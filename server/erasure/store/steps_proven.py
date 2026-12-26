"""The shared proven-query records a user wrote (`server.live.domain.proven`): rows of
agent, user and session `-`, which no step that matches a user id finds, found by the
principal their actor names on the versions the live plane wrote (`PROVEN_QUERY_ACTOR`)
in ClickHouse's current rows and history, a tombstoned version too. The user saga's
`memory.proven_query_by_actor` purges them by key, and its census counts what is left of
them per table (`PROVEN_RESIDUE`).

A key another writer also wrote a version at (a revision, a pin, a delete) is not the
user's alone: the step leaves it, so no other writer's version is deleted, and
`memory_principals.scrub` rewrites the user's name on it as on any memory another
principal revised. The history holds every version a key had, so it alone tells them.

No sort key orders the rows by their actor: each statement reads the org's rows of a
table, which the `actor_subject_bloom` index narrows to the granules holding the user.
"""

from __future__ import annotations

import contextlib
from collections.abc import Collection, Iterator, Sequence
from typing import Final

from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.store.mutations import count_deadline
from server.erasure.store.predicates import ACTOR_SUBJECT, PROVEN_QUERY_ACTOR

PROVEN_TABLES: Final = ("loom.memory", "loom.memory_versions")
# The census keys of the records left, one per table, and the step that purges them.
PROVEN_PREFIX: Final = "proven_query:"
PROVEN_RESIDUE: Final = tuple(f"{PROVEN_PREFIX}{t}" for t in PROVEN_TABLES)
PROVEN_STEP: Final = "memory.proven_query_by_actor"

# A record by its (namespace, memory_key).
Key = tuple[str, str]

# The user's versions in each table, counted by key.
_ROWS: Final = {
    t: f"SELECT namespace, memory_key, count() AS n FROM {t}"
    f" WHERE org = {{org:String}} AND {PROVEN_QUERY_ACTOR} GROUP BY namespace, memory_key"
    for t in PROVEN_TABLES
}
# Of the keys bound, those whose history holds a version another writer wrote.
_SHARED: Final = (
    "SELECT DISTINCT namespace, memory_key FROM loom.memory_versions"
    " WHERE org = {org:String} AND agent = '-' AND user_id = '-' AND session_id = '-'"
    " AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))}"
    f" AND {ACTOR_SUBJECT} NOT IN {{spellings:Array(String)}}"
)


async def proven_query_rows(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[Key, int]]:
    """The versions of the records the user (`spellings`, lower-cased) wrote, counted by
    key, in each table of `PROVEN_TABLES` (`_read`): sequential consistency finds a
    record written just before the erasure."""
    out: dict[str, dict[Key, int]] = {t: {} for t in PROVEN_TABLES}
    if not spellings:
        return out
    client = ch or _default_client()
    params = {"org": org, "spellings": list(spellings)}
    with _read():
        for table, sql in _ROWS.items():
            rows = await client.query_all(sql, params)
            out[table] = {(str(r["namespace"]), str(r["memory_key"])): int(r["n"]) for r in rows}
    return out


async def shared_keys(
    org: str, spellings: Sequence[str], keys: Collection[Key], *, ch: _CHClient | None = None
) -> set[Key]:
    """Of `keys`, those whose history holds a version a writer other than the user wrote,
    read as `proven_query_rows` reads, the keys bound a slice at a time."""
    if not keys or not spellings:
        return set()
    client = ch or _default_client()
    params = {"org": org, "spellings": list(spellings), "keys": sorted(keys)}
    with _read():
        rows = await query_all_sliced(client, _SHARED, params, "keys")
    return {(str(r["namespace"]), str(r["memory_key"])) for r in rows}


async def proven_query_keys(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> set[Key]:
    """The keys of the records the user wrote, in either table (`proven_query_rows`)."""
    rows = await proven_query_rows(org, spellings, ch=ch)
    return set().union(*rows.values())


async def count_proven_queries(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The versions of the records only the user wrote left in each table, by census key
    (`PROVEN_RESIDUE`): those at a key another writer shares the step leaves
    (`shared_keys`)."""
    rows = await proven_query_rows(org, spellings, ch=ch)
    shared = await shared_keys(org, spellings, set().union(*rows.values()), ch=ch)
    return {
        key: sum(n for k, n in rows[table].items() if k not in shared)
        for table, key in zip(PROVEN_TABLES, PROVEN_RESIDUE, strict=True)
    }


@contextlib.contextmanager
def _read() -> Iterator[None]:
    """How every read runs: decision statements whose answer decides what an erasure
    removes, with sequential consistency, under a user-scope count's deadline."""
    with sequential_reads(), decision_reads(), count_deadline("user_id"):
        yield
