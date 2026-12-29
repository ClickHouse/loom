-- The least and the most replicas a content warehouse's search service's autoscaling is
-- set to, recorded with its endpoints
-- (docs/architecture/content-directory.md#warehouse-services). A single-service
-- warehouse's are its one service's.
ALTER TABLE loom.content_warehouses
    ADD COLUMN IF NOT EXISTS search_replicas_min integer NOT NULL DEFAULT 1
        CHECK (search_replicas_min >= 1),
    ADD COLUMN IF NOT EXISTS search_replicas_max integer NOT NULL DEFAULT 1
        CHECK (search_replicas_max >= search_replicas_min);
