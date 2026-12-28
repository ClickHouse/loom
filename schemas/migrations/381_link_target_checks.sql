-- Target checks of source-asserted links (docs/architecture/links.md#target-checks): one row
-- per link of `loom.item_links` that a source's item asserts, keyed as that link is, saying
-- whether its target resolves to a stored document or entity (`resolved`), does not
-- (`unresolved`), or is in a scheme its source declares unresolvable (`unresolvable`, never
-- looked up). `holders` names the ordinary namespaces that hold the target and `mirrored`
-- says a mirror holds it. A row's `version` is that of the link row it checks, so a
-- retraction's tombstone is above the live row; a recheck writes the key again at the
-- version it read, and the later insert wins the tie. Reads take FINAL. Census: deleted
-- with `item_links` (owner_doc). Written only by the `link_target_check` worker, once every
-- replica runs this file (`link_checks.LINK_CHECKS_MIGRATION`).
CREATE TABLE IF NOT EXISTS loom.link_target_checks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` String,
    `owner_uri` String,
    `asserter` String,
    `relation` LowCardinality(String),
    `to_key` UInt64,
    `from_key` UInt64,
    `to_address` String,
    `scheme` LowCardinality(String),
    `container` String,
    `state` LowCardinality(String),
    `holders` Array(LowCardinality(String)) DEFAULT [],
    `mirrored` UInt8 DEFAULT 0,
    `link_version` UInt64,
    `checked_at` DateTime64(3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX owner_bloom owner_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX from_key_bloom from_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX to_key_bloom to_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, owner_uri, asserter, relation, to_key, from_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
