-- The replacing key names a line. Keep every observed invocation in its winning row.
ALTER TABLE loom.code_edges
    ADD COLUMN IF NOT EXISTS site_ranges Array(Tuple(UInt32, UInt32)) DEFAULT [] CODEC(ZSTD(3));

ALTER TABLE loom.code_call_sites_unresolved
    ADD COLUMN IF NOT EXISTS site_ranges Array(Tuple(UInt32, UInt32)) DEFAULT [] CODEC(ZSTD(3));
