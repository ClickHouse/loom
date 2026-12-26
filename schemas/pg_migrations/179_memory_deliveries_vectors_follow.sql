-- Whether the commit owed the revision's search document with no vectors staged: its writer
-- inserts that document after the answer (`set_after_answer`). A peer check and a search's
-- overlay read it to pass such a delivery without reading the journal, whose every
-- partition a statement on it plans and locks. An older build's commit leaves it false.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS vectors_follow boolean NOT NULL DEFAULT false;
