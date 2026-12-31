-- loom.derived_facts gains `content_sha256`: the content hash of the memory row a fact's
-- operand was stated beside, which memory.bulk_set stamps on each fact it writes
-- (`write_derived_facts` in server/memory/app/triple_projections.py). memory.redact
-- deletes by it the facts stated beside the text it scrubs, at the redacted version's key
-- (`derived_fact_scrub` in server/memory/store/redaction.py). The empty string: the
-- writer named no row, as a build one release behind writes it; a redaction of any
-- version of the fact's key deletes such a fact too, unless the key's live head still
-- holds the redacted text.
ALTER TABLE loom.derived_facts
    ADD COLUMN IF NOT EXISTS `content_sha256` String DEFAULT '';
