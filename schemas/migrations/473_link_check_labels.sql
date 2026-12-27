-- Target checks carry the removals of the link row each was derived from and those of the
-- rows that hold its target, and are read through the label scope
-- (docs/architecture/labels.md, "Derived rows"; docs/architecture/links.md#target-checks).
-- `label_set_id` and `reach_removed` are the link row's, as every derived table that holds
-- text of its own declares them; `holder_removed` holds the removals of the rows that hold
-- the target, which decide per reader whether the link resolves. No column joins the sort
-- key, and the table has no projection: the ALTER changes metadata only. The check worker
-- writes them only once every live build runs this migration
-- (`link_checks.LINK_CHECK_LABELS_MIGRATION`): an older build's rewrite of a row drops them.
ALTER TABLE loom.link_target_checks
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `holder_removed` Array(String) DEFAULT [];
