"""A preview's derived rows (`speaker_derived.PreviewFinder`): each document and memory
row a recorded `derived_from` edge links to the person's listed items, judged against the
person's words in those items. A quoting row is listed with its basis and path, a row
that only names the person is listed as naming, a row that does neither is recorded as
kept and not listed, one the caller cannot administer (or a shadow row whose label the
caller cannot read) is counted outside the scope, one past the per-kind cap is counted,
the person's own listed item is never its own derived row, and a decision is left to the
decision step.

A defect these fail on: a row judged against every item of the page rather than its own
sources, an unreadable shadow row listed, a decision listed twice, the person's own item
listed as derived, or a row with no basis listed."""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.app import speaker_derived
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import title_token_sequences
from server.erasure.store import derived_rows
from server.knowledge.app import speaker_documents
from server.knowledge.store.documents import DocumentRow
from tests.unit.speaker_world import WHEN

ORG = "acme"
NS = "eng"
WIKI = "wiki"
PLANNING = "zoom://acme/meetings/planning"
RETRO = "zoom://acme/meetings/retro"
SAID = "We ship the export on Friday after the review is done"
OTHER = "The launch checklist needs one more owner before the next sprint"
NEEDLES = title_token_sequences(["Ana Ruiz"], ["ana@example.com"])


class Fake:
    def __init__(self) -> None:
        self.links: list[derived_rows.DocumentLink] = []
        self.pages: dict[tuple[str, str], str] = {}
        self.edges: list[derived_rows.MemoryEdge] = []
        self.heads: list[derived_rows.MemoryHead] = []
        self.caller: object | None = None
        self.shadow_ids: dict[str, tuple[int, ...]] = {}

    def page(self, uri: str, text: str, *froms: str, ns: str = WIKI, item_ns: str = NS) -> None:
        self.pages[(ns, uri)] = text
        self.links += [derived_rows.DocumentLink(ns, uri, item_ns, f) for f in froms]

    def memo(
        self, key: str, value: str, *froms: str, ns: str = WIKI, label: int = 0, gone: bool = False
    ) -> derived_rows.MemoryHead:
        edge_ns = ns.removesuffix("~derived")
        self.edges += [derived_rows.MemoryEdge(edge_ns, key, f) for f in froms]
        head = derived_rows.MemoryHead(
            ns, "bot", "-", "-", key, f"id-{key}", 100, value, label, gone
        )
        self.heads.append(head)
        return head


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    f = Fake()

    async def documents_from(org: str, items: Sequence[tuple[str, str]], **kw: Any) -> list[Any]:
        wanted = set(items)
        return [link for link in f.links if (link.item_namespace, link.item_uri) in wanted]

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, DocumentRow]:
        return {
            u: DocumentRow(
                org=org,
                namespace=ns,
                source_uri=u,
                doc_id=f"doc-{u}",
                title="Notes",
                content=f.pages[(ns, u)],
                version=10,
                revision=1,
                ingested_at=WHEN,
            )
            for u in uris
            if (ns, u) in f.pages
        }

    async def memory_edges(org: str, uris: Sequence[str], **kw: Any) -> list[Any]:
        return [e for e in f.edges if e.item_uri in set(uris)]

    async def memory_heads(org: str, edges: Sequence[Any], **kw: Any) -> list[Any]:
        keys = {(e.namespace, e.memory_key) for e in edges}
        return [h for h in f.heads if (h.namespace.removesuffix("~derived"), h.memory_key) in keys]

    async def scope(org: str, namespaces: Sequence[str]) -> Any:
        return SimpleNamespace(shadows={s: frozenset(ids) for s, ids in f.shadow_ids.items()})

    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(derived_rows, "memory_edges", memory_edges)
    monkeypatch.setattr(derived_rows, "memory_heads", memory_heads)
    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    monkeypatch.setattr(speaker_derived.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_derived.auth_context, "current_auth", lambda: f.caller)
    return f


def _runs() -> dict[str, set[tuple[str, ...]]]:
    return {PLANNING: sm.quote_runs([SAID]), RETRO: sm.quote_runs([OTHER])}


