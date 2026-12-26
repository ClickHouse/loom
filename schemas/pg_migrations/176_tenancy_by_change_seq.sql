-- loom:online-index loom.tenancy_by_change_seq ON loom.tenancy (change_seq)
CREATE INDEX CONCURRENTLY tenancy_by_change_seq ON loom.tenancy
USING btree (change_seq);
