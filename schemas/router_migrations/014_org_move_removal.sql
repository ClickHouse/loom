-- The end of an org's move between cells (docs/architecture/cells.md, "Removal" and
-- "Restoring a cell a move names"). `backups` holds the target's backups that
-- `loom cell move backed-up` recorded, each started at least an hour after the flip and
-- after the store's last copy again; removal waits for them, records its start in
-- `removing_at` and ends the move `done`. `restores` holds what `loom cell restore` found
-- at each cell of an unfinished move it stopped; `loom cell move recover` judges the
-- target's stores by the records past the first `restores_settled`, the ones no earlier
-- `recover` settled, and records the end of each store's copy again in
-- `postgres_copied_at` or `clickhouse_copied_at`.
ALTER TABLE loom_router.moves
    ADD COLUMN IF NOT EXISTS backups jsonb CHECK (jsonb_typeof(backups) = 'object'),
    ADD COLUMN IF NOT EXISTS removing_at timestamptz,
    ADD COLUMN IF NOT EXISTS restores jsonb NOT NULL DEFAULT '[]'
        CHECK (jsonb_typeof(restores) = 'array'),
    ADD COLUMN IF NOT EXISTS restores_settled integer NOT NULL DEFAULT 0
        CHECK (restores_settled >= 0),
    ADD COLUMN IF NOT EXISTS postgres_copied_at timestamptz,
    ADD COLUMN IF NOT EXISTS clickhouse_copied_at timestamptz;
