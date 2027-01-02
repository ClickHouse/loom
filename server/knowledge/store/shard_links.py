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

from collections.abc import Sequence
from typing import Any, cast

from server.core import content_directory, label_scope, request_work
from server.core.naming import shadow_name_sql
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.document_links import Kind
from server.knowledge.store import shard_tables
from server.knowledge.store.document_links import DerivedSource, LinkRow
from server.knowledge.store.shard_tables import Joined

_TABLE = "document_links"
_LIVE_EDGE = " AND tombstoned_at IS NULL"
# A `LinkRow`'s columns, which a shard's row holds as main's does.
_LINK_COLUMNS = tuple(LinkRow.__annotations__)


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


__all__ = ["derived_sources", "naming", "replaced"]
