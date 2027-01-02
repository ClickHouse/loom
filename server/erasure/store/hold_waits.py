"""Statements of `loom.erasure_hold_waits`: the documents an erasure skipped because a legal
hold covered them, `waiting` until the release leg runs the erasure's steps for them, then
`done`, and deleted by whole key 90 days after they finished. Every statement but the
scans of every org's rows that page by the key (`waiting_versions`, `released_since`)
filters on the `(org, namespace)` prefix or a bound erasure id, and every one binds its
values."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch_params, governance_journal
from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.domain.held_scope import DERIVED_ERASE, DERIVED_SCRUB
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.steps_held import held_params_of, vector_rows_sql
from server.erasure.store.steps_index_vectors import CHUNK_COPIES
from server.knowledge.domain.legal_holds import HELD_DOCUMENTS_SQL, HELD_TARGETS_SQL, covered_sql

TABLE: Final = "loom.erasure_hold_waits"
# `erasure_id` is read as the column, never aliased to its text: an alias would shadow the
# column in the WHERE of the same statement. `_texts` turns it into text.
COLS: Final = (
    "org, namespace, erasure_id, source_uri, source_name, agent, "
    "user_id, session_id, scope_type, reference, hold_ids, turns, suppression_entry, "
    "decision_keys, state, created_at, finished_at, version"
)
INSERT_BATCH: Final = 1_000  # not a setting: rows a write sends at once
WAIT_KEYS_PAGE: Final = 10_000  # not a setting: (org, namespace) keys a discovery read answers
# A row's address as its content shard keys it (`content_seal.doc_address`), in hex.
DOC_KEY_SQL: Final = "hex(substring(SHA256(source_uri), 1, 16))"


# The scope types of a person erasure's derived documents a hold kept: one it erases
# whole at the release, and one it keeps whose quoting revisions the release deletes.
# Their rows wait apart from the person's own documents: no hold field of an erasure's
# receipt names or counts them, and they keep no erasure or removal request waiting. A
# hold's own view lists them among the erasures waiting on it, since its release runs
# them.
DERIVED_SCOPES: Final = (DERIVED_ERASE, DERIVED_SCRUB)
_NOT_DERIVED: Final = "scope_type NOT IN {derived:Array(String)}"


def _ch(ch: _CHClient | None) -> _CHClient:
    return ch or _default_client()


def _texts(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` with each erasure id as its text."""
    for r in rows:
        r["erasure_id"] = str(r["erasure_id"])
    return list(rows)


