-- Deployment-wide leases in Postgres mode (server/core/leases.py, `RowLease`): one row a
-- held name, with the token its take drew from loom.lease_tokens, so no two takes share a
-- token and a later holder's is larger. A take inserts the row, or replaces one past
-- renewed_at + ttl_s, in one statement on this database's clock; a renewal keeps the token;
-- a release deletes the row only while it holds the releaser's holder and token. The
-- keeper_sweep worker deletes rows an hour past their expiry, and `loom reconcile
-- --restored postgres` empties the table and moves the sequence above every token drawn
-- before the restore. No memory content.
CREATE SEQUENCE IF NOT EXISTS loom.lease_tokens AS bigint;

CREATE TABLE IF NOT EXISTS loom.leases (
    name text COLLATE "C" PRIMARY KEY,
    holder text NOT NULL,
    token bigint NOT NULL,
    acquired_at timestamptz NOT NULL,
    renewed_at timestamptz NOT NULL,
    ttl_s real NOT NULL
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 5000);
