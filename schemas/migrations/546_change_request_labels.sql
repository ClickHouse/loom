-- loom.memory_change_requests gains the label of what each asker read: the label columns of
-- the row the asker's own revision of the memory would store (`write.revision_label`), as
-- loom.memory declares them, and `label_recorded`, 1 on every ask a build that records the
-- label writes. A reader is shown an asked change only when its label scope admits every
-- ask's label, and an accept joins the label of the ask whose text it writes with the
-- accepting person's (docs/architecture/labels.md#revisions). An ask with `label_recorded`
-- 0 was filed by a build that records none, so its accept is refused. A labelled ask is
-- written only once every live build runs this migration (`LABEL_MIGRATION` in
-- server/memory/domain/change_requests.py): an older build lists every ask to the
-- memory's readers and accepts it under the person's label alone. A label names
-- namespaces, removal entries and person entries, no memory content: a user erasure takes
-- the asks whose label holds the user's person entry, and an erasure of a label namespace
-- the asks its reach finds. No column joins the sort key, and the table has no
-- projection: the ALTER changes metadata only.
ALTER TABLE loom.memory_change_requests
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `label_recorded` UInt8 DEFAULT 0;
