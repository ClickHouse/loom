-- The class of a logged search's query (docs/features/provenance.md): `asserted` for the
-- query its caller sent, else the class of the records a query Loom composed holds text
-- of (`memory.ask`'s entity follow, a mined decision's restatement check), copied when any
-- of them is. memory.search_trace_log reads a row that holds '' as copied and fences its
-- query over MCP: every row logged before this file, and one an older build logs.
ALTER TABLE loom.search_trace_log
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
