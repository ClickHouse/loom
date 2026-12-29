-- loom.knowledge_source_cards gains two fields of a table or push source, which
-- knowledge.source.worker_assign sets: `owner_webhook`, the id of a webhook of the source's
-- namespace that takes source.erasure_notice, and `derived`, whether the source's documents
-- are produced from Loom reads, so each entry must declare what it came from. Admin data,
-- no memory content. The table is rmt_carry-registered, so an older build's card write keeps
-- both; neither is set until every live process runs this migration
-- (`OWNER_WEBHOOK_MIGRATION` in server/knowledge/domain/assigned_source.py).
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `owner_webhook` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `derived` Bool DEFAULT false;
