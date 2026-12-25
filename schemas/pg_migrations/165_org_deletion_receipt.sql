-- The deletion's receipt (docs/architecture/cells.md, "Deleting an org"), which the
-- org_delete job's count step stores: the rows it found left in each store, all zero, and
-- when it found them. NULL until then.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS counts jsonb;
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS verified_at timestamptz;
