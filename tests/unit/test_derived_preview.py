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

from server.auth import namespace_labels, reach
from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core.errors import AuthInsufficientError
from server.core.field_classes import Declaration
from server.core.label_scope import ItemRef
from server.core.per_item_scope import Rows
from server.erasure.api.models_speaker import SpeakerMirrorLine, SpeakerPreviewNamespace
from server.erasure.app import speaker_derived, speaker_outside, speaker_preview
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import title_token_sequences
from server.erasure.store import derived_rows
from server.knowledge.app import speaker_documents
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as label_state
from tests.unit._fake_credentials import AWS_KEY_ID
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.principals import acting_as, principal
from tests.unit.speaker_world import BEN, DEMO, WHEN, meeting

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
        # Per shadow, its label sets as `namespace_labels.shadow_sets` reads them; by
        # default each label a row of it carries, with no item.
        self.sets: dict[str, tuple[ShadowSet, ...]] = {}
        # Per shadow, the sets this process's copy holds until it is dropped.
        self.stale: dict[str, tuple[ShadowSet, ...]] = {}
        self.dropped: list[str] = []
        self.items: dict[int, tuple[ItemRef, ...]] = {}  # item set id -> its items
        self.loads: list[list[int]] = []  # each load of item sets
        self.admitted: set[ItemRef] = set()  # what the per-item check admits
        self.checks: list[list[ItemRef]] = []  # each call of the check
        # (shadow, label set id) -> the items its item set holds, as the reverse read
        # from an item answers them
        self.carried: dict[tuple[str, int], frozenset[ItemRef]] = {}
        self.labelled_asks: list[list[tuple[str, int]]] = []  # each read of labelled rows
        # (key, label set id) an older version of a row carried, beside its head's
        self.older: list[tuple[tuple[str, ...], int]] = []
        # each read of the documents' links into the mirrors a search cut
        self.link_asks: list[tuple[list[tuple[str, str]], list[str]]] = []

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

    async def shadow_sets(org: str, shadows: Sequence[str]) -> dict[str, Any]:
        def default(shadow: str) -> tuple[ShadowSet, ...]:
            ids = sorted({h.label_set_id for h in f.heads if h.namespace == shadow})
            return tuple(ShadowSet(i, ()) for i in ids if i)

        return {
            s: ShadowSets(f.stale[s] if s in f.stale else f.sets.get(s, default(s)))
            for s in shadows
        }

    def drop_shadow_sets(org: str, shadow: str) -> None:
        f.dropped.append(shadow)
        f.stale.pop(shadow, None)

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        f.loads.append(sorted(ids))
        return {i: f.items.get(i, ()) for i in ids}

    async def items_admitted(org: str, items: Any) -> frozenset[ItemRef]:
        f.checks.append(list(items))
        return frozenset(i for i in items if i in f.admitted)

    async def sets_carrying(org: str, items: Any) -> dict[tuple[str, int], Any]:
        wanted = set(items)
        return {k: held & wanted for k, held in f.carried.items() if held & wanted}

    async def labelled_keys(org: str, sets: Sequence[tuple[str, int]], **kw: Any) -> list[Any]:
        f.labelled_asks.append(list(sets))
        wanted = set(sets)
        found = [(h.key, h.label_set_id) for h in f.heads]
        return [(k, i) for k, i in [*found, *f.older] if (k[0], i) in wanted]

    async def memory_heads_at(org: str, keys: Sequence[Any], **kw: Any) -> dict[Any, Any]:
        return {h.key: h for h in f.heads if h.key in set(keys)}

    async def links_into(
        org: str, documents: Sequence[tuple[str, str]], mirrors: Sequence[str], **kw: Any
    ) -> list[Any]:
        f.link_asks.append((list(documents), list(mirrors)))
        return [
            link
            for link in f.links
            if (link.namespace, link.source_uri) in set(documents)
            and link.item_namespace in mirrors
        ]

    monkeypatch.setattr(label_state, "sets_carrying", sets_carrying)
    monkeypatch.setattr(derived_rows, "labelled_keys", labelled_keys)
    monkeypatch.setattr(derived_rows, "memory_heads_at", memory_heads_at)
    monkeypatch.setattr(derived_rows, "links_into", links_into)
    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(derived_rows, "memory_edges", memory_edges)
    monkeypatch.setattr(derived_rows, "memory_heads", memory_heads)
    monkeypatch.setattr(derived_rows, "stored_versions", stored_versions)
    monkeypatch.setattr(derived_rows, "revisions_below", revisions_below)
    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    monkeypatch.setattr(speaker_outside.label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "drop_shadow_sets", drop_shadow_sets)
    monkeypatch.setattr(namespace_labels, "item_sets", item_sets)
    monkeypatch.setattr(namespace_labels, "items_admitted", items_admitted)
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
    fake: Fake, offered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace admin's request may include a mirror line of its preview, and the
    confirmation then reaches the mirror's derived rows (`scopes.in_reach`): such a
    row is listed, never counted outside the reach; one in a mirror no line offers is.
    The mirror's document behind an offered line is loaded, and its turn map, which names
    only another speaker, keeps it a derived row rather than a copy of the person's."""
    loaded: list[tuple[str, list[str]]] = []

    async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        loaded.append((ns, list(uris)))
        return {u: meeting(u, [("Ben Ode", DEMO)], (BEN,), ns=ns) for u in uris}

    monkeypatch.setattr(speaker_documents, "load_current", load_current)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING, ns="eng-copies")
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), [PLANNING])
    lines = [SpeakerMirrorLine(code="eng-copies", sources=["meetings"])] if offered else []
    block = SpeakerPreviewNamespace.model_construct(namespace=NS, documents=[], mirrors=lines)
    person = sm.ClearPerson.of(["ana@example.com"], [], ["Ana Ruiz"])
    ctx = SimpleNamespace(
        input=SimpleNamespace(org=ORG),
        may_admin=_admin,
        record=_Record(),
        counts_mirrors=False,
        person=person,
        ids=SimpleNamespace(person=lambda p, _ns: p),
    )
    await speaker_preview._derived(ctx, [block], {NS: finder}, org_reach=False)  # type: ignore[arg-type]
    assert [r.namespace for r in block.derived_rows] == (["eng-copies"] if offered else [])
    assert block.derived_outside_scope == (0 if offered else 1)
    assert len(ctx.record.rows) == 1
    assert loaded == ([("eng-copies", ["wiki://acme/notes"])] if offered else [])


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


