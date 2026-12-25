-- With no router, when an org's owner claim opens the org whatever it holds: set to the
-- issue time for the host's claim (`loom org admin add --claim`), NULL for any other, which
-- redeems only in an org open to the redeeming account (docs/architecture/security.md,
-- "Operators and tenant content"). Each reissue and the redeem set it again.
ALTER TABLE loom.org_directory ADD COLUMN IF NOT EXISTS owner_claim_opens_at Nullable(DateTime64(3));
