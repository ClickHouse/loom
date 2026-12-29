-- loom.permission_feeds: the permission feed of a mirrored source in a content namespace,
-- one row per (namespace, source) (docs/architecture/document-sources.md#permission-feeds):
-- the cursor the feed resumes from, the start of the last complete permissions listing
-- (`t0`), how far the feed is drained, and when a gap was found since. Mirrored reads of
-- such a source admit someone only while its row holds evidence. A cursor, times and ids:
-- no memory or document content.
CREATE TABLE IF NOT EXISTS loom.permission_feeds (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    source_id text COLLATE "C" NOT NULL,
    cursor text NOT NULL DEFAULT '',
    t0 timestamptz,
    drained_to timestamptz,
    gap_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, source_id)
);
