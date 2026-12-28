-- loom.citation_credits refuses every reserved name (`naming.not_reserved_sql`), as the
-- other tables that carry this check do: a derived shadow's (`<namespace>~derived`) and
-- the org layer's `_org`, beside a mirror's and a code store's. The table's one writer
-- drops an item under a reserved name before it queues the credit (`record` in
-- server/knowledge/app/citation_credits.py), in every build that writes the table, so no
-- insert meets the check. ClickHouse checks a constraint on an insert only: the rows
-- stored, merges and deletes are not checked (docs/architecture/rolling-upgrades.md).
ALTER TABLE loom.citation_credits DROP CONSTRAINT IF EXISTS ordinary_namespaces_only;
ALTER TABLE loom.citation_credits
    ADD CONSTRAINT IF NOT EXISTS ordinary_namespaces_only
    CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$');
