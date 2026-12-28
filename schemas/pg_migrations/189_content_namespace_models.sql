-- The embedding models a content namespace's shards hold vectors of
-- (docs/architecture/content-shards.md#a-change-of-model): the serving model first, which
-- searches embed with, and while the namespace changes model a second one, the space being
-- built beside it or, once the namespace switched, the old space being deleted. A
-- placement names the content model (`content_directory.place`).
ALTER TABLE loom.content_namespaces
    ADD COLUMN IF NOT EXISTS models text[] NOT NULL DEFAULT '{}'
        CHECK (cardinality(models) <= 2);
