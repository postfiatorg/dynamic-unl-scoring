"""Crawl client for validator IP resolution.

Probes each topology node's /crawl endpoint on port 2559 to extract
pubkey_validator, mapping validator master keys to their IP addresses.

Everything read here is unverified: the topology is self-reported by nodes,
and a node names its validator key without proving it. So only public IP
addresses on the peer port are probed, a probe has a size and a time limit,
and a claim cannot move a validator away from its known endpoint.
"""

import ipaddress
import json
import logging
import time
from typing import Optional

import httpx

from scoring_service.config import settings
from scoring_service.constants import PEER_PROTOCOL_PORT

logger = logging.getLogger(__name__)

# A /crawl body lists a node's peers and stays far below this size.
MAX_CRAWL_RESPONSE_BYTES = 1024 * 1024

# Total time allowed for one probe. The HTTP timeout only limits the wait for
# the next chunk, so on its own it never ends a body sent a few bytes at a time.
PROBE_DEADLINE_SECONDS = 30

# NAT64 addresses carry an IPv4 address inside a prefix that is itself public.
NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")


def _malformed(url: str, field: str, value: object, expected: str) -> None:
    """Log a malformed /crawl response and return None (no pubkey)."""
    kind = "an empty string" if value == "" else type(value).__name__
    logger.warning(
        "Ignoring malformed /crawl response from %s — %s is %s, expected %s",
        url,
        field,
        kind,
        expected,
    )
    return None


def is_public_ip(ip: object) -> bool:
    """Whether a topology address is a literal IP on the public internet.

    A hostname is rejected because what it resolves to is not known here, and
    a loopback, private or otherwise reserved address because it would point
    the probe at this host or its own network.
    """
    if not isinstance(ip, str):
        return False
    try:
        address = ipaddress.ip_address(ip.removeprefix("[").removesuffix("]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address.sixtofour or address.teredo or address in NAT64_NETWORK:
            # These forms embed an IPv4 address that is not checked here.
            return False
    # is_global alone still accepts multicast addresses.
    return address.is_global and not address.is_multicast


class CrawlClient:
    """Resolves validator IPs by probing topology nodes' /crawl endpoints."""

    def __init__(self):
        self._client = httpx.Client(
            timeout=settings.http_request_timeout,
            verify=False,
        )

    def close(self):
        self._client.close()

    def _fetch_crawl_body(self, url: str) -> object:
        """Read a /crawl body within the size and time limits and parse it."""
        deadline = time.monotonic() + PROBE_DEADLINE_SECONDS
        body = bytearray()
        with self._client.stream("GET", url) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_CRAWL_RESPONSE_BYTES:
                    raise ValueError(
                        f"body is larger than {MAX_CRAWL_RESPONSE_BYTES} bytes"
                    )
                if time.monotonic() > deadline:
                    raise ValueError(
                        f"body did not finish within {PROBE_DEADLINE_SECONDS} seconds"
                    )
        return json.loads(body)

    def _probe_node(self, ip: str, port: int) -> Optional[str]:
        """Probe a single node's /crawl endpoint. Returns pubkey_validator or None.

        The body comes from an arbitrary peer, so a non-object body, a
        non-object "server" section, or a pubkey_validator that is present
        but not a non-empty string is logged and treated as no pubkey
        instead of raising and aborting the rest of the crawl.
        """
        host = f"[{ip}]" if ":" in ip and not ip.startswith("[") else ip
        url = f"https://{host}:{port}/crawl"
        try:
            data = self._fetch_crawl_body(url)
            if not isinstance(data, dict):
                return _malformed(url, "body", data, "an object")
            server = data.get("server", {})
            if not isinstance(server, dict):
                return _malformed(url, "server", server, "an object")
            if "pubkey_validator" not in server:
                return None
            pubkey = server["pubkey_validator"]
            if not isinstance(pubkey, str) or not pubkey:
                return _malformed(
                    url, "server.pubkey_validator", pubkey, "a non-empty string"
                )
            return pubkey
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as exc:
            logger.warning("Failed to probe %s — %s", url, exc)
            return None

    def _collect_claims(
        self, topology_nodes: list[dict], master_keys: set[str]
    ) -> tuple[dict[str, list[str]], list[dict]]:
        """Probe every public topology address once.

        Returns ({master_key: [ip, ...]}, raw probe results list): the
        addresses whose node claims each validator, in probe order.
        """
        claims: dict[str, list[str]] = {}
        raw_probes: list[dict] = []
        probed: set[str] = set()

        for node in topology_nodes:
            ip = node.get("ip")
            if not ip:
                continue
            if not is_public_ip(ip):
                logger.warning("Skipping topology address %r — not a public IP", ip)
                continue
            if ip in probed:
                continue

            probed.add(ip)
            pubkey = self._probe_node(ip, PEER_PROTOCOL_PORT)

            raw_probes.append({
                "ip": ip,
                "port": PEER_PROTOCOL_PORT,
                "pubkey_validator": pubkey,
            })

            if pubkey and pubkey in master_keys:
                claims.setdefault(pubkey, []).append(ip)

        return claims, raw_probes

    def resolve_validators(
        self,
        topology_nodes: list[dict],
        master_keys: set[str],
        known_endpoints: dict[str, str],
    ) -> tuple[dict[str, str], list[dict]]:
        """Probe each topology node's /crawl endpoint.

        Returns (resolved map {master_key: ip}, raw probe results list).
        Nodes that are unreachable, lack pubkey_validator, or aren't
        validators are skipped from the resolved map but still recorded
        in the raw probe results.

        A validator with a known endpoint resolves only when that address
        claims it; a claim from any other address is ignored. A validator
        without one resolves when exactly one address claims it, and stays
        unresolved when several do, because the claims cannot be told apart.
        """
        claims, raw_probes = self._collect_claims(topology_nodes, master_keys)
        resolved: dict[str, str] = {}

        for master_key, ips in claims.items():
            known_ip = known_endpoints.get(master_key)
            if known_ip is not None:
                if known_ip in ips:
                    resolved[master_key] = known_ip
                else:
                    logger.warning(
                        "Ignoring claim on validator %s from %s — its known endpoint is %s",
                        master_key[:12] + "...",
                        ", ".join(ips),
                        known_ip,
                    )
            elif len(ips) == 1:
                resolved[master_key] = ips[0]
            else:
                logger.warning(
                    "Validator %s is claimed by several addresses (%s) — left unresolved",
                    master_key[:12] + "...",
                    ", ".join(ips),
                )

        for master_key, ip in resolved.items():
            logger.info("Resolved validator %s → %s", master_key[:12] + "...", ip)

        logger.info(
            "Resolved %d/%d validator IPs from %d topology addresses probed",
            len(resolved),
            len(master_keys),
            len(raw_probes),
        )
        return resolved, raw_probes
