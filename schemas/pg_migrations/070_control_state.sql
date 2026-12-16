-- Versioned control state (server/core/control_state.py), the Postgres authority's backend: one
-- JSON document per key, changed by compare-and-set. `key` names the feature that owns the
-- document and its subject (`<feature>:<subject>`); `body` is the feature's whole control state
-- for the subject; `rev` is the document's version, raised by one in the statement that
-- replaces `body` and tested in its WHERE (`UPDATE … WHERE key = $1 AND rev = $2 AND gen = $3`),
-- so of two writers that read one value one lands and `rev` is the fence a reader waits on,
-- never a clock; `gen` is the document's incarnation, a random hex set at create and carried
-- unchanged by every compare-and-set; a delete writes the reserved tombstone body
-- `{"__tombstone__": true}` at `rev + 1` with the same `gen` instead of removing the row, and
-- create revives a tombstone by compare-and-set with a new `gen` and `rev = tombstone rev + 1`,
-- so rev never restarts; `by` is a nonce of the live write that made the value (a delete
-- keeps it, so a tombstone names the write it superseded). The ClickHouse
-- authority keeps the same documents in the KeeperMap table of the same name (ClickHouse
-- migration 261); the table knows no feature.
--
-- Numbered one above the highest on origin/main (069_knowledge_jobs_cancelled_open.sql).
CREATE TABLE IF NOT EXISTS loom.control_state (
    key text COLLATE "C" PRIMARY KEY,
    rev bigint NOT NULL DEFAULT 1,
    by text NOT NULL DEFAULT '',
    gen text NOT NULL DEFAULT '',
    body jsonb NOT NULL
) WITH (fillfactor = 80);
