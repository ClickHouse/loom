-- Whether a read may group by a person-typed facet in the namespace
-- (docs/features/namespaces-and-sharing.md, Person grouping): 'allow', the value of a row
-- that never set it, or 'deny', which refuses a facet count or a facets group-by over a
-- person field. Any other value reads as deny. An older build's namespace.register writes
-- the registry row without the column, which resets it, so a change is written only once
-- every live replica runs this migration (facet_grouping.FACET_GROUPING_MIGRATION).
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `facet_person_grouping` LowCardinality(String) DEFAULT 'allow';
