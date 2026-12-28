-- loom.knowledge_source_cards gains a source's contract as its namespace admin set it
-- (docs/architecture/source-contract.md, The admin's choice): the rung chosen per data set
-- (`mode_choices`, a JSON object of data set -> rung), the lag bounds tightened per clock
-- (`lag_bounds`, a JSON object of clock -> seconds) and the terms tightened below the
-- spec's (`terms_override`, a JSON object, '' for none). Admin settings and the admin's
-- note on the terms, no memory content; all are deleted with the card table's namespace.
-- The table is rmt_carry-registered, so an older build's card write keeps the columns.
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `mode_choices` String DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS `lag_bounds` String DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS `terms_override` String DEFAULT '';
