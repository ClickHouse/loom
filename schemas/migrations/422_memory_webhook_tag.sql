-- Older writers see no subscribed events on a hook that requires a tag.
ALTER TABLE loom.memory_webhooks
    ADD COLUMN IF NOT EXISTS required_tag String DEFAULT '' AFTER events,
    ADD COLUMN IF NOT EXISTS tagged_events Array(LowCardinality(String)) DEFAULT [] AFTER required_tag;
