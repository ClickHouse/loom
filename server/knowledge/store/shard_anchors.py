"""The joined reads of `document_anchors` (`server/knowledge/store/document_anchors.py`) on
content namespaces' shards that the routed reads serve, each answering as main's does under
the Postgres authority: an outline's anchor rows (`anchor_views.read`) and the tracking
sections of a list's or a search's page (`marks_read.marks_for`), read by key beside each
document's newest landed head (`shard_tables`). No op, worker, boot step or CLI command
calls them until the content tier's switch routes those reads here.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast

from server.knowledge.domain.anchor_rows import ANCHOR_COLS, AnchorRow
from server.knowledge.domain.content_cutover import SEALED_COLUMNS
from server.knowledge.store import shard_tables
from server.knowledge.store.document_anchors import ROWS_PER_DOCUMENT, TRACKING_MAX

_TABLE = "document_anchors"
# A row's columns as `AnchorRow` holds them, a sealed one by its stored name.
_COLUMNS = tuple(f"{c}_enc" if c in SEALED_COLUMNS[_TABLE] else c for c in ANCHOR_COLS)


async def for_documents(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    code_namespaces: Sequence[str],
    with_tombstones: bool = True,
) -> dict[str, list[AnchorRow]]:
    """`document_anchors.for_documents`: source_uri -> the anchor rows of each of `uris` in
    `code_namespaces` ('' too: rows that never found a repository), tombstones included
    unless `with_tombstones` is off, read by key of documents whose newest landed head is
    live or deleted, as main reads them whatever their document's state. Live rows come
    first, so main's bound only ever drops tombstones."""
    wanted = sorted(set(uris))
    if not wanted or not code_namespaces:
        return {}
    params: dict[str, Any] = {"cns": sorted(set(code_namespaces))}
    rows, head = shard_tables.at_keys(params, [(namespace, uri) for uri in wanted])
    live = "" if with_tombstones else " AND tombstoned_at IS NULL"
    found = await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        _COLUMNS,
        where=" AND code_namespace IN {cns:Array(String)}" + live + rows,
        head_where=head,
        params=params,
        deleted=True,
    )
    found.sort(key=lambda r: r.row["tombstoned_at"] is not None)
    out: dict[str, list[AnchorRow]] = defaultdict(list)
    for r in found[: ROWS_PER_DOCUMENT * len(wanted)]:
        out[str(r.row["source_uri"])].append(cast(AnchorRow, r.row))
    return dict(out)


async def tracking_of(
    org: str, code_namespaces: Sequence[str], docs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """`document_anchors.tracking_of`: (namespace, source_uri) -> one row per section of
    each of `docs` that holds a tracking anchor in `code_namespaces`: `section_key`,
    `section_path`, and the repositories (`repo_ids`, `code_namespaces`, each sorted) of
    its tracking anchors, at most main's bound of sections. A tracking anchor is live,
    resolved by a reader, follows code, was resolved at least once and is not muted. A
    section path is sealed, so the rows are grouped here."""
    wanted = sorted(set(docs))
    cns = sorted(set(code_namespaces))
    if not wanted or not cns:
        return {}
    params: dict[str, Any] = {"cns": cns}
    rows, head = shard_tables.at_keys(params, wanted)
    found = await shard_tables.joined(
        org,
        sorted({ns for ns, _ in wanted}),
        _TABLE,
        (
            "source_uri",
            "section_key",
            "section_path_enc",
            "code_namespace",
            "path",
            "qualified_name",
            "anchor_key",
            "repo_id",
        ),
        where=" AND code_namespace IN {cns:Array(String)} AND tombstoned_at IS NULL"
        " AND resolvable = 1 AND tracks = 1 AND qualified_name != '*' AND muted_at IS NULL" + rows,
        head_where=head,
        params=params,
        deleted=True,
    )
    sections: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in found:
        key = (r.entry.namespace, str(r.row["source_uri"]), str(r.row["section_key"]))
        section = sections.setdefault(
            key,
            {
                "namespace": key[0],
                "source_uri": key[1],
                "section_key": key[2],
                "section_path": r.row["section_path"],
                "repo_ids": set(),
                "code_namespaces": set(),
            },
        )
        section["repo_ids"].add(str(r.row["repo_id"]))
        section["code_namespaces"].add(str(r.row["code_namespace"]))
    out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for key in sorted(sections)[:TRACKING_MAX]:
        section = sections[key]
        section["repo_ids"] = sorted(section["repo_ids"])
        section["code_namespaces"] = sorted(section["code_namespaces"])
        out[key[0], key[1]].append(section)
    return dict(out)


__all__ = ["for_documents", "tracking_of"]
