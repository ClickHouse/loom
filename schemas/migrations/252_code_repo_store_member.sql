-- Whether a loom.code_repos row's namespace shares its chunks with other branches of its
-- repository through a code store. 0 for every row written before this file and by a build
-- that writes no store; a build that does sets 1. A build that reads this column answers a
-- chunk read of a namespace carrying it with INDEXING, never an empty result
-- (server/code/app/store_members.py). Additive: a running pod of the previous build reads
-- the table by column name, writes a new row without the column and copies an existing row
-- whole, so it keeps working and keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `store_member` UInt8 DEFAULT 0;