async def test_the_heads_of_derived_documents_are_read_a_page_at_a_time(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every document a page of items links to is read in one call, so the
    preview holds more bodies than a page at once."""
    for i in range(saga.PAGE + 1):
        fake.page(f"wiki://acme/p{i:02}", f"Page {i}: {SAID}", PLANNING)
    heads, asked = speaker_documents.derived_heads, []

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, DocumentRow]:
        asked.append(len(uris))
        return await heads(org, ns, uris)

    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    rows = await _finish(fake)
    assert sorted(asked) == [1, saga.PAGE]
    assert len(rows.listed) == saga.PAGE + 1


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


# ============================================================
# Per-item rows: stored in a mirror, or with a label that carries items
# ============================================================

_ITEMS_ADMITTED = namespace_labels.items_admitted  # the real one, before any test patches it
MIRROR = "acl-0123456789abcdef01234567"
OTHER_MIRROR = "acl-fedcba9876543210fedcba98"
ITEM = ItemRef(MIRROR, "drive://acme/thread-1")
SHADOW = f"{WIKI}~derived"


def _per_item(fake: Fake, key: str = "notes/ship", label: int = 9, *items: ItemRef) -> None:
    """A shadow row quoting the person whose label set carries `items` (ITEM by default)."""
    held = items or (ITEM,)
    fake.memo(key, f"Decided: {SAID}", PLANNING, ns=SHADOW, label=label)
    sets = [s for s in fake.sets.get(SHADOW, ()) if s.label_set_id != label]
    fake.sets[SHADOW] = (*sets, ShadowSet(label, ("eng#0",), label * 10, len(held)))
    fake.items[label * 10] = held
    fake.shadow_ids[SHADOW] = (*fake.shadow_ids.get(SHADOW, ()), label)


async def _finish_lines(
    fake: Fake,
    codes: Sequence[str] = (MIRROR,),
    *,
    in_reach: Callable[[str], bool] = _org_reach,
    may_admin: Callable[[str], Any] = _admin,
) -> speaker_derived.BlockRows:
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    await finder.page(_runs(), [PLANNING])
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], {(NS, PLANNING)}, in_reach=in_reach, may_admin=may_admin, mirror_codes=codes
    )
    return rows[NS]


def _recorded(rows: speaker_derived.BlockRows) -> dict[str, dict[str, Any]]:
    return {key: json.loads(value) for _kind, _ns, key, value in rows.record}


def _shown(rows: speaker_derived.BlockRows) -> tuple[Any, ...]:
    """What a block answers its caller of its derived rows."""
    return ([r.model_dump() for r in rows.listed], rows.more, rows.outside)


async def test_a_per_item_row_the_check_hides_is_in_no_figure_and_counts_on_its_line(
    fake: Fake,
) -> None:
    _per_item(fake)
    fake.caller = object()
    rows = await _finish_lines(fake)
    assert _shown(rows) == ([], 0, 0)
    assert rows.lines == {MIRROR: 1}
    [value] = _recorded(rows).values()
    assert (value["state"], value["per_item"], value["line"]) == ("per_item", True, MIRROR)
    # One check for the page's distinct items.
    assert fake.checks == [[ITEM]]


async def test_a_hidden_per_item_row_outside_the_reach_adds_to_no_outside_figure(
    fake: Fake,
) -> None:
    _per_item(fake)
    rows = await _finish_lines(fake, in_reach=lambda ns: ns == NS)
    assert _shown(rows) == ([], 0, 0) and rows.lines == {MIRROR: 1}
    [value] = _recorded(rows).values()
    assert (value["state"], value["reach"]) == ("per_item", False)


async def test_a_block_reads_the_same_whether_it_hides_none_or_three_per_item_rows(
    fake: Fake,
) -> None:
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    fake.caller = object()
    none = await _finish_lines(fake)
    for i, label in enumerate((11, 12, 13)):
        _per_item(fake, f"notes/{i}", label)
    three = await _finish_lines(fake)
    assert _shown(none) == _shown(three)
    assert (none.lines, three.lines) == ({}, {MIRROR: 3})


async def test_an_admitted_per_item_row_is_listed_with_its_basis(fake: Fake) -> None:
    _per_item(fake)
    fake.admitted = {ITEM}
    fake.caller = object()
    rows = await _finish_lines(fake)
    [row] = rows.listed
    assert (row.kind, row.namespace, row.basis) == ("shadow", WIKI, "quotes")
    assert rows.lines == {}
    [value] = _recorded(rows).values()
    assert (value["state"], value["per_item"], value["line"]) == ("listed", True, MIRROR)


async def test_an_admitted_row_is_listed_only_when_every_item_is(fake: Fake) -> None:
    second = ItemRef(MIRROR, "drive://acme/thread-2")
    _per_item(fake, "notes/ship", 9, ITEM, second)
    fake.admitted = {ITEM}
    rows = await _finish_lines(fake)
    assert rows.listed == [] and rows.lines == {MIRROR: 1}


async def test_a_row_stored_in_a_mirror_is_never_listed(fake: Fake) -> None:
    """Not even to a caller every namespace check admits, such as a platform admin: no
    list admits a mirror's own item."""
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, ns=MIRROR)
    fake.page("drive://acme/copy", f"Copy: {SAID}", PLANNING, ns=MIRROR)
    fake.admitted = {ITEM, ItemRef(MIRROR, "")}
    rows = await _finish_lines(fake, may_admin=lambda _ns: _yes())
    assert _shown(rows) == ([], 0, 0) and rows.lines == {MIRROR: 2}
    assert {v["state"] for v in _recorded(rows).values()} == {"per_item"}
    # The mirror's own item is never sent to the check.
    assert fake.checks == []


