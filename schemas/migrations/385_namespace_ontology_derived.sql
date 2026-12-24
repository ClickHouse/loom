-- Derived relation rules (docs/architecture/links.md#derived-rules): a relation_verb entry
-- whose `derived_json` is set is a rule computed at read from a path of stored relations,
-- never a relation links are stored under. It holds
-- `{"path": [{"relation", "direction", "optional"}], "project"}`: relation and facet
-- names only, no memory content (census NO_MEMORY_CONTENT). '' for every other entry.
-- A register stores it once every live replica runs this file
-- (derived_rules.DERIVED_RULES_MIGRATION); a build before it ignores the field.
ALTER TABLE loom.namespace_ontology ADD COLUMN IF NOT EXISTS `derived_json` String DEFAULT '';
