-- The capture inbox (server/memory/store/capture_inbox.py): under the ClickHouse authority
-- an observe.record answers once its loom.memory row is an entry here, a Keeper write, and
-- the row lands in loom.memory after the answer through the checked insert. An entry holds
-- the row (`row`, JSON with its timestamps tagged), the row's identity tuple, when it was
-- accepted, and whether the protection rule judges the call that wrote it. The key is the
-- row's memory id and version, so a hook fired again writes an entry of its own. An entry
-- is deleted once its row lands or its landing is refused for good. At most 20,000 entries:
-- an insert past that fails, and the request writes its row to loom.memory itself. Postgres
-- mode never writes the table: there a capture answers at its Postgres commit. Old builds
-- never read or write it.
CREATE TABLE IF NOT EXISTS loom.capture_inbox
(
    `entry` String,
    `org` String,
    `namespace` String,
    `agent` String,
    `user_id` String,
    `session_id` String,
    `accepted_at` DateTime64(3),
    `judged` Bool,
    `row` String
)
ENGINE = KeeperMap('/loom/capture_inbox', 20000)
PRIMARY KEY entry;
