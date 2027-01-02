-- A persistent row id on loom.memory_exposures so a person erasure's actor rewrite can
-- insert `<erased>` copies and delete only the exact rows it copied, even when two calls
-- share a timestamp, token_id and request_id.
--
-- A row written by build N carries a random UUID (`exposure_ledger.build_row`); a row
-- stored before this file, or written by build N-1, takes a deterministic hash default
-- so reads of parts written before the column existed always return the same id (a
-- random default would re-evaluate on each read).
ALTER TABLE loom.memory_exposures
    ADD COLUMN IF NOT EXISTS `exposure_id` UUID DEFAULT reinterpretAsUUID(sipHash128(org,
        namespace, actor, token_id, agent, user_id, session_id, run_id, operation,
        request_id, read_scope, query_digest, toUnixTimestamp(ts), top_k,
        returned_count, below_floor_count));
