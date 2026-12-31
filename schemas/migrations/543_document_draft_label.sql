-- loom.document_drafts gains the label its author's write computed, which the draft's
-- publish stores on the document (`drafts._body`): the person who publishes it did not
-- write it, and the row it lands over carries another label, or none at a new address.
-- `label_json` holds the label columns as JSON (`labels.label_columns`), `{}` for a write
-- that computed none (an in-process writer's), whose publish keeps the label of the row
-- it builds on, and '' for a version a build that records none wrote, whose publish is
-- refused. No sort key changes and the table has no projection: the ALTER changes
-- metadata only.
ALTER TABLE loom.document_drafts
    ADD COLUMN IF NOT EXISTS `label_json` String DEFAULT '';
