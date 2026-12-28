-- A collection's limits on the per-item content (documents read through their own access
-- lists) a clamped read serves (docs/features/namespaces-and-sharing.md, Per-item limits of
-- a collection): `recall_per_item` bounds the recall reads and the reads a client makes on
-- its own, `bulk_per_item` the bulk reads. `any`, `people` or `off`; '' takes the
-- deployment default (knowledge_recall_per_item_default, knowledge_bulk_per_item_default),
-- and any other value reads as off. A build before this one serves per-item content with
-- no limit, so a collection's limit is stored only once every live process runs this
-- migration (per_item_scope.LIMITS_MIGRATION).
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `recall_per_item` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `bulk_per_item` LowCardinality(String) DEFAULT '';