async def _yes() -> bool:
    return True


async def test_a_hidden_row_with_no_line_in_reach_is_recorded_and_counted_nowhere(
    fake: Fake,
) -> None:
    _per_item(fake)
    rows = await _finish_lines(fake, codes=(OTHER_MIRROR,))
    assert _shown(rows) == ([], 0, 0) and rows.lines == {}
    [value] = _recorded(rows).values()
    assert (value["state"], value["line"]) == ("per_item", "")


async def test_a_row_with_items_behind_two_lines_counts_once_on_the_first(fake: Fake) -> None:
    _per_item(fake, "notes/ship", 9, ItemRef(OTHER_MIRROR, "drive://acme/a"), ITEM)
    rows = await _finish_lines(fake, codes=(OTHER_MIRROR, MIRROR))
    assert rows.lines == {MIRROR: 1}


async def test_a_set_that_loads_short_or_a_label_set_not_found_admits_no_one(
    fake: Fake,
) -> None:
    _per_item(fake)
    fake.items[90] = ()  # its item lost to an erasure of its mirror
    fake.admitted = {ITEM}
    assert (await _finish_lines(fake)).listed == []
    fake.memo("notes/other", f"Other: {SAID}", PLANNING, ns=SHADOW, label=44)
    fake.sets[SHADOW] = ()
    rows = await _finish_lines(fake)
    assert rows.listed == [] and rows.more == 0
    assert {v["state"] for v in _recorded(rows).values()} == {"per_item"}


