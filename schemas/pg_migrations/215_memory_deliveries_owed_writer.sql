-- loom:online-index loom.memory_deliveries_owed_writer ON loom.memory_deliveries (org, namespace, actor, seq) WHERE NOT settled AND isfinite(lease_until)
CREATE INDEX CONCURRENTLY memory_deliveries_owed_writer ON loom.memory_deliveries
USING btree (org COLLATE "C", namespace COLLATE "C", actor COLLATE "C", seq)
WHERE NOT settled AND isfinite(lease_until);
