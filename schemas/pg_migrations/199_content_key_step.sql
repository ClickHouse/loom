-- A content namespace's erasure key step (docs/architecture/content-shards.md#erasure):
-- set in the transaction that reads the namespace's holds, cleared in the one that deletes
-- its source keys. While it is set, a hold placement on the namespace answers
-- ERASURE_RUNNING. No memory or document content.
ALTER TABLE loom.content_namespaces
    ADD COLUMN IF NOT EXISTS key_step boolean NOT NULL DEFAULT false;
