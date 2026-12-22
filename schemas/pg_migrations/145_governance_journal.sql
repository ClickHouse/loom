-- The governance journal under governance_journal_store = postgres
-- (server/core/governance_journal_store.py): one signed note per record, seq the chain
-- order. Only the drainer appends, under the journal lease; nothing updates or deletes a
-- record (the triggers below). The head row is the one serialization point: an append
-- locks it, inserts seq + 1 onward and moves it in the same transaction, so an aborted
-- append leaves no gap and takes no number. The chain ends at the journal's last row: a
-- head row that disagrees with it is a fault. Deployment-wide, like loom.audit_keys: no org.
CREATE TABLE IF NOT EXISTS loom.governance_journal (
    seq bigint PRIMARY KEY,
    record_id uuid NOT NULL UNIQUE,
    kind text NOT NULL,
    committed_at timestamptz NOT NULL,
    appended_at timestamptz NOT NULL,
    key_id text NOT NULL,
    prev_hash bytea NOT NULL,
    record_hash bytea NOT NULL,
    note text NOT NULL
);
CREATE INDEX IF NOT EXISTS governance_journal_committed ON loom.governance_journal (committed_at);
-- The genesis, coverage and rotation records, which the key history and the coverage read.
CREATE INDEX IF NOT EXISTS governance_journal_control ON loom.governance_journal (seq)
    WHERE kind IN ('genesis', 'coverage', 'rotation');
CREATE TABLE IF NOT EXISTS loom.governance_journal_head (
    id smallint PRIMARY KEY CHECK (id = 1),
    seq bigint NOT NULL,
    record_hash bytea NOT NULL,
    appended_at timestamptz NOT NULL
);
INSERT INTO loom.governance_journal_head (id, seq, record_hash, appended_at)
VALUES (1, 0, decode(repeat('00', 32), 'hex'), '-infinity') ON CONFLICT (id) DO NOTHING;
-- The month data keys that seal personal ids and person hashes inside records, each sealed
-- under the sealing root. Nothing here deletes one.
CREATE TABLE IF NOT EXISTS loom.governance_journal_keys (
    period text PRIMARY KEY,
    sealed_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE OR REPLACE FUNCTION loom.governance_journal_refuse() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'loom.governance_journal is append-only' USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE OR REPLACE TRIGGER governance_journal_no_change BEFORE UPDATE OR DELETE ON loom.governance_journal
    FOR EACH ROW EXECUTE FUNCTION loom.governance_journal_refuse();
CREATE OR REPLACE TRIGGER governance_journal_no_truncate BEFORE TRUNCATE ON loom.governance_journal
    FOR EACH STATEMENT EXECUTE FUNCTION loom.governance_journal_refuse();
