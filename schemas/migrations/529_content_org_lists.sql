-- Each org's IVF centre sets for whole-org content searches, one a model
-- (docs/architecture/content-shards.md#org-lists), on the cell's ClickHouse and never on a
-- shard. A row's `level` says what it is: a top or middle node of a generation's tree with
-- its centre (a middle node's lists are the `lists` ids from `first`), a list's trained
-- centre, a list's exact sums of its members' int8 vectors and their count, which each
-- insert adds to (`delta` folds into `sums`, since a client sends no aggregate state), a
-- generation's own row (its lists, vector width and training rows), and the records that
-- keep the sums exact: a namespace on a shard re-listed, the namespaces serving when the
-- first re-list of them all ended, a masking run's sum (`run`) a namespace joined and how
-- far that sum got, the namespace covered, a generation complete, a version's members on a
-- shard subtracted, and the org's last count of its code rows on a shard. A row's other
-- columns are written once for its key, so a merge keeps any of them. Ids, sums and counts,
-- no document: an org's deletion takes its rows, and a restore of the cell drops them all.
-- Only content shards feed it, so under ClickHouse alone it stays empty.
CREATE TABLE IF NOT EXISTS loom.content_org_lists
(
    `org` SimpleAggregateFunction(anyLast, LowCardinality(String)),
    `org_id` UInt64,
    `model` LowCardinality(String),
    `generation` UInt8,
    `level` UInt8,
    `list` UInt32 DEFAULT 0,
    `shard` UInt64 DEFAULT 0,
    `ns_id` UInt64 DEFAULT 0,
    `doc_key` FixedString(16) DEFAULT '',
    `content_version` UInt64 DEFAULT 0,
    `run` UInt64 DEFAULT 0,
    `parent` SimpleAggregateFunction(anyLast, UInt32) DEFAULT 0,
    `first` SimpleAggregateFunction(anyLast, UInt32) DEFAULT 0,
    `lists` SimpleAggregateFunction(anyLast, UInt32) DEFAULT 0,
    `dim` SimpleAggregateFunction(anyLast, UInt32) DEFAULT 0,
    `centre` SimpleAggregateFunction(anyLast, Array(Int8)) DEFAULT [],
    `scale` SimpleAggregateFunction(anyLast, Float32) DEFAULT 0,
    `delta` Array(Int64) EPHEMERAL,
    `sums` AggregateFunction(sumForEach, Array(Int64)) DEFAULT arrayReduce('sumForEachState', [delta]),
    `size` SimpleAggregateFunction(sum, Int64) DEFAULT 0,
    `rows` SimpleAggregateFunction(anyLast, UInt64) DEFAULT 0,
    `ins_time` SimpleAggregateFunction(max, DateTime64(3)) DEFAULT now64(3)
)
ENGINE = AggregatingMergeTree
ORDER BY (org_id, model, generation, level, list, shard, ns_id, doc_key, content_version, run)
SETTINGS non_replicated_deduplication_window = 1000;
