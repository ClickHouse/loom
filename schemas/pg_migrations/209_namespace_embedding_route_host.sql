-- The host of its org's embedding route a namespace's own admin consented to, on the
-- registry's head as on its ClickHouse mirror
-- (schemas/migrations/538_namespace_embedding_route_host.sql). A write sets it only once
-- every live process runs the build that knows it
-- (governance_fields.EMBEDDING_ROUTE_HOST_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS embedding_route_host text NOT NULL DEFAULT '';
