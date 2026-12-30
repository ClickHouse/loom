-- Each episode version of a document stored in a derived shadow carries the label set and
-- removals of the document head it was written under, and a history reads the episodes
-- under the reader's label condition (docs/architecture/labels.md, "Reading a shadow"). A
-- target's episode carries neither: 0 and []. Neither column joins the sort key, and the
-- table has no projection: the ALTER changes metadata only. An older build's insert or
-- rewrite of a shadow episode leaves 0, which no label set is, so no reader is served it.
ALTER TABLE loom.document_marks
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
