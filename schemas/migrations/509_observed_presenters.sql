-- loom.knowledge_source_presenters: the people who present their own connected account to
-- an observed source (docs/architecture/document-sources.md, Observed access), one row per
-- (org, source id, person), replaced by a higher version. A row records the person (their
-- login handle), when they presented, the version of the notice they were shown, the
-- connection they present and their opt-ins; stopping writes it `stopped`. `namespace` is
-- the source's, so its namespace's erasure deletes the rows, and `user_id` the person, as
-- the identity tuple names them. The listing columns are written by the observed listing
-- pass: `first_listing_state` (in_progress | complete | failed), the pass id of the
-- presenter's last complete listing, its end, and when a later listing failed. Upstream
-- space ids and connection ids, no content. A user erasure deletes the person's rows
-- (`knowledge_source_presenters.delete`). Written only once every live replica runs this
-- migration (`observed.OBSERVED_MIGRATION`), since `knowledge.source.add` takes
-- `access: observed` only then.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_presenters
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_id` String,
    `person` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `connection_id` String,
    `consented_at` DateTime64(3, 'UTC'),
    `notice_version` UInt16,
    `single_presenter_opt_in` UInt8 DEFAULT 0,
    `opt_in_spaces` Array(String),
    -- presenting | waiting | stopped
    `state` LowCardinality(String),
    `first_listing_state` LowCardinality(String) DEFAULT 'in_progress',
    `complete_pass` String DEFAULT '',
    `last_complete_listing_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `listing_failed_at` Nullable(DateTime64(3, 'UTC')),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, source_id, person)
SETTINGS non_replicated_deduplication_window = 1000;
