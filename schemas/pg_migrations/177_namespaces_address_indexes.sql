-- The grant map's check of who else holds a person's verified alias, an ASCII address
-- (`grant_cache._pg_read_sql`): an account holds its login handle, in any state, and its
-- verified email, each compared as `str.lower()` lowers it, ASCII letters folded and the
-- Kelvin sign (U+212A) read as the `k` it lowers to. No other character beyond ASCII lowers
-- into ASCII. These index that form within an org, keyed as the other person indexes are
-- (`loom.email_key`, 122_namespaces_person_indexes.sql), so the check probes the org's
-- accounts by each alias instead of reading them all. Built in the file's transaction, as
-- 122 builds the others: the table is new in this release, and the upgrade's boot copies
-- its rows in after the migrations, so the file runs on an empty table.
CREATE INDEX IF NOT EXISTS namespaces_owner_address ON loom.namespaces
    (org, loom.email_key(lower(replace(owner_email, U&'\212A', 'k') COLLATE "C")));
CREATE INDEX IF NOT EXISTS namespaces_contact_address ON loom.namespaces
    (org, loom.email_key(lower(replace(contact_email, U&'\212A', 'k') COLLATE "C")));
