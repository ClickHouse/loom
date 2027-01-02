-- A head's dates, source kind and format, plain beside its title and tags, as main's
-- `loom.documents` derives them from a version's row and metadata: its write time to the
-- second (`ingested_at`), its source's last change else its write time (`dated_at`), its
-- creation at its source (`created_at`, NULL when the source records none), its source's
-- kind and the format its text was written as
-- (docs/architecture/content-shards.md#filters-and-orders). A list and a search filter and
-- order by them in their statements. None is content or an identifier. `deleted_at` is
-- when a deleting head landed, which a later head change of the version keeps. The skip
-- indexes let a filtered search find a few passing documents of a large namespace through
-- their tags or session, the bloom filters passing about 0.1% of the granules in error,
-- and a list of deleted documents read the recent ones.
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `ingested_at` DateTime DEFAULT toDateTime(0, 'UTC');
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `dated_at` DateTime DEFAULT toDateTime(0, 'UTC');
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `created_at` Nullable(DateTime64(0)) DEFAULT NULL;
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `source_kind` LowCardinality(String) DEFAULT '';
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `format` LowCardinality(String) DEFAULT '';
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `deleted_at` DateTime DEFAULT toDateTime(0, 'UTC');
ALTER TABLE heads ADD INDEX IF NOT EXISTS tags_bloom tags TYPE bloom_filter(0.001) GRANULARITY 1;
ALTER TABLE heads ADD INDEX IF NOT EXISTS session_bloom session_id TYPE bloom_filter(0.001) GRANULARITY 1;
ALTER TABLE heads ADD INDEX IF NOT EXISTS deleted_minmax deleted_at TYPE minmax GRANULARITY 1;
