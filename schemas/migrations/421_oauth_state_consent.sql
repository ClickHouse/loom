-- The consent a public client's refresh token was issued under, on a row of record type
-- `public_delegation_refresh` (server/auth/oauth_store.py); '' on every other row. A
-- refresh mints only while that consent is live, so a consent revoked and approved again
-- needs a new sign-in on the device. A public client gets a refresh token only once every
-- live process runs this file (`PUBLIC_REFRESH_MIGRATION` in server/auth/oauth.py): an
-- older one finds no such token, so its logout and its replay check would end nothing.
ALTER TABLE loom.oauth_state ADD COLUMN IF NOT EXISTS `consent_id` String DEFAULT '';
