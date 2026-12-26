-- loom.knowledge_source_passes: one record per ingestion pass of a document source per copy
-- namespace (docs/features/knowledge.md, Coverage: passes and backfill progress): the
-- namespace whose copies the counts describe is the source's home namespace, or for a
-- mirrored source its mirror, so nothing counted from a mirror's copies leaves it. A pass is
-- recorded once, when it ends, or when the next claim finds a worker turn that lapsed before
-- its last commit. Derived counts, names and times: no content and no end user (`actor` is
-- the sync worker, or the worker subject that ran the turn). Written only once every live
-- replica runs this migration (source_passes.record), so every build that erases a
-- namespace deletes its rows; an older build's passes leave none. Kept 90 days.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_passes
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_id` String,
    `home_namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `pass_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    -- native | worker | mapped | table | push | crawl
    `engine` LowCardinality(String),
    -- schedule | request | hint | qualify | full
    `trigger` LowCardinality(String),
    `full` Bool DEFAULT false,
    -- the pass's listing reached its end
    `complete` Bool DEFAULT false,
    -- ok | partial | failed | held
    `status` LowCardinality(String),
    `started_at` DateTime64(3, 'UTC'),
    `ended_at` DateTime64(3, 'UTC'),
    `listed` UInt64 DEFAULT 0,
    `written` UInt64 DEFAULT 0,
    `unchanged` UInt64 DEFAULT 0,
    `retired` UInt64 DEFAULT 0,
    `failed` UInt64 DEFAULT 0,
    `withheld` UInt64 DEFAULT 0,
    `total_estimate` Nullable(UInt64),
    -- the document fields the pass's documents carried
    `fields_seen` Array(LowCardinality(String)) DEFAULT [],
    -- changed items a change notice named before the pass read them, and those the pass
    -- found before any notice named them
    `hint_first` UInt32 DEFAULT 0,
    `poll_first` UInt32 DEFAULT 0
)
ENGINE = MergeTree
ORDER BY (org, namespace, source_id, ended_at, pass_id)
TTL toDateTime(ended_at) + toIntervalDay(90)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
