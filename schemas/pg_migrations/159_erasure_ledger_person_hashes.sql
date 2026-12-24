-- The person hashes of a user's verified emails that a user erasure pins, as its ClickHouse
-- ledger row's `detail` holds them: a replay after a ClickHouse restore keys the user's
-- entity rows by them, once the directory no longer ties those emails. NULL: no pin.
ALTER TABLE loom.erasure_ledger ADD COLUMN IF NOT EXISTS person_hashes text[];
