-- The Postgres half of schemas/migrations/357_run_reads.sql under the Postgres memory
-- authority: which namespaces each run read, keyed as its ClickHouse twin, so a repeated
-- reply's insert stores nothing (ON CONFLICT DO NOTHING). Text columns sort as ClickHouse
-- compares bytes (COLLATE "C"). `pg_retention_sweep` deletes the rows past `expires_at`;
-- each erasure step's filter has an index: the namespace, the session and the subjects a
-- user erasure matches.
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
    actor text NOT NULL DEFAULT '',
    subjects text[] NOT NULL DEFAULT '{}',
    first_read_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (org, run_key, kind, namespace, incarnation, audience)
);
CREATE INDEX IF NOT EXISTS run_reads_expiry ON loom.run_reads (expires_at);
CREATE INDEX IF NOT EXISTS run_reads_by_namespace ON loom.run_reads (org, namespace);
CREATE INDEX IF NOT EXISTS run_reads_by_session ON loom.run_reads (org, session_id);
CREATE INDEX IF NOT EXISTS run_reads_by_subject ON loom.run_reads USING gin (subjects);

-- A bot's companion writer and whether it declares what each write was derived from
-- (server/auth/bot_flags.py), as the ClickHouse migration adds them.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS companion_writer text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS declares_derivation boolean NOT NULL DEFAULT false;
