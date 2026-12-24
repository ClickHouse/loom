"""A preview's derived rows (`speaker_derived.PreviewFinder`, `finish_blocks`): each
document and memory row a recorded `derived_from` edge links to the person's listed items,
judged against the person's words in those items. A quoting row is listed with its basis
and path, a row that only names the person is listed as naming, a row that does neither is
recorded as kept and not listed, one outside the erasure's reach is counted outside, one in
reach the caller may not read (a namespace it does not administer, a shadow row whose
label it cannot read) or past the per-kind cap is counted and not listed, a row several
blocks found is listed once, the person's own listed document is never a derived row
whatever page or block lists it, a decision is left to the decision step, and a row whose
text holds a high shape is listed without it. A memory is judged on its value as
`memory.set` stores it, its JSON decoded, and a row its writer deleted on every version
it still stores, its text never shown.

A defect these fail on: a row judged against every item of the page rather than its own
sources, an unreadable shadow row listed, a decision listed twice, the person's own item
listed as derived (from a later page or another block), a row counted once per block that
found it, a row with no basis listed, a row in a mirror a block's line offers counted
outside the reach, a credential shown in a preview, a quote with a character JSON
escapes missed in a stored value, a deleted row skipped while its versions still quote
the person, or its deleted text shown in the preview."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.api.models_speaker import SpeakerMirrorLine, SpeakerPreviewNamespace
from server.erasure.app import speaker_derived, speaker_outside, speaker_preview
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import title_token_sequences
from server.erasure.store import derived_rows
from server.knowledge.app import speaker_documents
from server.knowledge.store.documents import DocumentRow
from tests.unit._fake_credentials import AWS_KEY_ID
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
        self.pages: dict[tuple[str, str], list[str]] = {}  # texts, oldest first
        self.deleted: set[tuple[str, str]] = set()
        self.edges: list[derived_rows.MemoryEdge] = []
        self.heads: list[derived_rows.MemoryHead] = []
        self.versions: dict[tuple[str, ...], list[derived_rows.MemoryVersion]] = {}
        self.caller: object | None = None
        self.shadow_ids: dict[str, tuple[int, ...]] = {}

    def page(
        self,
        uri: str,
        text: str,
        *froms: str,
        ns: str = WIKI,
        item_ns: str = NS,
        earlier: Sequence[str] = (),
        deleted: bool = False,
    ) -> None:
        self.pages[(ns, uri)] = [*earlier, text]
        if deleted:
            self.deleted.add((ns, uri))
        self.links += [derived_rows.DocumentLink(ns, uri, item_ns, f) for f in froms]

    def memo(
        self,
        key: str,
        value: Any,
        *froms: str,
        ns: str = WIKI,
        label: int = 0,
        gone: bool = False,
        sensitivity: str = "",
        earlier: Sequence[Any] = (),
    ) -> derived_rows.MemoryHead:
        """A memory row whose value, and each earlier one, is stored as `memory.set`
        stores it: its JSON."""
        edge_ns = ns.removesuffix("~derived")
        self.edges += [derived_rows.MemoryEdge(edge_ns, key, f) for f in froms]
        stored = [json.dumps(v) for v in (*earlier, value)]
        head = derived_rows.MemoryHead(
            ns,
            "bot",
            "-",
            "-",
            key,
            f"id-{key}",
            100 * len(stored),
            stored[-1],
            label,
            gone,
            gone,
            sensitivity,
        )
        self.heads.append(head)
        self.versions[head.key] = [
            derived_rows.MemoryVersion(
                f"id-{key}", 100 * (i + 1), v, False, gone and i == len(stored) - 1
            )
            for i, v in enumerate(stored)
        ]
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
                content=f.pages[(ns, u)][-1],
                version=10 * len(f.pages[(ns, u)]),
                revision=len(f.pages[(ns, u)]),
                ingested_at=WHEN,
                superseded_at=WHEN if (ns, u) in f.deleted else None,
            )
            for u in uris
            if (ns, u) in f.pages
        }

    async def revisions_below(
        org: str, ns: str, below: dict[str, int], **kw: Any
    ) -> AsyncIterator[list[tuple[str, derived_rows.Version]]]:
        for u in sorted(below):
            texts = f.pages[(ns, u)][: below[u] - 1]
            yield [(u, derived_rows.Version(r, ("Notes", t))) for r, t in enumerate(texts, 1)]

    async def stored_versions(
        org: str, keys: set[Any], **kw: Any
    ) -> AsyncIterator[list[tuple[Any, derived_rows.MemoryVersion]]]:
        for k in sorted(keys):
            yield [(k, v) for v in f.versions.get(k, [])]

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
    monkeypatch.setattr(derived_rows, "stored_versions", stored_versions)
    monkeypatch.setattr(derived_rows, "revisions_below", revisions_below)
    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(speaker_outside.auth_context, "current_auth", lambda: f.caller)
    return f


def _runs() -> dict[str, set[tuple[str, ...]]]:
    return {PLANNING: sm.quote_runs([SAID]), RETRO: sm.quote_runs([OTHER])}


async def _admin(ns: str) -> bool:
    return ns != "restricted"


def _org_reach(ns: str) -> bool:
    return True


async def _finish(
    fake: Fake,
    listed: Sequence[str] = (PLANNING,),
    decisions: Sequence[Any] = (),
    *,
    in_reach: Callable[[str], bool] = _org_reach,
) -> speaker_derived.BlockRows:
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), listed)
    finder.decisions.update(decisions)
    own = {(NS, u) for u in listed}
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], own, in_reach=in_reach, may_admin=_admin
    )
    return rows[NS]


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
    assert json.loads(value)["sources"] == [[NS, PLANNING]]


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


async def test_a_row_outside_the_erasures_reach_is_counted_outside(fake: Fake) -> None:
    # A namespace admin's erasure reaches only its own namespace.
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    rows = await _finish(fake, in_reach=lambda ns: ns == NS)
    assert rows.listed == [] and rows.outside == 1 and rows.more == 0
    assert list(_states(rows).values()) == ["outside"]


class _Record:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    async def add(self, rows: Sequence[Any]) -> None:
        self.rows += rows


@pytest.mark.parametrize("offered", [True, False])
async def test_a_row_in_a_mirror_a_block_offers_is_in_the_erasures_reach(
    fake: Fake, offered: bool
) -> None:
    """A namespace admin's request may include a mirror line of its preview, and the
    confirmation then reaches the mirror's derived rows (`scopes.in_reach`): such a
    row is listed, never counted outside the reach; one in a mirror no line offers is."""
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING, ns="eng-copies")
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), [PLANNING])
    lines = [SpeakerMirrorLine(code="eng-copies", sources=["meetings"])] if offered else []
    block = SpeakerPreviewNamespace.model_construct(namespace=NS, documents=[], mirrors=lines)
    ctx = SimpleNamespace(input=SimpleNamespace(org=ORG), may_admin=_admin, record=_Record())
    await speaker_preview._derived(ctx, [block], {NS: finder}, org_reach=False)  # type: ignore[arg-type]
    assert [r.namespace for r in block.derived_rows] == (["eng-copies"] if offered else [])
    assert block.derived_outside_scope == (0 if offered else 1)
    assert len(ctx.record.rows) == 1


async def test_a_row_in_reach_the_caller_cannot_administer_is_counted_not_listed(
    fake: Fake,
) -> None:
    # An org admin's erasure reaches it, but the caller may not read its namespace.
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING, ns="restricted")
    rows = await _finish(fake)
    assert rows.listed == [] and rows.more == 1 and rows.outside == 0
    assert list(_states(rows).values()) == ["hidden"]


async def test_a_shadow_row_is_listed_only_when_its_label_is_readable(fake: Fake) -> None:
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, ns=f"{WIKI}~derived", label=7)
    fake.caller = object()
    rows = await _finish(fake)
    assert rows.listed == [] and rows.more == 1 and rows.outside == 0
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


async def test_an_own_item_a_later_page_lists_is_no_derived_row(fake: Fake) -> None:
    # The retro, built from the planning, is the person's own item on the block's second
    # page: the first page finds it, the block's end drops it.
    fake.page(RETRO, f"Retro: {SAID}", PLANNING, ns=NS)
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), [PLANNING])
    await finder.page(_runs(), [RETRO])
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], {(NS, PLANNING), (NS, RETRO)}, in_reach=_org_reach, may_admin=_admin
    )
    assert rows[NS].listed == [] and rows[NS].record == []


async def test_an_own_item_another_block_lists_is_no_derived_row(fake: Fake) -> None:
    # The notes in `ops` quote the planning, and are the person's own item there.
    notes = "doc://acme/ops/notes"
    fake.page(notes, f"Notes: {SAID}", PLANNING, ns="ops")
    eng = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await eng.page(_runs(), [PLANNING])
    ops = speaker_derived.PreviewFinder(ORG, "ops", NEEDLES)
    own = {(NS, PLANNING), ("ops", notes)}
    rows = await speaker_derived.finish_blocks(
        ORG, [eng, ops], own, in_reach=_org_reach, may_admin=_admin
    )
    assert rows[NS].record == rows["ops"].record == []


async def test_a_row_several_blocks_found_is_listed_once_and_recorded_in_each(
    fake: Fake,
) -> None:
    standup = "zoom://acme/meetings/standup"
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", standup, item_ns="ops")
    eng = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await eng.page(_runs(), [PLANNING])
    ops = speaker_derived.PreviewFinder(ORG, "ops", NEEDLES)
    await ops.page({standup: sm.quote_runs([OTHER])}, [standup])
    rows = await speaker_derived.finish_blocks(
        ORG, [ops, eng], {(NS, PLANNING), ("ops", standup)}, in_reach=_org_reach, may_admin=_admin
    )
    # Listed and counted in the first block by namespace, recorded in both with every
    # source either found it from.
    assert [r.key for r in rows[NS].listed] == ["wiki://acme/notes"]
    assert rows["ops"].listed == [] and rows["ops"].more == rows["ops"].outside == 0
    [(_k, eng_ns, key, eng_value)] = rows[NS].record
    [(_k, ops_ns, ops_key, ops_value)] = rows["ops"].record
    assert (eng_ns, ops_ns) == (NS, "ops") and key == ops_key
    assert json.loads(eng_value) == json.loads(ops_value)
    assert json.loads(eng_value)["sources"] == [[NS, PLANNING], ["ops", standup]]


async def test_a_row_holding_a_credential_is_listed_without_its_text(fake: Fake) -> None:
    fake.memo("notes/deploy", f"Decided: {SAID}. Deploy key {AWS_KEY_ID}", PLANNING)
    fake.memo("notes/badge", f"Decided: {SAID}", PLANNING, sensitivity="high")
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    rows = await _finish(fake)
    summaries = {r.key: r.summary for r in rows.listed}
    assert summaries == {
        "notes/badge": "",
        "notes/deploy": "",
        "wiki://acme/notes": "Notes",
    }


async def test_a_decision_is_left_to_the_decision_step(fake: Fake) -> None:
    head = fake.memo("ship-friday", f"Decided: {SAID}", PLANNING, ns=NS)
    rows = await _finish(fake, decisions=[head.key])
    assert rows.listed == [] and rows.record == []


async def test_a_quote_json_escapes_in_a_stored_value_is_found(fake: Fake) -> None:
    # `memory.set` stores the value's JSON: a curly apostrophe, an accent and an em dash
    # are escapes there, and the person's words are matched in the decoded text.
    said = "We\u2019ll ship the export apr\u00e8s the review \u2014 on Friday"
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    fake.memo("notes/ship", f"Decided: {said}", PLANNING)
    fake.memo("notes/brief", {"brief": {"lines": [f"Ana: {said}"]}}, PLANNING)
    await finder.page({PLANNING: sm.quote_runs([said])}, [PLANNING])
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], {(NS, PLANNING)}, in_reach=_org_reach, may_admin=_admin
    )
    listed = {r.key: (r.basis, r.summary) for r in rows[NS].listed}
    assert listed == {
        "notes/ship": ("quotes", f"Decided: {said}"),
        "notes/brief": ("quotes", f"brief lines Ana: {said}"),
    }


async def test_a_credential_stated_as_a_json_pair_is_listed_without_its_text(
    fake: Fake,
) -> None:
    fake.memo("notes/deploy", {"note": f"Decided: {SAID}", "password": "hunter2xyz"}, PLANNING)
    [row] = (await _finish(fake)).listed
    assert (row.basis, row.summary) == ("quotes", "")


async def test_a_deleted_row_is_judged_on_every_version_it_still_stores(fake: Fake) -> None:
    # Their writers deleted them; their stored versions still quote the person.
    fake.memo("notes/ship", "Decided: tidy", PLANNING, gone=True, earlier=[f"Decided: {SAID}"])
    fake.page(
        "wiki://acme/notes", "Summary: tidy", PLANNING, earlier=[f"Summary: {SAID}"], deleted=True
    )
    rows = await _finish(fake)
    assert sorted((r.kind, r.key, r.basis) for r in rows.listed) == [
        ("document", "wiki://acme/notes", "quotes"),
        ("memory", "notes/ship", "quotes"),
    ]
    # Their text is judged, never shown: a deleted row's summary is withheld.
    assert [r.summary for r in rows.listed] == ["", ""]
    # One quoting in no version is recorded kept and not listed.
    fake.heads, fake.links = [], []
    fake.memo("notes/other", "", PLANNING, gone=True, earlier=["Decided: tidy the backlog"])
    rows = await _finish(fake)
    assert rows.listed == [] and list(_states(rows).values()) == ["kept"]
