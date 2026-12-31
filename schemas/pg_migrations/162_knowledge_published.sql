-- The text of each published document version, kept for the restore horizon: a document
-- head holds no text (server/knowledge/domain/document_heads.py), so a reconcile after a
-- ClickHouse restore owes a head again from its version's copy here. A commit's own
-- publication writes the copy, as do the one-time step of the upgrade and a head moved
-- onto ClickHouse's row (pg_documents.follow_clickhouse). `row` holds the stored row's
-- text keys alone (document_heads.TEXT_KEYS), the text and description sealed under the
-- source's content key; the key columns are those its removals match on.
-- Partitioned by the hour of publication: the knowledge retention worker adds the hours
-- ahead and drops each past the horizon whole. No foreign key points here.
-- docs/architecture/storage-authority.md, "Published copies".
CREATE TABLE IF NOT EXISTS loom.knowledge_published (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    source_uri text COLLATE "C" NOT NULL,
    version bigint NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    revision integer NOT NULL,
    doc_id text COLLATE "C" NOT NULL,
    row jsonb NOT NULL,
    published_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, source_uri, version, published_at)
) PARTITION BY RANGE (published_at);
-- A user erasure's copies across the org's namespaces.
CREATE INDEX IF NOT EXISTS knowledge_published_by_user ON loom.knowledge_published (org, user_id);
