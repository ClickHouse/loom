-- loom.knowledge_source_cards gains what a namespace admin chose for a native source whose
-- deletion clock is past its bound (docs/architecture/source-contract.md, The deletion
-- action): `flag` shows the clock behind, `withhold` leaves the source's documents out of
-- every read until a listing brings the clock within its bound. An admin setting, no
-- memory content. The table is rmt_carry-registered, so an older build's card write keeps
-- the column.
ALTER TABLE loom.knowledge_source_cards
    ADD COLUMN IF NOT EXISTS `deletion_lag_action` LowCardinality(String) DEFAULT 'flag'
        AFTER `terms_override`;