async def test_a_label_set_missing_from_this_processs_copy_is_read_again(
    fake: Fake,
) -> None:
    """Another replica added the set after this process read the shadow: the row is
    judged by the set read again, never taken as per-item for want of it."""
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, ns=SHADOW, label=5)
    fake.shadow_ids[SHADOW] = (5,)
    fake.stale[SHADOW] = ()
    rows = await _finish_lines(fake)
    assert [r.key for r in rows.listed] == ["notes/ship"] and rows.lines == {}
    [value] = _recorded(rows).values()
    assert value["state"] == "listed" and "per_item" not in value
    assert fake.dropped == [SHADOW]


async def test_a_label_set_with_an_item_set_and_no_item_is_per_item(fake: Fake) -> None:
    """A set that carries an item set is per-item whatever it loads: one that counts and
    loads no item is never admitted, and never in `derived_more`."""
    fake.memo("notes/ship", f"Decided: {SAID}", PLANNING, ns=SHADOW, label=9)
    fake.sets[SHADOW] = (ShadowSet(9, ("eng#0",), 90, 0),)
    fake.shadow_ids[SHADOW] = (9,)
    rows = await _finish_lines(fake)
    assert _shown(rows) == ([], 0, 0) and rows.lines == {}
    [value] = _recorded(rows).values()
    assert (value["state"], value["per_item"]) == ("per_item", True)
    assert fake.loads == []


async def test_item_sets_past_the_load_bound_hide_their_rows_unloaded(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_derived.label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 2)
    second = ItemRef(MIRROR, "drive://acme/thread-2")
    _per_item(fake, "notes/a", 9)
    _per_item(fake, "notes/b", 10, ITEM, second)
    fake.admitted = {ITEM, second}
    rows = await _finish_lines(fake)
    # The set left unloaded names no item, so no line counts its row.
    assert [r.key for r in rows.listed] == ["notes/a"] and rows.lines == {}
    assert sorted(_states(rows).values()) == ["listed", "per_item"]
    assert fake.loads == [[90]]


