"""Tests for the CrawlClient validator IP resolution."""

import json
import logging
from unittest.mock import patch

import httpx
import pytest

from scoring_service.clients import crawl
from scoring_service.clients.crawl import (
    MAX_CRAWL_RESPONSE_BYTES,
    PROBE_DEADLINE_SECONDS,
    CrawlClient,
    is_public_ip,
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


def _crawl_response(pubkey_validator=None):
    """Build a mock /crawl JSON response."""
    server = {"server_state": "full", "version": "3.0.0"}
    if pubkey_validator:
        server["pubkey_validator"] = pubkey_validator
    return {"server": server, "overlay": [], "unl": {}}


def _offline_client(handler) -> CrawlClient:
    """A CrawlClient whose requests are answered by ``handler``, never the network."""
    client = CrawlClient()
    client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _answering(json_data) -> CrawlClient:
    body = json.dumps(json_data).encode()
    return _offline_client(lambda request: httpx.Response(200, content=body))


def _raising(error: Exception) -> CrawlClient:
    def handle(request):
        raise error

    return _offline_client(handle)


CRAWL_LOGGER = "scoring_service.clients.crawl"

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


def _crawl_warnings(caplog):
    return [
        r for r in caplog.records
        if r.name == CRAWL_LOGGER and r.levelno == logging.WARNING
    ]


class TestIsPublicIp:
    @pytest.mark.parametrize(
        "ip",
        ["20.0.0.1", "8.8.8.8", "2606:4700:4700::1111", "[2606:4700:4700::1111]", "::ffff:8.8.8.8"],
    )
    def test_accepts_public_addresses(self, ip):
        assert is_public_ip(ip) is True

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
            "ff0e::1",
            "::",
            "::1",
            "fe80::1",
            "fd00::1",
            "2001:db8::1",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "2002:7f00:1::1",
            "64:ff9b::7f00:1",
        ],
    )
    def test_rejects_non_public_addresses(self, ip):
        assert is_public_ip(ip) is False

    @pytest.mark.parametrize(
        "ip",
        ["rpc.internal.example.com", "20.0.0.1/path", "20.0.0.1:443", "127.1", "", None, 5, {"ip": "20.0.0.1"}],
    )
    def test_rejects_values_that_are_not_a_literal_ip(self, ip):
        assert is_public_ip(ip) is False


class TestProbeNode:
    def test_extracts_pubkey_validator(self):
        seen = []

        def handle(request):
            seen.append(str(request.url))
            return httpx.Response(200, json=_crawl_response("nHBvalidator1"))

        client = _offline_client(handle)
        result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
        assert result == "nHBvalidator1"
        assert seen == [PROBE_URL]

    def test_returns_none_on_missing_pubkey(self):
        client = _answering(_crawl_response())
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    def test_returns_none_on_missing_server_section(self):
        client = _answering({"overlay": []})
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    def test_returns_none_on_timeout(self):
        client = _raising(httpx.ReadTimeout("Connection timed out"))
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    def test_returns_none_on_connect_error(self):
        client = _raising(httpx.ConnectError("Connection refused"))
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    def test_returns_none_on_error_status(self):
        client = _offline_client(lambda request: httpx.Response(503))
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    def test_does_not_follow_a_redirect(self):
        seen = []

        def handle(request):
            seen.append(str(request.url))
            if request.url.host == "20.0.0.1":
                return httpx.Response(
                    302, headers={"Location": "https://127.0.0.1:2559/crawl"}
                )
            return httpx.Response(200, json=_crawl_response("nHBvalidator1"))

        client = _offline_client(handle)
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None
        assert seen == [PROBE_URL]

    def test_returns_none_when_the_body_exceeds_the_size_limit(self, caplog):
        oversized = b" " * (MAX_CRAWL_RESPONSE_BYTES + 1)
        client = _offline_client(lambda request: httpx.Response(200, content=oversized))
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
        assert result is None
        assert f"larger than {MAX_CRAWL_RESPONSE_BYTES} bytes" in (
            _crawl_warnings(caplog)[0].getMessage()
        )

    def test_returns_none_when_the_body_does_not_finish_within_the_deadline(
        self, caplog, monkeypatch
    ):
        chunks = [b'{"server": {"pubkey_', b'validator": "nHBvalidator1"}}']
        client = _offline_client(
            lambda request: httpx.Response(200, content=iter(chunks))
        )
        clock = iter([0.0, PROBE_DEADLINE_SECONDS + 1.0])
        monkeypatch.setattr(crawl.time, "monotonic", lambda: next(clock))
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
        assert result is None
        assert f"within {PROBE_DEADLINE_SECONDS} seconds" in (
            _crawl_warnings(caplog)[0].getMessage()
        )

    def test_returns_none_on_a_body_nested_too_deeply_to_parse(self):
        depth = 100_000
        nested = b"[" * depth + b"]" * depth
        client = _offline_client(lambda request: httpx.Response(200, content=nested))
        assert client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT) is None

    @pytest.mark.parametrize(
        ("body", "field", "kind"), MALFORMED_BODIES, ids=MALFORMED_IDS
    )
    def test_returns_none_and_warns_on_malformed_body(self, caplog, body, field, kind):
        client = _answering(body)
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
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
        client = _answering(body)
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
        assert result is None
        assert _crawl_warnings(caplog) == []

    def test_transport_error_keeps_existing_warning(self, caplog):
        client = _raising(httpx.ConnectError("Connection refused"))
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result = client._probe_node("20.0.0.1", PEER_PROTOCOL_PORT)
        assert result is None
        warnings = _crawl_warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].getMessage() == (
            f"Failed to probe {PROBE_URL} — Connection refused"
        )


