"""Tests for the CrawlClient validator IP resolution."""

import asyncio
import gzip
import json
import logging
import ssl

import httpx
import pytest

from scoring_service.clients import crawl
from scoring_service.clients.crawl import (
    MAX_CRAWL_RESPONSE_BYTES,
    MAX_PROBED_ADDRESSES,
    PROBE_CONCURRENCY,
    PROBE_DEADLINE_SECONDS,
    CrawlClient,
    canonical_public_ipv4,
)
from scoring_service.constants import PEER_PROTOCOL_PORT


MASTER_KEYS = {"nHBvalidator1", "nHBvalidator2", "nHBvalidator3"}

TOPOLOGY_NODES = [
    {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node1"},
    {"ip": "20.0.0.2", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node2"},
    {"ip": "20.0.0.3", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node3"},
    {"ip": "20.0.0.4", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node4"},
]

PROBE_URL = f"https://20.0.0.1:{PEER_PROTOCOL_PORT}/crawl"

CRAWL_LOGGER = "scoring_service.clients.crawl"


def _crawl_response(pubkey_validator=None):
    """Build a /crawl JSON response."""
    server = {"server_state": "full", "version": "3.0.0"}
    if pubkey_validator:
        server["pubkey_validator"] = pubkey_validator
    return {"server": server, "overlay": [], "unl": {}}


def _streamed_response(body: bytes, headers: dict[str, str] | None = None) -> httpx.Response:
    """A response whose body arrives as a stream, as it does from a real node."""

    async def stream():
        yield body

    return httpx.Response(200, content=stream(), headers=headers)


def _json_response(body) -> httpx.Response:
    return _streamed_response(json.dumps(body).encode())


def _offline_client(handler) -> tuple[CrawlClient, list[str]]:
    """A CrawlClient answered by ``handler`` instead of the network.

    Returns the client and the list of URLs it requested. The client keeps
    its production HTTP settings; only the transport is replaced.
    """
    requested: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return handler(request)

    return CrawlClient(transport=httpx.MockTransport(record)), requested


def _claiming(validators_by_ip: dict[str, str | None]) -> tuple[CrawlClient, list[str]]:
    """A client whose node at each address claims the given validator key."""
    return _offline_client(
        lambda request: _json_response(
            _crawl_response(validators_by_ip.get(request.url.host))
        )
    )


def _probe(handler) -> str | None:
    """Probe 20.0.0.1 with a client answered by ``handler``."""
    client, _requested = _offline_client(handler)
    _resolved, raw = client.resolve_validators(TOPOLOGY_NODES[:1], MASTER_KEYS, {})
    return raw[0]["pubkey_validator"]


def _crawl_warnings(caplog):
    return [
        r for r in caplog.records
        if r.name == CRAWL_LOGGER and r.levelno == logging.WARNING
    ]


# (malformed /crawl body, field named in the warning, type named in the warning)
MALFORMED_BODIES = [
    (None, "body", "NoneType"),
    ([], "body", "list"),
    ("text", "body", "str"),
    (0, "body", "int"),
    ({"server": None}, "server", "NoneType"),
    ({"server": "up"}, "server", "str"),
    ({"server": []}, "server", "list"),
    ({"server": {"pubkey_validator": ["nH"]}}, "server.pubkey_validator", "list"),
    ({"server": {"pubkey_validator": 5}}, "server.pubkey_validator", "int"),
    ({"server": {"pubkey_validator": ""}}, "server.pubkey_validator", "an empty string"),
]
MALFORMED_IDS = [
    "body-null",
    "body-list",
    "body-string",
    "body-int",
    "server-null",
    "server-string",
    "server-list",
    "pubkey-list",
    "pubkey-int",
    "pubkey-empty",
]


class TestCanonicalPublicIpv4:
    @pytest.mark.parametrize(
        ("ip", "canonical"),
        [
            ("20.0.0.1", "20.0.0.1"),
            ("8.8.8.8", "8.8.8.8"),
            ("::ffff:8.8.8.8", "8.8.8.8"),
            ("::FFFF:8.8.8.8", "8.8.8.8"),
            ("0:0:0:0:0:ffff:808:808", "8.8.8.8"),
        ],
    )
    def test_returns_one_spelling_for_every_form_of_a_public_address(self, ip, canonical):
        assert canonical_public_ipv4(ip) == canonical

    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "192.0.2.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
        ],
    )
    def test_rejects_non_public_addresses(self, ip):
        assert canonical_public_ipv4(ip) is None

    @pytest.mark.parametrize(
        "ip",
        [
            "2606:4700:4700::1111",
            "::1",
            "::8.8.8.8",
            "2002:808:808::1",
            "64:ff9b::808:808",
            "2606:4700::1111%x]@127.0.0.1:8080#",
            "::ffff:8.8.8.8%eth0",
        ],
    )
    def test_rejects_ipv6_addresses(self, ip):
        assert canonical_public_ipv4(ip) is None

    @pytest.mark.parametrize(
        "ip",
        [
            "rpc.internal.example.com",
            "20.0.0.1/path",
            "20.0.0.1:443",
            "[20.0.0.1]",
            "20.0.0.1]",
            " 20.0.0.1",
            "020.0.0.1",
            "127.1",
            "bad\nhost",
            "",
            None,
            5,
            {"ip": "20.0.0.1"},
        ],
    )
    def test_rejects_values_that_are_not_a_literal_ip(self, ip):
        assert canonical_public_ipv4(ip) is None


class TestProbeNode:
    def test_extracts_pubkey_validator(self):
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        _resolved, raw = client.resolve_validators(TOPOLOGY_NODES[:1], MASTER_KEYS, {})

        assert raw == [{
            "ip": "20.0.0.1",
            "port": PEER_PROTOCOL_PORT,
            "pubkey_validator": "nHBvalidator1",
        }]
        assert requested == [PROBE_URL]

    def test_asks_for_an_uncompressed_body(self):
        encodings = []

        def handle(request):
            encodings.append(request.headers["Accept-Encoding"])
            return _json_response(_crawl_response())

        _probe(handle)

        assert encodings == ["identity"]

    def test_returns_none_on_missing_pubkey(self):
        assert _probe(lambda request: _json_response(_crawl_response())) is None

    def test_returns_none_on_missing_server_section(self):
        assert _probe(lambda request: _json_response({"overlay": []})) is None

    def test_returns_none_on_timeout(self):
        def handle(request):
            raise httpx.ReadTimeout("Connection timed out")

        assert _probe(handle) is None

    def test_returns_none_on_connect_error(self):
        def handle(request):
            raise httpx.ConnectError("Connection refused")

        assert _probe(handle) is None

    def test_returns_none_on_error_status(self):
        assert _probe(lambda request: httpx.Response(503)) is None

    def test_does_not_follow_a_redirect(self):
        def handle(request):
            if request.url.host == "20.0.0.1":
                return httpx.Response(
                    302, headers={"Location": "https://127.0.0.1:2559/crawl"}
                )
            return _json_response(_crawl_response("nHBvalidator1"))

        client, requested = _offline_client(handle)
        _resolved, raw = client.resolve_validators(TOPOLOGY_NODES[:1], MASTER_KEYS, {})

        assert raw[0]["pubkey_validator"] is None
        assert requested == [PROBE_URL]

    def test_stops_reading_a_body_that_exceeds_the_size_limit(self, caplog):
        chunk = b" " * 65536
        sent = []

        async def endless_body():
            while True:
                sent.append(len(chunk))
                yield chunk

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(lambda request: httpx.Response(200, content=endless_body()))

        assert result is None
        assert sum(sent) <= MAX_CRAWL_RESPONSE_BYTES + 2 * len(chunk)
        assert f"larger than {MAX_CRAWL_RESPONSE_BYTES} bytes" in (
            _crawl_warnings(caplog)[0].getMessage()
        )

    def test_rejects_a_compressed_body(self, caplog):
        compressed = gzip.compress(json.dumps(_crawl_response("nHBvalidator1")).encode())

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(
                lambda request: _streamed_response(
                    compressed, headers={"Content-Encoding": "gzip"}
                )
            )

        assert result is None
        assert "body is compressed" in _crawl_warnings(caplog)[0].getMessage()

    def test_gives_up_on_a_response_that_does_not_arrive_within_the_deadline(
        self, caplog, monkeypatch
    ):
        monkeypatch.setattr(crawl, "PROBE_DEADLINE_SECONDS", 0.05)

        async def stalled_before_any_response(request):
            await asyncio.sleep(5)
            return _json_response(_crawl_response("nHBvalidator1"))

        client = CrawlClient(transport=httpx.MockTransport(stalled_before_any_response))
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            _resolved, raw = client.resolve_validators(TOPOLOGY_NODES[:1], MASTER_KEYS, {})

        assert raw[0]["pubkey_validator"] is None
        assert "no complete response within" in _crawl_warnings(caplog)[0].getMessage()

    def test_gives_up_on_a_body_that_keeps_arriving_past_the_deadline(self, monkeypatch):
        monkeypatch.setattr(crawl, "PROBE_DEADLINE_SECONDS", 0.05)

        async def slow_body():
            while True:
                await asyncio.sleep(0.01)
                yield b" "

        assert _probe(lambda request: httpx.Response(200, content=slow_body())) is None

    def test_returns_none_on_a_body_nested_too_deeply_to_parse(self):
        depth = 100_000
        nested = b"[" * depth + b"]" * depth

        assert _probe(lambda request: _streamed_response(nested)) is None

    @pytest.mark.parametrize(
        "pubkey",
        ["nHB\u0000validator1", "\ud800", "nHB validator1", "n" * 65, "nHB-validator1"],
        ids=["null-character", "lone-surrogate", "space", "too-long", "punctuation"],
    )
    def test_drops_a_pubkey_that_cannot_be_a_validator_key(self, caplog, pubkey):
        body = json.dumps({"server": {"pubkey_validator": pubkey}}).encode()

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(lambda request: _streamed_response(body))

        assert result is None
        assert "is not a validator key" in _crawl_warnings(caplog)[0].getMessage()

    @pytest.mark.parametrize(
        ("body", "field", "kind"), MALFORMED_BODIES, ids=MALFORMED_IDS
    )
    def test_returns_none_and_warns_on_malformed_body(self, caplog, body, field, kind):
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(lambda request: _json_response(body))

        assert result is None
        warnings = _crawl_warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].getMessage() == (
            f"Ignoring malformed /crawl response from {PROBE_URL} — "
            f"{field} is {kind}, expected "
            + ("a non-empty string" if field == "server.pubkey_validator" else "an object")
        )

    @pytest.mark.parametrize(
        "body",
        [{"server": {}}, {"overlay": []}],
        ids=["server-empty", "server-missing"],
    )
    def test_missing_pubkey_returns_none_without_warning(self, caplog, body):
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(lambda request: _json_response(body))

        assert result is None
        assert _crawl_warnings(caplog) == []

    def test_transport_error_keeps_existing_warning(self, caplog):
        def handle(request):
            raise httpx.ConnectError("Connection refused")

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = _probe(handle)

        assert result is None
        warnings = _crawl_warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].getMessage() == (
            f"Failed to probe {PROBE_URL} — Connection refused"
        )


