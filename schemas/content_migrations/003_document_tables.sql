-- The cell's per-document tables whose rows of a content document live on its namespace's
-- shard (docs/architecture/content-shards.md), each with the cell table's columns, keyed
-- by the directory's numeric (org_id, ns_id) in place of (org, namespace) and by
-- `doc_key` in place of the document's address, and carrying the document key and content
-- version (`doc_key`, `content_version`) the erasure passes delete a version's rows by. A
-- table whose key puts other columns ahead of `doc_key` indexes `doc_key` with a bloom
-- filter, so a document's rows are found without reading the namespace's range; no skip
-- index reads the address. The tables that carry removals on the cell (facets,
-- derivation records, item links and their ends) leave out `label_set_id` and
-- `reach_removed`: a shard serves their rows only through their head, which carries the
-- label. A column that holds the document's text or a participant is sealed under the
-- document key: it takes the cell column's name with `_enc`, and no key or skip index
-- reads it.
-- `discussion_turns.speaker_keys` holds a per-org keyed HMAC of each normalised speaker
-- key, so a speaker erasure still finds its rows in SQL; its `person_keys`, already keyed
-- hashes of the people a turn map names, stay plain under their bloom filter, so a speaker
-- preview finds the maps that name a person in SQL too. A facet's `value` holds the
-- typed value, or a keyed HMAC of a text value, which `value_enc` holds sealed. Every row
-- is served only through a join with its document's head.

