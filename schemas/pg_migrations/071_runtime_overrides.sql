-- The limits and settings an operator sets at run time, under the Postgres authority
-- (server/core/pg_overrides.py): one row per (kind, key), a cleared one kept as `deleted`,
-- copied once from the ClickHouse table of the same name at the first boot, which then
-- stays as it was. A write upserts its row and bumps the deployment's `config` generation
-- in one transaction, and every process re-reads the table only once that generation
-- moved. `version` is set by Postgres under the row lock. No content: rate limits, latency
-- budgets, setting values and org limits as JSON.
CREATE TABLE IF NOT EXISTS loom.runtime_overrides (
    kind text COLLATE "C" NOT NULL,
    key text COLLATE "C" NOT NULL,
    value text NOT NULL,
    deleted boolean NOT NULL DEFAULT false,
    version bigint NOT NULL,
    PRIMARY KEY (kind, key)
);
