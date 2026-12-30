-- Each episode version of a document stored in a derived shadow carries the label set and
-- removals of the document version it describes, and a history reads the episodes under
-- the reader's label condition (docs/architecture/labels.md, "Reading a shadow").
-- `withheld` keeps a version from every reader while its label still names that version:
-- a version holding the text of another document version, or following one that does, so
-- a reach erasure of the label still finds it after a merge. A target's episode carries 0,
-- [] and 0. No column joins the sort key, and the table has no projection: the ALTER
-- changes metadata only. An older build's insert or rewrite of a shadow episode leaves
-- label 0, which no label set is, so no reader is served it.
ALTER TABLE loom.document_marks
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `withheld` UInt8 DEFAULT 0;
