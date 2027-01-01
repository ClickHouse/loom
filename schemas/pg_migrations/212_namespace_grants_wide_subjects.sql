-- loom:online-index loom.namespace_grants_wide_subjects ON loom.namespace_grants (org) WHERE octet_length(subject) > length(subject)
CREATE INDEX CONCURRENTLY namespace_grants_wide_subjects ON loom.namespace_grants
USING btree (org COLLATE "C")
WHERE octet_length(subject) > length(subject);
