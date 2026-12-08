"""Tests for the known validator endpoint store."""

from unittest.mock import MagicMock

from scoring_service.services.endpoint_store import (
    load_known_endpoints,
    remember_endpoints,
)


def _conn(stored_rows=None):
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = stored_rows or []
    conn.cursor.return_value = cursor
    return conn, cursor


class TestLoadKnownEndpoints:
    def test_returns_the_stored_address_of_each_validator(self):
        conn, cursor = _conn(stored_rows=[("nHU_a", "20.0.0.1"), ("nHU_b", "20.0.0.2")])

        assert load_known_endpoints(conn) == {"nHU_a": "20.0.0.1", "nHU_b": "20.0.0.2"}
        assert "FROM validator_endpoints ORDER BY master_key" in cursor.execute.call_args.args[0]

    def test_returns_empty_when_nothing_is_stored(self):
        conn, _cursor = _conn()

        assert load_known_endpoints(conn) == {}


class TestRememberEndpoints:
    def test_inserts_each_endpoint_with_the_round_that_learned_it(self):
        conn, cursor = _conn()

        remember_endpoints(conn, {"nHU_b": "20.0.0.2", "nHU_a": "20.0.0.1"}, 36)

        params = [c.args[1] for c in cursor.execute.call_args_list]
        assert params == [("nHU_a", "20.0.0.1", 36), ("nHU_b", "20.0.0.2", 36)]

    def test_never_replaces_a_stored_address(self):
        conn, cursor = _conn()

        remember_endpoints(conn, {"nHU_a": "20.0.0.1"}, 36)

        assert "ON CONFLICT (master_key) DO NOTHING" in cursor.execute.call_args.args[0]

    def test_leaves_the_transaction_to_the_caller(self):
        conn, _cursor = _conn()

        remember_endpoints(conn, {"nHU_a": "20.0.0.1"}, 36)

        conn.commit.assert_not_called()

    def test_no_op_when_empty(self):
        conn, cursor = _conn()

        remember_endpoints(conn, {}, 36)

        cursor.execute.assert_not_called()
