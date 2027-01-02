-- A head's dates, source kind and format, plain beside its title and tags, as main's
-- `loom.documents` derives them from a version's row and metadata: its write time to the
-- second (`ingested_at`), its source's last change else its write time (`dated_at`), its
-- creation at its source (`created_at`, NULL when the source records none), its source's
-- kind and the format its text was written as
-- (docs/architecture/content-shards.md#filters-and-orders). A list and a search filter and
-- order by them in their statements. None is content or an identifier.
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `ingested_at` DateTime DEFAULT toDateTime(0, 'UTC');
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `dated_at` DateTime DEFAULT toDateTime(0, 'UTC');
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `created_at` Nullable(DateTime64(0)) DEFAULT NULL;
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `source_kind` LowCardinality(String) DEFAULT '';
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `format` LowCardinality(String) DEFAULT '';
