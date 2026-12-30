-- The deletion's receipt (docs/architecture/cells.md, "Deleting an org"), which the
-- org_delete job's count step stores only once it found nothing left: each store it
-- counted, each 0, and when. NULL until then.
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS counts jsonb;
ALTER TABLE loom.org_deletions ADD COLUMN IF NOT EXISTS verified_at timestamptz;
