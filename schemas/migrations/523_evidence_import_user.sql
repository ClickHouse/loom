-- A restore bound to one user stores that user's id on both the chunk and its links.
-- The empty default keeps all other writers, existing rows and their tombstones in
-- the same replacement group. Apply these columns before rebuilding the two tables.
ALTER TABLE loom.memory_chunks ADD COLUMN IF NOT EXISTS `import_user_id` String DEFAULT '';
ALTER TABLE loom.memory_chunk_sources ADD COLUMN IF NOT EXISTS `import_user_id` String DEFAULT '';
