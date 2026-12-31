-- loom.document_drafts gains the label its author's write computed, which the draft's
-- publish stores on the document (`drafts._body`): the person who publishes it did not
-- write it, and the row it lands over carries another label, or none at a new address.
-- The label is stored in the head columns of loom.documents, with their names and types
-- (`label_scope.HEAD_COLUMNS`). `label_recorded` says what they hold: 'computed', the
-- label the write computed; 'carried', none, for a write that computes no label
-- (`knowledge.add`, an in-process writer), whose publish keeps the label of the row it
-- builds on; '' for a version a build that records no label wrote, or wrote again, whose
-- publish is refused.
-- No sort key changes and the table has no projection: the ALTER changes metadata only.
ALTER TABLE loom.document_drafts
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `label_recorded` LowCardinality(String) DEFAULT '';
