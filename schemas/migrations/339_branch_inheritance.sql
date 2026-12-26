-- Whether a repository branch takes its trunk's readers (docs/architecture/branch-inheritance.md):
-- 0 no, 1 yes, 2 undecided. A row written before this file, or by a build that does not know
-- the column, reads 2, which readers treat as no; the code-repos refresher decides it once
-- (server/code/app/index/inheritance_decide.py). Every older writer of an existing row copies
-- it whole, so a decided value survives it. Readers apply the column only once every live
-- process runs this version (INHERITANCE_MIGRATION in server/code/domain/inheritance.py).
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS `inherits_trunk_access` UInt8 DEFAULT 2;
