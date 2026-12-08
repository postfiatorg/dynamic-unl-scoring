"""Tests for the DataCollectorService."""

import json
from unittest.mock import MagicMock, patch

import pytest

from scoring_service.models import ValidatorProfile
from scoring_service.server_version import ServerVersion
from scoring_service.services.collector import (
    DataCollectorService,
    _content_hash,
    _filter_eligible_validators,
    check_known_endpoints_confirmed,
    check_minimum_safe_version,
)


def _make_validators():
    return [
        ValidatorProfile(
            master_key="nHBval1",
            signing_key="n9sign1",
            server_version="1.0.4",
        ),
        ValidatorProfile(
            master_key="nHBval2",
            signing_key="n9sign2",
            server_version="1.0.4",
        ),
    ]


VHS_RAW = {"validators": [{"master_key": "nHBval1"}, {"master_key": "nHBval2"}]}
TOPOLOGY_RAW = {"nodes": [{"ip": "10.0.0.1", "node_public_key": "n9node1"}]}
TOPOLOGY_PARSED = [{"ip": "10.0.0.1", "port": 2559, "node_public_key": "n9node1"}]
CRAWL_RAW = [{"ip": "10.0.0.1", "port": 2559, "pubkey_validator": "nHBval1"}]
ASN_RAW = {"10.0.0.1": {"asn": 20473, "as_name": "Choopa, LLC"}}
GEOIP_RAW = {"10.0.0.1": {"country": "United States"}}


@pytest.fixture(autouse=True)
def known_endpoints():
    """The stored validator endpoints the collector loads; empty unless a test fills it."""
    endpoints: dict[str, str] = {}
    with patch(
        "scoring_service.services.collector.load_known_endpoints",
        return_value=endpoints,
    ):
        yield endpoints


def _collector_resolving(resolved: dict[str, str], validators=None):
    """A collector whose crawl client resolves exactly ``resolved``."""
    mock_vhs = MagicMock()
    mock_vhs.fetch_validators.return_value = (validators or _make_validators(), VHS_RAW)
    mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

    mock_crawl = MagicMock()
    mock_crawl.resolve_validators.return_value = (resolved, CRAWL_RAW)

    mock_asn = MagicMock()
    mock_asn.enrich_validators.return_value = ASN_RAW

    mock_geoip = MagicMock()
    mock_geoip.enrich_validators.return_value = GEOIP_RAW

    service = DataCollectorService(
        vhs_client=mock_vhs,
        crawl_client=mock_crawl,
        asn_client=mock_asn,
        geoip_client=mock_geoip,
    )
    return service, mock_crawl


def _profiles(resolved_count: int, total: int) -> list[ValidatorProfile]:
    return [
        ValidatorProfile(
            master_key=f"nHB{index}",
            signing_key=f"n9{index}",
            ip=f"20.0.0.{index}" if index < resolved_count else None,
        )
        for index in range(total)
    ]


class TestKnownEndpointsConfirmed:
    def test_fails_when_too_few_known_validators_resolved(self):
        validators = _profiles(resolved_count=1, total=44)
        known = {v.master_key: f"20.0.0.{i}" for i, v in enumerate(validators)}

        with pytest.raises(RuntimeError) as error:
            check_known_endpoints_confirmed(validators, known, 0.5)

        assert "only 1 of 44 validators with a known endpoint" in str(error.value)
        assert "at least 22 are required" in str(error.value)

    def test_passes_when_exactly_the_required_share_resolved(self):
        validators = _profiles(resolved_count=2, total=4)
        known = {v.master_key: "20.0.0.9" for v in validators}

        check_known_endpoints_confirmed(validators, known, 0.5)

    def test_rounds_the_required_count_up(self):
        validators = _profiles(resolved_count=2, total=5)
        known = {v.master_key: "20.0.0.9" for v in validators}

        with pytest.raises(RuntimeError, match="at least 3 are required"):
            check_known_endpoints_confirmed(validators, known, 0.5)

    def test_counts_only_validators_with_a_known_endpoint(self):
        validators = _profiles(resolved_count=1, total=10)

        check_known_endpoints_confirmed(validators, {"nHB0": "20.0.0.0"}, 0.5)

    def test_ignores_known_endpoints_of_validators_outside_the_round(self):
        validators = _profiles(resolved_count=1, total=1)
        known = {"nHB0": "20.0.0.0", "nHBgone1": "20.0.0.7", "nHBgone2": "20.0.0.8"}

        check_known_endpoints_confirmed(validators, known, 0.5)

    def test_passes_when_no_endpoint_is_known_yet(self):
        check_known_endpoints_confirmed(_profiles(resolved_count=0, total=5), {}, 0.5)

    def test_a_zero_ratio_disables_the_check(self):
        validators = _profiles(resolved_count=0, total=5)
        known = {v.master_key: "20.0.0.9" for v in validators}

        check_known_endpoints_confirmed(validators, known, 0)