async def stored_rows(
    org: str,
    namespace: str,
    erasure_id: str,
    uris: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """The stored row of each of `uris` for the erasure, by address."""
    if not uris:
        return {}
    with sequential_reads():
        rows = await query_all_sliced(
            _ch(ch),
            f"SELECT {COLS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND erasure_id = {eid:UUID} "
            "AND source_uri IN {uris:Array(String)}",
            {"org": org, "ns": namespace, "eid": erasure_id, "uris": list(uris)},
            "uris",
        )
    return {str(r["source_uri"]): r for r in _texts(rows)}


async def done_addresses(
    org: str, erasure_id: str, scope_types: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """namespace -> the addresses, in order, of the erasure's rows of `scope_types` whose
    release ran (`done`)."""
    with sequential_reads():
        rows = await _ch(ch).query_all(
            f"SELECT namespace, source_uri FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND erasure_id = {eid:UUID} AND scope_type IN {types:Array(String)} "
            "AND state = 'done' ORDER BY namespace, source_uri",
            {"org": org, "eid": erasure_id, "types": list(scope_types)},
        )
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(str(r["namespace"]), []).append(str(r["source_uri"]))
    return out


async def waiting_addresses(
    org: str,
    erasure_id: str,
    addresses: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """Of `addresses` (namespace, source_uri), in any namespace, those the erasure waits
    on: the ones whose row of it reads `waiting`. A decision read: its answer says
    which heads a replay of the erasure keeps."""
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(
            _ch(ch),
            f"SELECT namespace, source_uri FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND erasure_id = {eid:UUID} AND state = 'waiting' "
            "AND (namespace, source_uri) IN {pairs:Array(Tuple(String, String))}",
            {"org": org, "eid": erasure_id, "pairs": list(addresses)},
            "pairs",
        )
    return {(str(r["namespace"]), str(r["source_uri"])) for r in rows}


async def write(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Whole version rows, a batch at a time."""
    for i in range(0, len(rows), INSERT_BATCH):
        await _ch(ch).insert(TABLE, [dict(r) for r in rows[i : i + INSERT_BATCH]])


# Waiting rows no active hold of their namespace covers: by the address, by any `source:`
# tag of its head, or by the source the row names. `{held_ns}` is the one namespace, and
# `{held_mirrors}` pairs it with its source's namespace when it is a mirror.
_FREE: Final = f"NOT {covered_sql()}"


async def free_waiting_rows(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's waiting rows no active hold covers, in key order: what a release
    leg may finish. A decision statement, read at sequential consistency as the holds
    are."""
    with sequential_reads(), decision_reads():
        rows = await _ch(ch).query_all(
            f"SELECT {COLS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND state = 'waiting' AND {_FREE} "
            "ORDER BY erasure_id, source_uri LIMIT {lim:UInt32}",
            params={
                **await held_params_of(org, [namespace], ch=ch),
                "ns": namespace,
                "lim": limit,
            },
        )
    return _texts(rows)


async def expired_done_keys(
    org: str, namespace: str, *, days: int, limit: int, ch: _CHClient | None = None
) -> dict[tuple[str, str], int]:
    """(erasure_id, source_uri) -> the `done` version of the rows that finished more than
    `days` ago."""
    with sequential_reads():
        rows = await _ch(ch).query_all(
            f"SELECT erasure_id, source_uri, version FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'done' "
            "AND finished_at < now64(3) - INTERVAL {days:UInt16} DAY LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "days": days, "lim": limit},
        )
    return {(str(r["erasure_id"]), str(r["source_uri"])): int(r["version"]) for r in rows}


async def delete_done(
    org: str, namespace: str, done: Mapping[tuple[str, str], int], *, ch: _CHClient | None = None
) -> int:
    """Delete, per key of `done`, its `done` version and every older one, by literal
    (erasure_id, source_uri, version): FINAL then never answers an older `waiting`
    version, and a version written above the `done` one (a wait reopened since) stays.
    Answers the versions deleted."""
    if not done:
        return 0
    client = _ch(ch)
    keys = sorted(done)
    with sequential_reads():
        rows = await query_all_sliced(
            client,
            f"SELECT erasure_id, source_uri, version FROM {TABLE} "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND (erasure_id, source_uri) IN {keys:Array(Tuple(UUID, String))}",
            {"org": org, "ns": namespace, "keys": keys},
            "keys",
        )
    triples = sorted(
        (str(r["erasure_id"]), str(r["source_uri"]), int(r["version"]))
        for r in rows
        if int(r["version"]) <= done.get((str(r["erasure_id"]), str(r["source_uri"])), -1)
    )
    with governance_journal.not_journalled("store.settled"):
        for part in ch_params.chunks(triples):
            await delete_scoped(
                TABLE,
                org=org,
                scope_where=(
                    "namespace = {ns:String} AND (erasure_id, source_uri, version) "
                    "IN {rows:Array(Tuple(UUID, String, UInt64))}"
                ),
                params={"ns": namespace, "rows": list(part)},
                ch=client,
            )
    return len(triples)


async def waiting_versions(*, days: int, ch: _CHClient | None = None) -> dict[tuple[str, str], int]:
    """Every (org, namespace) holding a waiting row or a `done` row finished more than
    `days` ago, with its newest version: the release leg's discovery. No FINAL: a stale
    version only adds a namespace whose read is empty. Paged by the key until a short
    page."""
    out: dict[tuple[str, str], int] = {}
    after = ("", "")
    while True:
        rows = await _ch(ch).query_all(
            f"SELECT org, namespace, max(version) AS v FROM {TABLE} "
            "WHERE (state = 'waiting' OR (state = 'done' "
            "AND finished_at < now64(3) - INTERVAL {days:UInt16} DAY)) "
            "AND (org, namespace) > ({a_org:String}, {a_ns:String}) "
            "GROUP BY org, namespace ORDER BY org, namespace LIMIT {page:UInt32}",
            {
                "days": days,
                "a_org": after[0],
                "a_ns": after[1],
                "page": WAIT_KEYS_PAGE,
            },
        )
        for r in rows:
            out[(str(r["org"]), str(r["namespace"]))] = int(r["v"])
        if len(rows) < WAIT_KEYS_PAGE:
            return out
        after = (str(rows[-1]["org"]), str(rows[-1]["namespace"]))


# The scope types whose release runs an erasure's document steps, which delete rows of
# `loom.documents` (`server.erasure.app.hold_waits.RELEASE_RUNNERS`): a namespace's, a
# namespace list's and a user's runners, and a label reach's (`label_reach.WAIT_SCOPE`),
# which takes whole the documents it reached in other namespaces through those steps.
DOCUMENT_SCOPES: Final = ("namespace", "namespace_list", "user_id", "label_reached")


async def released_since(
    since: datetime,
    *,
    org: str | None = None,
    after: tuple[str, str, str, str] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows of `DOCUMENT_SCOPES` whose release finished (`done`) at or after `since`
    (naive UTC), of one org or of every org, in key order after `after`
    (org, namespace, erasure_id, source_uri), at most `limit`: their key, scope type and
    user. A row stays 90 days after it finished, past its saga's ledger row, which it
    does not read. As a decision, sequentially consistent: the answer picks what
    `loom erasure-re-verify` deletes."""
    where = (
        "state = 'done' AND finished_at >= {since:DateTime64(3)} "
        "AND scope_type IN {scopes:Array(String)}"
    )
    params: dict[str, Any] = {"since": since, "scopes": list(DOCUMENT_SCOPES), "n": limit}
    if org:
        where += " AND org = {org:String}"
        params["org"] = org
    if after:
        where += (
            " AND (org, namespace, erasure_id, source_uri) > "
            "({a_org:String}, {a_ns:String}, {a_id:UUID}, {a_uri:String})"
        )
        params |= {"a_org": after[0], "a_ns": after[1], "a_id": after[2], "a_uri": after[3]}
    with sequential_reads(), decision_reads():
        rows = await _ch(ch).query_all(
            "SELECT org, namespace, erasure_id, source_uri, scope_type, user_id "
            f"FROM {TABLE} FINAL WHERE {where} "
            "ORDER BY org, namespace, erasure_id, source_uri LIMIT {n:UInt32}",
            params,
        )
    return _texts(rows)


async def hold_counts(
    org: str, erasure_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The rows of the erasures, any state, and their turns, per (erasure, namespace,
    state, recorded source, recorded holds): what `erasure.status` and `erasure.list`
    count their hold fields from, one row per group, never one per document. A person
    erasure's derived documents (`DERIVED_SCOPES`) are left out: they wait apart."""
    if not erasure_ids:
        return []
    rows = await query_all_sliced(
        _ch(ch),
        "SELECT erasure_id, namespace, state, source_name, hold_ids, "
        f"count() AS documents, sum(turns) AS turns FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND erasure_id IN {ids:Array(UUID)} "
        f"AND {_NOT_DERIVED} "
        "GROUP BY erasure_id, namespace, state, source_name, hold_ids",
        {"org": org, "ids": list(erasure_ids), "derived": list(DERIVED_SCOPES)},
        "ids",
    )
    return _texts(rows)


async def wait_states(
    org: str,
    erasure_ids: Sequence[str],
    namespaces: Sequence[str],
    doc_keys: Collection[bytes],
    *,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str, bool]]:
    """(erasure_id, namespace, source_uri, waiting) of each row of the erasures in
    `namespaces`, any scope and state, whose address's content shard key is one of
    `doc_keys` (`content_seal.doc_address`): the documents whose shard waits the erasure's
    hold fields leave to these rows (`hold_waits.shard_waits`), one row a document."""
    if not erasure_ids or not namespaces or not doc_keys:
        return []
    with sequential_reads():
        rows = await query_all_sliced(
            _ch(ch),
            "SELECT erasure_id, namespace, source_uri, state = 'waiting' AS waiting "
            f"FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace IN {namespaces:Array(String)} AND erasure_id IN {ids:Array(UUID)} "
            f"AND {DOC_KEY_SQL} IN {{keys:Array(String)}}",
            {
                "org": org,
                "ids": sorted(set(erasure_ids)),
                "namespaces": sorted(set(namespaces)),
                "keys": sorted({k.hex().upper() for k in doc_keys}),
            },
            "keys",
        )
    return [
        (str(r["erasure_id"]), str(r["namespace"]), str(r["source_uri"]), bool(r["waiting"]))
        for r in rows
    ]


async def derived_wait_counts(
    org: str,
    erasure_ids: Sequence[str],
    *,
    kept: str,
    per_item: str,
    held_apart: Collection[tuple[str, bytes]] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """How many rows of these person erasures' derived documents a hold kept from being
    erased whole (`speaker_derived`), any state, fall in each group of erasure, namespace,
    `done`, whether their decision keys hold `kept`, and `per_item`, the first of them
    that starts with `per_item` ('' for none): one row a group, never one a document. A
    done row of (namespace, content shard key) of `held_apart`, a document whose shard
    wait still waits, is left to that wait."""
    if not erasure_ids:
        return []
    apart = ""
    params: dict[str, Any] = {
        "org": org,
        "ids": sorted(set(erasure_ids)),
        "erase": DERIVED_ERASE,
        "kept": kept,
        "per_item": per_item,
    }
    if held_apart:
        apart = (
            f" AND NOT (state = 'done' AND (namespace, {DOC_KEY_SQL})"
            " IN {apart:Array(Tuple(String, String))})"
        )
        params["apart"] = sorted({(ns, k.hex().upper()) for ns, k in held_apart})
    with sequential_reads():
        rows = await query_all_sliced(
            _ch(ch),
            "SELECT erasure_id, namespace, state = 'done' AS done,"
            " has(decision_keys, {kept:String}) AS kept,"
            " arrayFirst(k -> startsWith(k, {per_item:String}), decision_keys) AS per_item,"
            f" count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}}"
            f" AND erasure_id IN {{ids:Array(UUID)}} AND scope_type = {{erase:String}}{apart}"
            " GROUP BY erasure_id, namespace, done, kept, per_item"
            " ORDER BY erasure_id, namespace, done, kept, per_item",
            params,
            "ids",
        )
    return _texts([dict(r) for r in rows])


async def derived_waiting(
    org: str,
    erasure_id: str,
    namespaces: Sequence[str],
    *,
    per_item: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """The first `limit` (namespace, address) pairs, in that order, of the erasure's
    derived documents in `namespaces` a hold still keeps from being erased whole, less
    those with a decision key that starts with `per_item`."""
    if not namespaces:
        return []
    with sequential_reads():
        rows = await _ch(ch).query_all(
            f"SELECT namespace, source_uri FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace IN {ns:Array(String)} AND erasure_id = {id:UUID}"
            " AND scope_type = {erase:String} AND state != 'done'"
            " AND NOT arrayExists(k -> startsWith(k, {per_item:String}), decision_keys)"
            " ORDER BY namespace, source_uri LIMIT {lim:UInt32}",
            {
                "org": org,
                "ns": sorted(set(namespaces)),
                "id": erasure_id,
                "erase": DERIVED_ERASE,
                "per_item": per_item,
                "lim": limit,
            },
        )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


async def waiting_rows_held_otherwise(
    org: str,
    erasure_ids: Sequence[str],
    namespaces: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The waiting rows of the erasures in `namespaces` that an active hold of their
    namespace keeps otherwise than through the source they recorded: at a `document`
    target, through another `source:` tag of their head when no hold targets the recorded
    source, or in the document set of a `repository` target, whose rows record no source.
    The holds are read inside the statement, so only the namespaces are bound."""
    if not erasure_ids or not namespaces:
        return []
    rows = await query_all_sliced(
        _ch(ch),
        "SELECT erasure_id, namespace, source_uri, source_name, hold_ids, turns "
        f"FROM {TABLE} FINAL WHERE org = {{org:String}} AND erasure_id IN {{ids:Array(UUID)}} "
        "AND namespace IN {held_ns:Array(String)} AND state = 'waiting' "
        f"AND {_NOT_DERIVED} "
        "AND ((namespace, source_uri) IN (SELECT namespace, value FROM "
        f"({HELD_TARGETS_SQL}) WHERE kind = 'document') "
        "OR ((namespace, source_name) NOT IN (SELECT namespace, value FROM "
        f"({HELD_TARGETS_SQL}) WHERE kind = 'source') "
        f"AND (namespace, source_uri) IN ({HELD_DOCUMENTS_SQL})))",
        {
            **await held_params_of(org, sorted(set(namespaces)), ch=ch),
            "ids": list(erasure_ids),
            "derived": list(DERIVED_SCOPES),
        },
        "ids",
    )
    return _texts(rows)


async def released_vectors_left(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    user_id: str = "",
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Vector rows of `uris` still stored in the document index's build staging table
    and in its graph tables (`CHUNK_COPIES`, read in that order), per address, of
    `user_id`'s chunks only when given (what a user's runner deleted): counted after a
    rebuild. A decision read: an address with none left finishes its wait row."""
    if not uris:
        return {}
    mine = " AND user_id = {uid:String}" if user_id else ""
    where = (
        "org = {org:String} AND namespace = {ns:String} "
        f"AND source_uri IN {{uris:Array(String)}}{mine}"
    )
    params = {"org": org, "ns": namespace, "uris": list(uris), "uid": user_id}
    left: dict[str, int] = {}
    with sequential_reads(), decision_reads():
        for tables in CHUNK_COPIES:
            rows = await query_all_sliced(
                _ch(ch),
                "SELECT source_uri, count() AS n FROM "
                f"({vector_rows_sql('source_uri', where, tables)}) GROUP BY source_uri",
                params,
                "uris",
            )
            for r in rows:
                uri = str(r["source_uri"])
                left[uri] = left.get(uri, 0) + int(r["n"])
    return left


async def visible_namespaces(
    names: Sequence[str], where: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> set[str]:
    """Of `names`, those an org-wide view's filter (`every_namespace_scope`: a fragment
    with a leading AND over a `namespace` column) admits, evaluated as every org-wide
    read evaluates it."""
    if not names:
        return set()
    rows = await _ch(ch).query_all(
        "SELECT namespace FROM (SELECT arrayJoin({names:Array(String)}) AS namespace) "
        f"WHERE 1{where}",
        params={**params, "names": list(names)},
    )
    return {str(r["namespace"]) for r in rows}
