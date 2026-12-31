-- The commit and line a review comment was made on, and the definition holding that line
-- in that commit's file: its qualified name, and its symbol id where other definitions in
-- the file share the name under another signature. A row without them names its file
-- alone. A build that does not write them leaves the defaults.
ALTER TABLE loom.code_pr_reviews
    ADD COLUMN IF NOT EXISTS original_commit_id String DEFAULT '' AFTER in_reply_to,
    ADD COLUMN IF NOT EXISTS original_line UInt32 DEFAULT 0 AFTER original_commit_id,
    ADD COLUMN IF NOT EXISTS symbol String DEFAULT '' AFTER original_line,
    ADD COLUMN IF NOT EXISTS symbol_id String DEFAULT '' AFTER symbol;
