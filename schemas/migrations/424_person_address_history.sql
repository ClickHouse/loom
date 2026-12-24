-- loom.person_address_history: each address a provisioning write named as a person's, kept
-- after the person is deactivated, renamed or deleted, so the personal-mailbox guard of a
-- mail source (server/knowledge/app/mail_guard.py) still refuses a mailbox at an address
-- that was a person's. One row per (org, address hash, source), the address held only as
-- `person_hash(org, "email", address)`, never in clear: `first_seen_at` is kept by every
-- later write and `last_seen_at` moves with it. A refusal record that outlives the person on
-- purpose, as the erasure keep-out entries do. Org '' holds what the cell's provisioning
-- token wrote, which names a person in every org. No namespace or identity columns: org
-- scope, written by no agent.
CREATE TABLE IF NOT EXISTS loom.person_address_history
(
    `org` LowCardinality(String),
    `address_sha256` FixedString(64),
    `source` LowCardinality(String),
    `first_seen_at` DateTime64(3, 'UTC'),
    `last_seen_at` DateTime64(3, 'UTC'),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, address_sha256, source)
SETTINGS non_replicated_deduplication_window = 1000;

-- loom.knowledge_source_cards gains `mail`: a mail source's fields as JSON (the shape, the
-- mailboxes it reads, the attestations a person admin gave and the wide-credential
-- acknowledgement), which knowledge.source.worker_assign and knowledge.source.update set.
-- Team mailbox addresses and admin text, no memory content. The table is
-- rmt_carry-registered, so an older build's card write keeps it; no mail field is taken
-- until every live process runs this migration (`MAIL_SOURCES_MIGRATION` in
-- server/knowledge/domain/mail_guard.py).
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `mail` String DEFAULT '';

-- loom.scim_users gains a bloom filter on `addresses`: the guard looks each mailbox up among
-- every provisioned user's addresses on each decision, which the sort key by id does not
-- serve. Not materialized (that would be a mutation): a part written before this file is
-- read in full until a merge rewrites it.
ALTER TABLE loom.scim_users
    ADD INDEX IF NOT EXISTS addresses_bloom_idx addresses TYPE bloom_filter(0.01) GRANULARITY 1;
