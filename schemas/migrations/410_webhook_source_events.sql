-- A source's state notice in the namespace webhook outbox (docs/architecture/document-sources.md,
-- "State notices"): the source's id and the two states, never text. A memory event leaves
-- them ''.
--
-- This file's number is the notice's fleet gate (`SOURCE_NOTICE_MIGRATION`): webhook.register
-- refuses `source.state_changed` until every live process runs it, so no older build's
-- delivery worker meets a source event.
ALTER TABLE loom.memory_webhook_outbox ADD COLUMN IF NOT EXISTS `source_id` String DEFAULT '';
ALTER TABLE loom.memory_webhook_outbox ADD COLUMN IF NOT EXISTS `source_state` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_webhook_outbox ADD COLUMN IF NOT EXISTS `previous_state` LowCardinality(String) DEFAULT '';
