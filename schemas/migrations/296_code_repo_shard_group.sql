-- The shard group of a registry entry: which group of workers pods runs it. '' is the
-- default group, which every row written before this file belongs to, so a deployment that
-- names no group indexes as before. Additive: a running pod of the previous build reads the
-- table by column name, writes a new row without the column and copies an existing row
-- whole, so it keeps working and keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `shard_group` LowCardinality(String) DEFAULT '';
