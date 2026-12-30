-- A minmax skip index on whether a ledger row's namespace has a reserved name: a mirror's,
-- a code store's, a derived shadow's or the org layer's (`naming.reserved_name_sql`). An
-- org-wide scope leaves those namespaces out with the same term (`naming.not_reserved_sql`),
-- which the sort key's analysis cannot use, so an org admin's ledger read skips their
-- granules through this index and its counted rows do not grow with theirs. The expression
-- is the term's text, as ClickHouse matches an index to a condition by its expression.
--
-- Metadata only: inserts and merges write the index into every new part. A part written
-- before this file is read whole by those statements until a merge rewrites it, and a past
-- month's parts, already merged, may never be merged again. No MATERIALIZE INDEX runs at
-- boot: `ALTER TABLE loom.<table> MATERIALIZE INDEX reserved_namespace_minmax` on each of
-- the four tables builds it into every part, a mutation an operator runs at a quiet time.
ALTER TABLE loom.agent_events
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.agent_events_private
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.agent_cost_rollup_daily
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
ALTER TABLE loom.agent_turn_usage
    ADD INDEX IF NOT EXISTS reserved_namespace_minmax
        match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$') TYPE minmax GRANULARITY 1;
