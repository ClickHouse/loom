-- With no router, an org's owner address (docs/architecture/cells.md, "Owner claims"): the
-- email org.create named or a self-service sign-up verified, which the org's owner claim
-- was bound to; '' for none. Only an org admin changes it (org.owner.set), and the
-- org_delete job's tombstone blanks it.
ALTER TABLE loom.org_directory ADD COLUMN IF NOT EXISTS owner_email String DEFAULT '';
