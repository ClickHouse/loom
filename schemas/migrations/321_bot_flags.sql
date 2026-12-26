-- The flags and attributes of a bot (server/auth/bot_flags.py). Every default reads as
-- "no flag", so a row a build that does not know the columns writes leaves the bot
-- unflagged, which is its state before flags existed. The narrowing flags are copied into
-- the bot's tokens when they are minted; the other columns are read from the row.
ALTER TABLE loom.machine_identities
    ADD COLUMN IF NOT EXISTS `read_only` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `grants_only` UInt8 DEFAULT 0,
    -- '' reads as viewer; the only other value is 'writer'
    ADD COLUMN IF NOT EXISTS `grants_only_max_role` LowCardinality(String) DEFAULT '',
    -- '' reads as attribution; the only other value is 'strict'
    ADD COLUMN IF NOT EXISTS `acting_for` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `require_audience` UInt8 DEFAULT 0,
    -- '' or 'consented'
    ADD COLUMN IF NOT EXISTS `delegation` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `public_client` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `client_id_url` String DEFAULT '',
    -- where a consent code may be sent
    ADD COLUMN IF NOT EXISTS `redirect_uris` Array(String) DEFAULT [],
    -- identity labels a namespace admin may map to a source's principals
    ADD COLUMN IF NOT EXISTS `reads_as` Array(String) DEFAULT [],
    -- the groups whose membership the bot may check
    ADD COLUMN IF NOT EXISTS `audience_groups` Array(String) DEFAULT [];
