-- A chat source's bot thread rule keeps the bot-only threads of each channel whose current
-- name starts with one of `bot_threads_keep_channel_prefixes` (casefolded; `BotThreads` in
-- server/knowledge/domain/source_controls.py), beside the channels named by id in
-- `bot_threads_keep_channels`. Empty by default. knowledge.source.update writes a prefix,
-- and a sync turn keeps a channel by its name, only once every live process runs this
-- version (`BOT_THREAD_PREFIXES_MIGRATION`): an older build's controls write leaves the
-- column to its default, and its turns leave those channels' bot-only threads out.
-- Channel name prefixes an admin set, no content: the erasure steps are unchanged.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `bot_threads_keep_channel_prefixes` Array(String) DEFAULT [];
