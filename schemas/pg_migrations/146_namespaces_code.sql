-- loom:online-index loom.namespaces_code ON loom.namespaces (org) WHERE kind = 'code'
CREATE INDEX CONCURRENTLY namespaces_code ON loom.namespaces
USING btree (org COLLATE "C")
WHERE kind = 'code';
