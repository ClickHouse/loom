-- Each org's model-call switch under the Postgres authority (server/core/pg_model_calls.py):
-- one row per org that was ever set, no row meaning enabled, copied once from the
-- ClickHouse table of the same name by the upgrade's one-time step, which leaves that table
-- as it was. `version` is set by Postgres under the row lock, above the row it replaces.
-- No content: the switch, the lock, who set them and the admin's note.
CREATE TABLE IF NOT EXISTS loom.org_model_calls (
    org text COLLATE "C" PRIMARY KEY,
    enabled boolean NOT NULL,
    reason text NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL,
    locked boolean NOT NULL,
    locked_by text NOT NULL,
    version bigint NOT NULL
);
-- The orgs switched off, which every process reads at each refresh of its copy.
CREATE INDEX IF NOT EXISTS org_model_calls_off ON loom.org_model_calls (org) WHERE NOT enabled;
