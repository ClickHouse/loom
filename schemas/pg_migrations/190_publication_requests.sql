-- The Postgres half of schemas/migrations/493_publication_requests.sql under the Postgres
-- memory authority: one row per publication request, updated in place as its state moves.
-- The GIN index serves the reads by holder, the memory_id index the reads by row, the
-- requester index a person's declined requests and a user erasure's, and the partial index
-- the org's open requests, as closed ones stay. Text columns sort as ClickHouse compares
-- bytes (COLLATE "C"); `label_set_id` holds the unsigned ClickHouse id as the bigint of the
-- same 64 bits. No memory content.
CREATE TABLE IF NOT EXISTS loom.publication_requests (
    org text COLLATE "C" NOT NULL,
    request_id text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    memory_id uuid NOT NULL,
    label_set_id bigint NOT NULL,
    content_sha256 text NOT NULL,
    target text COLLATE "C" NOT NULL,
    requester text COLLATE "C" NOT NULL,
    holders text[] NOT NULL DEFAULT '{}',
    state text NOT NULL
        CHECK (state IN ('open', 'declined', 'published', 'withdrawn', 'gone')),
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    PRIMARY KEY (org, request_id)
);
CREATE INDEX IF NOT EXISTS publication_requests_by_holder
    ON loom.publication_requests USING gin (holders);
CREATE INDEX IF NOT EXISTS publication_requests_by_row
    ON loom.publication_requests (org, memory_id);
CREATE INDEX IF NOT EXISTS publication_requests_by_requester
    ON loom.publication_requests (org, requester);
CREATE INDEX IF NOT EXISTS publication_requests_open
    ON loom.publication_requests (org) WHERE state = 'open';
