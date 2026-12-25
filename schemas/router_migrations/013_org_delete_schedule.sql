-- An org's scheduled deletion (docs/architecture/cells.md, "Deleting an org"): when
-- org.delete's grace ends and the org's cell moves it to `deleting`, who asked and why, and
-- the sha256 of the deletion receipt's secret, which the deleted row keeps. NULL and ''
-- while no deletion is scheduled; a reactivation clears them.
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS delete_after timestamptz;
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS delete_requested_by text NOT NULL DEFAULT '';
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS delete_reason text NOT NULL DEFAULT '';
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS delete_receipt_sha256 bytea;
