"""Statements over loom.memory_event_refs: the PRs and issues a memory's text names, which
the link worker writes (`server.memory.app.event_refs`) and reads join to the PR-history
mirror. Every read selects `memory_id` as stored and turns it into text here: an alias of
that name would be what WHERE reads, a String against the UUID the key holds.

A ref holds no label column. A read of a namespace's refs (`cued_in_namespace`,
`code_namespaces_of`, `has_cued_refs`) leaves out, inside its WHERE and so before its
LIMIT, the refs of each memory whose head the request's label condition leaves out
(`_shown`), and the refs into repositories the caller may not read, which its caller
binds: no answer, and no bound, depends on a memory or a repository hidden from the
caller."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import ch_params, label_scope, request_work
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.event_refs import CUE_CLASSES, MAX_REFS
from server.memory.domain.trust import hash_is_set
from server.memory.store.code_links import StoredAt, drop_rows_of_erased
from server.memory.store.sql import FINAL_INDEX_MAX_KEYS

TABLE = "loom.memory_event_refs"

# Every column, with the value a row that does not set it holds.
COLS: dict[str, Any] = {
    "org": "",
    "namespace": "",
    "memory_id": "",
    "code_namespace": "",
    "ref": "",
    "agent": "",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "",
    "cue": "",
    "cue_version": 0,
    "inputs_hash": "",
    "written_at": None,
    "tombstoned_at": None,
    "version": 0,
}

_COLUMNS = ", ".join(COLS)
_LIVE = f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}}"
# a ref with in-flight wording, of a repository indexed here: the only kind that can mark
_CUED = "cue != '' AND NOT startsWith(code_namespace, 'repo:')"
# A memory's identity, which each of its refs names and loom.memory's sort key holds.
_IDENTITY = "namespace, agent, user_id, session_id, memory_key"
# The refs made from the stored rows bound in `keys` (`code_links.stored_at`).
_AT_STORED = (
    f"({_IDENTITY}, memory_id) "
    "IN {keys:Array(Tuple(String, String, String, String, String, UUID))}"
)
# Ends a read that judges heads: the refs' identities, whose rows are read under FINAL, go
# to loom.memory's primary index up to `sql.FINAL_INDEX_MAX_KEYS`; past that they filter the
# rows of the namespace (`label_scope.key_sql`) unpruned.
_HEADS_SETTINGS = f" SETTINGS use_index_for_in_with_subqueries_max_values = {FINAL_INDEX_MAX_KEYS}"


def ref_row(
    base: Mapping[str, Any] | None = None, *, follows: int | None = None, **fields: Any
) -> dict[str, Any]:
    """A full ref row: `base` (a row read back) with `fields` over it, a fresh version;
    with `follows`, the version right after that one, so the write beats the row it read
    even on a host whose clock is behind."""
    if unknown := fields.keys() - COLS.keys():
        raise TypeError(f"no such ref column: {', '.join(sorted(unknown))}")
    read: Mapping[str, Any] = base or {}
    row = {k: read.get(k, default) for k, default in COLS.items()} | fields
    row["version"] = time.time_ns() if follows is None else follows + 1
    return row


def ref_tombstones(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`rows` deleted, each one version above the row read."""
    now = naive_utc_now()
    return [ref_row(r, follows=int(r["version"]), tombstoned_at=now) for r in rows]


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write `rows`; where an org had a recent erasure, delete those of gone memories
    again, as the link store does."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, rows)
    await drop_rows_of_erased(ch, TABLE, rows)


def _refs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ref rows read back, `memory_id` (a UUID) as text."""
    for r in rows:
        r["memory_id"] = str(r["memory_id"])
    return rows


async def refs_for_memories(
    org: str, keys: Sequence[StoredAt], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live refs made from the stored rows `keys` (`code_links.stored_at`)."""
    if not keys:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"{_LIVE} AND {_AT_STORED} AND tombstoned_at IS NULL LIMIT {{lim:UInt32}}",
        {"org": org, "keys": sorted(set(keys)), "lim": len(keys) * MAX_REFS},
        "keys",
    )
    return _refs(rows)


