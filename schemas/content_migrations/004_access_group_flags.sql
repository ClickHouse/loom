-- What an access group's rows tell the head check
-- (docs/architecture/content-shards.md#access-groups). `namespace_wide`: a group every
-- reader of an ordinary namespace reads, with no member rows (group 0 of direct writes and
-- uploads, and each connector source's own). `discover_org_wide`: the source showed its
-- org-wide and link-shared copies in search and listing when the group was interned.
-- `fetch_only`: a member row of an org-wide or link-shared list that names no one, which
-- a fetch by address counts, and search and listing only while the source shows such
-- copies.
ALTER TABLE access_groups ADD COLUMN IF NOT EXISTS `namespace_wide` UInt8 DEFAULT 0;
ALTER TABLE access_groups ADD COLUMN IF NOT EXISTS `discover_org_wide` UInt8 DEFAULT 0;
ALTER TABLE access_members ADD COLUMN IF NOT EXISTS `fetch_only` UInt8 DEFAULT 0;
