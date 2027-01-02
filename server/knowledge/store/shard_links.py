"""The joined reads of `document_links` (`server/knowledge/store/document_links.py`) on
content namespaces' shards, each answering as main's does under the Postgres authority: the
edges a document declares, read beside its newest landed head (`shard_tables`). No op,
worker, boot step or CLI command calls them until the content tier's switch routes those
reads here.

An edge and its reverse row sit on the shard of the document that declares it, so a read by
target (`naming`, `replaced`) reads every content namespace of the org by the reverse rows'
target range, as a whole-org search does. A namespace it leaves out, restoring or being
dropped, refuses it only when the caller reads it (a target's namespace, or one its scopes
read); another's edges are passed over, as a whole-org search passes over its passages.
Where main's statement nests the replaced documents in the statement that lists them
(`document_links.replaced_targets_sql`), the shard twin answers their addresses, for a list
to leave out.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, cast
from uuid import UUID

from server.core import content_directory, label_scope, request_work
from server.core.naming import shadow_name_sql
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.document_links import Kind
from server.knowledge.store import shard_tables
from server.knowledge.store.document_links import DERIVED_FROM, Declaring, DerivedSource, LinkRow
from server.knowledge.store.shard_tables import Joined

_TABLE = "document_links"
_TARGETS = "document_link_targets"
_LIVE_EDGE = " AND tombstoned_at IS NULL"
# A `LinkRow`'s columns, which a shard's row holds as main's does.
_LINK_COLUMNS = tuple(LinkRow.__annotations__)


def _uuid_order(value: Any) -> tuple[int, int]:
    """A UUID's place in ClickHouse's order, which compares its second half first."""
    n = UUID(str(value)).int
    return n & (2**64 - 1), n >> 64


def _link(j: Joined) -> LinkRow:
    """An edge as main reads it: the UUID as text."""
    row = {c: j.row[c] for c in _LINK_COLUMNS}
    row |= {"org": j.entry.org, "namespace": j.entry.namespace, "edge_id": str(row["edge_id"])}
    return cast(LinkRow, row)


async def _org_namespaces(org: str) -> list[str]:
    """Every content namespace of the org, in name order."""
    return sorted(e.namespace for e in await content_directory.org_entries(org))


async def derived_sources(
    org: str,
    namespace: str,
    *,
    after: tuple[str, str] | None,
    limit: int,
    source_uri: str = "",
) -> list[DerivedSource]:
    """`document_links.derived_sources`: each live `derived_from` edge of a live document
    the request's label scope admits and the source it names, whatever the edge's stored
    state, after `after` (source_uri, edge id as text) in that order, at most `limit`. The
    request's store figures are held back by its scope as main's read holds them back
    (`request_work.decided_scope`)."""
    scope = await request_work.decided_scope(org, [namespace])
    params: dict[str, Any] = {"limit": int(limit)}
    head_where = " AND " + label_scope.namespaces_sql(scope, params, alias="h")
    if source_uri:
        head_where += " AND h.source_uri = {uri:String}"
        params["uri"] = source_uri
    where = " AND kind = 'derived_from'" + _LIVE_EDGE
    if after is not None:
        where += " AND (source_uri, toString(edge_id)) > ({a_uri:String}, {a_edge:String})"
        params["a_uri"], params["a_edge"] = after
    edges = await shard_tables.joined(
        org,
        label_scope.read_names(scope),
        _TABLE,
        ("source_uri", "edge_id", "target_namespace", "target_uri", "target_key"),
        where=where + (shard_tables.addressed(params, [source_uri]) if source_uri else ""),
        head_where=head_where,
        tail="ORDER BY t.source_uri, toString(t.edge_id) LIMIT {limit:UInt32}",
        params=params,
    )
    found = sorted(
        (
            str(e.row["source_uri"]),
            str(e.row["edge_id"]),
            str(e.row["target_namespace"]),
            str(e.row["target_uri"]),
            int(e.row["target_key"]) == 0,
        )
        for e in edges
    )
    return [
        DerivedSource(
            source_uri=uri, edge_id=edge, target_namespace=ns, target_uri=target, scrubbed=gone
        )
        for uri, edge, ns, target, gone in found[:limit]
    ]


# The live replaces edges naming a namespace of `rp_names`, read by the reverse rows' range.
_REPLACING = (
    " AND kind = 'replaces' AND target_namespace IN {rp_names:Array(String)}"
    + _LIVE_EDGE
    + " AND (ns_id, doc_key, kind, edge_id) IN (SELECT ns_id, doc_key, kind, edge_id "
    "FROM document_link_targets WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND target_namespace IN {rp_names:Array(String)} AND kind = 'replaces'" + _LIVE_EDGE + ")"
)
# The edges whose reverse row names one of the keys asked for, of the statement's kind.
_NAMED = (
    " AND kind = {kind:String} AND (target_namespace, target_uri) IN "
    "{targets:Array(Tuple(String, String))} AND (ns_id, doc_key, kind, edge_id) IN ("
    "SELECT ns_id, doc_key, kind, edge_id FROM document_link_targets "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND (target_namespace, target_key) IN {keys:Array(Tuple(String, UInt64))} "
    "AND kind = {kind:String}<live>)"
)


async def naming(
    org: str,
    targets: Sequence[tuple[str, str]],
    *,
    kind: Kind,
    limit: int | None,
    include_ended: bool = False,
    declared_under: Sequence[label_scope.LabelScope] | None = None,
) -> list[LinkRow]:
    """`document_links.naming`: the live edges of `kind` (every one with `include_ended`)
    whose newest version names one of `targets`, the exact address matched, of documents
    whose newest landed head is live or deleted, at most `limit` (every one with None), in
    (namespace, address, edge id) order. With `declared_under`, only the edges whose
    declaring document's newest head one of those scopes admits. A namespace left out
    refuses the read when it is a target's or one of those scopes reads it."""
    wanted = sorted(set(targets))
    if not wanted or limit == 0:
        return []
    live = "" if include_ended else _LIVE_EDGE
    params: dict[str, Any] = {
        "kind": kind,
        "targets": wanted,
        "keys": [(ns, rules.target_key(org, ns, uri)) for ns, uri in wanted],
    }
    head_where = ""
    needed = {ns for ns, _ in wanted}
    if declared_under is not None:
        admitted = " OR ".join(
            label_scope.namespaces_sql(scope, params, prefix=f"dc{i}", alias="h")
            for i, scope in enumerate(declared_under)
        )
        head_where = f" AND ({admitted or '0'})"
        needed |= {n for scope in declared_under for n in label_scope.read_names(scope)}
    edges = await shard_tables.joined(
        org,
        await _org_namespaces(org),
        _TABLE,
        _LINK_COLUMNS,
        where=_NAMED.replace("<live>", live) + live,
        head_where=head_where,
        params=params,
        deleted=True,
        needed=needed,
    )
    found = sorted(
        (_link(e) for e in edges), key=lambda r: (r["namespace"], r["source_uri"], r["edge_id"])
    )
    return found if limit is None else found[:limit]


