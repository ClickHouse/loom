-- An org deletion's steps on content shards (docs/architecture/cells.md, "Deleting an org";
-- docs/architecture/content-shards.md#deleting-an-org). Ids, names and times; no content.
-- NULL for an org with no content namespace, and until each step reaches its time.

-- The org's content ids and its dedicated warehouses, as the content key step and the
-- shard step read them before the directory rows that hold them go: `org_id`, and each
-- dedicated warehouse's name, services and ClickHouse Cloud service.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS content jsonb;
-- When the content key step's commit deleted the org's content keys: from then no sealed
-- byte of the org opens.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS unreadable_at timestamptz;
-- When the org's dedicated databases were dropped and its rows on pooled shards masked.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS dropped_at timestamptz;
-- When the last backup that may hold the org's content rows expires.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS backups_expire_at timestamptz;

-- A deletion an earlier build ran past its stop wait kept the org's content directory rows
-- and left its rows on content shards: it runs again from the content key step, which reads
-- the org's content id from the directory rows it kept.
UPDATE loom.org_deletions AS d
SET step = 'content_keys', cursor = NULL, quiet_at = NULL, rounds = 0, completed_at = NULL
WHERE d.content IS NULL
  AND d.step NOT IN ('wait', 'content_keys', 'cancelled')
  AND EXISTS (SELECT 1 FROM loom.content_orgs AS o WHERE o.org = d.org);
