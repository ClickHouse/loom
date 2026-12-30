-- loom.derived_facts gains `version`: the version of the memory row a fact's operand was
-- written from, which memory.bulk_set stamps on each fact it writes
-- (`write_derived_facts` in server/memory/app/triple_projections.py). memory.redact
-- deletes by it the facts of the versions it scrubs (`derived_fact_scrub` in
-- server/memory/store/redaction.py). 0: the writer named no version, as a build one
-- release behind writes it; a redaction of any version of the fact's key deletes such a
-- fact too.
ALTER TABLE loom.derived_facts
    ADD COLUMN IF NOT EXISTS `version` UInt64 DEFAULT 0;
