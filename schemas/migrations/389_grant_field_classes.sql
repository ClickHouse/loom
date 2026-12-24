-- The field classes a grant lets its subject read unmasked (server/core/field_classes.py;
-- docs/architecture/sharing.md, Field classes). A row a build that does not know the
-- column writes lists none, so no class exists before every replica runs this.
ALTER TABLE loom.namespace_grants ADD COLUMN IF NOT EXISTS `field_classes` Array(String) DEFAULT [];