async def replaced(org: str, scope: label_scope.LabelScope) -> set[tuple[str, str]]:
    """`document_links.replaced_targets_sql`'s documents: the (namespace, address) of each
    document under the names `scope` reads (`label_scope.read_names`) that a live replaces
    edge names by the name it is stored under, counting only an edge whose declaring
    document's newest head `scope`'s condition admits, or one of another namespace that no
    label hides: not a target, not a shadow, with no removal entry. The replacer's liveness
    is not read, as main's is not. A namespace left out refuses the read when `scope` reads
    it."""
    names = label_scope.read_names(scope)
    if not names:
        return set()
    params: dict[str, Any] = {"rp_names": names, "rp_targets": list(scope.targets or ())}
    admitted = label_scope.namespaces_sql(scope, params, prefix="rp", alias="h")
    plain = (
        "(NOT has({rp_targets:Array(String)}, h.namespace)"
        f" AND NOT {shadow_name_sql('h.namespace')} AND empty(h.reach_removed))"
    )
    edges = await shard_tables.joined(
        org,
        await _org_namespaces(org),
        _TABLE,
        ("target_namespace", "target_uri"),
        where=_REPLACING,
        head_where=f" AND ({admitted} OR {plain})",
        params=params,
        deleted=True,
        needed=names,
    )
    return {(str(e.row["target_namespace"]), str(e.row["target_uri"])) for e in edges}


async def of_documents(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    kinds: Collection[Kind] = DERIVED_FROM,
    include_ended: bool = False,
) -> list[LinkRow]:
    """`document_links.of_documents`: the edges of `kinds` that `docs` declare (their live
    ones, or every edge's newest version with `include_ended`), read by key, of documents
    whose newest landed head is live or deleted."""
    wanted = sorted(set(docs))
    if not wanted:
        return []
    params: dict[str, Any] = {"kinds": sorted(kinds)}
    rows, head = shard_tables.at_keys(params, wanted)
    live = "" if include_ended else _LIVE_EDGE
    edges = await shard_tables.joined(
        org,
        sorted({ns for ns, _ in wanted}),
        _TABLE,
        _LINK_COLUMNS,
        where=" AND kind IN {kinds:Array(String)}" + live + rows,
        head_where=head,
        params=params,
        deleted=True,
    )
    return [_link(e) for e in edges]


# A reverse row's declaring key past the cursor, compared column by column.
_PAST_KEY = " AND (namespace, source_uri, edge_id) > ({a_ns:String}, {a_uri:String}, {a_edge:UUID})"