class TestKnownEndpointsInCollection:
    @patch("scoring_service.services.collector.get_db")
    def test_hands_the_known_endpoints_to_the_crawl_client(self, mock_get_db, known_endpoints):
        mock_get_db.return_value = MagicMock()
        known_endpoints["nHBval1"] = "20.0.0.1"
        service, mock_crawl = _collector_resolving({"nHBval1": "20.0.0.1"})

        service.collect(round_number=7, network="testnet")

        mock_crawl.resolve_validators.assert_called_once_with(
            TOPOLOGY_PARSED, {"nHBval1", "nHBval2"}, {"nHBval1": "20.0.0.1"}
        )

    @patch("scoring_service.services.collector.remember_endpoints")
    @patch("scoring_service.services.collector.get_db")
    def test_public_round_remembers_only_newly_resolved_endpoints(
        self, mock_get_db, mock_remember, known_endpoints
    ):
        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn
        known_endpoints["nHBval1"] = "20.0.0.1"
        service, _crawl = _collector_resolving(
            {"nHBval1": "20.0.0.1", "nHBval2": "20.0.0.2"}
        )

        service.collect(round_number=7, network="testnet")

        mock_remember.assert_called_once_with(mock_conn, {"nHBval2": "20.0.0.2"}, 7)

    @patch("scoring_service.services.collector.remember_endpoints")
    @patch("scoring_service.services.collector.get_db")
    def test_dry_run_does_not_remember_endpoints(self, mock_get_db, mock_remember):
        mock_get_db.return_value = MagicMock()
        service, _crawl = _collector_resolving({"nHBval1": "20.0.0.1"})

        service.collect_dry_run(dry_run_id=101, network="testnet")

        mock_remember.assert_not_called()

    @patch("scoring_service.services.collector.remember_endpoints")
    @patch("scoring_service.services.collector.get_db")
    def test_fails_and_stores_nothing_when_known_validators_do_not_resolve(
        self, mock_get_db, mock_remember, known_endpoints
    ):
        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn
        known_endpoints.update({"nHBval1": "20.0.0.1", "nHBval2": "20.0.0.2"})
        service, _crawl = _collector_resolving({})

        with pytest.raises(RuntimeError, match="only 0 of 2 validators"):
            service.collect(round_number=7, network="testnet")

        mock_remember.assert_not_called()
        mock_conn.commit.assert_not_called()
        mock_conn.rollback.assert_called_once()


class TestValidatorEligibility:
    def test_excludes_configured_server_versions_by_exact_match(self):
        validators = [
            ValidatorProfile(
                master_key="nHBcurrent",
                signing_key="n9current",
                server_version="1.0.4",
            ),
            ValidatorProfile(
                master_key="nHBlegacy",
                signing_key="n9legacy",
                server_version="3.0.0",
            ),
            ValidatorProfile(
                master_key="nHBfuture",
                signing_key="n9future",
                server_version="3.0.1",
            ),
        ]

        eligible, excluded = _filter_eligible_validators(
            validators,
            frozenset({"3.0.0"}),
        )

        assert [v.master_key for v in eligible] == ["nHBcurrent", "nHBfuture"]
        assert [v.master_key for v in excluded] == ["nHBlegacy"]

    def test_missing_and_malformed_versions_remain_eligible_unless_configured(self):
        validators = [
            ValidatorProfile(master_key="nHBmissing", signing_key="n9missing"),
            ValidatorProfile(
                master_key="nHBmalformed",
                signing_key="n9malformed",
                server_version="not-semver",
            ),
        ]

        eligible, excluded = _filter_eligible_validators(
            validators,
            frozenset({"3.0.0"}),
        )

        assert eligible == validators
        assert excluded == []


