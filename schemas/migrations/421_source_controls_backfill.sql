-- The first-run backfill window of a source assigned to a worker subject: an item older
-- than the source's creation less this many days, with no copy stored, is never fetched
-- or stored; 0 reads nothing from before the source was added, as a Slack source's
-- backfill_days of 0 does. NULL, every existing row and a source never given a window,
-- reads every item. Per-source settings, no memory content. Written only once every
-- live process runs this migration (`SOURCE_BACKFILL_MIGRATION` in
-- server/knowledge/domain/source_controls.py), as is retention on such a source: an
-- older build applies neither.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `backfill_days` Nullable(UInt16) DEFAULT NULL;
