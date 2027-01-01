-- loom:online-index loom.memory_unconfirmed_writer ON loom.memory_unconfirmed (org, namespace, actor, id) WHERE seq IS NOT NULL
CREATE INDEX CONCURRENTLY memory_unconfirmed_writer ON loom.memory_unconfirmed
USING btree (org COLLATE "C", namespace COLLATE "C", actor COLLATE "C", id)
WHERE seq IS NOT NULL;
