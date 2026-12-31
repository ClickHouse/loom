-- loom:online-index loom.knowledge_jobs_by_source ON loom.knowledge_jobs (org, namespace, source_uri, created_at)
CREATE INDEX CONCURRENTLY knowledge_jobs_by_source ON loom.knowledge_jobs
USING btree (org COLLATE "C", namespace COLLATE "C", source_uri COLLATE "C", created_at);
