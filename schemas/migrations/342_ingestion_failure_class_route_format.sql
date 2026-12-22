-- The failure class of a failed knowledge ingestion job: item (its own failure) or
-- dependency (an embedder, extractor or store that did not answer while it was charged;
-- docs/architecture/failure-and-recovery.md). '' on a job that did not fail and on rows
-- written before it, read as item.
-- The format a job's extractor route is read by, stored when it is queued, so the queue
-- read leaves out the jobs routed to a held extractor service. '' for a job with no route
-- and on rows an earlier build wrote, which the queue read does not leave out.
ALTER TABLE loom.knowledge_ingestions
    ADD COLUMN IF NOT EXISTS failure_class LowCardinality(String) DEFAULT '' AFTER error_message,
    ADD COLUMN IF NOT EXISTS route_format LowCardinality(String) DEFAULT '' AFTER format;
