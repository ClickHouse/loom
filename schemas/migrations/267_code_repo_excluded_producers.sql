-- The compiler tiers a loom.code_repos row never runs although its tree calls for them
-- (`scip_excluded_producers` of the entry), so a branch added from an index that excludes
-- a tier excludes it too. [] for every row written before this file and for an add that
-- names none. Additive: a running pod of the previous build reads the table by column
-- name, writes a new row without the column and copies an existing row whole, so it keeps
-- working and keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `scip_excluded_producers` Array(String) DEFAULT [];
