-- The address each validator was first resolved at. A node's /crawl page names
-- its validator key without proving it, so the first resolved address is kept
-- and a later claim from another address cannot move the validator. Rows are
-- written by public rounds and corrected by an operator when a validator
-- really moves.
CREATE TABLE IF NOT EXISTS validator_endpoints (
    master_key TEXT PRIMARY KEY,
    ip TEXT NOT NULL,
    learned_round INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
