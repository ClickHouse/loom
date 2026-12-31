-- A source's disclosure option: '' (the default, `declassify_role`) lets a person who holds
-- the declassify role on the source's collection, and whom an item's list admits, publish a
-- row drawn from its items to readers the list does not admit; `off` lets nobody. `off` is
-- written only once every live replica runs this migration
-- (source_controls.DISCLOSURE_MIGRATION), so an older build's controls write, which drops
-- the column, never turns disclosure back on.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `disclosure` LowCardinality(String) DEFAULT '';
