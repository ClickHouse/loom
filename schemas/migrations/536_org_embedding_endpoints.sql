-- An org's embedding route (server/llm/embedding_route.py, `org.set_embedding_endpoint`,
-- docs/architecture/embedding-routes.md): the org's own OpenAI-compatible endpoint that
-- serves the deployment's embedding model for the namespaces of the org's standard scope.
--
-- One row per (org, role) per change, the newest version winning. base_url is the org
-- admin's endpoint, '' once cleared; key_enc its key, sealed (secrets_at_rest purpose
-- `org_embedding_endpoints.key`), '' for none. spaces lists the embedding spaces the
-- endpoint passed verification for, as JSON: each space's fingerprint, model label, width
-- and time. generation names the route's cache entries and moves only when a save changes
-- the URL, the key (a stored key that no longer opens counts) or the verified spaces, or a
-- platform admin clears the route. A failed verification writes nothing. last_error is
-- Loom's own wording of the last failed call since the last save, cleared once the route
-- answers again, never the endpoint's text. The admitted_* columns and held
-- are a platform admin's: the host the org's route may reach, whether it is private and
-- the address ranges approved for it, and a hold that stops the route.
-- No memory content: no vector and no text an endpoint sent is kept here.
CREATE TABLE IF NOT EXISTS loom.org_embedding_endpoints
(
    `org` String,
    `role` LowCardinality(String),
    `base_url` String,
    `key_enc` String,
    `fallback` UInt8,
    `concurrency` UInt16,
    `spaces` String,
    `generation` UInt64,
    `last_error` String,
    `admitted_host` String,
    `admitted_private` UInt8,
    `admitted_ranges` Array(String),
    `held` UInt8,
    `platform_by` String,
    `updated_by` String,
    `updated_at` DateTime64(3, 'UTC'),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, role)
SETTINGS non_replicated_deduplication_window = 1000;
