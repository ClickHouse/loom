-- The tables that refuse every reserved name (`naming.not_reserved_sql`) refuse the org
-- layer's `_org` too, beside a mirror's, a code store's and a derived shadow's name. An
-- answer that carries an item under `_org` goes whole to loom.read_receipts_private
-- (`is_private_answer` in server/memory/app/read_receipts.py), and no token, store or
-- request names `_org`, so neither an answer's home nor a task's collection is one.
-- ClickHouse checks a constraint on an insert only: the rows stored, merges and deletes
-- are not checked (docs/architecture/rolling-upgrades.md).
ALTER TABLE loom.read_receipts DROP CONSTRAINT IF EXISTS ordinary_namespaces_only;
ALTER TABLE loom.read_receipts
    ADD CONSTRAINT IF NOT EXISTS ordinary_namespaces_only
    CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$');
ALTER TABLE loom.answer_feedback DROP CONSTRAINT IF EXISTS ordinary_namespaces_only;
ALTER TABLE loom.answer_feedback
    ADD CONSTRAINT IF NOT EXISTS ordinary_namespaces_only
    CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$');
ALTER TABLE loom.decision_strata DROP CONSTRAINT IF EXISTS ordinary_namespaces_only;
ALTER TABLE loom.decision_strata
    ADD CONSTRAINT IF NOT EXISTS ordinary_namespaces_only
    CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$');
