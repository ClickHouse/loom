-- Whether an org's grants to `public` serve (server/core/public_grants.py,
-- `org.set_public_grants`).
--
-- enabled = 1 lets the org's collections and repositories granted to `public` be read by
-- anyone a reply goes to. No row, or enabled = 0, is off: an op that adds a grant to
-- `public` (`grants.create`, `code.repo.set_access` adding it) is refused
-- (`public_grants_off`), a repository list that keeps a stored `public` is accepted, an
-- operator entry's `public` is stored, and every public grant stored opens nothing until
-- the switch is on again. reason is the org admin's note; updated_by the subject that set
-- it; updated_at when it last changed.
-- An older build neither reads nor writes the table and serves every public grant.
CREATE TABLE IF NOT EXISTS loom.org_public_grants
(
    `org` String,
    `enabled` UInt8,
    `reason` String,
    `updated_by` String,
    `updated_at` DateTime64(3, 'UTC'),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY org
SETTINGS non_replicated_deduplication_window = 1000;
