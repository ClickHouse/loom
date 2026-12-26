-- A collection's limits on the per-item content a clamped read serves, on the registry's
-- head as on its ClickHouse mirror (schemas/migrations/455_collection_per_item_limits.sql).
-- '' takes the deployment default. A limit is stored only once every live process runs the
-- build that knows it (per_item_scope.LIMITS_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS recall_per_item text NOT NULL DEFAULT '';
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS bulk_per_item text NOT NULL DEFAULT '';
