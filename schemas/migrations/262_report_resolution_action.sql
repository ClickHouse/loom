-- A removal request's outcome and what it asks to remove (docs/architecture/knowledge-reports.md).
-- `resolution_action`: the JSON {"kind", "ref", "reason"} an admin resolved or declined a
-- `remove` report with, plus the server-set "address" of the item the action took out.
-- `remove_what`: `item` or `my_words`, on `remove` reports only. Written only once every live
-- replica runs this file (REMOVAL_REQUEST_MIGRATION): an older build writes a report's next
-- version without them.
ALTER TABLE loom.knowledge_reports ADD COLUMN IF NOT EXISTS resolution_action String DEFAULT '';
ALTER TABLE loom.knowledge_reports ADD COLUMN IF NOT EXISTS remove_what LowCardinality(String) DEFAULT '';
