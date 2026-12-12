-- Four tables no code reads or writes. loom.task_claims, loom.oauth_claims and
-- loom.grant_claims are claim tables nothing writes: task claims are held in
-- loom.task_leases, and grant and account claims are keys of loom._migration_lock.
-- loom._migration_lease is a lease table no module names; the migrator's lock is
-- loom._migration_lock. A server without a Keeper never created the two KeeperMap
-- tables, so each drop checks that its table exists.
DROP TABLE IF EXISTS loom.task_claims;

DROP TABLE IF EXISTS loom.oauth_claims;

DROP TABLE IF EXISTS loom.grant_claims;

DROP TABLE IF EXISTS loom._migration_lease;