async def reverse_keys(
    org: str,
    targets: Sequence[tuple[str, str]],
    *,
    kind: Kind,
    per_target: int,
    after: Declaring | None = None,
) -> dict[tuple[str, str], list[Declaring]]:
    """`document_links.reverse_keys`: of each of `targets`, the first `per_target` keys of
    `kind` the reverse rows file under its target key, in key order (past `after` when
    given), decided on the reverse rows' own live versions, of declaring documents whose
    newest landed head is live or deleted. Two addresses with one target key take the same
    keys. Every shard answers its first `per_target` of each target key, and the twin keeps
    the first of theirs in main's order: by declaring document, then edge id as ClickHouse
    orders a UUID."""
    named: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for t in sorted(set(targets)):
        named.setdefault((t[0], rules.target_key(org, *t)), []).append(t)
    out: dict[tuple[str, str], list[Declaring]] = {t: [] for ts in named.values() for t in ts}
    if not named:
        return out
    params: dict[str, Any] = {"keys": sorted(named), "kind": kind, "each": int(per_target)}
    past = ""
    if after is not None:
        past = _PAST_KEY
        params["a_ns"], params["a_uri"], params["a_edge"] = after
    rows = await shard_tables.joined(
        org,
        await _org_namespaces(org),
        _TARGETS,
        ("target_namespace", "target_key", "namespace", "source_uri", "edge_id"),
        where=" AND (target_namespace, target_key) IN {keys:Array(Tuple(String, UInt64))}"
        " AND kind = {kind:String}" + _LIVE_EDGE + past,
        tail="ORDER BY target_namespace, target_key, namespace, source_uri, edge_id "
        "LIMIT {each:UInt32} BY target_namespace, target_key",
        params=params,
        deleted=True,
        needed={ns for ns, _ in named},
    )
    # Main's order within a target: by declaring document, then edge id.
    by_key: dict[tuple[str, int], list[Declaring]] = {}
    ordered = sorted(
        rows,
        key=lambda r: (
            str(r.row["namespace"]),
            str(r.row["source_uri"]),
            _uuid_order(r.row["edge_id"]),
        ),
    )
    for r in ordered:
        key = (str(r.row["target_namespace"]), int(r.row["target_key"]))
        found = by_key.setdefault(key, [])
        if len(found) < per_target:
            found.append((str(r.row["namespace"]), str(r.row["source_uri"]), str(r.row["edge_id"])))
    for key, ts in named.items():
        for t in ts:
            out[t] = list(by_key.get(key, ()))
    return out


async def edges_at(
    org: str, keys: Mapping[tuple[str, str], Sequence[Declaring]], *, kind: Kind
) -> list[LinkRow]:
    """`document_links.edges_at`: the live edges of `kind` at the keys `reverse_keys` took
    for each target whose newest version names that target by its exact address, read by
    the declaring documents' keys."""
    wanted = {(t, k) for t, ks in keys.items() for k in ks}
    if not wanted:
        return []
    docs = sorted({(ns, uri) for _, (ns, uri, _) in wanted})
    params: dict[str, Any] = {"kind": kind, "edges": sorted({e for _, (_, _, e) in wanted})}
    rows, head = shard_tables.at_keys(params, docs)
    edges = await shard_tables.joined(
        org,
        sorted({ns for ns, _ in docs}),
        _TABLE,
        _LINK_COLUMNS,
        where=" AND kind = {kind:String} AND edge_id IN {edges:Array(UUID)}" + _LIVE_EDGE + rows,
        head_where=head,
        params=params,
        deleted=True,
    )
    found = [_link(e) for e in edges]
    return [
        e
        for e in found
        if (
            (e["target_namespace"], e["target_uri"]),
            (e["namespace"], e["source_uri"], e["edge_id"]),
        )
        in wanted
    ]


async def resting_pages(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    limit: int,
    after: tuple[str, str] | None = None,
) -> list[tuple[str, str]]:
    """`document_links.resting_pages`: (namespace, source_uri) of the documents with a live
    rests_on edge to any of the decisions `keys` of `namespace`, in that order, at most
    `limit`, past `after` when given: decided on the reverse rows' live versions, of
    declaring documents whose newest landed head is live or deleted."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "ns_t": namespace,
        "tk": sorted({rules.target_key(org, namespace, k) for k in keys}),
        "lim": int(limit),
    }
    past = ""
    if after is not None:
        past = " AND (namespace, source_uri) > ({a_ns:String}, {a_uri:String})"
        params["a_ns"], params["a_uri"] = after
    rows = await shard_tables.joined(
        org,
        await _org_namespaces(org),
        _TARGETS,
        ("namespace", "source_uri"),
        where=" AND target_namespace = {ns_t:String} AND target_key IN {tk:Array(UInt64)}"
        " AND kind = 'rests_on'" + _LIVE_EDGE + past,
        tail="ORDER BY namespace, source_uri LIMIT 1 BY namespace, source_uri LIMIT {lim:UInt32}",
        params=params,
        deleted=True,
        needed={namespace},
    )
    found = sorted({(str(r.row["namespace"]), str(r.row["source_uri"])) for r in rows})
    return found[:limit]


__all__ = [
    "derived_sources",
    "edges_at",
    "naming",
    "of_documents",
    "replaced",
    "resting_pages",
    "reverse_keys",
]
