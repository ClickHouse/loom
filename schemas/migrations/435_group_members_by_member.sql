-- A reader's upstream groups are read by member
-- (docs/architecture/content-shards.md#access-groups): a bloom filter on each membership
-- row's members as a mirror read compares them, trimmed and lower-cased, lets that read
-- skip the granules of an org's rows that name none of the reader's addresses. A term uses
-- it by repeating the expression (`group_members.MEMBER_SPELLINGS`). No index is
-- materialized (that would be a mutation): parts written before this file are read in full
-- until a merge rewrites them.
ALTER TABLE loom.knowledge_group_members
    ADD INDEX IF NOT EXISTS members_spelled_bloom
        arrayMap(m -> lowerUTF8(trimBoth(m)), members)
        TYPE bloom_filter(0.01) GRANULARITY 1;
