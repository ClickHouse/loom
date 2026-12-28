-- The observed listing pass (docs/architecture/document-sources.md, Observed access).
--
-- loom.knowledge_presenter_listing: the items one presenter's own account listed in one
-- listing of an observed source, a row per address under the listing's `pass_id`. A
-- presenter's current listing is the rows of the `complete_pass` their presenter row
-- names, so a complete listing replaces the last one by moving that pointer. Once a pass
-- has moved past a listing no presenter row names (one replaced, failed, or a stopped
-- person's), it deletes it with a lightweight delete, so the table holds about one
-- listing per presenter. The TTL is the backstop: a literal, since a TTL cannot read a
-- setting, twice the most a pass trusts a listing for (604,800 s: the pass reads
-- knowledge_source_acl_stale_seconds as that at most, `observed.LISTING_BOUND_MAX_S`), so
-- raising the setting never expires a listing a presenter is judged by. A partition holds
-- one day's listings, so a whole day's part drops once its rows expire, however often the
-- source is listed after it. `namespace` is the source's, so its namespace's erasure
-- deletes the rows, and `presenter`, which `user_id` repeats, the person's login handle.
-- Upstream addresses and edit times, no content. A user erasure deletes the person's rows
-- (`knowledge_presenter_listing.delete`).
CREATE TABLE IF NOT EXISTS loom.knowledge_presenter_listing
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_id` String,
    `presenter` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `pass_id` String,
    `address` String,
    -- the item's last edit as the listing gave it; NULL when the upstream gives none
    `edited_at` Nullable(DateTime64(3, 'UTC')),
    `listed_at` DateTime64(3, 'UTC')
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(listed_at)
ORDER BY (org, source_id, presenter, pass_id, address)
TTL toDateTime(listed_at) + INTERVAL 1209600 SECOND
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;

-- loom.knowledge_presenter_sets: the distinct presenter sets of a mirror's observed
-- items, each the sorted person subjects whose current listing holds an item, under
-- `set_id`, the first 32 hex characters of the SHA-256 of that list. An observed copy's
-- `access_json` names its set by id (`{"presenters": "<set_id>"}`), so a list of any
-- length below the presenter cap costs a copy one id. Content-addressed: a pass that finds
-- a new set writes a new row and leaves the old one, and a copy whose set id no longer
-- loads admits nobody. Person subjects, no content. A user erasure deletes every set that
-- names the person (`knowledge_presenter_sets.delete`); the next pass writes each item's
-- set without them.
CREATE TABLE IF NOT EXISTS loom.knowledge_presenter_sets
(
    `org` LowCardinality(String),
    `mirror` LowCardinality(String),
    `set_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `presenters` Array(String),
    `created_at` DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (org, mirror, set_id)
SETTINGS non_replicated_deduplication_window = 1000;

-- What a presenter's current listing holds, as the pass that moved it counted: the items
-- stored for them, and those held back because only they list them and they did not opt
-- in. Connected accounts shows both. And the upstream requests that listing sent, which
-- the source's rate is checked against.
ALTER TABLE loom.knowledge_source_presenters
    ADD COLUMN IF NOT EXISTS `readable_count` UInt32 DEFAULT 0;
ALTER TABLE loom.knowledge_source_presenters
    ADD COLUMN IF NOT EXISTS `held_back_count` UInt32 DEFAULT 0;
ALTER TABLE loom.knowledge_source_presenters
    ADD COLUMN IF NOT EXISTS `listing_requests` UInt32 DEFAULT 0;
