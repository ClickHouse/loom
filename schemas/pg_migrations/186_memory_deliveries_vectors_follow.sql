-- Whether the commit owed the revision's search document with no vectors staged and left
-- its delivery to the lanes: its writer inserts that document after the answer
-- (`set_after_answer`). The admission's watermark, the search barriers and backlog and a
-- search's overlay read it to pass such a delivery without reading the journal, whose every
-- partition a statement on it plans and locks. An older build's commit leaves it false.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS vectors_follow boolean NOT NULL DEFAULT false;
