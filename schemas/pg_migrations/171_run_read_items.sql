-- The Postgres half of schemas/migrations/435_run_read_items.sql under the Postgres memory
-- authority. Item entries live in a table of their own, whose key holds the item, the
-- person read as and the delegator: loom.run_reads' key has none of them, so an insert
-- there would keep the first item of a mirror and drop the rest. The key holds the reader
-- too (the session and the subjects an erasure matches), as loom.run_reads' does, so an
-- erasure of one session or user takes its own reads and leaves another's. A repeated read
-- of an entry moves its `first_read_at` and `expires_at` forward (ON CONFLICT DO UPDATE
-- with GREATEST), so the stored time is the newest read, and so does a repeated
-- 'item_incomplete' marker. Text columns sort as ClickHouse compares bytes (COLLATE "C").
-- `pg_retention_sweep` deletes the rows past `expires_at`; each erasure step's filter has
-- an index: the namespace (with the item, for the document step), the session (by the
-- namespace the request named as its own) and the subjects a user erasure matches.
CREATE TABLE IF NOT EXISTS loom.run_read_items (
    org text COLLATE "C" NOT NULL,
    run_key text COLLATE "C" NOT NULL,
    kind text NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    item text COLLATE "C" NOT NULL DEFAULT '',
    reader_person text COLLATE "C" NOT NULL DEFAULT '',
    delegator text COLLATE "C" NOT NULL DEFAULT '',
    incarnation bigint NOT NULL DEFAULT 0,
    audience text COLLATE "C" NOT NULL DEFAULT '',
    family text NOT NULL DEFAULT '',
    agent text NOT NULL DEFAULT '-',
    user_id text NOT NULL DEFAULT '-',
    session_id text NOT NULL DEFAULT '-',
    session_namespace text COLLATE "C" NOT NULL DEFAULT '',
    actor text NOT NULL DEFAULT '',
    subjects text[] NOT NULL DEFAULT '{}',
    first_read_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (
        org, run_key, kind, namespace, item, reader_person, delegator, incarnation, audience,
        session_namespace, session_id, subjects
    )
);
CREATE INDEX IF NOT EXISTS run_read_items_expiry ON loom.run_read_items (expires_at);
CREATE INDEX IF NOT EXISTS run_read_items_by_namespace
    ON loom.run_read_items (org, namespace, item);
CREATE INDEX IF NOT EXISTS run_read_items_by_session
    ON loom.run_read_items (org, session_namespace, session_id);
CREATE INDEX IF NOT EXISTS run_read_items_by_subject ON loom.run_read_items USING gin (subjects);

-- Whether a bot keeps contexts apart (server/auth/bot_flags.py), as the ClickHouse
-- migration adds it.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS isolates_contexts boolean NOT NULL DEFAULT false;

-- Each mirrored document a call whose answer is stored served, as [mirror, source URI]
-- pairs, as the ClickHouse column of the same name holds them. Null records none: a call
-- that served none, a claim that has no answer yet, and a row a build that does not know
-- the column stored. No default: adding it rewrites no row.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS served_items jsonb;
