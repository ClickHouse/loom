-- loom:online-index loom.memory_deliveries_unsettled ON loom.memory_deliveries (org, namespace, seq) WHERE NOT settled
CREATE INDEX CONCURRENTLY memory_deliveries_unsettled ON loom.memory_deliveries
USING btree (org COLLATE "C", namespace COLLATE "C", seq)
WHERE NOT settled;