async def test_the_preview_loads_item_sets_within_the_requests_bound(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview charges its loads to the item rows the request has left, the bound its
    label scope reads charge too: a request that loaded two of three loads one more."""
    monkeypatch.setattr(speaker_derived.label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 3)
    memo = namespace_labels.ItemMemo(loaded=2)
    token = namespace_labels.items_memo.set((fake.caller, memo))
    try:
        second = ItemRef(MIRROR, "drive://acme/thread-2")
        _per_item(fake, "notes/a", 9)
        _per_item(fake, "notes/b", 10, ITEM, second)
        fake.admitted = {ITEM, second}
        rows = await _finish_lines(fake)
    finally:
        namespace_labels.items_memo.reset(token)
    assert [r.key for r in rows.listed] == ["notes/a"]
    assert fake.loads == [[90]] and memo.loaded == 3


@pytest.mark.parametrize("unread", ["shadow_sets", "item_sets"])
async def test_unread_label_or_item_sets_hide_their_rows_and_fail_no_preview(
    fake: Fake, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    async def down(*_args: Any) -> Any:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, unread, down)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    _per_item(fake)
    fake.admitted = {ITEM}
    rows = await _finish_lines(fake)
    assert [r.key for r in rows.listed] == ["wiki://acme/notes"]
    assert (rows.more, rows.outside, rows.lines) == (0, 0, {})
    assert sorted(_states(rows).values()) == ["listed", "per_item"]


async def test_the_check_runs_once_a_page_of_rows(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_derived, "BATCH", 1)
    second = ItemRef(MIRROR, "drive://acme/thread-2")
    _per_item(fake, "notes/a", 9)
    _per_item(fake, "notes/b", 10, second)
    rows = await _finish_lines(fake)
    assert rows.lines == {MIRROR: 2}
    assert (fake.loads, fake.checks) == ([[90], [100]], [[ITEM], [second]])


async def test_an_unverifiable_check_hides_every_per_item_row(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no check that can verify, the real admission admits nothing: the preview fails
    closed with no error."""
    monkeypatch.setattr(namespace_labels, "items_admitted", _ITEMS_ADMITTED)
    monkeypatch.setattr(speaker_derived.label_scope, "item_check", lambda: None)
    _per_item(fake)
    fake.admitted = {ITEM}
    rows = await _finish_lines(fake)
    assert _shown(rows) == ([], 0, 0) and rows.lines == {MIRROR: 1}


async def test_a_none_ceiling_checks_no_item(fake: Fake) -> None:
    _per_item(fake)
    fake.admitted = {ITEM}
    with speaker_derived.label_scope.per_item_ceiling(Rows.NONE):
        rows = await _finish_lines(fake)
    assert rows.listed == [] and rows.lines == {MIRROR: 1} and fake.checks == []


async def test_a_mirror_line_carries_its_derived_figure_for_a_platform_admin_alone(
    fake: Fake,
) -> None:
    """The preview sums each block's hidden per-item rows on the mirror lines of its
    answered blocks; only a caller who sees a line's count sees its figure."""
    _per_item(fake)
    _per_item(fake, "notes/two", 10)

    async def answer(platform: bool) -> SpeakerPreviewNamespace:
        block = SpeakerPreviewNamespace.model_construct(
            namespace=NS,
            documents=[],
            mirrors=[SpeakerMirrorLine(code=MIRROR, sources=["Team Drive"])],
        )
        finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
        await finder.page(_runs(), [PLANNING])
        ctx = SimpleNamespace(
            input=SimpleNamespace(org=ORG),
            may_admin=_admin,
            record=_Record(),
            counts_mirrors=platform,
        )
        await speaker_preview._derived(ctx, [block], {NS: finder}, org_reach=True)  # type: ignore[arg-type]
        return block

    shown = await answer(platform=False)
    assert shown.mirrors[0].derived is None
    assert (shown.derived_rows, shown.derived_more, shown.derived_outside_scope) == ([], 0, 0)
    assert (await answer(platform=True)).mirrors[0].derived == 2


async def test_a_derived_document_is_not_listed_where_a_class_of_its_namespace_is_hidden(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a preview lists a derived document, whose summary is its title and the
    start of its text, or records the blocks' derived rows, for a request a field class
    of the document's namespace is hidden from (each request with another party); when
    it refuses the admin alone; when the refusal names a party of the request; or when
    it names the namespace of a derived document the caller does not administer, which
    declares the class too and is not listed."""
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    fake.page("doc://made-up/one", f"Summary: {SAID}", PLANNING, ns="restricted")
    parties_world(
        monkeypatch,
        [
            Declaration(ns, "customer", "customer_id", "facet:plans/customer")
            for ns in ("restricted", WIKI)
        ],
    )

    async def answer() -> tuple[SpeakerPreviewNamespace, _Record]:
        block = SpeakerPreviewNamespace.model_construct(namespace=NS, documents=[], mirrors=[])
        finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
        await finder.page(_runs(), [PLANNING])
        ctx = SimpleNamespace(
            input=SimpleNamespace(org=ORG), may_admin=_admin, record=_Record(), counts_mirrors=False
        )
        try:
            await speaker_preview._derived(ctx, [block], {NS: finder}, org_reach=True)  # type: ignore[arg-type]
        finally:
            recorded.append(len(ctx.record.rows))
        return block, ctx.record

    recorded: list[int] = []
    alone = principal("admin", org=ORG, namespaces=(NS, WIKI), subject="ci", service_account=False)
    with acting_as(alone):
        block, _record = await answer()
    assert [(r.namespace, r.summary) for r in block.derived_rows] == [(WIKI, "Notes")]
    assert recorded == [2]

    requests = await requests_with_another_party(
        monkeypatch, "erasure.speaker_preview", org=ORG, namespace=WIKI
    )
    assert len(requests) == 5
    for auth, bound in requests:
        with acting_as(auth), reach.bound(bound, metered=False):
            with pytest.raises(AuthInsufficientError) as refused:
                await answer()
        assert refused.value.extra == {"reason": "field_class_not_granted"}
        message = refused.value.message
        assert "erasure.speaker_preview" in message and "'customer_id'" in message
        assert f"namespace '{WIKI}'" in message and "'restricted'" not in message
        assert not any(word in message for word in ("helper", "group:g", "u1", "gateway"))
    assert recorded == [2, 0, 0, 0, 0, 0]


def test_the_preview_hash_covers_no_mirror_line_figure() -> None:
    """A row added behind a mirror between a platform admin's preview and its
    confirmation moves the line's figures, never the hash the confirmation checks."""

    def block(count: int, derived: int) -> SpeakerPreviewNamespace:
        line = SpeakerMirrorLine(code=MIRROR, sources=["Team Drive"], count=count, derived=derived)
        return SpeakerPreviewNamespace.model_construct(namespace=NS, documents=[], mirrors=[line])

    assert speaker_preview._hash_parts(ORG, [block(1, 0)]) == speaker_preview._hash_parts(
        ORG, [block(4, 40)]
    )


# ============================================================
# Rows found through the person's copies behind a mirror line
# ============================================================

COPY = ItemRef(MIRROR, "drive://acme/standup-copy")  # one of the person's copies there
OTHER_COPY = ItemRef(MIRROR, "drive://acme/retro-copy")


def _hashes(*said: str) -> frozenset[str]:
    return sm.text_run_hashes(ORG, list(said))


def _carrying(
    fake: Fake, key: str, label: int, *items: ItemRef, text: str = SAID, froms: Sequence[str] = ()
) -> None:
    """A shadow row quoting `text` whose label set carries `items`, found from them alone
    unless a `derived_from` edge names one of `froms`."""
    fake.memo(key, f"Decided: {text}", *froms, ns=SHADOW, label=label)
    fake.sets[SHADOW] = (
        *(s for s in fake.sets.get(SHADOW, ()) if s.label_set_id != label),
        ShadowSet(label, ("eng#0",), label * 10, len(items)),
    )
    fake.items[label * 10] = items
    fake.shadow_ids[SHADOW] = (*fake.shadow_ids.get(SHADOW, ()), label)
    fake.carried[(SHADOW, label)] = frozenset(items)


async def _finish_mirrored(
    fake: Fake,
    mirrored: dict[str, frozenset[str]],
    *,
    listed: Sequence[str] = (),
    cut: bool = False,
) -> speaker_derived.BlockRows:
    """A block with `listed` items of its own and a page of the person's copies behind its
    mirror line (address there -> the run hashes of their words), searched as the preview
    searches them, with `cut` up to a bound the person's copies there pass."""
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    if cut:
        finder.cut.add(MIRROR)
    await finder.page(_runs(), listed)
    await finder.mirrored_documents(MIRROR, mirrored)
    carried = await finder.mirrored_items([(MIRROR, u) for u in mirrored])
    await finder.mirrored_shadows(MIRROR, {u: mirrored[u] for _m, u in carried})
    own = {(NS, u) for u in listed}
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], own, in_reach=_org_reach, may_admin=_admin, mirror_codes=(MIRROR,)
    )
    return rows[NS]


