-- The least and the most replicas of a content warehouse's search service
-- (docs/architecture/content-directory.md#warehouse-services): the service's replicas follow
-- its measured search CPU between them. A single-service warehouse's are its one service's.
ALTER TABLE loom.content_warehouses
    ADD COLUMN IF NOT EXISTS search_replicas_min integer NOT NULL DEFAULT 1
        CHECK (search_replicas_min >= 1),
    ADD COLUMN IF NOT EXISTS search_replicas_max integer NOT NULL DEFAULT 1
        CHECK (search_replicas_max >= search_replicas_min);
