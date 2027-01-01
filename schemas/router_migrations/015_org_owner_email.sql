-- An org's owner address (docs/architecture/cells.md, "Owner claims"): the email org.create
-- named or a self-service sign-up verified, which the org's owner claim was bound to; ''
-- for none. Only the org's own cell changes it, for an org admin (org.owner.set), and the
-- org's deleted post blanks it.
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS owner_email text NOT NULL DEFAULT '';
