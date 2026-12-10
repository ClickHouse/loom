-- loom.oauth_signin_state holds up to 2,000,000 keys.
--
-- Each session holds one key for 30 days after its last refresh or its end, so
-- the key limit is the number of sessions a deployment without cells, or a
-- cell, serves in 30 days. A session's key takes about 300 bytes of Keeper
-- memory, about 600 MB at the limit, and the limit stays the backstop against
-- a flood of sign-in starts.
--
-- A KeeperMap's key limit is an engine argument, so the table is replaced. The
-- new table names the same Keeper path and keeps every key: dropping the old
-- table frees no key while another table names the path.
CREATE OR REPLACE TABLE loom.oauth_signin_state
(
    `claim_key` String,
    `value` String,
    `expires_at` UInt32
)
ENGINE = KeeperMap('/loom/oauth_signin_state', 2000000)
PRIMARY KEY claim_key;
