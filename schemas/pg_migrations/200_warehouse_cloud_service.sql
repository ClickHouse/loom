-- The ClickHouse Cloud service whose backups hold a content warehouse's storage
-- (docs/architecture/content-shards.md#backups); '' for a warehouse whose shards Loom
-- backs up to content_backup_destination. No memory or document content.
ALTER TABLE loom.content_warehouses
    ADD COLUMN IF NOT EXISTS cloud_service text NOT NULL DEFAULT '';
