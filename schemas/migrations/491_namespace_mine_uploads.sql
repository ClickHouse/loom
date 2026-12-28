-- Whether the decision mining worker mines a namespace's uploads: the documents no source
-- wrote, mined as one source of the namespace (false mines none). An older build's
-- namespace.register writes the registry row without the column, which resets it, so the
-- switch is written only once every live replica runs this migration
-- (mining.MINE_UPLOADS_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `mine_uploads` Bool DEFAULT false;
