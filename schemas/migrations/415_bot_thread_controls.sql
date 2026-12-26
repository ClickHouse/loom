-- A chat source's rule for threads no person wrote in (`Controls.bot_threads` in
-- server/knowledge/domain/source_controls.py): with `bot_threads_exclude` set, a thread
-- whose every message a bot, app, integration or webhook wrote is not copied, unless its
-- channel is in `bot_threads_keep_channels` (channel ids) or one of its messages is by an
-- author in `bot_threads_keep_authors` (member and bot ids, as `exclude_authors` names
-- them). Off by default. knowledge.source.update writes it only once every live process
-- runs this version (`BOT_THREADS_MIGRATION`): an older build's controls write leaves the
-- columns to their defaults. Ids, no content: the erasure steps are unchanged.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `bot_threads_exclude` UInt8 DEFAULT 0;
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `bot_threads_keep_channels` Array(String) DEFAULT [];
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `bot_threads_keep_authors` Array(String) DEFAULT [];
