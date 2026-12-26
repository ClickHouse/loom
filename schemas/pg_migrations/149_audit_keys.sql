-- The audit-signing keys under the Postgres authority (server/core/pg_audit_keys.py): a row
-- per kid, the private half sealed, the public half in the clear. A rotation inserts a row
-- and sets the previous rows' retired_at in one transaction; a past-grace key's private half
-- is blanked in place. Every time is the Postgres clock. Copied from ClickHouse at the
-- upgrade's boot (the one-time step table_copied:audit_keys, server/core/audit_keys.py),
-- which then deletes the rows it copied there. A few rows, read whole by every process: no
-- sweep and no tenant data.
CREATE TABLE IF NOT EXISTS loom.audit_keys (
    kid text COLLATE "C" PRIMARY KEY,
    algorithm text NOT NULL DEFAULT 'ed25519',
    sealed_private text NOT NULL,
    public_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    activate_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    retired_at timestamptz
);