async def test_a_row_built_only_from_a_copy_is_judged_on_the_copy_and_hidden_on_its_line(
    fake: Fake,
) -> None:
    """A shadow row whose label carries the copy, a document whose link names it and a
    shadow row an older version of which carried it, while its head's label carries no
    item: each quotes the person's words there, which a confirmation that includes the
    line erases, so each is judged on the copy as on a listed item. Per-item by the copy,
    each is hidden and counted on the line for a requester the copy's list does not
    admit, and listed for one it admits, and marked as built only from copies, so it
    covers no added row of its key."""
    _carrying(fake, "notes/ship", 9, COPY)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", COPY.source_uri, item_ns=MIRROR)
    older = fake.memo("notes/older", f"Decided: {SAID}", ns=SHADOW, label=5)
    fake.sets[SHADOW] = (*fake.sets[SHADOW], ShadowSet(5, ("eng#0",)))
    fake.older.append((older.key, 9))
    hidden = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)})
    assert _shown(hidden) == ([], 0, 0) and hidden.lines == {MIRROR: 3}
    recorded = _recorded(hidden)
    assert len(recorded) == 3
    for value in recorded.values():
        assert (value["state"], value["basis"], value["path"]) == (
            "per_item",
            "quotes",
            "derived_from",
        )
        assert (value["per_item"], value["line"]) == (True, MIRROR)
        assert value["sources"] == [[MIRROR, COPY.source_uri]]
        assert value[speaker_derived.FROM_COPIES] is True
    assert fake.checks == [[COPY]]
    fake.admitted = {COPY}
    listed = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)})
    assert len(listed.listed) == 3 and listed.lines == {}
    for value in _recorded(listed).values():
        assert (value["state"], value[speaker_derived.FROM_COPIES]) == ("listed", True)


async def test_a_row_is_judged_against_the_copies_its_label_carries_alone(fake: Fake) -> None:
    """The page's other copy holds the words the row quotes, but its label carries only
    the copy that does not: it holds nothing of the person, and is recorded `kept`."""
    _carrying(fake, "notes/ship", 9, OTHER_COPY)
    page = {COPY.source_uri: _hashes(SAID), OTHER_COPY.source_uri: _hashes(OTHER)}
    rows = await _finish_mirrored(fake, page)
    assert rows.listed == [] and rows.lines == {}
    [value] = _recorded(rows).values()
    assert (value["state"], value["basis"], value["sources"]) == (
        "kept",
        "",
        [[MIRROR, OTHER_COPY.source_uri]],
    )


