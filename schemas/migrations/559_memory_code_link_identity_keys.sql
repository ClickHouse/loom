-- loom.memory_code_links and loom.memory_event_refs keep one row per stored memory.
--
-- Both sort keys gain the identity of the memory row a link or a ref was made from
-- (agent, user_id, session_id, memory_key), columns every build already writes. A copy
-- restored into its namespace under another agent keeps each memory's id, so under the
-- old keys its links and refs replaced the original's at a merge. The link worker makes
-- and drops the links and refs of each stored row by that identity, and the reads join
-- them to a row by it. The columns, the indexes and the settings are unchanged;
-- `covered`, `changed_at`, `deps_changed`, `deps_more`, `deps_checked_commit` and the
-- deduplication window, each added by an ALTER, are restated, since a rebuild carries no
-- ALTER over.
--
-- A sort key is CREATE-only, so each table is rebuilt, not altered. On a database whose
-- table holds rows, run scripts/ops/table_rebuild.py --table memory_code_links and
-- --table memory_event_refs before deploying this file; the runner then finds the target
-- layouts and records the file. On chDB (Loom Lite) the boot copies the rows itself.
--
-- loom: rebuild-if-empty memory_code_links
-- loom: rebuild-if-empty memory_event_refs

-- Under the old key one row of a link's place and memory id stood for every identity that
-- wrote there: the newest. Parts not yet merged can still hold an older identity's row,
-- which the new key would read as that identity's live link. This writes, for each
-- identity whose newest row at a place is live and older than the place's newest row, a
-- tombstone of that row one version below the place's newest. Under the old key the
-- tombstone is never a place's newest row, so no read there changes; under the new key it
-- replaces that identity's row, so each place reads as it did. Where a live row and a
-- tombstone tie at an identity's newest version, a merge may keep either, so the live one
-- ranks first and is tombstoned; the step's own tombstone, one version below the place's
-- newest, ranks above the live row it ties with there, so a rerun writes nothing. A row
-- exactly one version below its place's newest ties with its tombstone, and a copy may
-- keep either: versions are nanosecond times, so that takes two identities writing one
-- nanosecond apart. It ranks, by place, identity, version and tombstone alone, the rows
-- of the memories that hold rows of more than one identity under one name, told apart by
-- a hash of the identity, whose minimum and maximum hold half the memory a tuple of its
-- strings holds for each memory of the table. It then reads every row of the table again,
-- every column, and joins it to the rows ranked for a tombstone on place, identity and
-- version. That second read adds a pass over the table; what it saves is memory, since
-- the ranking holds only its own columns where ranking whole rows held every column of
-- every such memory. It inserts every row it writes: under the old key the tombstones of
-- two identities at one place share a key and a version, and an insert that merged its
-- block would keep one of them. As a statement before the target it is a step on the old
-- key, run where the rows are copied (docs/development/migrations.md).
INSERT INTO loom.memory_code_links
SELECT l.* REPLACE (
    t.retracted AS version, now() AS tombstoned_at, now() AS checked_at, '' AS suggestion,
    '' AS judged_hash, [] AS deps_changed, 0 AS deps_more)
FROM loom.memory_code_links AS l
INNER JOIN (
    SELECT org, code_namespace, path, qualified_name, namespace, memory_id,
           agent, user_id, session_id, memory_key, version, retracted
    FROM (
        SELECT org, code_namespace, path, qualified_name, namespace, memory_id,
               agent, user_id, session_id, memory_key, version, tombstoned_at, retracted,
               row_number() OVER (
                   PARTITION BY org, code_namespace, path, qualified_name, namespace, memory_id,
                                agent, user_id, session_id, memory_key
                   ORDER BY version DESC, (tombstoned_at IS NULL) != (version = retracted) DESC
               ) AS nth
        FROM (
            SELECT org, code_namespace, path, qualified_name, namespace, memory_id,
                   agent, user_id, session_id, memory_key, version, tombstoned_at,
                   max(version) OVER (
                       PARTITION BY org, code_namespace, path, qualified_name, namespace, memory_id
                   ) - 1 AS retracted
            FROM loom.memory_code_links
            WHERE (org, namespace, memory_id) IN (
                SELECT org, namespace, memory_id FROM loom.memory_code_links
                GROUP BY org, namespace, memory_id
                HAVING min(sipHash128(agent, user_id, session_id, memory_key))
                    != max(sipHash128(agent, user_id, session_id, memory_key))
            )
        )
    )
    WHERE nth = 1 AND tombstoned_at IS NULL AND version <= retracted
) AS t
ON l.org = t.org AND l.code_namespace = t.code_namespace AND l.path = t.path
    AND l.qualified_name = t.qualified_name AND l.namespace = t.namespace
    AND l.memory_id = t.memory_id AND l.agent = t.agent AND l.user_id = t.user_id
    AND l.session_id = t.session_id AND l.memory_key = t.memory_key
    AND l.version = t.version