CREATE TABLE IF NOT EXISTS datasets
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `dataset_id` String,
    `doc_version` UInt64,
    `snapshot_id` UInt64,
    `revision` UInt64 DEFAULT 0,
    `table_id` String DEFAULT '',
    `position` UInt32 DEFAULT 0,
    `name` String DEFAULT '',
    `sheet` String DEFAULT '',
    `row_start` UInt32 DEFAULT 0,
    `row_end` UInt32 DEFAULT 0,
    `schema` String DEFAULT '[]',
    `schema_state` LowCardinality(String) DEFAULT 'inferred',
    `clarifications` String DEFAULT '[]',
    `row_count` UInt64 DEFAULT 0,
    `rejected_rows` UInt64 DEFAULT 0,
    `rejected` String DEFAULT '[]',
    `complete` Bool DEFAULT true,
    `artifact_sha256` String DEFAULT '',
    `approved_by` String DEFAULT '',
    `approved_at` Nullable(DateTime64(3)),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `created_at` DateTime64(3) DEFAULT now64(3),
    `updated_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, content_version, dataset_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS dataset_rows
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `dataset_id` String,
    `snapshot_id` UInt64,
    `row_id` UInt32,
    `source_uri` String,
    `doc_version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `s1` Nullable(String),
    `s2` Nullable(String),
    `s3` Nullable(String),
    `s4` Nullable(String),
    `s5` Nullable(String),
    `s6` Nullable(String),
    `s7` Nullable(String),
    `s8` Nullable(String),
    `s9` Nullable(String),
    `s10` Nullable(String),
    `s11` Nullable(String),
    `s12` Nullable(String),
    `s13` Nullable(String),
    `s14` Nullable(String),
    `s15` Nullable(String),
    `s16` Nullable(String),
    `s17` Nullable(String),
    `s18` Nullable(String),
    `s19` Nullable(String),
    `s20` Nullable(String),
    `s21` Nullable(String),
    `s22` Nullable(String),
    `s23` Nullable(String),
    `s24` Nullable(String),
    `n1` Nullable(Decimal(38, 9)),
    `n2` Nullable(Decimal(38, 9)),
    `n3` Nullable(Decimal(38, 9)),
    `n4` Nullable(Decimal(38, 9)),
    `n5` Nullable(Decimal(38, 9)),
    `n6` Nullable(Decimal(38, 9)),
    `n7` Nullable(Decimal(38, 9)),
    `n8` Nullable(Decimal(38, 9)),
    `n9` Nullable(Decimal(38, 9)),
    `n10` Nullable(Decimal(38, 9)),
    `n11` Nullable(Decimal(38, 9)),
    `n12` Nullable(Decimal(38, 9)),
    `n13` Nullable(Decimal(38, 9)),
    `n14` Nullable(Decimal(38, 9)),
    `n15` Nullable(Decimal(38, 9)),
    `n16` Nullable(Decimal(38, 9)),
    `n17` Nullable(Decimal(38, 9)),
    `n18` Nullable(Decimal(38, 9)),
    `n19` Nullable(Decimal(38, 9)),
    `n20` Nullable(Decimal(38, 9)),
    `n21` Nullable(Decimal(38, 9)),
    `n22` Nullable(Decimal(38, 9)),
    `n23` Nullable(Decimal(38, 9)),
    `n24` Nullable(Decimal(38, 9)),
    `f1` Nullable(Float64),
    `f2` Nullable(Float64),
    `f3` Nullable(Float64),
    `f4` Nullable(Float64),
    `f5` Nullable(Float64),
    `f6` Nullable(Float64),
    `f7` Nullable(Float64),
    `f8` Nullable(Float64),
    `t1` Nullable(DateTime64(6, 'UTC')),
    `t2` Nullable(DateTime64(6, 'UTC')),
    `t3` Nullable(DateTime64(6, 'UTC')),
    `t4` Nullable(DateTime64(6, 'UTC')),
    `t5` Nullable(DateTime64(6, 'UTC')),
    `t6` Nullable(DateTime64(6, 'UTC')),
    `t7` Nullable(DateTime64(6, 'UTC')),
    `t8` Nullable(DateTime64(6, 'UTC')),
    `b1` Nullable(Bool),
    `b2` Nullable(Bool),
    `b3` Nullable(Bool),
    `b4` Nullable(Bool),
    `b5` Nullable(Bool),
    `b6` Nullable(Bool),
    `b7` Nullable(Bool),
    `b8` Nullable(Bool),
    `created_at` DateTime64(3) DEFAULT now64(3),
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
ORDER BY (org_id, ns_id, doc_key, content_version, dataset_id, snapshot_id, row_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS discussion_turns
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `source_uri` String,
    `revision` UInt64,
    `doc_id` UUID,
    `kind` LowCardinality(String),
    `item_type` LowCardinality(String),
    `item_time` Nullable(DateTime64(3, 'UTC')),
    `time_precision` LowCardinality(String),
    `recording_start` Nullable(DateTime64(3, 'UTC')),
    `recording_link_enc` String DEFAULT '',
    `recording_files` UInt16 DEFAULT 0,
    `topic_enc` String DEFAULT '',
    `participants_enc` String DEFAULT '',
    `participant_emails_enc` String DEFAULT '',
    `speaker_keys` Array(String) DEFAULT [],
    `confidence_available` UInt8 DEFAULT 0,
    `turn_speaker_enc` String DEFAULT '',
    `turn_speaker_ref` Array(Int32),
    `turn_start_ms` Array(Int64),
    `turn_end_ms` Array(Int64),
    `turn_file` Array(UInt16),
    `turn_said_at` Array(Nullable(DateTime64(3, 'UTC'))),
    `turn_char_start` Array(UInt32),
    `turn_char_end` Array(UInt32),
    `turn_permalink_enc` String DEFAULT '',
    `turn_author_kind` Array(LowCardinality(String)) DEFAULT [],
    `turn_confidence` Array(Float32),
    `low_confidence` Array(Tuple(UInt32, UInt32, Float32, Int64)),
    `version` UInt64,
    `person_keys` Array(String) DEFAULT [],
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX speaker_keys_bloom speaker_keys TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_person_keys person_keys TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, revision)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_parses
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `doc_version` UInt64,
    `revision` UInt64 DEFAULT 0,
    `content_sha256` String DEFAULT '',
    `parse_version` UInt16 DEFAULT 1,
    `rules_digest` String DEFAULT '',
    `inputs_sha256` String DEFAULT '',
    `repo_ids` Array(String) DEFAULT [],
    `scope_via` Enum8('none' = 0, 'trunk' = 1, 'tag' = 2, 'frontmatter' = 3, 'default' = 4, 'placed' = 5) DEFAULT 'none',
    `scope_ref_enc` String DEFAULT '',
    `auto_anchors` UInt8 DEFAULT 0,
    `sections_enc` String DEFAULT '',
    `properties_enc` String DEFAULT '',
    `properties_skipped_enc` String DEFAULT '',
    `fm_links_enc` String DEFAULT '',
    `fm_auto_anchors` Int8 DEFAULT -1,
    `fm_check` Int8 DEFAULT -1,
    `anchor_warnings_enc` String DEFAULT '',
    `link_warnings_enc` String DEFAULT '',
    `explicit_anchors` UInt16 DEFAULT 0,
    `parsed_at` DateTime64(3) DEFAULT now64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    `md_links_enc` String DEFAULT '',
    `md_links_cut` UInt8 DEFAULT 0,
    `content_bytes` UInt32 DEFAULT 0,
    `section_bytes` Array(UInt32) DEFAULT [],
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_anchors
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `code_namespace` LowCardinality(String),
    `path` String,
    `qualified_name` String,
    `namespace` LowCardinality(String),
    `source_uri` String,
    `anchor_key` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `section_key` String,
    `section_path_enc` String DEFAULT '',
    `section_sha256` String DEFAULT '',
    `channel` Enum8('frontmatter' = 1, 'inline' = 2, 'automatic' = 3),
    `declared_in` LowCardinality(String) DEFAULT '',
    `kind` Enum8('symbol' = 1, 'file' = 2, 'glob' = 3),
    `declared_enc` String DEFAULT '',
    `repo_id` String DEFAULT '',
    `resolvable` UInt8 DEFAULT 1,
    `reason` LowCardinality(String) DEFAULT '',
    `tracks` UInt8 DEFAULT 0,
    `cited_names_enc` String DEFAULT '',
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
    `former` Array(Tuple(path String, name String, hash String, baseline_commit String, baseline_path String, baseline_name String)) DEFAULT [],
    `carried` UInt8 DEFAULT 0,
    `covered` UInt8 DEFAULT 0,
    `fingerprint_version` LowCardinality(String) DEFAULT '',
    `checked_at` DateTime64(3) DEFAULT now64(3),
    `sig_hash` String DEFAULT '',
    `checked_sig_hash` String DEFAULT '',
    `change_kind` Enum8('' = 0, 'signature' = 1, 'body' = 2) DEFAULT '',
    `glob_class` Enum8('' = 0, 'subtree' = 1, 'ext' = 2, 'basename' = 3, 'regex' = 4, 'all' = 5) DEFAULT '',
    `glob_key` String DEFAULT '',
    `glob_re2` String DEFAULT '',
    `glob_rank` Int32 DEFAULT 0,
    `def_kind` Enum8('' = 0, 'leaf' = 1, 'container' = 2) DEFAULT '',
    `doc_blind_hash` String DEFAULT '',
    `checked_doc_blind_hash` String DEFAULT '',
    `own_hash` String DEFAULT '',
    `checked_own_hash` String DEFAULT '',
    `pending_since` Nullable(DateTime64(3)) DEFAULT NULL,
    `mark_id` String DEFAULT '',
    `muted_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `muted_by` String DEFAULT '',
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX idx_doc_anchors_doc doc_key TYPE bloom_filter GRANULARITY 1,
    INDEX idx_doc_anchors_former former.path TYPE bloom_filter GRANULARITY 1,
    INDEX idx_doc_anchors_anchored anchored_path TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, code_namespace, path, qualified_name, doc_key, anchor_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_facets
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `field` LowCardinality(String),
    `value` String,
    `value_enc` String DEFAULT '',
    `source_uri` String,
    `value_type` Enum8('keyword' = 1, 'enum' = 2, 'number' = 3, 'version' = 4, 'datetime' = 5, 'duration' = 6, 'boolean' = 7, 'person' = 8, 'address' = 9),
    `value_number` Float64 DEFAULT 0,
    `value_time` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `value_version` Array(UInt32) DEFAULT [],
    `source_name` LowCardinality(String) DEFAULT '',
    `rule_id` String,
    `revision` UInt64,
    `explain_enc` String DEFAULT '',
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX person_value value TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, field, value, doc_key)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_facet_items
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `field` LowCardinality(String),
    `value` String,
    `value_enc` String DEFAULT '',
    `value_type` Enum8('keyword' = 1, 'enum' = 2, 'number' = 3, 'version' = 4, 'datetime' = 5, 'duration' = 6, 'boolean' = 7, 'person' = 8, 'address' = 9),
    `value_number` Float64 DEFAULT 0,
    `value_time` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `value_version` Array(UInt32) DEFAULT [],
    `source_name` LowCardinality(String) DEFAULT '',
    `rule_id` String,
    `revision` UInt64,
    `explain_enc` String DEFAULT '',
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX person_value value TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, field, value)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_links
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `kind` Enum8('derived_from' = 1, 'replaces' = 2, 'rests_on' = 3),
    `edge_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `declared_by` Enum8('field' = 1, 'frontmatter' = 2),
    `target_namespace` LowCardinality(String) DEFAULT '',
    `target_uri` String DEFAULT '',
    `target_key` UInt64 DEFAULT 0,
    `target_user_id` String DEFAULT '',
    `target_revision` UInt64 DEFAULT 0,
    `target_sha256` String DEFAULT '',
    `state` Enum8('live' = 1, 'revised' = 2, 'deleted' = 3, 'gone' = 4),
    `target_revision_now` UInt64 DEFAULT 0,
    `checked_at` DateTime64(3) DEFAULT now64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, kind, edge_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_link_targets
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `target_namespace` LowCardinality(String),
    `target_key` UInt64,
    `kind` Enum8('derived_from' = 1, 'replaces' = 2, 'rests_on' = 3),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `edge_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `target_user_id` String DEFAULT '',
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, target_namespace, target_key, kind, doc_key, edge_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_marks
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `section_key` String,
    `cause` Enum8('code' = 1, 'source' = 2, 'decision' = 3),
    `mark_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `section_path_enc` String DEFAULT '',
    `repo_ids` Array(String) DEFAULT [],
    `code_namespaces` Array(String) DEFAULT [],
    `open` UInt8,
    `worst_state` Enum8('moved' = 1, 'changed' = 2, 'unresolved' = 3, 'missing' = 4, 'revised' = 5, 'deleted' = 6, 'gone' = 7, 'returned' = 8),
    `demotes` UInt8 DEFAULT 0,
    `sorts_last` UInt8 DEFAULT 0,
    `first_commit` String DEFAULT '',
    `latest_commit` String DEFAULT '',
    `latest_commit_author` String DEFAULT '',
    `section_sha256` String DEFAULT '',
    `parts_enc` String DEFAULT '',
    `opened_at` DateTime64(3),
    `changed_at` DateTime64(3),
    `closed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `closed_how` LowCardinality(String) DEFAULT '',
    `closed_by` String DEFAULT '',
    `closed_channel` LowCardinality(String) DEFAULT '',
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, cause, mark_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_mark_events
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `repo_id` String DEFAULT '',
    `day` Date,
    `namespace` LowCardinality(String),
    `source_uri` String,
    `mark_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `at` DateTime64(3),
    `cause` Enum8('code' = 1, 'source' = 2, 'decision' = 3),
    `event` Enum8('opened' = 1, 'closed' = 2, 'part_closed' = 3),
    `code_namespace` LowCardinality(String) DEFAULT '',
    `opened_at` DateTime64(3),
    `channel` LowCardinality(String) DEFAULT '',
    `kind` LowCardinality(String) DEFAULT '',
    `def_kind` LowCardinality(String) DEFAULT '',
    `state` LowCardinality(String) DEFAULT '',
    `change_kind` LowCardinality(String) DEFAULT '',
    `how` LowCardinality(String) DEFAULT '',
    `closer` LowCardinality(String) DEFAULT '',
    `expected_revision_predates_mark` UInt8 DEFAULT 0,
    `format_only` UInt8 DEFAULT 0,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = MergeTree