async def test_a_row_built_from_a_listed_item_and_a_copy_is_per_item_by_the_copy(
    fake: Fake,
) -> None:
    """A document whose link names a listed item and a copy, and a shadow row with an edge
    to the listed item whose label carries the copy: judged on the listed item's words,
    hidden and counted on the copy's line for a requester the copy's list does not admit,
    listed for one it admits, with the listed item's address and never the copy's in its
    path. Its basis holds on the listed item whatever lines the confirmation includes, so
    it is not marked as resting on copies."""
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    fake.links.append(derived_rows.DocumentLink(WIKI, "wiki://acme/notes", MIRROR, COPY.source_uri))
    _carrying(fake, "notes/ship", 9, COPY, froms=[PLANNING])
    copies = {COPY.source_uri: _hashes(SAID)}
    hidden = await _finish_mirrored(fake, copies, listed=[PLANNING])
    assert _shown(hidden) == ([], 0, 0) and hidden.lines == {MIRROR: 2}
    for value in _recorded(hidden).values():
        assert (value["state"], value["basis"], value["line"]) == ("per_item", "quotes", MIRROR)
        assert value["path"] == f"derived_from {PLANNING}"
        assert speaker_derived.FROM_COPIES not in value
    assert fake.checks[-1] == [COPY]
    fake.admitted = {COPY}
    listed = (await _finish_mirrored(fake, copies, listed=[PLANNING])).listed
    assert [(r.kind, r.key, r.basis, r.path) for r in listed] == [
        ("document", "wiki://acme/notes", "quotes", f"derived_from {PLANNING}"),
        ("shadow", "notes/ship", "quotes", f"derived_from {PLANNING}"),
    ]


async def test_a_row_quoting_only_a_copy_beside_a_listed_item_quotes_the_person(
    fake: Fake,
) -> None:
    """Built from a listed item whose words it does not quote and from a copy whose words
    it does: its basis counts the copy, so it is hidden and counted on the copy's line for
    a requester the copy's list does not admit, and listed as quoting for one it admits.
    Its basis rests on the copy, which a confirmation that leaves the line keeps, so it is
    marked as resting on copies whatever its state."""
    fake.page("wiki://acme/notes", f"Summary: {SAID}", RETRO)
    fake.links.append(derived_rows.DocumentLink(WIKI, "wiki://acme/notes", MIRROR, COPY.source_uri))
    rows = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)}, listed=[RETRO])
    assert _shown(rows) == ([], 0, 0) and rows.lines == {MIRROR: 1}
    [value] = _recorded(rows).values()
    assert (value["state"], value["basis"]) == ("per_item", "quotes")
    assert value["sources"] == [[MIRROR, COPY.source_uri], [NS, RETRO]]
    assert value[speaker_derived.FROM_COPIES] is True
    fake.admitted = {COPY}
    rows = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)}, listed=[RETRO])
    assert [(r.key, r.basis) for r in rows.listed] == [("wiki://acme/notes", "quotes")]
    [value] = _recorded(rows).values()
    assert (value["state"], value["basis"]) == ("listed", "quotes")
    assert value[speaker_derived.FROM_COPIES] is True  # it covers no added row of its key


async def test_a_listed_row_is_recorded_with_the_basis_it_is_listed_with(fake: Fake) -> None:
    """Naming the person, and quoting neither a listed item's words nor a copy's: listed
    as naming, and recorded so, for the export to serve as listed. A name holds on the
    listed item whatever lines the confirmation includes: not marked as resting on
    copies."""
    fake.page("wiki://acme/notes", "Ana Ruiz owns the follow-up", RETRO)
    fake.links.append(derived_rows.DocumentLink(WIKI, "wiki://acme/notes", MIRROR, COPY.source_uri))
    fake.admitted = {COPY}
    rows = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)}, listed=[RETRO])
    assert [(r.key, r.basis) for r in rows.listed] == [("wiki://acme/notes", "names")]
    [value] = _recorded(rows).values()
    assert (value["state"], value["basis"]) == ("listed", "names")
    assert speaker_derived.FROM_COPIES not in value


