-- With no router, an org's scheduled deletion (docs/architecture/cells.md, "Deleting an
-- org"): when org.delete's grace ends and the org_delete job moves the org to `deleting`,
-- who asked and why, and the sha256 of the deletion receipt's secret, which the tombstone
-- keeps. NULL and '' while no deletion is scheduled; a reactivation clears them.
ALTER TABLE loom.org_directory
    ADD COLUMN IF NOT EXISTS delete_after Nullable(DateTime64(3)),
    ADD COLUMN IF NOT EXISTS delete_requested_by String DEFAULT '',
    ADD COLUMN IF NOT EXISTS delete_reason String DEFAULT '',
    ADD COLUMN IF NOT EXISTS delete_receipt_sha256 String DEFAULT '';

-- The deletion's receipt, which its count step stores only once it found nothing left:
-- JSON of each store it counted, each 0, and when.
ALTER TABLE loom.org_deletions
    ADD COLUMN IF NOT EXISTS counts String DEFAULT '',
    ADD COLUMN IF NOT EXISTS verified_at Nullable(DateTime64(3));
