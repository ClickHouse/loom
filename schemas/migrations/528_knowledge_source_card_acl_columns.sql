-- loom.knowledge_source_cards gains `acl_columns`: what the table profile a worker source's
-- turn last reported does with the access columns its table holds (`use`, `ignore`, or ''
-- before any report), which knowledge.source.worker.commit sets. A profile that ignores
-- them makes the source need a person's acknowledgement before every reader of its
-- collection reads its copies (`card_needs_ack` in server/knowledge/domain/exposure.py).
-- Admin data, no memory content. The table is rmt_carry-registered, so an older build's
-- card write keeps it; an older build's decisions read it as none reported.
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `acl_columns` String DEFAULT '';
