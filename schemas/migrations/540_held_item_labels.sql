-- loom.knowledge_held_items gains the label of the document version each row describes:
-- `label_set_id` and `reach_removed` as the version's row stores them, and
-- `label_carried` 1 on a row that carries them. A write's screen reads a person's
-- release, purge or hold of a value only from a row its caller's label scope admits
-- (`held_items.decisions_for`), so another label's document at the same address, or one
-- that carries a removal the caller lacks, changes no write's screen. A row an older build
-- wrote, or wrote again, keeps `label_carried` 0: no decision in a derived shadow, and in
-- a target one only for a caller whose scope leaves out no row of it. No sort key changes
-- and the table has no projection: the ALTER changes metadata only.
ALTER TABLE loom.knowledge_held_items
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_carried` UInt8 DEFAULT 0;
