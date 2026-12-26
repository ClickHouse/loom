-- A namespace's default answer set on the registry's head, as on its ClickHouse mirror
-- (schemas/migrations/443_namespace_answer_defaults.sql). A write changes it only once
-- every live process runs the build that knows it (answer_defaults.ANSWER_DEFAULTS_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS assistant_default_namespaces text[] NOT NULL DEFAULT '{}';
