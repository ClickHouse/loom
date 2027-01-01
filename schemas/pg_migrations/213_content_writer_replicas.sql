-- How many replicas a content warehouse's writer service runs, recorded with its
-- endpoints (docs/architecture/content-directory.md#warehouse-services). While fewer
-- answer, the compaction pass starts no rewrite on the warehouse's shards
-- (docs/architecture/content-shards.md#with-a-writer-replica-down); 1, the default,
-- waits for none.
ALTER TABLE loom.content_warehouses
    ADD COLUMN IF NOT EXISTS writer_replicas integer NOT NULL DEFAULT 1
        CHECK (writer_replicas >= 1);
