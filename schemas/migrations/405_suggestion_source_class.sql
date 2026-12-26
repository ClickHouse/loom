-- The class of the prompt a link or kind suggestion was made from
-- (docs/features/provenance.md): `imported` or `external` when a row of the prompt was
-- copied from outside Loom, since the suggestion's reason may draw on any of them, else
-- `derived`. A row an older build writes or rewrites keeps the default '', which a read
-- names `imported`, so its reason and quote are fenced as copied text.
ALTER TABLE loom.memory_suggestions
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
