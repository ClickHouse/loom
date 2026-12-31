"""How a replicated deployment makes its Loom databases before the first migration, and
how long its migrating boot may take. The replica stacks' fixtures and the fault gate
share them; the gate also runs in an image without pytest, so this module imports
nothing."""

# `replicas` is the stacks' login of the cluster the database makes under its own name
# (dev/clickhouse-replicas/replica.xml).
CREATE_DATABASE = (
    "CREATE DATABASE IF NOT EXISTS {db} ENGINE = Replicated('/loom/databases/{db}',"
    " '{{shard}}', '{{replica}}') SETTINGS collection_name = 'replicas'"
)
# A migrating boot of a replicated deployment runs every migration through Keeper.
BOOT_S = 900.0
