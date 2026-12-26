-- The version of the head a privacy removal read at the record's address
-- (server/knowledge/app/document_removals.py, privacy_remove): set on a record the removal
-- writes `removed` with a head, 0 on every other record and on one a build without the
-- column writes. After a restore, `loom reconcile` compares a document head with it
-- (server/knowledge/store/pg_documents.py, purged_heads). A number, never a title, text
-- or id.
ALTER TABLE loom.document_removals
    ADD COLUMN IF NOT EXISTS `removed_version` UInt64 DEFAULT 0;
