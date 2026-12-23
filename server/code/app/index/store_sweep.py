"""Freeing a repository's store: deleting the chunk rows no branch names.

A store (`content_store`) holds the chunk content its shared branches name. A branch that
is removed, erased or pinned stops naming it, and a branch that no longer holds a chunk
leaves its content behind; `free_store` deletes the rows nobody names. It runs when a
branch is erased (`erasure` saga step `code_index.purge`, which a removal runs too) and once
a day (`sweep_when_due`, from the ingest pass).

It holds the store's lease (`code_store:<org>/<store>`), which a pin holds too while it copies
a branch's rows out of the store, and deletes the rows that no live member row names. The
branches it lets go of are claimed first, each with the claim of a copy of it
(`entry_lock.copy_lease_name`), and the registry is read again under it: a branch whose claim is
held, or that is not one that lets go any more, counts as any other, and no copy of it runs
while its marker and member rows are written here. No
writer's clock is read. A writer puts its member rows in before its store rows
(`content_store.write_chunk_rows`), always writes the store row of a chunk it names, also when
the store has it, and both inserts are complete when it goes on. A DELETE changes only the
parts that exist when it is submitted, and reads the members as it runs: a store row it can
take was inserted before it, so its member row was too and names it; a row inserted after it
is not its to take, and the row it takes of a chunk a writer names again is replaced by the
writer's new one. The statements run under `sequential_reads()`, so a replica that
runs them has the members a writer's insert acknowledged.

A member row counts whatever namespace it is in, except those of the branches `_dropped`
names, which come from the registry rows themselves, read with a read that raises: a registry
that cannot be read frees nothing. A branch registered after that read has no lease of the
store, and its member rows are in before its store rows, so the statement sees them. The
member rows of a branch that is pinned or restricted stay while a process may still read
the store through them: until this process has read the branch so for `_RECENT_S`, a time on
its own monotonic clock, which is longer than any process takes to read the registry again.
A process that has not seen the branch before keeps them until a later freeing. The member
rows of any other index with rows of its own count: its repository holds it in the store
(`store_fill`).
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import Any

from server.code.app.index import grants, retire
from server.code.app.index.entry_lock import (
    EntryLockHeld,
    EntryLockUnavailable,
    check_held,
    copy_lease_name,
    pass_lease_name,
)
from server.code.domain.index import content_stores, repos
from server.code.store.index import CodeRepo, content_store
from server.core import ch as ch_core
from server.core import governance_journal
from server.core.ch import sequential_reads
from server.core.naming import store_name_sql

logger = logging.getLogger("loom.code_index.store_sweep")

_RECENT_S = 3600.0  # not a setting: longer than a process takes to read the registry again
_DAY_S = 86400.0  # not a setting: the stores are freed when a branch goes and once a day
# When this process last listed the stores that hold rows, monotonic, and the ones of that
# listing it has not freed yet.
_listed_at = -_DAY_S
_due: list[tuple[str, str]] = []
# (org, namespace) -> when this process first read the entry as one with rows of its own, monotonic.
_own_since: dict[tuple[str, str], float] = {}

_UNNAMED = (
    "org = {org:String} AND namespace = {store:String}"
    " AND chunk_id NOT IN"
    " (SELECT chunk_id FROM loom.code_chunk_members FINAL"
    " WHERE org = {org:String} AND namespace NOT IN {dropped:Array(String)}"
    " AND tombstoned_at IS NULL)"
)

# The lexical leg's tables an insert view fills from a store's rows: one row per chunk
# (`code_doc_stats`), and one per term with the chunks that hold it (`code_term_freq`).
_DOC_STATS = "loom.code_doc_stats"
_TERM_FREQ = "loom.code_term_freq"
LEXICAL_TABLES = (_DOC_STATS, _TERM_FREQ)

# A term of the store that no chunk a branch names holds, as the insert view splits `lexemes`.
_UNUSED_TERM = (
    "org = {org:String} AND namespace = {store:String} AND term NOT IN"
    " (SELECT DISTINCT term FROM loom.code_chunks"
    " ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 2, splitByChar(' ', lexemes)))"
    " AS term WHERE org = {org:String} AND namespace = {store:String}"
    " AND lexemes != '' AND tombstoned_at IS NULL AND chunk_id IN"
    " (SELECT chunk_id FROM loom.code_chunk_members FINAL"
    " WHERE org = {org:String} AND namespace NOT IN {dropped:Array(String)}"
    " AND tombstoned_at IS NULL))"
)


def _lets_go(row: dict[str, Any]) -> bool:
    """A registry row of a branch the store does not hold: its rows are its own by choice
    (pinned) or because it is restricted. A maintainer's access row of an operator entry is
    not one: it decides nothing of the entry's route, which `_letting_go_entries` reads."""
    return (
        row.get("row_kind") != "access"
        and not row["content_store"]
        and (bool(row.get("pinned")) or row.get("classification") == "restricted")
    )


def _never_shared(row: dict[str, Any]) -> bool:
    """A restricted index that is not pinned: a shared branch is refused a restriction, so it
    never shared and no process reads it through its member rows."""
    return row.get("classification") == "restricted" and not row.get("pinned")


