"""The tables a ClickHouse migrated under the Postgres memory authority creates with no
partition key.

The migration files partition the three memory tables by month of `created_at` and the
tables of `TENANT_PARTITIONED` by tenant. Under the Postgres authority each process
publishes its commits to the memory tables in batched inserts, and an insert writes a
part for each partition its rows span: an update keeps its key's `created_at`, so a
monthly table takes a part for every month a batch touches. A tenant partition holds
parts no merge joins with another tenant's, so at thousands of orgs each table holds
thousands of partitions and an org's erasure mutation walks every one. With no
partition key a read still selects its rows by the sort key, which leads with
`(org, namespace)`, and FINAL already merges a key's rows across partitions.

Under the Postgres authority the runner drops the `PARTITION BY` clause of these
tables' `CREATE TABLE` (`drop_partition_key`). Each of them is `CREATE TABLE IF NOT
EXISTS`, so only a database that lacks the table runs it: a new deployment has the
layout from its first file on, later files alter the tables as written, and a deployment
that already has the tables keeps their partitions. Under the ClickHouse authority, on a
server or on chDB, the files run as written.
"""

from __future__ import annotations

import re

from server.core.schema.vector_index_ddl import INDEX_TABLES

# Tables partitioned per tenant, one partition per org or namespace. At thousands of
# tenants each holds parts no merge joins, every mutation walks them all, and one insert
# block spans at most 100 partitions. Each is rebuilt without the tenant key or moved to
# Postgres by its storage-layout wave, and leaves this map; no other table joins it
# (`tests/unit/test_schema_baseline.py`). The index tables are the exception: a graph is
# per part, so a read set shares a graph with no other tenant's rows only in a partition
# of its own (one model and, for memory, one scope). They hold rows only for the
# namespaces an index worker selected, at most a cap per org, and their inserts are
# split into blocks of at most 100 partitions.
TENANT_PARTITIONED = {
    "chunk_vectors": "(org, namespace, embedding_model)",
    "memory_vectors": "(org, namespace, embedding_model, scope)",
    "entity_canonical_map": "org",
    "namespace_grants": "org",
    "namespace_ontology": "org",
    "namespace_snapshots": "org",
    "namespace_types": "org",
    "namespace_visits": "org",
    "namespaces": "org",
    "service_accounts": "org",
    "shared": "(org, namespace)",
    "user_state": "org",
    "working_memory": "(org, namespace)",
}

MEMORY_TABLES = ("memory", "memory_versions", "memory_embeddings")

# What a migration under the Postgres authority creates with no partition key: the
# memory tables and every tenant-partitioned table but the index tables.
UNPARTITIONED = frozenset(MEMORY_TABLES) | (TENANT_PARTITIONED.keys() - set(INDEX_TABLES))

_CREATE = re.compile(r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?loom\.(\w+)\s*\(", re.I)
_PARTITION_BY = re.compile(r"^[ \t]*PARTITION[ \t]+BY[ \t][^\n]*\n?", re.M | re.I)


def created_table(stmt: str) -> str | None:
    """`x` for a `CREATE TABLE [IF NOT EXISTS] loom.x (` statement, else None."""
    found = _CREATE.match(stmt)
    return found.group(1) if found else None


def drop_partition_key(stmt: str) -> str:
    """`stmt` without its `PARTITION BY` line when it creates a table of `UNPARTITIONED`;
    any other statement unchanged. Pure."""
    if created_table(stmt) not in UNPARTITIONED:
        return stmt
    return _PARTITION_BY.sub("", stmt, count=1)
