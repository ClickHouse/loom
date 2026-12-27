-- What the head check reads of a copy's access group
-- (docs/architecture/content-shards.md#access-groups). A group's id and `access_json` hold
-- its list's canonical form less the time it was read, which the head keeps instead.
-- `heads.access_checked_at`: when the source read the copy's access list (its
-- `checked_at`, '' for none).
-- `access_groups.namespace_wide`: a group every reader of an ordinary namespace reads, with
-- no member rows (group 0 of direct writes and uploads, and each connector source's own).
-- `access_members.fetch_only`: a member row of an org-wide or link-shared list that names
-- no one, which a fetch by address counts, and search and listing only while the source
-- shows such copies.
ALTER TABLE heads ADD COLUMN IF NOT EXISTS `access_checked_at` String DEFAULT '';
ALTER TABLE access_groups ADD COLUMN IF NOT EXISTS `namespace_wide` UInt8 DEFAULT 0;
ALTER TABLE access_members ADD COLUMN IF NOT EXISTS `fetch_only` UInt8 DEFAULT 0;