async def _dropped(ch: Any, org: str, store: str) -> list[str]:
    """The branches whose member rows no longer count. A member row counts whatever namespace
    it is in, so a branch registered after this read, whose build writes member rows before the
    statement runs, is named by them; a removed branch's member rows go with its purge. The
    ones that do not count are the active branches with rows of their own that this process
    has read so for `_RECENT_S`: a process that has not heard of a pin yet still reads the
    store through their member rows. The rows are read with a read that raises: a registry
    that cannot be read frees nothing."""
    with sequential_reads():
        rows = await CodeRepo(ch).registry_rows()
    now = time.monotonic()
    # A branch that is no longer an active one with rows of its own, or left the registry, is
    # forgotten: a later pin starts its hour again.
    own = {(r["org"], str(r["namespace"])) for r in rows if r["active"] and _lets_go(r)}
    for key in [k for k in _own_since if k not in own]:
        del _own_since[key]
    dropped: list[str] = []
    for r in rows:
        if r["org"] != org or not r["active"]:
            continue
        if content_stores.store_namespace(org, r["repo"]) != store:
            continue  # another repository's: its store is freed under its own lease
        key = (org, str(r["namespace"]))
        if not _lets_go(r):
            _own_since.pop(key, None)
        elif _never_shared(r) or now - _own_since.setdefault(key, now) >= _RECENT_S:
            dropped.append(key[1])
    # An operator entry the configuration restricts has no row to say so, and is never pinned.
    dropped += [
        c.namespace
        for c in _letting_go_entries()
        if c.org == org and content_stores.store_namespace(org, c.repo) == store
    ]
    return sorted(set(dropped))


def _letting_go_entries() -> list[Any]:
    """The operator entries that let go of the store: restricted and decided to have rows of
    their own (`_lets_go`). One that holds member rows from before its configuration restricted
    it is left undecided (`repo_registry`): its member rows keep counting, so that the rows they
    name stay until it is listed as it was or removed."""
    routes = repos.operator_routes()
    return [
        c
        for c in repos.config_entries()
        if c.source == "config"
        and routes.get((c.org, c.namespace)) == ""
        and _lets_go({"content_store": c.content_store, "classification": c.classification})
    ]


async def store_tables(ch: Any) -> list[str]:
    """Every table that holds, or held, chunk rows of a store, whatever the vector mapping says
    today: the code tables keyed by namespace that retiring a repository purges
    (`retire.code_tables_keyed_by_namespace`) which have a chunk id and a model (a prefix
    twin's among them), every table of the database, views left out, with every column of
    `loom.code_chunks` whatever its name (a table of another family lacks the chunk's own
    columns), and every chunk table the mapping names."""
    keyed = await retire.code_tables_keyed_by_namespace(ch)
    rows = await ch.query_all(
        "SELECT table FROM system.columns WHERE database = currentDatabase()"
        " AND table IN {tables:Array(String)} AND name IN ('chunk_id', 'embedding_model')"
        " GROUP BY table HAVING count() = 2",
        {"tables": [t.removeprefix("loom.") for t in keyed]},
    )
    found = {f"loom.{r['table']}" for r in rows if r["table"] != "code_chunk_members"}
    rows = await ch.query_all(
        "SELECT table FROM system.columns WHERE database = currentDatabase()"
        " AND name IN (SELECT name FROM system.columns WHERE database = currentDatabase()"
        " AND table = 'code_chunks') AND table IN (SELECT name FROM system.tables"
        " WHERE database = currentDatabase() AND engine NOT LIKE '%View%')"
        " GROUP BY table HAVING count() = (SELECT count() FROM system.columns"
        " WHERE database = currentDatabase() AND table = 'code_chunks')",
    )
    found |= {f"loom.{r['table']}" for r in rows}
    return sorted(found | set(content_store.chunk_tables()))


async def free_store(org: str, store: str, *, ch: Any | None = None) -> int:
    """Delete the rows of `store` that no branch of it names, in every chunk
    table; the rows freed. EntryLockHeld while a pin or another freeing holds the store:
    nothing is deleted, the next call frees."""
    ch = ch or ch_core.get_client()
    async with grants.granted(
        org,
        store,
        pass_lease_name("code_store", org, store),
        lambda: _dropped(ch, org, store),
        fence=True,
    ) as grant:
        with governance_journal.not_journalled("code.store_sweep"), sequential_reads():
            freed = await _free(ch, org, store, grant.values)
    return freed


async def _lets_go_now(ch: Any, org: str, namespace: str) -> bool:
    """With the branch claimed: the registry, read now, says it is an active branch of `org`
    that lets go of the store (`_lets_go`)."""
    with sequential_reads():
        rows = await CodeRepo(ch).registry_rows()
    return any(
        r["org"] == org and str(r["namespace"]) == namespace and r["active"] and _lets_go(r)
        for r in rows
    ) or any((c.org, c.namespace) == (org, namespace) for c in _letting_go_entries())


