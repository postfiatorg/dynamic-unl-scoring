"""Known validator endpoint store.

A node's /crawl page names its validator key without proving it, so any node
can claim any validator. The address a validator is first resolved at is
remembered in ``validator_endpoints``; from then on the validator resolves
only at that address, and a claim from another address is ignored. An
operator corrects the row when a validator really moves.
"""

import logging

logger = logging.getLogger(__name__)


def load_known_endpoints(conn) -> dict[str, str]:
    """Return the remembered address of every validator, keyed by master key."""
    cursor = conn.cursor()
    cursor.execute("SELECT master_key, ip FROM validator_endpoints ORDER BY master_key")
    known_endpoints = dict(cursor.fetchall())
    cursor.close()
    return known_endpoints


def remember_endpoints(conn, endpoints: dict[str, str], round_number: int) -> None:
    """Store the address of validators resolved for the first time.

    An address that is already stored is never replaced here. The caller owns
    the transaction.
    """
    if not endpoints:
        return
    cursor = conn.cursor()
    for master_key, ip in sorted(endpoints.items()):
        cursor.execute(
            """
            INSERT INTO validator_endpoints (master_key, ip, learned_round)
            VALUES (%s, %s, %s)
            ON CONFLICT (master_key) DO NOTHING
            """,
            (master_key, ip, round_number),
        )
    cursor.close()
    logger.info(
        "Remembered the endpoint of %d newly resolved validator(s)", len(endpoints)
    )
