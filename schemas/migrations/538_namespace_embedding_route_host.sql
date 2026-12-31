-- The host of its org's embedding route a namespace's own admin consented to
-- (docs/architecture/embedding-routes.md#opting-in): a route carries the text of a
-- collection, a restricted namespace, a repository or a namespace with a default label only
-- while its host is this one; '' for none. An older build's namespace.register writes the
-- registry row without the column, which resets it, so it is written only once every live
-- replica runs this migration (governance_fields.EMBEDDING_ROUTE_HOST_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `embedding_route_host` String DEFAULT '';
