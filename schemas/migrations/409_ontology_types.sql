-- The parent type of an entity type and the origin label of each term
-- (docs/architecture/team-vocabulary.md#parent-types). A non-empty parent type is written
-- only once every live replica runs this version (`ONTOLOGY_TYPES_MIGRATION` in
-- server/identity/domain/type_tree.py); an older build's register stores ''. No memory
-- content.
ALTER TABLE loom.namespace_ontology
    -- entity_type: the name of its parent type, '' for a top-level type
    ADD COLUMN IF NOT EXISTS `parent_type` String DEFAULT '',
    -- 'starter:<name>@<version>', 'file:[<label>[@<commit>]]' or ''; a register keeps it
    ADD COLUMN IF NOT EXISTS `source` String DEFAULT '';
