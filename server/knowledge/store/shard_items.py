"""The reads of `server/knowledge/store/item_links.py` over content namespaces' shards, each
answering as main's does under the Postgres authority: the candidates of a `not_linked`
filter, read from the live heads (`shard_reads.newest_heads`), and a writer's derivation
records, read beside each document's newest landed head (`shard_tables`). No op, worker,
boot step or CLI command calls them until the content tier's switch routes those reads
here.

A head carries no mirror's access keys, so a candidate read over mirrors does not narrow
by the reader's keys (`CandidateFilter.access_keys`): it keeps more candidates, which the
reader's check decides, as a filter the candidates answer more widely does.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from server.core import label_scope, request_work
from server.core.tag_sql import tag_where
from server.knowledge.store import documents, shard_tables
from server.knowledge.store.item_links import CandidateFilter, Derivation
from server.knowledge.store.shard_reads import newest_heads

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


def _candidate_terms(f: CandidateFilter, params: dict[str, Any]) -> list[str]:
    """`item_links._candidate_terms` over a live head: the head's write time, date,
    creation time and source kind in place of main's row and metadata, and no mirror's
    access keys."""
    where: list[str] = []
    if homes := documents.source_homes_term(params, f.source_homes):
        where.append(homes)
    if f.tags is not None:
        where.append(tag_where(f.tags, params))
    if prefixes := documents.prefix_term(params, f.uri_prefixes):
        where.append(prefixes)
    if f.source_tags:
        where.append("hasAny(tags, {w_source_tags:Array(String)})")
        params["w_source_tags"] = list(f.source_tags)
    for side, op in (("since", ">="), ("until", "<=")):
        if f.dated is not None and (bound := getattr(f.dated, side)) is not None:
            arms = [f"dated_at {op} {{w_dated_{side}:DateTime}}", "dated_at = ingested_at"]
            if f.created_kinds:
                arms.append(
                    "(toString(source_kind) IN {w_kinds:Array(String)} "
                    f"AND created_at {op} {{w_dated_{side}:DateTime}})"
                )
                params["w_kinds"] = list(f.created_kinds)
            where.append(f"({' OR '.join(arms)})")
            params[f"w_dated_{side}"] = bound
        if f.created is not None and (bound := getattr(f.created, side)) is not None:
            where.append(f"(created_at IS NULL OR created_at {op} {{w_created_{side}:DateTime}})")
            params[f"w_created_{side}"] = bound
    return where


async def witness_candidates(
    org: str,
    f: CandidateFilter,
    *,
    after: tuple[str, str],
    n: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """`item_links.witness_candidates`: the next `n` live documents of `f` in (namespace,
    source_uri) order after `after`, with the columns a reader's check reads, under the
    request's label scope over `f.namespaces`, less the copies `exclude` leaves out. Each
    shard answers its first `n`; the answer is the first `n` of theirs. The request's
    store figures are held back by its scope (`request_work.decided_scope`)."""
    if not f.namespaces:
        return []
    params: dict[str, Any] = {"w_ns": after[0], "w_uri": after[1], "n": int(n)}
    label = await request_work.decided_scope(org, f.namespaces)
    where = [
        "state = 'live'",
        label_scope.namespaces_sql(label, params, prefix="wl"),
        "(namespace, source_uri) > ({w_ns:String}, {w_uri:String})",
        *_candidate_terms(f, params),
    ]
    if exclude is not None and (withheld := exclude(params)):
        where.append(withheld)
    columns = ", ".join(_CANDIDATE)
    sql = (
        f"WITH {newest_heads('{owned}', extra=('input_namespaces',))} "
        f"SELECT 1 AS found, ns_id, {columns} FROM h WHERE {' AND '.join(where)} "
        "ORDER BY namespace, source_uri LIMIT {n:UInt32}"
    )
    found = await shard_tables.read(
        org, label_scope.read_names(label), f"{shard_tables.HEADS} {sql}", params
    )
    rows = sorted(
        ({c: r[c] for c in _CANDIDATE} for r in found.all_rows()),
        key=lambda r: (str(r["namespace"]), str(r["source_uri"])),
    )
    return rows[:n]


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


__all__ = ["derivation_totals", "derivations_by_prefix", "witness_candidates"]
