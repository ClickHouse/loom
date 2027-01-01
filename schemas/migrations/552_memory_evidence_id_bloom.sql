-- A bloom filter skip index on loom.memory_evidence's `evidence_id`, for the reads that
-- find turns by their ids alone in a namespace, which no sort key orders: the retirement
-- of a memory's links to the turns stored beside it in a derived shadow
-- (server/memory/store/apart_turns.py, retire_links) names the turns its links point to,
-- and a link carries neither the user nor the session its turn is stored under. Without
-- the index each such read takes every turn of the namespace.
--
-- A false positive rate of 0.001, not the 0.01 other bloom indexes take: a memory's links
-- can name a capture's whole window of turns, and those of every capture that restated
-- it, and each id adds its own false positives, so at 0.01 a read of 40 ids still takes
-- about a third of the namespace's granules.
--
-- Metadata only, with no MATERIALIZE INDEX, which would be a mutation over every part:
-- inserts and merges write the index into every new part, and in a part written before
-- this file that statement reads every granule of the (org, namespace) range until a
-- merge rewrites the part.
ALTER TABLE loom.memory_evidence
    ADD INDEX IF NOT EXISTS evidence_id_bloom evidence_id TYPE bloom_filter(0.001) GRANULARITY 4;