async def refs_for_memories_in(
    keys: Sequence[tuple[str, ...]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`refs_for_memories` for stored rows of any number of orgs, each its org and then
    where it is stored, in one read on the sort key's prefix."""
    if not keys:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        f"WHERE (org, {_IDENTITY}, memory_id) "
        "IN {keys:Array(Tuple(String, String, String, String, String, String, UUID))} "
        "AND tombstoned_at IS NULL LIMIT {lim:UInt32}",
        {"keys": sorted(set(keys)), "lim": len(keys) * MAX_REFS},
        "keys",
    )
    return _refs(rows)


async def cued_for_memories(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live refs of these (namespace, memory_id) memories that can mark: cued, and
    of a repository indexed here. Each stored row of a memory keeps refs of its own (a
    copy restored into the namespace under another agent keeps the id), up to `MAX_REFS`
    of them."""
    if not keys:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"{_LIVE} AND (namespace, memory_id) IN {{keys:Array(Tuple(String, UUID))}} "
        f"AND tombstoned_at IS NULL AND {_CUED} "
        f"LIMIT {{lim:UInt32}} BY {_IDENTITY}, memory_id",
        {"org": org, "keys": sorted(set(keys)), "lim": MAX_REFS},
        "keys",
    )
    return _refs(rows)


async def cued_in_namespace(
    org: str,
    ns: str,
    *,
    scope: ReadFilters,
    readable: Sequence[str],
    keys: Sequence[str] = (),
    limit: int = 10_000,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's live refs that can mark, into the code namespaces
    `readable` (the trunks the caller may read, bound before the limit, in as many
    parameters as the list takes), of memories inside the read scope `scope` whose head
    the request's labels do not hide (`_shown`): of the memories under `keys`, when given.
    In key order; with `keys`, in key order within each slice of them, the first slices
    first. A full read means there may be more. With no readable trunk it returns [] and
    sends no statement."""
    if not readable:
        return []
    in_readable, bound = ch_params.one_of("code_namespace", sorted(set(readable)), "readable")
    params: dict[str, Any] = {**bound, "org": org, "ns": ns, "lim": int(limit)}
    where = (
        f"org = {{org:String}} AND namespace = {{ns:String}} AND tombstoned_at IS NULL AND {_CUED}"
        f" AND {in_readable}"
    )
    where += scope_and(scope, params)  # a ref carries its memory's user and session
    if keys:
        where += " AND memory_key IN {keys:Array(String)}"
    shown, settings = await _shown(org, ns, where, params)
    sql = (
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {where}{shown} "
        f"ORDER BY memory_id, code_namespace, ref LIMIT {{lim:UInt32}}{settings}"
    )
    ch = ch or _default_client()
    if not keys:
        return _refs(await ch.query_all(sql, params=params))
    # a long key list is read a slice at a time, each slice up to the limit
    rows = await query_all_sliced(ch, sql, params | {"keys": sorted(set(keys))}, "keys")
    return _refs(rows[: int(limit)])


async def code_namespaces_of(
    org: str,
    ns: str,
    *,
    scope: ReadFilters,
    readable: Sequence[str],
    folded: Mapping[str, str],
    unread_tags: Sequence[str],
    limit: int = 20,
    ch: _CHClient | None = None,
) -> list[str]:
    """The repositories the refs of the namespace's memories inside the read scope
    `scope`, whose head the request's labels do not hide (`_shown`), name, one per
    repository and first `limit` by name: each trunk among `readable` (those the caller
    may read), and each `repo:` tag (a repository not indexed when the ref was written)
    but those in `unread_tags` (the tags of repositories indexed here whose trunk the
    caller may not read). A tag in `folded` (tag -> trunk, for the repositories the
    caller may read) names its trunk, so a repository takes one place whether its refs
    are stored under its trunk, its tag or both. All of it is bound before the limit, each
    list in as many parameters as it takes. Read without FINAL: a repository whose refs
    were all tombstoned since may be among them."""
    tags = sorted(folded)
    in_readable, bound = ch_params.one_of("code_namespace", sorted(set(readable)), "readable")
    not_unread, unread = ch_params.none_of("code_namespace", sorted(set(unread_tags)), "unread")
    fold_from, from_params = ch_params.array_unfolded(tags, "fold_tag")
    fold_to, to_params = ch_params.array_unfolded([folded[t] for t in tags], "fold_trunk")
    params: dict[str, Any] = bound | unread | from_params | to_params
    params |= {"org": org, "ns": ns, "lim": int(limit)}
    where = (
        "org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL "
        f"AND ({in_readable} OR (startsWith(code_namespace, 'repo:') AND {not_unread}))"
    )
    where += scope_and(scope, params)
    shown, settings = await _shown(org, ns, where, params)
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT transform(code_namespace, {fold_from}, {fold_to}, code_namespace) "
        f"AS repository FROM {TABLE} WHERE {where}{shown} "
        f"ORDER BY repository LIMIT {{lim:UInt32}}{settings}",
        params=params,
    )
    return [str(r["repository"]) for r in rows]


async def has_cued_refs(
    org: str,
    ns: str,
    code_namespaces: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> bool:
    """Whether a memory of the namespace inside the read scope `scope`, whose head the
    request's labels do not hide (`_shown`), names a PR or issue of these code
    namespaces (a trunk, or the `repo:` tag of a repository not indexed here) in wording a
    read honours: one read on the sort key's (org, namespace) prefix. Where the labels leave
    out no row of the namespace it stops at the first row; where they do, it first reads
    the identities of those refs and the heads they name. Read without FINAL, as
    `code_namespaces_of`: a ref tombstoned since may still answer, which at worst shows
    the startup gap line one more week."""
    if not code_namespaces:
        return False
    params: dict[str, Any] = {
        "org": org,
        "ns": ns,
        "cns": sorted(set(code_namespaces)),
        "cues": sorted(CUE_CLASSES),
    }
    where = (
        "org = {org:String} AND namespace = {ns:String} "
        "AND code_namespace IN {cns:Array(String)} AND cue IN {cues:Array(String)} "
        "AND tombstoned_at IS NULL" + scope_and(scope, params)
    )
    shown, settings = await _shown(org, ns, where, params)
    rows = await (ch or _default_client()).query_all(
        f"SELECT 1 AS found FROM {TABLE} WHERE {where}{shown} LIMIT 1{settings}", params=params
    )
    return bool(rows)


async def _shown(org: str, ns: str, refs: str, params: dict[str, Any]) -> tuple[str, str]:
    """The clause, appended to a read of `ns`'s refs, that leaves out the refs of each
    memory whose head the request's label condition leaves out
    (`label_scope.namespaces_sql`, with no requested version: the read reports on the
    namespace), as one ` AND …`, and the settings that end the statement; two '' when the
    condition leaves out no row of `ns` itself (`LabelScope.leaves_out`). The heads are read
    by the identities of the refs `refs` (a WHERE over this table) picks, a set on
    loom.memory's sort key handed its index up to `sql.FINAL_INDEX_MAX_KEYS`, and judged
    once versions are merged. A ref is stored under the name its memory is stored in, so
    the refs of `ns` are of its own rows, never of its derived shadow's: the heads are read
    and judged under `ns`'s own name alone (`label_scope.without_shadows`), which leaves the
    condition's truth for each of them as it is.

    The rows and bytes the read takes grow with the refs and heads it leaves out, and a
    granule at the edge of `ns`'s refs can hold its shadow's, so the request's store
    figures are held back by the scope, before the read, as for a read at keys
    (`request_work.withhold_store_parts_under`)."""
    label = label_scope.without_requested(await label_scope.scope(org, [ns]))
    await request_work.withhold_store_parts_under(org, label)
    if not label.leaves_out(ns):
        return "", ""
    if label.shadows_only:
        # fail closed: `ns` is a derived shadow's own name, whose scope is its target's
        # shadow alone, and the refs of its rows are not judged by their label sets here
        return " AND 0", ""
    bare = label_scope.without_shadows(label)
    names = label_scope.key_sql(bare, params, table="loom.memory")
    kept = label_scope.namespaces_sql(bare, params, table="loom.memory")
    shown = (
        f" AND ({_IDENTITY}) NOT IN (SELECT {_IDENTITY} FROM loom.memory FINAL "
        f"WHERE org = {{org:String}} AND {names} AND ({_IDENTITY}) IN "
        f"(SELECT {_IDENTITY} FROM {TABLE} WHERE {refs}) AND NOT {kept})"
    )
    return shown, _HEADS_SETTINGS


async def ref_repos(limit: int = 10_000, *, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, code namespace) whose memories name a PR or issue, up to `limit`;
    repositories not indexed here left out. Read without FINAL, as `code_namespaces_of`."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT org, code_namespace FROM {TABLE} WHERE tombstoned_at IS NULL "
        "AND NOT startsWith(code_namespace, 'repo:') LIMIT {lim:UInt32}",
        params={"lim": int(limit)},
    )
    return [(str(r["org"]), str(r["code_namespace"])) for r in rows]


_FIRST_WRITTEN = """
SELECT toString(memory_id) AS mid, toString(content_sha256) AS sha, min(updated_at) AS at
FROM loom.memory_versions
WHERE org = {org:String}
  AND (namespace, agent, user_id, session_id, memory_key)
      IN {idents:Array(Tuple(String, String, String, String, String))}
  AND content_sha256 IN {shas:Array(String)}
GROUP BY memory_id, content_sha256
"""


def _wanted(heads: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> list[tuple[str, ...]]:
    """The `columns` of each head whose hash is set, then that hash."""
    return sorted(
        {
            (*(str(h[c]) for c in columns), sha)
            for h in heads
            if hash_is_set(sha := hash_text(h["sha"]))
        }
    )


async def first_written(
    org: str, heads: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], datetime]:
    """(mid, sha) -> when that text of the memory was first written: the earliest
    version of its key with that hash. A pin, lock, tag or verify writes the text again
    and moves `updated_at`, never this. A head whose hash is unset, or whose text is
    older than the history, has no entry."""
    wanted = _wanted(heads, ("namespace", "agent", "user_id", "session_id", "memory_key"))
    ch = ch or _default_client()
    out: dict[tuple[str, str], datetime] = {}
    # each slice binds its identities and their hashes, each list no longer than the slice
    for part in chunks(wanted):
        rows = await ch.query_all(
            _FIRST_WRITTEN,
            params={
                "org": org,
                "idents": [w[:5] for w in part],
                "shas": sorted({w[5] for w in part}),
            },
        )
        for r in rows:
            out[(str(r["mid"]), hash_text(r["sha"]))] = r["at"]
    return out


_FIRST_WRITTEN_IN = """
SELECT org, toString(memory_id) AS mid, toString(content_sha256) AS sha, min(updated_at) AS at
FROM loom.memory_versions
WHERE (org, namespace, agent, user_id, session_id, memory_key)
      IN {idents:Array(Tuple(String, String, String, String, String, String))}
  AND content_sha256 IN {shas:Array(String)}
GROUP BY org, memory_id, content_sha256
"""


async def first_written_in(
    heads: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> dict[str, dict[tuple[str, str], datetime]]:
    """`first_written` for the heads of any number of orgs, in one read: org -> (mid,
    sha) -> when that text was first written."""
    wanted = _wanted(heads, ("org", "namespace", "agent", "user_id", "session_id", "memory_key"))
    ch = ch or _default_client()
    out: dict[str, dict[tuple[str, str], datetime]] = {}
    for part in chunks(wanted):
        rows = await ch.query_all(
            _FIRST_WRITTEN_IN,
            params={"idents": [w[:6] for w in part], "shas": sorted({w[6] for w in part})},
        )
        for r in rows:
            out.setdefault(str(r["org"]), {})[(str(r["mid"]), hash_text(r["sha"]))] = r["at"]
    return out
