-- Multi-branch repositories (docs/architecture/code-index-architecture.md, "Multi-branch
-- repositories"). Three new tables; no existing table changes shape. A build before this
-- file reads none of them; a repository gets its store when it has a second branch.

-- loom.code_stores: the registry of multi-branch repositories. A repository row
-- (`row_kind = 'repository'`) is keyed by its store's name, a hidden `crs-` namespace that
-- holds the members' chunk content once; it records the repository's remote, its trunk,
-- the chunk-id seed fixed at creation, the extraction profile the members share and the
-- admission and eviction marks of its scan factor. A member row (`row_kind = 'member'`)
-- is keyed by the member's own namespace: `repository` names its repository's store, and
-- `store` the store its chunk content lives in, '' for a member with content of its own.
-- `pinned` marks a member that keeps chunk rows of its own and reads them plain, with no
-- join to the store; 0 reads the member through its store. `external` marks a member from
-- another remote. Names only, no content. The code-index purge leaves it out, so a
-- member's membership is forgotten by its own erasure step, last.
CREATE TABLE IF NOT EXISTS loom.code_stores
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `row_kind` LowCardinality(String),
    `store` String DEFAULT '',
    `repository` String DEFAULT '',
    `repo_key` String DEFAULT '',
    `git_remote` String DEFAULT '',
    `trunk_namespace` String DEFAULT '',
    `id_seed` String DEFAULT '',
    `profile_digest` String DEFAULT '',
    `rho_admit` Float32 DEFAULT 0,
    `rho_evict` Float32 DEFAULT 0,
    `external` Bool DEFAULT false,
    `active` Bool DEFAULT true,
    `pinned` UInt8 DEFAULT 0,
    `updated_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace)
SETTINGS non_replicated_deduplication_window = 1000;

-- loom.code_chunk_members: the store chunks a member holds, one row per chunk, with the
-- member's own lines, kind and indexed commit (a store row's are its first writer's).
-- `store` lets the sweep read liveness from this table alone; `content_hash` lets the
-- reconcile flag a member row whose store row holds other bytes. No vector column, so no
-- placeholder vector is written for it. Unpartitioned like loom.code_chunks (165): the
-- sort key leads with (org, namespace), so a read or a purge of one member selects its
-- rows by key and parts merge across tenants.
CREATE TABLE IF NOT EXISTS loom.code_chunk_members
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `store` LowCardinality(String),
    `path` String,
    `chunk_id` UUID,
    `content_hash` FixedString(64) DEFAULT '',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `kind` Enum8('function' = 1, 'class_skeleton' = 2, 'comment_block' = 3, 'file_header' = 4, 'other' = 5) DEFAULT 'other',
    `indexed_commit` FixedString(40) DEFAULT '',
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, path, chunk_id)
SETTINGS non_replicated_deduplication_window = 1000;

-- loom.code_store_intents: a writer's pin on a path of a store before it adopts or writes
-- that path's chunks. A store row on a path with an intent younger than the grace is
-- live even when no member row names it yet. Keyed by the store, so a member's purge
-- never reaches it; the TTL reaps old intents (liveness reads only those younger than
-- the grace, which is far shorter) and a store's purge deletes its rows.
CREATE TABLE IF NOT EXISTS loom.code_store_intents
(
    `org` LowCardinality(String),
    `store` LowCardinality(String),
    `path` String,
    `at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(at)
ORDER BY (org, store, path)
TTL toDateTime(at) + INTERVAL 1 DAY
SETTINGS non_replicated_deduplication_window = 1000;
