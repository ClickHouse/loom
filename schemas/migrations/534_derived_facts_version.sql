-- loom.derived_facts gains `memory_id` and `version`: the id and the version of the memory
-- row a fact's operand was written from, which memory.bulk_set stamps on each fact it
-- writes (`write_derived_facts` in server/memory/app/triple_projections.py). memory.redact
-- deletes by the pair the facts of the versions it scrubs (`derived_fact_scrub` in
-- server/memory/store/redaction.py). The zero id and version 0: the writer named no row,
-- as a build one release behind writes it; a redaction of any version of the fact's key
-- deletes such a fact too.
ALTER TABLE loom.derived_facts
    ADD COLUMN IF NOT EXISTS `memory_id` UUID DEFAULT '00000000-0000-0000-0000-000000000000',
    ADD COLUMN IF NOT EXISTS `version` UInt64 DEFAULT 0;
