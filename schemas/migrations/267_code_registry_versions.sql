-- The multi-branch registry version each running process reads members through
-- (docs/architecture/code-index-architecture.md, "Multi-branch repositories"). A process
-- writes its row each time it reads loom.code_stores: its `loom.instances` key and the
-- newest `version` of the registry rows it read. A membership switch (a member moved out
-- of its store to content of its own) drops what it made unreferenced only once every
-- live process reports a version at or above the switch's. A table of its own because a
-- KeeperMap table takes no new column; a live process with no row reports nothing and
-- holds every switch back.
--
-- A Keeper key per process: a report is one Keeper write and no part.
CREATE TABLE IF NOT EXISTS loom.code_registry_versions
(
    `instance_id` String,
    `registry_version` UInt64 DEFAULT 0,
    `reported_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = KeeperMap('/loom/code_registry_versions')
PRIMARY KEY instance_id;