class TestMinimumSafeVersion:
    def test_older_missing_and_unreadable_versions_fail_the_minimum(self):
        validators = [
            ValidatorProfile(master_key=f"nHB{index}", signing_key=f"n9{index}", server_version=version)
            for index, version in enumerate(["1.0.4", "1.0.8", "1.0.10", "1.0.8-rc1", "", "unknown"])
        ]

        failing = check_minimum_safe_version(
            validators, ServerVersion(release=(1, 0, 8), is_final=True)
        )

        assert failing == 4
        assert [v.fails_minimum_safe_version for v in validators] == [
            True, False, False, True, True, True,
        ]

    def test_without_a_minimum_no_validator_fails_it(self):
        validators = _make_validators()
        validators[0].server_version = ""
        validators[1].fails_minimum_safe_version = True

        assert check_minimum_safe_version(validators, None) == 0
        assert not any(v.fails_minimum_safe_version for v in validators)


class TestCollect:
    @patch("scoring_service.services.collector.settings")
    @patch("scoring_service.services.collector.get_db")
    def test_records_which_validators_fail_the_minimum_safe_version(self, mock_get_db, mock_settings):
        mock_get_db.return_value = MagicMock()
        mock_settings.excluded_validator_server_version_set = frozenset()
        mock_settings.minimum_safe_version = "1.0.8"
        mock_settings.minimum_safe_server_version = ServerVersion(
            release=(1, 0, 8), is_final=True
        )
        validators = _make_validators()
        validators[1].server_version = "1.0.8"

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (validators, VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)
        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, [])
        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = {}
        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = {}

        snapshot = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        ).collect(round_number=1, network="testnet")

        assert [v.fails_minimum_safe_version for v in snapshot.validators] == [True, False]

    @patch("scoring_service.services.collector.get_db")
    def test_full_collection_sequence(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        validators = _make_validators()

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (validators, VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({"nHBval1": "10.0.0.1"}, CRAWL_RAW)

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        snapshot = service.collect(round_number=1, network="testnet")

        assert snapshot.round_number == 1
        assert snapshot.network == "testnet"
        assert len(snapshot.validators) == 2
        assert snapshot.validators[0].ip == "10.0.0.1"
        assert snapshot.validators[1].ip is None

        mock_vhs.fetch_validators.assert_called_once()
        mock_vhs.fetch_topology.assert_called_once()
        mock_crawl.resolve_validators.assert_called_once()
        mock_asn.enrich_validators.assert_called_once_with(validators)
        mock_geoip.enrich_validators.assert_called_once_with(validators)
        mock_conn.commit.assert_called_once()
        mock_conn.close.assert_called_once()

    @patch("scoring_service.services.collector.get_db")
    def test_excludes_configured_versions_before_scoring_snapshot(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        validators = [
            ValidatorProfile(
                master_key="nHBcurrent",
                signing_key="n9current",
                server_version="1.0.4",
            ),
            ValidatorProfile(
                master_key="nHBlegacy",
                signing_key="n9legacy",
                server_version="3.0.0",
            ),
            ValidatorProfile(master_key="nHBmissing", signing_key="n9missing"),
            ValidatorProfile(
                master_key="nHBmalformed",
                signing_key="n9malformed",
                server_version="not-semver",
            ),
        ]
        raw_validators = {
            "validators": [
                {"master_key": v.master_key, "server_version": v.server_version}
                for v in validators
            ],
        }

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (validators, raw_validators)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = (
            {
                "nHBcurrent": "10.0.0.1",
                "nHBlegacy": "10.0.0.2",
                "nHBmissing": "10.0.0.3",
            },
            CRAWL_RAW,
        )

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        snapshot = service.collect(round_number=1, network="testnet")

        assert [v.master_key for v in snapshot.validators] == [
            "nHBcurrent",
            "nHBmissing",
            "nHBmalformed",
        ]
        assert snapshot.validators[0].ip == "10.0.0.1"
        assert snapshot.validators[1].ip == "10.0.0.3"
        assert snapshot.validators[2].ip is None

        mock_crawl.resolve_validators.assert_called_once_with(
            TOPOLOGY_PARSED,
            {"nHBcurrent", "nHBmissing", "nHBmalformed"},
            {},
        )
        mock_asn.enrich_validators.assert_called_once_with(snapshot.validators)
        mock_geoip.enrich_validators.assert_called_once_with(snapshot.validators)

        vhs_insert = next(
            c for c in mock_cursor.execute.call_args_list
            if c[0][1][1] == "vhs_validators"
        )
        saved_raw = json.loads(vhs_insert[0][1][2])
        saved_master_keys = {
            validator["master_key"]
            for validator in saved_raw["validators"]
        }
        assert "nHBlegacy" in saved_master_keys

    @patch("scoring_service.services.collector.get_db")
    def test_saves_five_raw_evidence_rows(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (_make_validators(), VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, CRAWL_RAW)

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        service.collect(round_number=1, network="testnet")

        insert_calls = [c for c in mock_cursor.execute.call_args_list if "INSERT INTO raw_evidence" in str(c)]
        assert len(insert_calls) == 5

    @patch("scoring_service.services.collector.get_db")
    def test_publishable_flag_true_for_all_sources(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (_make_validators(), VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, CRAWL_RAW)

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        service.collect(round_number=1, network="testnet")

        insert_calls = mock_cursor.execute.call_args_list
        for c in insert_calls:
            if "INSERT INTO raw_evidence" in str(c):
                args = c[0][1]
                publishable = args[4]
                assert publishable is True

    @patch("scoring_service.services.collector.get_db")
    def test_dry_run_saves_private_raw_evidence(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (_make_validators(), VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, CRAWL_RAW)

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        snapshot, raw_evidence = service.collect_dry_run(
            dry_run_id=101,
            network="testnet",
        )

        insert_sql = "\n".join(c.args[0] for c in mock_cursor.execute.call_args_list)
        assert "INSERT INTO dry_run_raw_evidence" in insert_sql
        assert "INSERT INTO raw_evidence" not in insert_sql
        assert snapshot.round_number == 101
        assert set(raw_evidence.keys()) == {
            "vhs_validators",
            "vhs_topology",
            "crawl_probes",
            "asn_lookups",
            "geoip_lookups",
        }

    @patch("scoring_service.services.collector.get_db")
    def test_rolls_back_on_failure(self, mock_get_db):
        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.side_effect = RuntimeError("VHS down")

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=MagicMock(),
            asn_client=MagicMock(),
            geoip_client=MagicMock(),
        )

        try:
            service.collect(round_number=1, network="testnet")
        except RuntimeError:
            pass

        mock_conn.rollback.assert_called_once()
        mock_conn.close.assert_called_once()

    @patch("scoring_service.services.collector.get_db")
    def test_fails_when_vhs_validators_raw_evidence_is_missing(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = ([], None)

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=MagicMock(),
            asn_client=MagicMock(),
            geoip_client=MagicMock(),
        )

        with pytest.raises(RuntimeError, match="VHS validators response unavailable"):
            service.collect(round_number=1, network="testnet")

        mock_conn.rollback.assert_called_once()

    @patch("scoring_service.services.collector.get_db")
    def test_successful_empty_vhs_response_produces_empty_snapshot(self, mock_get_db):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = ([], {"validators": []})
        mock_vhs.fetch_topology.return_value = ([], {"nodes": []})

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, [])

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = {}

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = {}

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        snapshot = service.collect(round_number=1, network="testnet")

        insert_calls = [c for c in mock_cursor.execute.call_args_list if "INSERT INTO raw_evidence" in str(c)]
        assert len(insert_calls) == 2
        assert len(snapshot.validators) == 0

    @patch("scoring_service.services.collector.get_db")
    def test_snapshot_has_content_hash(self, mock_get_db):
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = MagicMock()
        mock_get_db.return_value = mock_conn

        mock_vhs = MagicMock()
        mock_vhs.fetch_validators.return_value = (_make_validators(), VHS_RAW)
        mock_vhs.fetch_topology.return_value = (TOPOLOGY_PARSED, TOPOLOGY_RAW)

        mock_crawl = MagicMock()
        mock_crawl.resolve_validators.return_value = ({}, CRAWL_RAW)

        mock_asn = MagicMock()
        mock_asn.enrich_validators.return_value = ASN_RAW

        mock_geoip = MagicMock()
        mock_geoip.enrich_validators.return_value = GEOIP_RAW

        service = DataCollectorService(
            vhs_client=mock_vhs,
            crawl_client=mock_crawl,
            asn_client=mock_asn,
            geoip_client=mock_geoip,
        )
        snapshot = service.collect(round_number=1, network="testnet")

        content_hash = snapshot.content_hash()
        assert len(content_hash) == 64
        assert content_hash == snapshot.content_hash()


class TestContentHash:
    def test_deterministic(self):
        data = {"key": "value", "number": 42}
        assert _content_hash(data) == _content_hash(data)

    def test_different_data_different_hash(self):
        assert _content_hash({"a": 1}) != _content_hash({"a": 2})

    def test_key_order_independent(self):
        assert _content_hash({"b": 2, "a": 1}) == _content_hash({"a": 1, "b": 2})
