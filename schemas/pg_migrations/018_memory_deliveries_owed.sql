-- loom:online-index loom.memory_deliveries_owed ON loom.memory_deliveries (org, namespace) WHERE ((NOT settled) AND (lease_until <> 'infinity'::timestamp with time zone))
CREATE INDEX CONCURRENTLY memory_deliveries_owed ON loom.memory_deliveries
USING btree (org COLLATE "C", namespace COLLATE "C")
WHERE ((NOT settled) AND (lease_until <> 'infinity'::timestamp with time zone));
