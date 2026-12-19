-- The per-person reads of the namespace registry's head (`loom.namespaces`): sign-in,
-- refresh, the alias and grant-map reads and SCIM's owner checks find one person's rows on
-- an index instead of reading every row of the org. Built in the file's transaction: the
-- table is new in this release, and the upgrade's boot copies its rows in after the
-- migrations, so the file runs on an empty table.
--
-- An email's active accounts in every org, matched exactly: the deployment IdP's sign-in
-- names no org (`pg_sso_links.reaching`).
CREATE INDEX IF NOT EXISTS namespaces_contact_active ON loom.namespaces (contact_email)
WHERE active;
-- A person's accounts in one org in any case, on the expressions the reads compare
-- (`pg_registry.folded`: ASCII letters folded alone, as ClickHouse's lower() does).
CREATE INDEX IF NOT EXISTS namespaces_owner_folded
ON loom.namespaces (org, lower(owner_email COLLATE "C"));
CREATE INDEX IF NOT EXISTS namespaces_contact_folded
ON loom.namespaces (org, lower(contact_email COLLATE "C"));
-- The rows that keep a spelling a release took away, which the grant map reads as a cap.
CREATE INDEX IF NOT EXISTS namespaces_released ON loom.namespaces USING gin (released_aliases)
WHERE released_aliases <> '{}';
