"""The reads of `server/knowledge/store/item_links.py` over content namespaces' shards, each
answering as main's does under the Postgres authority: the candidates of a `not_linked`
filter, read from the live heads (`shard_reads.newest_heads`), and a writer's derivation
records, read beside each document's newest landed head (`shard_tables`). No op, worker,
boot step or CLI command calls them until the content tier's switch routes those reads
here.

A head carries no mirror's access keys, so a candidate read over mirrors does not narrow by
the reader's keys (`CandidateFilter.access_keys`): it keeps more candidates, which the
reader's check decides, as a filter the candidates answer more widely does. The candidates
page by the shard's key, not main's address order, and judge a withhold on each head's own
address and tags (`Withheld.head_terms`), so no statement reads a cell table.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import content_directory, label_scope, request_work
from server.core.content_directory import Resolution
from server.knowledge.domain.access_groups import AccessScope, HeadTerms
from server.knowledge.domain.shard_reads import Window, merged
from server.knowledge.store import access_groups, shard_tables
from server.knowledge.store.item_links import CandidateFilter, Derivation, candidate_terms
from server.knowledge.store.shard_reads import newest_heads, past_key

_RECORDS = "item_derivations"
# The candidate columns a reader's check reads.
_CANDIDATE = (
    "namespace",
    "source_uri",
    "tags",
    "input_namespaces",
    "label_set_id",
    "reach_removed",
)
# The head rows a call's first window reads on each shard; each next window reads twice the
# last, up to `_WINDOW_MAX`. Not settings: they bound one statement's reads.
_WINDOW_FIRST: Final = 1_000
_WINDOW_MAX: Final = 64_000


@dataclass(frozen=True)
class CandidatePage:
    """A page of candidates in the shards' key order, and the key (ns_id, doc_key) the next
    page starts past: None once every shard's heads are read."""

    rows: list[dict[str, Any]]
    after: tuple[int, bytes] | None


def _key(row: Mapping[str, Any]) -> tuple[int, bytes]:
    return int(row["ns_id"]), bytes.fromhex(str(row["doc_key_hex"]))


async def witness_candidates(
    org: str,
    f: CandidateFilter,
    *,
    after: tuple[int, bytes] | None,
    n: int,
    withheld: Callable[[str], HeadTerms] | None = None,
) -> CandidatePage:
    """`item_links.witness_candidates`: the first `n` live documents of `f` past the shard
    key `after` (ns_id, doc_key), in the shards' key order, with the columns a reader's
    check reads, under the request's label scope over `f.namespaces`, less what `withheld`
    leaves out of each namespace read (`Withheld.ahead_of_legs().head_terms`). A page holds
    fewer than `n` only when the heads end, and then names no key to start past, so a
    reader reads until a page's `after` is None. Each statement reads a bounded window of
    head rows on each shard
    (docs/architecture/content-shards.md#the-twins-of-mains-other-reads). The request's store
    figures are held back by its scope (`request_work.decided_scope`)."""
    if not f.namespaces:
        return CandidatePage([], None)
    params: dict[str, Any] = {}
    label = await request_work.decided_scope(org, f.namespaces)
    names = label_scope.read_names(label)
    resolution = await content_directory.resolve(org, names)
    where = [
        "state = 'live'",
        label_scope.namespaces_sql(label, params, prefix="wl"),
        # A head holds the creation time and source kind plain, and no mirror's keys.
        *candidate_terms(
            f, params, created="created_at", source_kind="toString(source_kind)", access_keys=False
        ),
    ]
    if withheld is not None:
        terms = {e.ns_id: withheld(name) for name, e in resolution.placed.items()}
        if held := access_groups.withheld_sql(params, AccessScope(frozenset(), terms)):
            where.append(held)
    rows: list[Mapping[str, Any]] = []
    window = _WINDOW_FIRST
    while True:
        found, cut = await _window(
            org, names, resolution, " AND ".join(where), params, after, window
        )
        rows += found
        if len(rows) >= n or cut is None:
            break
        after, window = cut, min(2 * window, _WINDOW_MAX)
    if len(rows) > n:
        rows, cut = rows[:n], _key(rows[n - 1])
    return CandidatePage([{c: r[c] for c in _CANDIDATE} for r in rows], cut)