class TestResolveValidators:
    @patch.object(CrawlClient, "_probe_node")
    def test_resolves_matching_validators(self, mock_probe):
        mock_probe.side_effect = ["nHBvalidator1", "nHBvalidator2", None, None]
        client = CrawlClient()
        result, raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})
        assert result == {"nHBvalidator1": "20.0.0.1", "nHBvalidator2": "20.0.0.2"}
        assert len(raw) == 4

    @patch.object(CrawlClient, "_probe_node")
    def test_raw_probes_capture_all_results(self, mock_probe):
        mock_probe.side_effect = ["nHBvalidator1", None, None, None]
        client = CrawlClient()
        _result, raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})
        assert raw[0] == {
            "ip": "20.0.0.1",
            "port": PEER_PROTOCOL_PORT,
            "pubkey_validator": "nHBvalidator1",
        }
        assert raw[1]["pubkey_validator"] is None

    @patch.object(CrawlClient, "_probe_node")
    def test_skips_non_validators(self, mock_probe):
        mock_probe.side_effect = ["nHBunknown_key", None, None, None]
        client = CrawlClient()
        result, _raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})
        assert result == {}

    @patch.object(CrawlClient, "_probe_node")
    def test_skips_nodes_with_null_ip(self, mock_probe):
        nodes = [
            {"ip": None, "port": PEER_PROTOCOL_PORT, "node_public_key": "n9null"},
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node1"},
        ]
        mock_probe.return_value = "nHBvalidator1"
        client = CrawlClient()
        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})
        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert len(raw) == 1
        mock_probe.assert_called_once_with("20.0.0.1", PEER_PROTOCOL_PORT)

    @pytest.mark.parametrize(
        "ip",
        ["127.0.0.1", "10.0.0.1", "rpc.internal.example.com", "20.0.0.9/path", "bad\nhost"],
    )
    @patch.object(CrawlClient, "_probe_node")
    def test_never_probes_an_address_that_is_not_a_public_ip(self, mock_probe, ip):
        nodes = [
            {"ip": ip, "port": PEER_PROTOCOL_PORT, "node_public_key": "n9bad"},
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9node1"},
        ]
        mock_probe.return_value = "nHBvalidator1"
        client = CrawlClient()
        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})
        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert [entry["ip"] for entry in raw] == ["20.0.0.1"]
        mock_probe.assert_called_once_with("20.0.0.1", PEER_PROTOCOL_PORT)

    @pytest.mark.parametrize("port", [None, 443, 5005, "6006"])
    @patch.object(CrawlClient, "_probe_node")
    def test_always_probes_the_peer_port(self, mock_probe, port):
        nodes = [{"ip": "20.0.0.1", "port": port, "node_public_key": "n9node1"}]
        mock_probe.return_value = "nHBvalidator1"
        client = CrawlClient()
        _result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})
        mock_probe.assert_called_once_with("20.0.0.1", PEER_PROTOCOL_PORT)
        assert raw[0]["port"] == PEER_PROTOCOL_PORT

    @patch.object(CrawlClient, "_probe_node")
    def test_probes_an_address_once_when_several_nodes_share_it(self, mock_probe):
        nodes = [
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9a"},
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9b"},
        ]
        mock_probe.return_value = "nHBvalidator1"
        client = CrawlClient()
        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})
        assert result == {"nHBvalidator1": "20.0.0.1"}
        assert len(raw) == 1
        mock_probe.assert_called_once()

    @patch.object(CrawlClient, "_probe_node")
    def test_returns_empty_for_empty_topology(self, mock_probe):
        client = CrawlClient()
        result, raw = client.resolve_validators([], MASTER_KEYS, {})
        assert result == {}
        assert raw == []
        mock_probe.assert_not_called()

    @patch.object(CrawlClient, "_probe_node")
    def test_mixed_topology(self, mock_probe):
        """Some nodes resolve, some fail, some aren't validators."""
        nodes = [
            {"ip": "20.0.0.1", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9a"},
            {"ip": "20.0.0.2", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9b"},
            {"ip": None, "port": None, "node_public_key": "n9c"},
            {"ip": "20.0.0.4", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9d"},
            {"ip": "20.0.0.5", "port": PEER_PROTOCOL_PORT, "node_public_key": "n9e"},
        ]
        mock_probe.side_effect = [
            "nHBvalidator1",    # matches
            None,               # unreachable
            # null IP skipped
            "nHBunknown",       # not a validator
            "nHBvalidator3",    # matches
        ]
        client = CrawlClient()
        result, raw = client.resolve_validators(nodes, MASTER_KEYS, {})
        assert result == {"nHBvalidator1": "20.0.0.1", "nHBvalidator3": "20.0.0.5"}
        assert len(raw) == 4

    @pytest.mark.parametrize(
        ("body", "field", "kind"), MALFORMED_BODIES, ids=MALFORMED_IDS
    )
    def test_malformed_node_does_not_stop_next_node(self, caplog, body, field, kind):
        """A bad /crawl body from one peer is skipped; the next peer still resolves."""
        bodies = {"20.0.0.1": body, "20.0.0.2": _crawl_response("nHBvalidator2")}
        client = _offline_client(
            lambda request: httpx.Response(
                200, content=json.dumps(bodies[request.url.host]).encode()
            )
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

    @patch.object(CrawlClient, "_probe_node")
    def test_resolves_at_the_known_endpoint_when_it_claims_the_validator(self, mock_probe):
        mock_probe.side_effect = ["nHBvalidator1", None, None, None]
        client = CrawlClient()
        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.1"}
        )
        assert result == {"nHBvalidator1": "20.0.0.1"}

    @patch.object(CrawlClient, "_probe_node")
    def test_ignores_a_claim_from_another_address(self, mock_probe, caplog):
        mock_probe.side_effect = [None, "nHBvalidator1", None, None]
        client = CrawlClient()
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, raw = client.resolve_validators(
                TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.1"}
            )
        assert result == {}
        assert raw[1]["pubkey_validator"] == "nHBvalidator1"
        assert "its known endpoint is 20.0.0.1" in _crawl_warnings(caplog)[0].getMessage()

    @patch.object(CrawlClient, "_probe_node")
    def test_keeps_the_known_endpoint_when_another_address_also_claims(self, mock_probe):
        mock_probe.side_effect = ["nHBvalidator1", "nHBvalidator1", None, None]
        client = CrawlClient()
        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator1": "20.0.0.2"}
        )
        assert result == {"nHBvalidator1": "20.0.0.2"}

    @patch.object(CrawlClient, "_probe_node")
    def test_leaves_an_unknown_validator_unresolved_when_several_addresses_claim_it(
        self, mock_probe, caplog
    ):
        mock_probe.side_effect = ["nHBvalidator1", "nHBvalidator1", "nHBvalidator2", None]
        client = CrawlClient()
        with caplog.at_level(logging.WARNING, logger=CRAWL_LOGGER):
            result, _raw = client.resolve_validators(TOPOLOGY_NODES, MASTER_KEYS, {})
        assert result == {"nHBvalidator2": "20.0.0.3"}
        assert "claimed by several addresses" in _crawl_warnings(caplog)[0].getMessage()

    @patch.object(CrawlClient, "_probe_node")
    def test_a_known_endpoint_of_another_validator_does_not_affect_resolution(self, mock_probe):
        mock_probe.side_effect = ["nHBvalidator1", None, None, None]
        client = CrawlClient()
        result, _raw = client.resolve_validators(
            TOPOLOGY_NODES, MASTER_KEYS, {"nHBvalidator2": "20.0.0.9"}
        )
        assert result == {"nHBvalidator1": "20.0.0.1"}


class TestRealUrlParsing:
    """Exercise HTTPX URL parsing with an offline transport."""

    def test_mixed_ipv6_ipv4_topology_preserves_original_ips(self):
        seen = []

        def handle(request):
            seen.append(str(request.url))
            key = "nHBvalidator1" if request.url.host == "2606:4700::1111" else "nHBvalidator2"
            return httpx.Response(200, json=_crawl_response(key))

        client = _offline_client(handle)
        try:
            result, raw = client.resolve_validators([
                {"ip": "2606:4700::1111", "port": 2559},
                {"ip": "20.0.0.1", "port": 2559},
            ], MASTER_KEYS, {})
        finally:
            client.close()
        assert seen == ["https://[2606:4700::1111]:2559/crawl", "https://20.0.0.1:2559/crawl"]
        assert result == {"nHBvalidator1": "2606:4700::1111", "nHBvalidator2": "20.0.0.1"}
        assert [entry["ip"] for entry in raw] == ["2606:4700::1111", "20.0.0.1"]

    def test_already_bracketed_ipv6_is_not_double_wrapped(self):
        seen = []

        def handle(request):
            seen.append(str(request.url))
            return httpx.Response(200, json=_crawl_response("nHBvalidator1"))

        client = _offline_client(handle)
        try:
            assert client._probe_node("[2606:4700::1111]", 51235) == "nHBvalidator1"
        finally:
            client.close()
        assert seen == ["https://[2606:4700::1111]:51235/crawl"]
