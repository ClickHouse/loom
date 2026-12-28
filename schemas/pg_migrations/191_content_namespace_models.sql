-- The embedding models of a content namespace's change of model
-- (docs/architecture/content-shards.md#a-change-of-model). `models`: the serving model first,
-- which searches embed with, and while the namespace changes model the one it switches to,
-- whose space is being built beside it. `retired`: the models whose space on the namespace's
-- shards is being deleted, an old serving model after a flip or a model a boot abandoned. A
-- placement names the content model (`content_directory.place`).
ALTER TABLE loom.content_namespaces
    ADD COLUMN IF NOT EXISTS models text[] NOT NULL DEFAULT '{}'
        CHECK (cardinality(models) <= 2),
    ADD COLUMN IF NOT EXISTS retired text[] NOT NULL DEFAULT '{}';
