-- The per-person reads of the namespace registry's head (`loom.namespaces`): sign-in,
-- refresh, the alias and grant-map reads and SCIM's owner checks find one person's rows on
-- an index instead of reading every row of the org. Built in the file's transaction: the
-- table is new in this release, and the upgrade's boot copies its rows in after the
-- migrations, so the file runs on an empty table.
--
-- Each index keys an email by its first 256 characters (`loom.scim_key`, and
-- `loom.scim_keys` for an array, from 104_scim_users.sql), and each read compares the
-- whole value too (`pg_registry.equals`): an index entry holds at most about 2.7 kB, and
-- ClickHouse holds an email of any length, which the copy and the writes must store all
-- the same.
--
-- An email's active accounts in every org, matched exactly: the deployment IdP's sign-in
-- names no org (`pg_sso_links.reaching`).
CREATE INDEX IF NOT EXISTS namespaces_contact_active
ON loom.namespaces (loom.scim_key(contact_email)) WHERE active;
-- An owner's active accounts in every org, which SCIM's deactivation reads (`_orgs_beyond`
-- in server/auth/scim.py): keyed as the others, in place of the index on the whole value
-- that 115_namespace_grants.sql builds. A read of one org takes the folded index below.
DROP INDEX IF EXISTS loom.namespaces_owner_active;
CREATE INDEX IF NOT EXISTS namespaces_owner_active
ON loom.namespaces (loom.scim_key(owner_email)) WHERE active;
-- A person's accounts in one org in any case, on the expressions the reads compare
-- (`pg_registry.folded`: ASCII letters folded alone, as ClickHouse's lower() does).
CREATE INDEX IF NOT EXISTS namespaces_owner_folded
ON loom.namespaces (org, loom.scim_key(lower(owner_email COLLATE "C")));
CREATE INDEX IF NOT EXISTS namespaces_contact_folded
ON loom.namespaces (org, loom.scim_key(lower(contact_email COLLATE "C")));
-- The rows that keep a spelling a release took away, which the grant map reads as a cap.
CREATE INDEX IF NOT EXISTS namespaces_released
ON loom.namespaces USING gin (loom.scim_keys(released_aliases))
WHERE released_aliases <> '{}';
