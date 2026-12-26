-- A namespace's default answer set: the namespaces an assistant answer on it reads, besides
-- the namespace itself, when the request names none; [] reads the namespace alone. Under
-- the ClickHouse authority an older build's namespace.register writes the registry row
-- without the column, which resets it, so the set is changed only once every live replica
-- runs this migration (answer_defaults.ANSWER_DEFAULTS_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `assistant_default_namespaces` Array(String) DEFAULT [];