ORDER BY (org_id, ns_id, repo_id, day, doc_key, mark_id)
TTL day + toIntervalDay(400)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS document_open_marks
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `section_key` String,
    `cause` Enum8('code' = 1, 'source' = 2, 'decision' = 3),
    `mark_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `section_path_enc` String DEFAULT '',
    `repo_ids` Array(String) DEFAULT [],
    `code_namespaces` Array(String) DEFAULT [],
    `worst_state` Enum8('moved' = 1, 'changed' = 2, 'unresolved' = 3, 'missing' = 4, 'revised' = 5, 'deleted' = 6, 'gone' = 7, 'returned' = 8),
    `demotes` UInt8 DEFAULT 0,
    `sorts_last` UInt8 DEFAULT 0,
    `returned_only` UInt8 DEFAULT 0,
    `first_commit` String DEFAULT '',
    `latest_commit` String DEFAULT '',
    `latest_commit_author` String DEFAULT '',
    `section_sha256` String DEFAULT '',
    `parts_enc` String DEFAULT '',
    `opened_at` DateTime64(3),
    `oldest_alarm_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `changed_at` DateTime64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, section_key, cause)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS item_derivations
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `source_name` LowCardinality(String) DEFAULT '',
    `revision` UInt64,
    `content_sha256` String,
    `profile_version` UInt32 DEFAULT 0,
    `profile_digest` String DEFAULT '',
    `state` Enum8('current' = 1, 'retracted' = 2, 'pending' = 3),
    `links_written` UInt32 DEFAULT 0,
    `links_retracted` UInt32 DEFAULT 0,
    `links_invalid` UInt32 DEFAULT 0,
    `links_refused` UInt32 DEFAULT 0,
    `links_capped` UInt32 DEFAULT 0,
    `matches_dropped` UInt32 DEFAULT 0,
    `facets_written` UInt32 DEFAULT 0,
    `facets_dropped` UInt32 DEFAULT 0,
    `counts` Map(LowCardinality(String), UInt32),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX state_set state TYPE set(3) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS knowledge_held_items
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `match_hmac` String,
    `item_id` String,
    `placeholder_ref` String,
    `kind` LowCardinality(String),
    `source_name` String DEFAULT '',
    `revision` UInt64 DEFAULT 0,
    `chunk_idx` UInt32 DEFAULT 0,
    `char_starts` Array(UInt32) DEFAULT [],
    `preview_enc` String DEFAULT '',
    `sealed_span` String DEFAULT '',
    `state` LowCardinality(String) DEFAULT 'held',
    `held_at` DateTime64(3) DEFAULT now64(3),
    `decided_by` String DEFAULT '',
    `decided_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `removed` UInt8 DEFAULT 0,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, match_hmac)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS item_links
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `owner_uri` String,
    `asserter` String,
    `relation` LowCardinality(String),
    `from_address` String,
    `to_address` String,
    `from_key` UInt64,
    `to_key` UInt64,
    `basis` Enum8('declared' = 1, 'stated' = 2, 'inferred' = 3, 'decided' = 4),
    `authority` Enum8('strong' = 1, 'lead' = 2),
    `authority_rule` String DEFAULT '',
    `attributes` Map(LowCardinality(String), String),
    `valid_from` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `valid_to` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `asserted_revision` UInt64,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX asserter_bloom asserter TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX from_key_bloom from_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX to_key_bloom to_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_version version TYPE minmax GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, asserter, relation, to_key, from_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS item_link_ends
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `end_key` UInt64,
    `relation` LowCardinality(String),
    `direction` Enum8('out' = 1, 'in' = 2),
    `namespace` LowCardinality(String),
    `owner_uri` String,
    `asserter` String,
    `other_key` UInt64,
    `end_address` String,
    `other_address` String,
    `basis` Enum8('declared' = 1, 'stated' = 2, 'inferred' = 3, 'decided' = 4),
    `authority` Enum8('strong' = 1, 'lead' = 2),
    `authority_rule` String DEFAULT '',
    `attributes` Map(LowCardinality(String), String),
    `valid_from` DateTime64(3, 'UTC'),
    `valid_to` DateTime64(3, 'UTC'),
    `asserted_revision` UInt64,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8,
    `removed_at` DateTime64(3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX other_key_bloom other_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, end_key, relation, direction, other_key, doc_key, asserter)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS address_aliases
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `alias_key` UInt64,
    `namespace` LowCardinality(String),
    `canonical_address` String,
    `owner_uri` String,
    `alias_address` String,
    `reason` Enum8('moved' = 1, 'lookup_form' = 2, 'external_key' = 3),
    `source_name` LowCardinality(String) DEFAULT '',
    `asserted_revision` UInt64 DEFAULT 0,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, alias_key, canonical_address, doc_key)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS address_alias_owners
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `owner_uri` String,
    `alias_key` UInt64,
    `canonical_address` String,
    `alias_address` String,
    `reason` Enum8('moved' = 1, 'lookup_form' = 2, 'external_key' = 3),
    `source_name` LowCardinality(String),
    `asserted_revision` UInt64,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8,
    `removed_at` DateTime64(3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, doc_key, alias_key, canonical_address)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE TABLE IF NOT EXISTS link_audit_labels
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `extractor_id` String,
    `extractor_version` UInt32,
    `sample_id` String,
    `owner_namespace` LowCardinality(String),
    `owner_uri` String,
    `owner_revision` UInt64,
    `relation` LowCardinality(String),
    `from_address` String,
    `to_address` String,
    `span_start` UInt32,
    `span_end` UInt32,
    `label` Enum8('unlabelled' = 0, 'correct' = 1, 'incorrect' = 2),
    `labelled_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX doc_key_bloom doc_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org_id, ns_id, source_name, extractor_id, extractor_version, sample_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