class TestResolveValidators:
    def test_resolves_matching_validators(self):
        client, _requested = _claiming(
            {"20.0.0.1": "nHBvalidator1", "20.0.0.2": "nHBvalidator2"}
        )

        result, raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})

        assert result == {"nHBvalidator1": "20.0.0.1", "nHBvalidator2": "20.0.0.2"}
        assert [entry["ip"] for entry in raw] == [
            "20.0.0.1", "20.0.0.2", "20.0.0.3", "20.0.0.4",
        ]

    def test_raw_probes_capture_all_results(self):
        client, _requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        _result, raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})

        assert raw[0]["pubkey_validator"] == "nHBvalidator1"
        assert raw[1]["pubkey_validator"] is None

    def test_skips_non_validators(self):
        client, _requested = _claiming({"20.0.0.1": "nHBunknownkey"})

        result, raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})

        assert result == {}
        assert raw[0]["pubkey_validator"] == "nHBunknownkey"

    def test_skips_nodes_with_null_ip(self):
        nodes = [
            {"ip": None, "port": PEER_PROTOCOL_PORT, "node_public_key": "n9null"},
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node1"},
        ]
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert len(raw) == 1
        assert requested == [PROBE_URL]

    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "10.0.0.1",
            "rpc.internal.example.com",
            "20.0.0.9/path",
            "bad\nhost",
            "2606:4700:4700::1111",
            "2606:4700::1111%x]@127.0.0.1:8080#",
        ],
    )
    def test_never_probes_an_address_that_is_not_a_public_ipv4(self, ip):
        nodes = [
            {"ip": ip, "port": PEER_PROTOCOL_PORT, "node_public_key": "n9bad"},
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node1"},
        ]
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert [entry["ip"] for entry in raw] == ["20.0.0.1"]
        assert requested == [PROBE_URL]

    @pytest.mark.parametrize("port", [None, 443, 5005, "6006"])
    def test_always_probes_the_peer_port(self, port):
        nodes = [{"ip": "20.0.0.1", "port": port, "node_public_key": "n9node1"}]
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        _result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert requested == [PROBE_URL]
        assert raw[0]["port"] == PEER_PROTOCOL_PORT

    def test_probes_an_address_once_however_it_is_spelled(self):
        nodes = [
            {"ip": "20.0.0.1", "node_public_key": "n9a"},
            {"ip": "20.0.0.1", "node_public_key": "n9b"},
            {"ip": "::ffff:20.0.0.1", "node_public_key": "n9c"},
            {"ip": "0:0:0:0:0:ffff:1400:1", "node_public_key": "n9d"},
        ]
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert requested == [PROBE_URL]
        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert [entry["ip"] for entry in raw] == ["20.0.0.1"]

    def test_returns_empty_for_empty_topology(self):
        client, requested = _claiming({})

        result, raw = client.resolve_validators([], MASTER_KEYS, {})

        assert result == {}
        assert raw == []
        assert requested == []

    def test_caps_a_padded_topology_without_failing(self, caplog):
        nodes = [
            {"ip": f"20.0.{index // 250}.{index % 250 + 1}"}
            for index in range(MAX_PROBED_ADDRESSES + 100)
        ]
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert len(requested) == MAX_PROBED_ADDRESSES
        assert len(raw) == MAX_PROBED_ADDRESSES
        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert "more than a real network has" in _crawl_warnings(caplog)[0].getMessage()

    @pytest.mark.parametrize(
        "error",
        [ssl.SSLError("record layer failure"), OSError("socket closed"), RuntimeError("unexpected")],
        ids=["tls-error", "os-error", "unexpected-error"],
    )
    def test_a_node_failing_in_any_way_does_not_stop_the_other_probes(self, error):
        def handle(request):
            if request.url.host == "20.0.0.1":
                raise error
            return _json_response(_crawl_response("nHBvalidator2"))

        client, _requested = _offline_client(handle)
        result, raw = client.resolve_validators(TOPOLOGY_NODES[:2], MASTER_KEYS, {})

        assert result == {"nHBvalidator2": "20.0.0.2"}
        assert raw[0]["pubkey_validator"] is None

    def test_probes_several_addresses_at_once_within_the_concurrency_limit(self):
        nodes = [{"ip": f"20.0.0.{index + 1}"} for index in range(PROBE_CONCURRENCY * 3)]
        in_flight = 0
        most_in_flight = 0

        async def handle(request):
            nonlocal in_flight, most_in_flight
            in_flight += 1
            most_in_flight = max(most_in_flight, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return _json_response(_crawl_response())

        client = CrawlClient(transport=httpx.MockTransport(handle))
        client.resolve_validators(nodes, MASTER_KEYS, {})

        assert most_in_flight == PROBE_CONCURRENCY

    def test_mixed_topology(self):
        """Some nodes resolve, some fail, some aren't validators."""
        nodes = [
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9a"},
            {"ip": "20.0.0.2", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9b"},
            {"ip": None, "port": None, "node_public_key": "n9c"},
            {"ip": "20.0.0.4", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9d"},
            {"ip": "20.0.0.5", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9e"},
        ]

        def handle(request):
            if request.url.host == "20.0.0.2":
                raise httpx.ConnectError("Connection refused")
            claims = {
                "20.0.0.1": "nHBvalidator1",
                "20.0.0.4": "nHBunknown",
                "20.0.0.5": "nHBvalidator3",
            }
            return _json_response(_crawl_response(claims[request.url.host]))

        client, _requested = _offline_client(handle)
        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})

        assert result == {"nHBvalidator1": "20.0.0.1", "nHBvalidator3": "20.0.0.5"}
        assert len(raw) == 4

    @pytest.mark.parametrize(
        ("body", "field", "kind"), MALFORMED_BODIES, ids=MALFORMED_IDS
    )
    def test_malformed_node_does_not_stop_next_node(self, caplog, body, field, kind):
        """A bad /crawl body from one peer is skipped; the next peer still resolves."""
        bodies = {"20.0.0.1": body, "20.0.0.2": _crawl_response("nHBvalidator2")}
        client, _requested = _offline_client(
            lambda request: _json_response(bodies[request.url.host])
        )

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, raw = client.resolve_validators(TOPOLOGY_NODES[:2], MASTER_KEYS, {})

        assert result == {"nHBvalidator2": "20.0.0.2"}
        assert raw[0]["pubkey_validator"] is None
        assert raw[1]["pubkey_validator"] == "nHBvalidator2"
        warnings = _crawl_warnings(caplog)
        assert len(warnings) == 1
        assert f"{field} is {kind}" in warnings[0].getMessage()


class TestKnownEndpoints:
    """A validator with a known endpoint cannot be moved by another address's claim."""

    def test_resolves_at_the_known_endpoint_when_it_claims_the_validator(self):
        client, _requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.1"}
        )

        assert result == {"nHBvalidator1": "20.0.0.1"}

    def test_ignores_a_claim_from_another_address(self, caplog):
        client, _requested = _claiming({"20.0.0.2": "nHBvalidator1"})

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, raw = client.resolve_validators(
                TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.1"}
            )

        assert result == {}
        assert raw[1]["pubkey_validator"] == "nHBvalidator1"
        assert "its known endpoint is 20.0.0.1" in _crawl_warnings(caplog)[0].getMessage()

    def test_keeps_the_known_endpoint_when_another_address_also_claims(self):
        client, _requested = _claiming(
            {"20.0.0.1": "nHBvalidator1", "20.0.0.2": "nHBvalidator1"}
        )

        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.2"}
        )

        assert result == {"nHBvalidator1": "20.0.0.2"}

    def test_resolves_at_the_known_endpoint_when_the_topology_spells_it_differently(self):
        nodes = [{"ip": "::ffff:20.0.0.1", "node_public_key": "n9node1"}]
        client, _requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, _raw = client.resolve_validators(
            nodes, MASTER_KEYS, {"nHBvalidator1": "20.0.0.1"}
        )

        assert result == {"nHBvalidator1": "20.0.0.1"}

    def test_probes_a_known_endpoint_that_the_topology_does_not_list(self):
        client, requested = _claiming({"20.0.9.9": "nHBvalidator1"})

        result, raw = client.resolve_validators(
            TOPOLOGY_NODES[:1], MASTER_KEYS, {"nHBvalidator1": "20.0.9.9"}
        )

        assert result == {"nHBvalidator1": "20.0.9.9"}
        assert requested[0] == f"https://20.0.9.9:{PEER_PROTOCOL_PORT}/crawl"
        assert [entry["ip"] for entry in raw] == ["20.0.9.9", "20.0.0.1"]

    def test_known_endpoints_are_probed_before_a_padded_topology_is_cut(self):
        padding = [
            {"ip": f"20.1.{index // 250}.{index % 250 + 1}"}
            for index in range(MAX_PROBED_ADDRESSES + 100)
        ]
        client, requested = _claiming({"20.0.9.9": "nHBvalidator1"})

        result, _raw = client.resolve_validators(
            padding, MASTER_KEYS, {"nHBvalidator1": "20.0.9.9"}
        )

        assert result == {"nHBvalidator1": "20.0.9.9"}
        assert len(requested) == MAX_PROBED_ADDRESSES

    def test_only_probes_the_known_endpoints_of_validators_in_the_round(self):
        client, requested = _claiming({})

        client.resolve_validators([], MASTER_KEYS, {"nHBgone": "20.0.9.9"})

        assert requested == []

    def test_reads_a_stored_endpoint_in_any_spelling(self):
        client, _requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "::ffff:20.0.0.1"}
        )

        assert result == {"nHBvalidator1": "20.0.0.1"}

    def test_never_probes_a_stored_endpoint_that_is_not_a_public_ipv4(self, caplog):
        client, requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, _raw = client.resolve_validators(
                TOPOLOGY_NODES[:1], MASTER_KEYS, {"nHBvalidator1": "10.0.0.1"}
            )

        assert result == {}
        assert requested == [PROBE_URL]
        assert "Ignoring the stored endpoint '10.0.0.1'" in (
            _crawl_warnings(caplog)[0].getMessage()
        )

    def test_leaves_an_unknown_validator_unresolved_when_several_addresses_claim_it(
        self, caplog
    ):
        client, _requested = _claiming({
            "20.0.0.1": "nHBvalidator1",
            "20.0.0.2": "nHBvalidator1",
            "20.0.0.3": "nHBvalidator2",
        })

        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, _raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})

        assert result == {"nHBvalidator2": "20.0.0.3"}
        assert "claimed by several addresses" in _crawl_warnings(caplog)[0].getMessage()

    def test_a_known_endpoint_of_another_validator_does_not_affect_resolution(self):
        client, _requested = _claiming({"20.0.0.1": "nHBvalidator1"})

        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator2": "20.0.0.9"}
        )

        assert result == {"nHBvalidator1": "20.0.0.1"}