async def test_a_document_linked_past_the_search_bound_is_hidden_on_the_line(
    fake: Fake,
) -> None:
    """The search read the person's copies behind the line only up to its bound. A
    document built from a listed item also links to a document of that mirror the search
    did not match, perhaps a copy of theirs past the bound: it is per-item by the mirror
    with no address, which no list admits, so it is hidden and counted on the line even
    for a requester every copy's list admits, its path naming the listed item. One linked
    there only to a copy the search matched is per-item by that copy alone. With no cut,
    no link is read and the first is listed on its listed item."""
    past = "drive://acme/past-copy"
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    fake.links.append(derived_rows.DocumentLink(WIKI, "wiki://acme/notes", MIRROR, past))
    fake.page("wiki://acme/recap", f"Recap: {SAID}", PLANNING)
    fake.links.append(derived_rows.DocumentLink(WIKI, "wiki://acme/recap", MIRROR, COPY.source_uri))
    fake.admitted = {COPY, ItemRef(MIRROR, past)}
    copies = {COPY.source_uri: _hashes(SAID)}
    rows = await _finish_mirrored(fake, copies, listed=[PLANNING], cut=True)
    assert [(r.key, r.path) for r in rows.listed] == [
        ("wiki://acme/recap", f"derived_from {PLANNING}")
    ]
    assert (rows.more, rows.outside, rows.lines) == (0, 0, {MIRROR: 1})
    hidden = _recorded(rows)[derived_rows.document_key(WIKI, "wiki://acme/notes")]
    assert (hidden["state"], hidden["basis"], hidden["path"], hidden["line"]) == (
        "per_item",
        "quotes",
        f"derived_from {PLANNING}",
        MIRROR,
    )
    assert hidden["sources"] == [[MIRROR, ""], [NS, PLANNING]]
    assert fake.link_asks == [
        ([(WIKI, "wiki://acme/notes"), (WIKI, "wiki://acme/recap")], [MIRROR])
    ]
    assert fake.checks[-1] == [COPY]
    fake.link_asks.clear()
    whole = await _finish_mirrored(fake, copies, listed=[PLANNING])
    assert [r.key for r in whole.listed] == ["wiki://acme/notes", "wiki://acme/recap"]
    assert whole.lines == {} and fake.link_asks == []


async def test_a_copy_is_never_a_derived_row_of_its_own(fake: Fake) -> None:
    """A copy of the person's that is also built from a listed item goes with its mirror
    line, not with the derived rows."""
    fake.page(COPY.source_uri, f"Copy: {SAID}", PLANNING, ns=MIRROR)
    fake.page("wiki://acme/notes", f"Summary: {SAID}", PLANNING)
    rows = await _finish_mirrored(fake, {COPY.source_uri: _hashes(SAID)}, listed=[PLANNING])
    assert [r.key for r in rows.listed] == ["wiki://acme/notes"] and rows.lines == {}
    assert list(_recorded(rows)) == [derived_rows.document_key(WIKI, "wiki://acme/notes")]


async def test_a_label_set_carrying_copies_on_two_pages_is_read_once_a_block(
    fake: Fake,
) -> None:
    """The rows carrying the block's copies are read once from their addresses, and judged
    against each page's copies they carry: quoting only the copy on the second page, the
    row is found the person's there. Only the copies some row carries are answered."""
    _carrying(fake, "notes/ship", 9, OTHER_COPY, COPY)
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    loose = (MIRROR, "drive://acme/loose-copy")
    carried = await finder.mirrored_items(
        [(MIRROR, OTHER_COPY.source_uri), (MIRROR, COPY.source_uri), loose]
    )
    assert carried == [(MIRROR, OTHER_COPY.source_uri), (MIRROR, COPY.source_uri)]
    await finder.mirrored_shadows(MIRROR, {OTHER_COPY.source_uri: _hashes(OTHER)})
    await finder.mirrored_shadows(MIRROR, {COPY.source_uri: _hashes(SAID)})
    rows = await speaker_derived.finish_blocks(
        ORG, [finder], set(), in_reach=_org_reach, may_admin=_admin, mirror_codes=(MIRROR,)
    )
    [value] = _recorded(rows[NS]).values()
    assert (value["state"], value["basis"]) == ("per_item", "quotes")
    assert fake.labelled_asks == [[(SHADOW, 9)]]


async def test_no_copy_asks_for_no_carrier(fake: Fake) -> None:
    finder = speaker_derived.PreviewFinder(ORG, NS, NEEDLES)
    assert await finder.mirrored_items([]) == [] and fake.labelled_asks == []
