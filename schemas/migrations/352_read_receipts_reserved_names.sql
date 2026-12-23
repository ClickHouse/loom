-- loom.read_receipts refuses every reserved name (`naming.not_reserved_sql`): a mirror's,
-- a code store's and a derived shadow's (`<namespace>~derived`). An answer that carries
-- an item under one goes whole to loom.read_receipts_private (`is_private_answer` in
-- server/memory/app/read_receipts.py), on this build and the one before it. ClickHouse
-- checks a constraint on an insert only: the rows stored, merges and deletes are not
-- checked (docs/architecture/rolling-upgrades.md, rule 676).
ALTER TABLE loom.read_receipts DROP CONSTRAINT IF EXISTS ordinary_namespaces_only;
ALTER TABLE loom.read_receipts
    ADD CONSTRAINT IF NOT EXISTS ordinary_namespaces_only
    CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived)$');
