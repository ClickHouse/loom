-- The request row's `detail` as its saga registered it: a namespace erasure's reach plan
-- over the rows other namespaces hold labelled with an erased name, which its
-- `label_reached.erase` step erases by. A replay after a ClickHouse restore, and the saga
-- the recovery worker resumes after one, read it here. '': none. A constant default: no
-- rewrite.
ALTER TABLE loom.erasure_ledger ADD COLUMN IF NOT EXISTS detail text NOT NULL DEFAULT '';
