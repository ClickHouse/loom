-- loom.code_chunk_members.doc_lines: the 1-indexed rows of the chunk's `content` that hold
-- the unit's doc, as the member's own parser reports them -- one of the member's own
-- lines (like `start_line`, `kind` and `indexed_commit`), since the chunk id does not see
-- them and the store row keeps its first writer's. The reconcile re-versions a member's
-- chunk whose reported rows differ from the ones it reads back, and `code.calibrate` takes
-- exactly these rows off its probes.
--
-- The column starts empty: a member row from before this file reads as no doc rows, so
-- the first re-ingest of its file writes them (vector and content untouched). A build
-- before this file never writes it, and reads the store's rows as it always has.
ALTER TABLE loom.code_chunk_members
    ADD COLUMN IF NOT EXISTS `doc_lines` Array(UInt32) DEFAULT [];
