-- No build reads or writes a namespace's write stamp: the publication lanes judge a send
-- with no outcome by the sends of their own process that landed meanwhile
-- (`server/memory/app/pg_delivery.py`). The table holds no content.
DROP TABLE IF EXISTS loom.namespace_write_stamps;
