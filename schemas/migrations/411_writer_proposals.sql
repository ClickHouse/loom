-- With '' a member may publish a shared memory. With 'required' a writer submits it for
-- an admin to decide. Older builds store '' on the next namespace write, so turning the
-- rule on waits for every replica to enforce it. Existing namespaces keep their rules.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `writer_proposals` LowCardinality(String) DEFAULT '';
