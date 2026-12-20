-- A person's tokens in one org in any case, on the expressions the reads compare, in place
-- of the index on `lower(created_by)`, whose fold follows the database's locale. A read
-- folds a creator as its ClickHouse-only statement does: ASCII letters alone, as lower()
-- does (`pg_registry.folded`), or, for lowerUTF8, the folded match or a creator longer in
-- bytes than in characters, which the caller lowers (`pg_registry.folded_or_wide`; the
-- partial index is that second leg). Built in the file's transaction: the table is new in
-- this release, and the upgrade's boot copies its rows in after the migrations.
DROP INDEX IF EXISTS loom.service_accounts_creator;
CREATE INDEX IF NOT EXISTS service_accounts_creator_folded
    ON loom.service_accounts (org, lower(created_by COLLATE "C"));
CREATE INDEX IF NOT EXISTS service_accounts_creator_wide
    ON loom.service_accounts (org) WHERE octet_length(created_by) > length(created_by);
