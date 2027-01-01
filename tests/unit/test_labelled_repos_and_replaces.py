"""Two reads of side rows that hold no label column judge them by the documents they
belong to: the repositories a namespace's parse records are scoped to
(`document_parses.repos_of_namespaces`) are those of the documents the caller's label
scope admits under either name, and `exclude_replaced`
(`document_links.replaced_targets_sql`) leaves out a document stored under either name
that a replaces edge names, counting only an edge whose declaring document no label hides
from the caller. The statements run on clickhouse-local against the real tables, under a
loader that answers as the real one does: a scope of a target reads its shadow's readable
set and leaves out the target's rows that carry a removal the caller does not hold."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.domain.document_links import target_key
from server.knowledge.store import document_parses
from server.knowledge.store import documents as documents_repo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, OTHER = "acme", "docs", "other"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope over `NS`, as the real loader builds it: the shadow's readable
    set, and the target's removal the caller does not hold."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if NS not in names:
            return LabelScope(targets=names)
        return LabelScope(
            targets=names,
            shadows={SHADOW: (READ,)},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({READ, HIDDEN})},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


def _doc(
    namespace: str, uri: str, label: int = 0, removed: Sequence[str] = (), *, gone: bool = False
) -> str:
    """The document at the address, live, or the tombstone a delete or a move left when
    `gone`."""
    at = "toDateTime('2026-05-17 12:00:00', 'UTC')"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at, superseded_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label},"
        f" {list(removed)}, {at}, {at if gone else 'NULL'})"
    )


def _record(namespace: str, uri: str, repo: str) -> str:
    """The document's live parse record, stored under the name the document is, scoped
    to `repo`."""
    return (
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, repo_ids, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 1, 'h-{uri}', ['{repo}'], 1)"
    )


def _edge(n: int, at: tuple[str, str], replaced: tuple[str, str]) -> str:
    """A live replaces edge of the document at `at` naming the one at `replaced`."""
    return (
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        " declared_by, target_namespace, target_uri, target_key, state, version) VALUES"
        f" ('{ORG}', '{at[0]}', '{at[1]}', 'replaces', '00000000-0000-4000-8000-{n:012d}',"
        f" 'frontmatter', '{replaced[0]}', '{replaced[1]}', {target_key(ORG, *replaced)},"
        " 'live', 1)"
    )


def _local(*rows: str) -> LocalCH:
    return LocalCH(
        "SET enable_quantized_codec = 1",
        *(ddl(t) for t in ("documents", "chunks", "chunk_supersessions", "document_parses")),
        *(ddl(t) for t in ("document_links", "document_link_targets")),
        view("document_link_targets_mv"),
        *rows,
    )


# The documents each repository's record is of: two the caller is served, one under each
# name, and two it is not, one under each name, and the record a document moved into a set
# the caller does not read left under the target, live until the move's effects tombstone
# it. The hidden ones sort first, so a read that counts them shows them in a cut list too.
SCOPED = [
    _doc(NS, "m.md", gone=True),
    _record(NS, "m.md", "r0"),
    _doc(SHADOW, "m.md", HIDDEN),
    _doc(NS, "a.md"),
    _record(NS, "a.md", "r3"),
    _doc(SHADOW, "b.md", READ),
    _record(SHADOW, "b.md", "r4"),
    _doc(SHADOW, "c.md", HIDDEN),
    _record(SHADOW, "c.md", "r1"),
    _doc(NS, "d.md", removed=[REMOVAL]),
    _record(NS, "d.md", "r2"),
]


async def test_the_repositories_are_those_of_the_documents_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read binds the targets' records alone (a served labelled document's
    repository is left out, and a target document the scope hides counts), or binds the
    names alone (a hidden shadow document's repository is named). A scope with nothing to
    leave out still counts only a live document's record: the record a moved document left
    under the target names no repository for either scope."""
    ch = _local(*SCOPED)
    assert await document_parses.repos_of_namespaces(ORG, [NS], ch=ch) == ["r3", "r4"]
    # a cut list keeps the first the caller reads, by id
    assert await document_parses.repos_of_namespaces(ORG, [NS], limit=1, ch=ch) == ["r3"]

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", plain)
    assert await document_parses.repos_of_namespaces(ORG, [NS], ch=ch) == ["r2", "r3"]
    assert await document_parses.repos_of_namespaces(ORG, [NS], limit=1, ch=ch) == ["r2"]


