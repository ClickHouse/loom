-- The org identity source (server/knowledge/app/org_identity.py): the one assigned source an
-- org admin designates, whose identity turns load the org's directory. Its memberships go to
-- loom.knowledge_group_members under the namespace '' (org scope): each group's own members
-- under the source id `org-identity-direct`, which only the turn's flattening reads, and the
-- members of the group and of the groups it holds, flattened within
-- `knowledge_identity_nesting_max_depth`, under `org-identity`, which a group entry of a
-- source that declares `group_evidence: org` reads. Nothing writes a row until every live
-- process runs this migration (`org_identity.ORG_IDENTITY_MIGRATION`): an older build admits
-- by no org evidence, which is narrower.
--
-- loom.org_identity_groups: one row per (org, group_id) of the directory, rewritten at a
-- higher version by each turn that lists the group: its display name, its own addresses, the
-- ids of the groups it holds (`member_groups`), whether the turn read its own members whole
-- (`complete`: a group flattened through one that was not admits nobody), and the claim time
-- of the turn that last listed it (`synced_at`). A complete turn, and a clear, rewrite a group
-- the directory no longer lists with no address and no held group, so it matches no group
-- entry. Group ids, names and addresses only: no person. Org scope, so no namespace or
-- identity columns.
CREATE TABLE IF NOT EXISTS loom.org_identity_groups
(
    `org` LowCardinality(String),
    `group_id` String,
    `display_name` String,
    `emails` Array(String),
    `member_groups` Array(String),
    `complete` UInt8,
    `synced_at` DateTime64(3, 'UTC'),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, group_id)
SETTINGS non_replicated_deduplication_window = 1000;

-- loom.org_identity_people: one row per (org, address hash) the directory lists or listed,
-- each address stored only as `person_hash(org, "email", address)`, never in clear. `state`:
-- `active` or `deactivated` as the directory lists the person, `removed` once a complete turn
-- no longer lists the address, `erased` once a user erasure named it. `has_account`: a Loom
-- account held the record's primary address when the row was written. `synced_at`: the claim
-- time of the turn that last listed the address. A turn writes its rows at the default
-- version and an erasure its `erased` rows at the top one, so no turn row ever replaces an
-- `erased` one: a refusal record that outlives the person on purpose, which keeps an erased
-- address out of every later turn and which the personal-mailbox guard reads.
CREATE TABLE IF NOT EXISTS loom.org_identity_people
(
    `org` LowCardinality(String),
    `address_sha256` String,
    `state` LowCardinality(String),
    `has_account` UInt8,
    `synced_at` DateTime64(3, 'UTC'),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, address_sha256)
SETTINGS non_replicated_deduplication_window = 1000;
