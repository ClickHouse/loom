-- Each content shard's newest totals, which placement decides by
-- (docs/architecture/content-directory.md#placement-at-creation): the bytes on disk of its
-- tables' rows, the text bytes its namespaces wrote in the hour before and the search CPU
-- of the newest hour metered, as the metering worker read them in `metered_hour`; NULL
-- until the worker first meters the shard. A creation reads them here, so it reaches no
-- shard but the one it picks. Totals only: no memory or document content.
ALTER TABLE loom.content_shards
    ADD COLUMN IF NOT EXISTS metered_hour timestamptz,
    ADD COLUMN IF NOT EXISTS stored_bytes bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS written_bytes bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS search_cpu_us bigint NOT NULL DEFAULT 0;
