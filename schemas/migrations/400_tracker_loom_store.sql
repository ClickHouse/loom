-- A tracker binding may read Loom's own store: `store` says which one a source reads
-- ('external': a ClickHouse database holding the record contract; 'loom': the documents,
-- facets and links of the namespaces its `store_spec` names), and `store_spec` holds that
-- spec as JSON ('' for an external source). `tracker.source.add` writes a 'loom' row only
-- once every live process runs this version (`TRACKER_STORE_MIGRATION` in
-- server/tracker/domain/store_loom.py): an older build reads every row as external.
ALTER TABLE loom.qa_sources ADD COLUMN IF NOT EXISTS `store` LowCardinality(String) DEFAULT 'external';
ALTER TABLE loom.qa_sources ADD COLUMN IF NOT EXISTS `store_spec` String DEFAULT '';
-- The host's stable id of a document (`source_document_id`); '' when the document carries
-- none. Metadata-only: old parts compute it on read and merges write it.
ALTER TABLE loom.documents ADD COLUMN IF NOT EXISTS `host_document_id` String
    MATERIALIZED JSONExtractString(metadata, 'source_document_id');
-- When the upstream item was created; the ingest time when the host gave none or a value
-- outside 1971 to 2100.
ALTER TABLE loom.documents ADD COLUMN IF NOT EXISTS `host_created_at` DateTime
    MATERIALIZED if((parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_created_at'), 0, 'UTC') IS NULL)
                 OR (parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_created_at'), 0, 'UTC') < toDateTime64('1971-01-01 00:00:00', 0, 'UTC'))
                 OR (parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_created_at'), 0, 'UTC') >= toDateTime64('2100-01-01 00:00:00', 0, 'UTC')),
                 ingested_at,
                 toDateTime(parseDateTime64BestEffortOrNull(JSONExtractString(metadata, 'source_created_at'), 0, 'UTC')));
