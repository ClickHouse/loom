-- The consent a public client's refresh token was issued under, on a row of record type
-- `public_delegation_refresh` (server/auth/oauth_store.py); '' on every other row. A
-- refresh mints only while that consent is live, so a consent revoked and approved again
-- needs a new sign-in on the device.
ALTER TABLE loom.oauth_state ADD COLUMN IF NOT EXISTS `consent_id` String DEFAULT '';
