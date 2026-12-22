-- Whether a repository branch takes its trunk's readers under the Postgres authority, as
-- schemas/migrations/339_branch_inheritance.sql adds it in ClickHouse: 0 no, 1 yes, 2
-- undecided, which readers treat as no until the code-repos refresher decides it. An older
-- build's write of an existing row names only the columns it knows, so it keeps this one.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS inherits_trunk_access smallint NOT NULL DEFAULT 2
        CHECK (inherits_trunk_access IN (0, 1, 2));
