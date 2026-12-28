-- loom:online-index loom.tenancy_not_held ON loom.tenancy (org) WHERE state <> 'held'
CREATE INDEX CONCURRENTLY tenancy_not_held ON loom.tenancy
USING btree (org COLLATE "C")
WHERE state <> 'held';
