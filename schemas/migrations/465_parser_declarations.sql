-- A full parser pass can keep unchanged symbol rows at earlier revisions.
ALTER TABLE loom.code_files ADD COLUMN IF NOT EXISTS declaration_digest String DEFAULT '' AFTER blob_sha;
