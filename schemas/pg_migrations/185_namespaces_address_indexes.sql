-- What the grant map's holder check compares (`grant_cache._pg_read_sql`): each address
-- with ASCII letters and the Kelvin sign (U+212A) folded, as `str.lower()` lowers an
-- address into ASCII. Keyed as 122_namespaces_person_indexes.sql keys its indexes, and
-- built in the file's transaction for the same reason: the table is empty when it runs.
CREATE INDEX IF NOT EXISTS namespaces_owner_address ON loom.namespaces
    (org, loom.email_key(lower(replace(owner_email, U&'\212A', 'k') COLLATE "C")));
CREATE INDEX IF NOT EXISTS namespaces_contact_address ON loom.namespaces
    (org, loom.email_key(lower(replace(contact_email, U&'\212A', 'k') COLLATE "C")));
