"""Crawl client for validator IP resolution.

Probes each topology node's /crawl endpoint on port 2559 to extract
pubkey_validator, mapping validator master keys to their IP addresses.

Everything read here is unverified: the topology is self-reported by nodes,
and a node names its validator key without proving it. So only public IPv4
addresses are probed, in one canonical spelling and on the peer port, every
probe has a hard time and size limit, and a claim cannot move a validator
away from its known endpoint. Known endpoints are probed whether or not the
topology lists them, so a broken topology cannot hide a located validator.
"""

import asyncio
import ipaddress
import json
import logging
from typing import Optional

import httpx

from scoring_service.config import settings
from scoring_service.constants import PEER_PROTOCOL_PORT

logger = logging.getLogger(__name__)

# A /crawl body lists a node's peers and stays far below this size.
MAX_CRAWL_RESPONSE_BYTES = 1024 * 1024

# Wall-clock limit for one probe, from connecting to the last body byte. The
# HTTP timeout only limits the wait for the next bytes, so on its own it never
# ends a response sent a few bytes at a time.
PROBE_DEADLINE_SECONDS = 30

PROBE_CONCURRENCY = 16

# Far above the size of any PostFiat network. Known endpoints are probed
# first, then topology addresses up to this total, so a topology padded with
# fake addresses can neither stretch a round for hours nor push out the
# validators that are already located.
MAX_PROBED_ADDRESSES = 500

# Validator master keys are about 52 base58 characters.
MAX_VALIDATOR_KEY_LENGTH = 64

SKIPPED_ADDRESS_LOG_EXAMPLES = 5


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


def canonical_public_ipv4(ip: object) -> Optional[str]:
    """Return a topology address as a dotted public IPv4 address, or None.

    PostFiat nodes are reached over IPv4. The address is returned in its one
    canonical spelling, with an IPv4-mapped IPv6 address unwrapped, so every
    spelling of an address is probed, compared and stored as the same value.
    A hostname is rejected because what it resolves to is not known here, and
    a loopback, private or otherwise reserved address because it would point
    the probe at this host or its own network.
    """
    if not isinstance(ip, str):
        return None
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is None or address.scope_id is not None:
            return None
        address = address.ipv4_mapped
    # is_global alone still accepts multicast addresses.
    if not address.is_global or address.is_multicast:
        return None
    return str(address)