async def _window(
    org: str,
    names: Sequence[str],
    resolution: Resolution,
    where: str,
    params: Mapping[str, Any],
    after: tuple[int, bytes] | None,
    window: int,
) -> tuple[list[Mapping[str, Any]], tuple[int, bytes] | None]:
    """The heads passing `where` among the next `window` head rows of each shard past
    `after`, in key order up to the cut, and the cut (`merged`): the newest head of each
    document those rows name is judged, so a statement reads at most `window` head rows
    and those documents' other versions on a shard."""
    bound = {**params, "window": window}
    past = past_key(bound, "doc_key", after, inclusive=False)
    keys = (
        "(SELECT groupArray((ns_id, doc_key)) FROM (SELECT ns_id, doc_key FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{past}{{owned}} "
        "ORDER BY org_id, ns_id, doc_key LIMIT {window:UInt32})) AS _w"
    )
    named = " AND (ns_id, doc_key) IN (SELECT x.1, x.2 FROM (SELECT arrayJoin(_w) AS x))"
    # Every row carries the shard's window: the head rows it read and the last one's key.
    edges = (
        "SELECT arrayJoin({ns:Array(UInt64)}) AS ns_id, length(_w) AS scanned, "
        "_w[-1].1 AS edge_ns, hex(_w[-1].2) AS edge_key"
    )
    columns = ", ".join(f"w.{c} AS {c}" for c in _CANDIDATE)
    sql = (
        f"WITH {keys}, {newest_heads(named, extra=('input_namespaces',))} "
        "SELECT 1 AS found, e.ns_id AS ns_id, e.scanned AS scanned, e.edge_ns AS edge_ns, "
        "e.edge_key AS edge_key, w.passed AS passed, hex(w.doc_key) AS doc_key_hex, "
        f"{columns} FROM ({edges}) AS e LEFT JOIN (SELECT *, 1 AS passed FROM h "
        f"WHERE {where}) AS w ON w.ns_id = e.ns_id"
    )
    found = await shard_tables.read(
        org, names, f"{shard_tables.HEADS} {sql}", bound, resolution=resolution
    )
    # Only the namespaces read: one a shard reports dropping is in no entry (`Read.rows`).
    return merged([_shard_window(found.rows(shard), window) for shard in found.answers], _key)


def _shard_window(
    rows: Sequence[Mapping[str, Any]], window: int
) -> Window[tuple[int, bytes], Mapping[str, Any]]:
    """A shard's candidate window: its passing rows, the key of the last head row it read,
    and whether it read all `window` it could."""
    scanned = int(rows[0]["scanned"]) if rows else 0
    last = (int(rows[0]["edge_ns"]), bytes.fromhex(str(rows[0]["edge_key"]))) if scanned else None
    return Window([r for r in rows if int(r["passed"])], last, scanned >= window)


async def _records(org: str, namespace: str, prefix: str, columns: tuple[str, ...]) -> list[Any]:
    """The derivation records of `namespace`'s owners whose address starts with `prefix`,
    of documents whose newest landed head is live or deleted, as main reads them whatever
    their document's state."""
    if not prefix:
        raise ValueError("a derivation prefix reads one writer's owners; '' reads every one")
    found = await shard_tables.joined(
        org,
        [namespace],
        _RECORDS,
        columns,
        where=" AND startsWith(source_uri, {prefix:String})",
        params={"prefix": prefix},
        deleted=True,
    )
    return [j.row for j in found]


async def derivations_by_prefix(org: str, namespace: str, prefix: str) -> dict[str, Derivation]:
    """`item_links.derivations_by_prefix`: the derivation record of every owner of
    `namespace` whose address starts with `prefix`, by address."""
    rows = await _records(
        org, namespace, prefix, ("source_uri", "revision", "profile_digest", "state")
    )
    return {
        str(r["source_uri"]): Derivation(
            int(r["revision"]), str(r["profile_digest"]), str(r["state"])
        )
        for r in rows
    }


async def derivation_totals(
    org: str, namespace: str, prefix: str, digests: Collection[str]
) -> tuple[int, int]:
    """`item_links.derivation_totals`: (records, sum of their revisions) of the owners of
    `namespace` under `prefix` whose record is under one of `digests`, summed in the
    process over the records `derivations_by_prefix` reads."""
    rows = await _records(org, namespace, prefix, ("revision", "profile_digest"))
    wanted = set(digests)
    kept = [int(r["revision"]) for r in rows if str(r["profile_digest"]) in wanted]
    return len(kept), sum(kept)


__all__ = ["CandidatePage", "derivation_totals", "derivations_by_prefix", "witness_candidates"]