# Replaces edges between documents under either name, served or hidden, and from other
# namespaces: (edge, declaring document, replaced document).
EDGES: list[tuple[int, tuple[str, str], tuple[str, str]]] = [
    (1, (SHADOW, "b.md"), (SHADOW, "e.md")),  # a served shadow document replaces another
    (2, (SHADOW, "c.md"), (NS, "f.md")),  # a hidden shadow document replaces a target's
    (3, (NS, "d.md"), (NS, "g.md")),  # a target document the scope hides replaces one
    (4, (SHADOW, "c.md"), (SHADOW, "h.md")),  # a hidden shadow document replaces a served one
    (5, (NS, "a.md"), (NS, "i.md")),  # a served target document replaces another
    (6, (OTHER, "new.md"), (NS, "j.md")),  # a plain document of another namespace
    (7, (naming.shadow_of(OTHER), "s.md"), (NS, "k.md")),  # another namespace's shadow
    (8, (OTHER, "held.md"), (NS, "l.md")),  # a document there that carries a removal
]
REPLACING = [
    _doc(NS, "a.md"),
    _doc(SHADOW, "b.md", READ),
    _doc(SHADOW, "c.md", HIDDEN),
    _doc(NS, "d.md", removed=[REMOVAL]),
    _doc(SHADOW, "e.md", READ),
    _doc(NS, "f.md"),
    _doc(NS, "g.md"),
    _doc(SHADOW, "h.md", READ),
    _doc(NS, "i.md"),
    _doc(NS, "j.md"),
    _doc(NS, "k.md"),
    _doc(NS, "l.md"),
    _doc(OTHER, "new.md"),
    _doc(naming.shadow_of(OTHER), "s.md", READ),
    _doc(OTHER, "held.md", removed=[REMOVAL]),
    *(_edge(n, at, replaced) for n, at, replaced in EDGES),
]
# What a list over `NS` serves with `exclude_replaced`: every document the scope admits but
# those a document it admits replaces (e, i) and the one a plain document of another
# namespace replaces (j). A shadow of another namespace, or a document there that carries a
# removal, is one the scope over `NS` cannot judge, so its edge leaves nothing out.
KEPT = {
    (NS, "a.md"),
    (SHADOW, "b.md"),
    (NS, "f.md"),
    (NS, "g.md"),
    (SHADOW, "h.md"),
    (NS, "k.md"),
    (NS, "l.md"),
}


def _listed(rows: Sequence[Any]) -> set[tuple[str, str]]:
    return {(r["namespace"], r["source_uri"]) for r in rows}


async def test_the_list_leaves_out_only_what_a_document_no_label_hides_replaces() -> None:
    """Fails when the filter matches the replaced documents under the targets' names alone
    (a shadow document a served one replaces stays), or counts an edge whose declaring
    document the scope hides under either name, or one of another namespace's shadow, or
    one there that carries a removal (the list would then leave out a document because of
    one a label hides, or may hide, from the caller)."""
    rows = await documents_repo.list_with_chunk_counts(
        ORG, [NS], exclude_replaced=True, ch=_local(*REPLACING)
    )
    assert _listed(rows) == KEPT


async def test_the_folder_listing_and_the_stale_lists_filter_leave_out_the_same() -> None:
    """The folder listing and the stale list's document filter (`documents_term`) take the
    same filter: fails when either judges the edges otherwise than the list does."""
    ch = _local(*REPLACING)
    entries = await documents_repo.directory_entries(
        ORG, [NS], prefix="", limit=50, exclude_replaced=True, ch=ch
    )
    assert {(e.namespace, e.entry) for e in entries} == KEPT
    term = await documents_repo.documents_term(
        ORG,
        [NS],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals=None,
        exclude_replaced=True,
        exclude=None,
    )
    params: dict[str, Any] = {}
    rows = await ch.query_all(
        f"SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = '{ORG}'"
        f" AND {term(params)}",
        params,
    )
    assert _listed(rows) == KEPT
