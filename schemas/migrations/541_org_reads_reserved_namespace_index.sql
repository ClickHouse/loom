-- The minmax skip index of the ledger_reserved_namespace_index migration on the tables
-- whose org-wide reads leave the reserved namespaces out by the same term
-- (`naming.not_reserved_sql`) and whose mirrors, code stores, derived shadows or org layer
-- hold rows: the speaker preview's discussion namespaces (documents, discussion_turns), the
-- vector index's namespace counts (chunks), a user's erasure export (memory, chunks,
-- conversations, audit_log), the erasure's count of the memories a writer left, the
-- decision owners' counts and the analytics export's namespaces (memory), the owner report
-- (memory, memory_usage_totals), the decision reads by key and by org (memory_records), and
-- the operator's audit summary and an org-wide audit.list (audit_log). The sort key cannot
-- narrow to that term, so each of those reads skips the granules that hold only reserved
-- namespaces' rows through this index, and the rows it reads do not grow with theirs. The
-- expression is the term's text, as ClickHouse matches an index to a condition by its
-- expression.
--
-- Metadata only: inserts and merges write the index into every new part. On loom.chunks it
-- is not among the text indexes `exclude_materialize_skip_indexes_on_merge` names, so a
-- merge writes it whatever `LOOM_KNOWLEDGE_TEXT_INDEX_MERGES` says. A part written before
-- this file is read whole by those statements until a merge rewrites it, and a past
-- month's parts, already merged, may never be merged again. No MATERIALIZE INDEX runs at
-- boot: `ALTER TABLE loom.<table> MATERIALIZE INDEX reserved_namespace_minmax` on each of
-- these tables builds it into every part, a mutation an operator runs at a quiet time.
ALTER TABLE loom.documents
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.discussion_turns
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.chunks
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.conversations
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.memory_usage_totals
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.memory_records
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.audit_log
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
