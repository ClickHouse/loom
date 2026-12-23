-- Whether a read may group by a person-typed facet in the namespace, on the registry's
-- head as on its ClickHouse mirror (schemas/migrations/388_namespace_facet_person_grouping.sql).
-- A write changes it only once every live process runs the build that knows it
-- (facet_grouping.FACET_GROUPING_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS facet_person_grouping text NOT NULL DEFAULT 'allow';