async def _claimed(
    stack: contextlib.AsyncExitStack, ch: Any, org: str, candidates: list[str]
) -> list[str]:
    """The `candidates` whose copy claim is taken (held until `stack` closes, renewed) and
    that the registry, read under it, still says let go of the store; the others are left
    to a later freeing."""
    claimed: list[str] = []
    for ns in candidates:
        try:
            await stack.enter_async_context(
                grants.granted(
                    org,
                    ns,
                    copy_lease_name(org, ns),
                    lambda ns=ns: _lets_go_now(ch, org, ns),  # type: ignore[misc]
                    lambda letting_go: "" if letting_go else "it does not let go of the store",
                )
            )
        except (EntryLockHeld, EntryLockUnavailable, grants.Refused) as e:
            logger.info("%s/%s keeps its member rows for now: %s", org, ns, e)
            continue
        claimed.append(ns)
    return claimed


async def _free(ch: Any, org: str, store: str, candidates: list[str]) -> int:
    async with contextlib.AsyncExitStack() as stack:
        dropped = await _claimed(stack, ch, org, candidates)
        return await _free_claimed(ch, org, store, dropped)


async def _free_claimed(ch: Any, org: str, store: str, dropped: list[str]) -> int:
    params = {"org": org, "store": store, "dropped": dropped}
    held = await ch.query_all(
        "SELECT DISTINCT namespace FROM loom.code_chunk_members"
        " WHERE org = {org:String} AND namespace IN {dropped:Array(String)}",
        params,
    )
    names = [str(r["namespace"]) for r in held]
    # First, before any row goes: a branch held in the store again is copied from the start, also
    # when this is stopped between the deletes.
    for name in names:
        check_held()  # every claim the freeing holds, each branch's too
        await CodeRepo(ch).set_state(org, name, content_stores.COPY_MARKER_KEY, "0")
    # The lexical leg's rows go before the chunk rows they are made from: a freeing cut short
    # leaves the chunk rows, by which the store is listed and freed again (`held_stores`).
    # `code_term_freq` holds no row per chunk: a term goes once no chunk a branch names holds
    # it, and a term still held keeps the freed chunks in its document count, as a term of a
    # branch with rows of its own keeps the chunks it retired.
    for table, unnamed in ((_DOC_STATS, _UNNAMED), (_TERM_FREQ, _UNUSED_TERM)):
        row = await ch.query_one(f"SELECT count() AS n FROM {table} WHERE {unnamed}", params)
        if row and int(row["n"]):
            check_held()
            await ch.execute(f"DELETE FROM {table} WHERE {unnamed}", params)
    freed = 0
    for table in await store_tables(ch):
        row = await ch.query_one(f"SELECT count() AS n FROM {table} WHERE {_UNNAMED}", params)
        if n := int(row["n"]) if row else 0:
            check_held()
            await ch.execute(f"DELETE FROM {table} WHERE {_UNNAMED}", params)
            freed += n
    if names:
        check_held()
        await ch.execute(
            "DELETE FROM loom.code_chunk_members WHERE org = {org:String}"
            " AND namespace IN {held:Array(String)}",
            {"org": org, "held": names},
        )
    return freed


async def held_stores(ch: Any, org: str | None = None) -> list[tuple[str, str]]:
    """The (org, store) of every namespace of the reserved store form that holds chunk rows, or
    rows of the lexical leg, in `org` or in every org. The full name says it is a store; a
    repository that is gone, or a branch whose member rows are gone, leaves its store listed
    here until it is freed."""
    found: set[tuple[str, str]] = set()
    # A model mapped to its own table holds its rows there alone.
    for table in [*await store_tables(ch), *LEXICAL_TABLES]:
        rows = await ch.query_all(
            f"SELECT DISTINCT org, namespace FROM {table}"
            f" WHERE {store_name_sql()}" + ("" if org is None else " AND org = {org:String}"),
            {} if org is None else {"org": org},
        )
        found |= {(str(r["org"]), str(r["namespace"])) for r in rows}
    return sorted(found)


async def free_org(org: str, *, ch: Any | None = None) -> int:
    """`free_store` of every store `org` holds rows in."""
    ch = ch or ch_core.get_client()
    freed = 0
    for _, store in await held_stores(ch, org):
        freed += await free_store(org, store, ch=ch)
    return freed


async def sweep_when_due() -> None:
    """Free every store that holds rows, once a day: a store whose last shared branch was
    pinned holds what the pinned branch's member rows name, a removed repository's store holds
    what its last purge left. A store that was held by a pin or another freeing, or whose
    freeing failed, is tried again on the next pass."""
    global _listed_at, _due
    if time.monotonic() - _listed_at >= _DAY_S:
        try:
            _due = await held_stores(ch_core.get_client())
        except Exception:
            logger.exception("listing the stores to free failed")
            return  # the next pass lists again
        _listed_at = time.monotonic()
    waiting: list[tuple[str, str]] = []
    for org, store in _due:
        try:
            await free_store(org, store)
        except EntryLockHeld:
            logger.info(
                "store %s/%s is held by a pin or another freeing; freed on a later pass", org, store
            )
            waiting.append((org, store))
        except Exception:
            logger.exception("freeing store %s/%s failed", org, store)
            waiting.append((org, store))
    _due = waiting