class CrawlClient:
    """Resolves validator IPs by probing topology nodes' /crawl endpoints."""

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None):
        self._transport = transport

    def _new_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=settings.http_request_timeout,
            verify=False,
            # A redirect would send the probe to a host the probed node chose.
            follow_redirects=False,
            # The size limit is applied to the bytes on the wire, so a
            # compressed body is not accepted.
            headers={"Accept-Encoding": "identity"},
            transport=self._transport,
        )

    @staticmethod
    async def _fetch_crawl_body(client: httpx.AsyncClient, url: str) -> object:
        """Read a /crawl body within the size limit and parse it."""
        body = bytearray()
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("body is compressed")
            async for chunk in response.aiter_raw():
                body.extend(chunk)
                if len(body) > MAX_CRAWL_RESPONSE_BYTES:
                    raise ValueError(
                        f"body is larger than {MAX_CRAWL_RESPONSE_BYTES} bytes"
                    )
        return json.loads(body)

    async def _probe_node(self, client: httpx.AsyncClient, ip: str) -> Optional[str]:
        """Probe a single node's /crawl endpoint. Returns pubkey_validator or None.

        The body comes from an arbitrary peer, so a non-object body, a
        non-object "server" section, or a pubkey_validator that is present
        but not a plausible key is logged and treated as no pubkey instead of
        raising and aborting the rest of the crawl.
        """
        url = f"https://{ip}:{PEER_PROTOCOL_PORT}/crawl"
        try:
            data = await asyncio.wait_for(
                self._fetch_crawl_body(client, url), PROBE_DEADLINE_SECONDS
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Failed to probe %s — no complete response within %d seconds",
                url,
                PROBE_DEADLINE_SECONDS,
            )
            return None
        except Exception as exc:
            # This is the boundary to one arbitrary node. Whatever its answer
            # raises (transport, TLS, encoding or parsing errors), that node
            # is treated as unreachable and the other probes go on.
            logger.warning("Failed to probe %s — %s", url, exc)
            return None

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
        if (
            len(pubkey) > MAX_VALIDATOR_KEY_LENGTH
            or not pubkey.isascii()
            or not pubkey.isalnum()
        ):
            # The value is archived as evidence, so anything that cannot be a
            # key is dropped here instead of reaching the database.
            logger.warning(
                "Ignoring malformed /crawl response from %s — "
                "server.pubkey_validator is not a validator key",
                url,
            )
            return None
        return pubkey

    async def _probe_addresses(self, addresses: list[str]) -> list[Optional[str]]:
        """Probe every address, a bounded number at a time, keeping their order."""
        slots = asyncio.Semaphore(PROBE_CONCURRENCY)

        async with self._new_http_client() as client:

            async def probe(ip: str) -> Optional[str]:
                async with slots:
                    return await self._probe_node(client, ip)

            return list(await asyncio.gather(*(probe(ip) for ip in addresses)))

    @staticmethod
    def _addresses_to_probe(
        topology_nodes: list[dict], known_addresses: list[str]
    ) -> list[str]:
        """List each address to probe once: known endpoints, then the topology."""
        reported = [node.get("ip") for node in topology_nodes if node.get("ip")]
        canonical = [canonical_public_ipv4(ip) for ip in reported]

        skipped = [ip for ip, public in zip(reported, canonical) if public is None]
        if skipped:
            logger.warning(
                "Skipping %d topology address(es) that are not public IPv4, e.g. %r",
                len(skipped),
                skipped[:SKIPPED_ADDRESS_LOG_EXAMPLES],
            )

        addresses = list(
            dict.fromkeys([*known_addresses, *(ip for ip in canonical if ip is not None)])
        )
        if len(addresses) > MAX_PROBED_ADDRESSES:
            logger.warning(
                "%d addresses to probe, more than a real network has — probing "
                "the known endpoints and the first topology addresses, %d in total",
                len(addresses),
                MAX_PROBED_ADDRESSES,
            )
        return addresses[:MAX_PROBED_ADDRESSES]

    def resolve_validators(
        self,
        topology_nodes: list[dict],
        master_keys: set[str],
        known_endpoints: dict[str, str],
    ) -> tuple[dict[str, str], list[dict]]:
        """Probe the known endpoints and each topology node's /crawl endpoint.

        Returns (resolved map {master_key: ip}, raw probe results list).
        Nodes that are unreachable, lack pubkey_validator, or aren't
        validators are skipped from the resolved map but still recorded
        in the raw probe results.

        A validator with a known endpoint resolves only when that address
        claims it; a claim from any other address is ignored. A validator
        without one resolves when exactly one address claims it, and stays
        unresolved when several do, because the claims cannot be told apart.
        """
        known_ips: dict[str, str] = {}
        for master_key in sorted(master_keys & known_endpoints.keys()):
            known_ip = canonical_public_ipv4(known_endpoints[master_key])
            if known_ip is None:
                logger.warning(
                    "Ignoring the stored endpoint %r of validator %s — not a public IPv4 address",
                    known_endpoints[master_key],
                    master_key[:12] + "...",
                )
            else:
                known_ips[master_key] = known_ip

        addresses = self._addresses_to_probe(topology_nodes, list(known_ips.values()))
        pubkeys = asyncio.run(self._probe_addresses(addresses))

        claims: dict[str, list[str]] = {}
        raw_probes: list[dict] = []
        for ip, pubkey in zip(addresses, pubkeys):
            raw_probes.append({
                "ip": ip,
                "port": PEER_PROTOCOL_PORT,
                "pubkey_validator": pubkey,
            })
            if pubkey and pubkey in master_keys:
                claims.setdefault(pubkey, []).append(ip)

        resolved: dict[str, str] = {}
        for master_key, ips in claims.items():
            known_ip = known_ips.get(master_key)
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
            elif master_key in known_endpoints:
                logger.warning(
                    "Validator %s left unresolved — its stored endpoint is not usable",
                    master_key[:12] + "...",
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
            "Resolved %d/%d validator IPs from %d addresses probed",
            len(resolved),
            len(master_keys),
            len(raw_probes),
        )
        return resolved, raw_probes