async def _admin(ns: str) -> bool:
    return ns != "restricted"


async def _finish(
    fake: Fake, listed: Sequence[str] = (PLANNING,), decisions: Sequence[Any] = ()
) -> speaker_derived.BlockRows:
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), listed)
    return await finder.finish(set(decisions), _admin)


def _states(rows: speaker_derived.BlockRows) -> dict[str, str]:
    return {key: json.loads(value)["state"] for _kind, _ns, key, value in rows.record}


async def test_a_quoting_document_is_listed_with_its_basis_and_path(fake: Fake) -> None:
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    rows = await _finish(fake)
    [row] = rows.listed
    assert (row.kind, row.namespace, row.key, row.basis) == (
        "document",
        WIKI,
        "wiki://acme/notes",
        "quotes",
    )
    assert row.path == f"derived_from {PLANNING}"
    [(kind, ns, key, value)] = rows.record
    assert (kind, ns, key) == (
        "preview_derived",
        NS,
        derived_rows.document_key(WIKI, "wiki://acme/notes"),
    )
    assert json.loads(value)["source_keys"] == [PLANNING]


async def test_a_row_is_judged_against_its_own_sources_only(fake: Fake) -> None:
    # It quotes the person's words from the retro, but is built from the planning only.
    fake.memo("notes/retro", f"Next: {OTHER}", PLANNING)
    rows = await _finish(fake, listed=(PLANNING, RETRO))
    assert rows.listed == []
    assert _states(rows) == {
        derived_rows.memory_key_text("memory", (WIKI, "bot", "-", "-", "notes/retro")): "kept"
    }


async def test_a_naming_row_is_listed_as_naming(fake: Fake) -> None:
    fake.memo("notes/owner", "Owner: Ana Ruiz", PLANNING)
    [row] = (await _finish(fake)).listed
    assert (row.kind, row.basis, row.memory_id) == ("memory", "names", "id-notes/owner")


async def test_a_row_the_caller_cannot_administer_is_counted_outside(fake: Fake) -> None:
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING, ns="restricted")
    rows = await _finish(fake)
    assert rows.listed == [] and rows.outside == 1
    assert list(_states(rows).values()) == ["outside"]


async def test_a_shadow_row_is_listed_only_when_its_label_is_readable(fake: Fake) -> None:
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, ns=f"{WIKI}~derived", label=7)
    fake.caller = object()
    rows = await _finish(fake)
    assert rows.listed == [] and rows.outside == 1
    fake.shadow_ids = {f"{WIKI}~derived": (7,)}
    [row] = (await _finish(fake)).listed
    assert (row.kind, row.namespace) == ("shadow", WIKI)
    fake.caller, fake.shadow_ids = None, {}
    assert len((await _finish(fake)).listed) == 1


async def test_rows_past_the_cap_are_counted_and_recorded(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_derived, "LISTED_MAX", 1)
    fake.page("wiki://acme/a", f"A: {SAID}", PLANNING)
    fake.page("wiki://acme/b", f"B: {SAID}", PLANNING)
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING)
    rows = await _finish(fake)
    assert [r.kind for r in rows.listed] == ["document", "memory"]
    assert rows.more == 1
    assert sorted(_states(rows).values()) == ["listed", "listed", "past_cap"]


async def test_the_persons_own_listed_item_is_not_its_own_derived_row(fake: Fake) -> None:
    fake.page(RETRO, f"Retro: {SAID}", PLANNING, ns=NS)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    rows = await _finish(fake, listed=(PLANNING, RETRO))
    assert [r.key for r in rows.listed] == ["wiki://acme/notes"]


async def test_a_decision_is_left_to_the_decision_step(fake: Fake) -> None:
    head = fake.memo("ship-friday", f"Decided: {SAID}", PLANNING, ns=NS)
    rows = await _finish(fake, decisions=[head.key])
    assert rows.listed == [] and rows.record == []


async def test_a_gone_row_is_not_found(fake: Fake) -> None:
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, gone=True)
    rows = await _finish(fake)
    assert rows.listed == [] and rows.record == []
