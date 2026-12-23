-- The Postgres half of schemas/migrations/373_run_reads.sql under the Postgres memory
-- authority: which namespaces each run read, keyed as its ClickHouse twin is sorted and by
-- the reader (the session and the subjects an erasure matches), so a repeated reply's
-- insert stores nothing (ON CONFLICT DO NOTHING) while each reader's read of a namespace
-- is a row of its own, which erasing another reader leaves. A run keeps one begin row, the
-- first stored, which names its family. Text columns sort as ClickHouse compares bytes
-- (COLLATE "C"). `pg_retention_sweep` deletes the rows past `expires_at`; each erasure
-- step's filter has an index: the namespace, the session (by the namespace the request
-- named as its own) and the subjects a user erasure matches.
CREATE TABLE IF NOT EXISTS loom.run_reads (
    org text COLLATE "C" NOT NULL,
    run_key text COLLATE "C" NOT NULL,
    kind text NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    incarnation bigint NOT NULL DEFAULT 0,
    audience text COLLATE "C" NOT NULL DEFAULT '',
    principal_set text NOT NULL DEFAULT '',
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
        org, run_key, kind, namespace, incarnation, audience, session_namespace, session_id,
        subjects
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS run_reads_one_begin ON loom.run_reads (org, run_key)
    WHERE kind = 'begin';
CREATE INDEX IF NOT EXISTS run_reads_expiry ON loom.run_reads (expires_at);
CREATE INDEX IF NOT EXISTS run_reads_by_namespace ON loom.run_reads (org, namespace);
CREATE INDEX IF NOT EXISTS run_reads_by_session ON loom.run_reads (org, session_namespace, session_id);
CREATE INDEX IF NOT EXISTS run_reads_by_subject ON loom.run_reads USING gin (subjects);

-- A bot's companion writer and whether it declares what each write was derived from
-- (server/auth/bot_flags.py), as the ClickHouse migration adds them.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS companion_writer text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS declares_derivation boolean NOT NULL DEFAULT false;

-- The namespaces the handler of a call whose answer is stored noted it served from, as the
-- ClickHouse column of the same name holds them. Null records none: a handler that noted
-- none, a claim that has no answer yet, and a row a build that does not know the column
-- stored. Namespace names, no content. No default: adding it rewrites no row.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS served_namespaces text[];
