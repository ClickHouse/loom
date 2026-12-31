-- Each org's embedding route under the Postgres authority (server/core/embedding_routes.py):
-- the columns of the ClickHouse table of the same name, one row per (org, role), replaced
-- under the org's lock. The ClickHouse `version` column has no counterpart.
-- No content: the endpoint, its sealed key, the verified spaces and the admission.
CREATE TABLE IF NOT EXISTS loom.org_embedding_endpoints (
    org text COLLATE "C" NOT NULL,
    role text COLLATE "C" NOT NULL,
    base_url text NOT NULL,
    key_enc text NOT NULL,
    fallback boolean NOT NULL,
    concurrency integer NOT NULL,
    spaces text NOT NULL,
    generation bigint NOT NULL,
    last_error text NOT NULL,
    admitted_host text NOT NULL,
    admitted_private boolean NOT NULL,
    admitted_ranges text[] NOT NULL,
    held boolean NOT NULL,
    platform_by text NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (org, role)
);