SETTINGS optimize_on_insert = 0;

CREATE TABLE loom.memory_code_links
(
    `org` LowCardinality(String),
    `code_namespace` LowCardinality(String),
    `path` String,
    `qualified_name` String,
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    `memory_key` String,
    `agent` LowCardinality(String) DEFAULT '',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `inputs_hash` String DEFAULT '',
    `complete` UInt8 DEFAULT 1,
    `body_hash` String DEFAULT '',
    `checked_hash` String DEFAULT '',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `state` Enum8('fresh' = 1, 'moved' = 2, 'changed' = 3, 'missing' = 4, 'pending' = 5, 'unresolved' = 6),
    `checked_commit` String DEFAULT '',
    `checked_path` String DEFAULT '',
    `anchored_commit` String DEFAULT '',
    `anchored_path` String DEFAULT '',
    `anchored_hash` String DEFAULT '',
    `anchored_name` String DEFAULT '',
    `baseline_commit` String DEFAULT '',
    `baseline_path` String DEFAULT '',
    `baseline_name` String DEFAULT '',
    `changed_since` String DEFAULT '',
    `former` Array(Tuple(
        path String, name String, hash String,
        baseline_commit String, baseline_path String, baseline_name String)) DEFAULT [],
    `policy_due` UInt8 DEFAULT 0,
    `suggestion` String DEFAULT '',
    `judged_hash` String DEFAULT '',
    `carried` UInt8 DEFAULT 0,
    `fingerprint_version` LowCardinality(String) DEFAULT '',
    `checked_at` DateTime DEFAULT now(),
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `covered` UInt8 DEFAULT 0,
    `changed_at` DateTime DEFAULT toDateTime(0),
    `deps_changed` Array(Tuple(
        path String,
        name String,
        commit String,
        at DateTime)) DEFAULT [],
    `deps_more` UInt16 DEFAULT 0,
    `deps_checked_commit` String DEFAULT '',
    INDEX idx_memory_code_links_memory_id memory_id TYPE bloom_filter GRANULARITY 1,
    INDEX idx_memory_code_links_memory_key memory_key TYPE bloom_filter GRANULARITY 1,
    INDEX idx_memory_code_links_former_paths former.path TYPE bloom_filter GRANULARITY 1,
    INDEX idx_memory_code_links_anchored_path anchored_path TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, code_namespace, path, qualified_name, namespace, memory_id, agent, user_id, session_id, memory_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- The same step for the refs: each identity's live newest ref older than the newest row
-- at its memory's ref is tombstoned one version below it.
INSERT INTO loom.memory_event_refs
SELECT r.* REPLACE (t.retracted AS version, now() AS tombstoned_at)
FROM loom.memory_event_refs AS r
INNER JOIN (
    SELECT org, namespace, memory_id, code_namespace, ref,
           agent, user_id, session_id, memory_key, version, retracted
    FROM (
        SELECT org, namespace, memory_id, code_namespace, ref,
               agent, user_id, session_id, memory_key, version, tombstoned_at, retracted,
               row_number() OVER (
                   PARTITION BY org, namespace, memory_id, code_namespace, ref,
                                agent, user_id, session_id, memory_key
                   ORDER BY version DESC, (tombstoned_at IS NULL) != (version = retracted) DESC
               ) AS nth
        FROM (
            SELECT org, namespace, memory_id, code_namespace, ref,
                   agent, user_id, session_id, memory_key, version, tombstoned_at,
                   max(version) OVER (
                       PARTITION BY org, namespace, memory_id, code_namespace, ref
                   ) - 1 AS retracted
            FROM loom.memory_event_refs
            WHERE (org, namespace, memory_id) IN (
                SELECT org, namespace, memory_id FROM loom.memory_event_refs
                GROUP BY org, namespace, memory_id
                HAVING min(sipHash128(agent, user_id, session_id, memory_key))
                    != max(sipHash128(agent, user_id, session_id, memory_key))
            )
        )
    )
    WHERE nth = 1 AND tombstoned_at IS NULL AND version <= retracted
) AS t
ON r.org = t.org AND r.namespace = t.namespace AND r.memory_id = t.memory_id
    AND r.code_namespace = t.code_namespace AND r.ref = t.ref AND r.agent = t.agent
    AND r.user_id = t.user_id AND r.session_id = t.session_id
    AND r.memory_key = t.memory_key AND r.version = t.version
SETTINGS optimize_on_insert = 0;

CREATE TABLE loom.memory_event_refs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    `code_namespace` LowCardinality(String),
    `ref` String,
    `agent` LowCardinality(String) DEFAULT '',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    `cue` LowCardinality(String) DEFAULT '',
    `cue_version` UInt16 DEFAULT 0,
    `inputs_hash` String,
    `written_at` DateTime,
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, memory_id, code_namespace, ref, agent, user_id, session_id, memory_key)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
