-- A record schema's declared link (docs/features/memory/writing.md#findings-as-links): each
-- active record of the schema reads as a lead link from the item its address field names to
-- the record. It holds `{"address_field", "relation", "title_field"}`: a relation name and
-- two field names, no memory content (the table's census class). '' declares none.
-- A register stores it once every live replica runs this file (findings.FINDINGS_MIGRATION);
-- a build before it ignores the field.
ALTER TABLE loom.memory_schemas ADD COLUMN IF NOT EXISTS `link_json` String DEFAULT '';
