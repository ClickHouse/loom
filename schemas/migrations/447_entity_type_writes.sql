-- When a writer typed an entity in a memory row (docs/features/entity-graph.md#entity-types):
-- the type read takes the latest `typed_at` per entity and row, so a re-type or a clear
-- (entity_type '') of an unchanged value takes effect. 0 for older rows and older builds.
-- Not in the sort key: a row equal but for it collapses to the last inserted. No gate: an
-- older build reads the rows without it and leaves the clear rows out of its vote.
ALTER TABLE loom.entity_type_rows
    ADD COLUMN IF NOT EXISTS `typed_at` DateTime64(3) DEFAULT toDateTime64(0, 3);
