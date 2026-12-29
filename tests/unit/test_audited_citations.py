"""Which `derived_from` references a write's audit row keeps (`labels.audited_refs`), from
the label its own read computes (`labels.label_for_write`): a document only when that read
found the cited namespace's own document, none of a write whose label carries per-item
items, and every memory key. The read of each cited document runs through
`document_reads.readable_heads`, with its store, the mirror plan and the copies' checks
faked; the run records, fleet, readers and item checks are `test_per_item_write`'s. The
cited items of `governance.labelled_list` are read from the stored row."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz
from server.core import label_scope, naming
from server.core.datetimes import naive_utc_now
from server.knowledge.app import copy_freshness, document_reads, source_access, source_documents
from server.knowledge.app.source_access import Admitted
from server.knowledge.store import documents as documents_repo
from server.memory import store as memory_repo
from server.memory.api.models_declassify import DerivedItem
from server.memory.app import labelled_list, labels
from server.memory.domain.labels import LabelSet
from server.memory.store import declassify as declassify_store
from server.observability.audit import audit_row
from tests.unit.test_per_item_write import MIRROR, ORG, PERSON, _ctx
from tests.unit.test_per_item_write import world as world  # the fixture

# The collection the write cites, whose mirror holds its per-item copies under `SOURCE`.
DOCS, SOURCE = "docs", "s1"
# A document the collection holds itself, one it never held, and a per-item item's address,
# held only as a copy in the mirror: a tracker issue's link, which ends in its title's words.
OWN, GONE = "guide.md", "gone.md"
ITEM = "https://tracker.example.com/issue/IT-42/offboard-ada"
COPY = f"{ITEM}#{SOURCE}"
OWN_REF, GONE_REF, ITEM_REF = (f"knowledge:{DOCS}/{u}" for u in (OWN, GONE, ITEM))
# A memory key the writer reads, and one no namespace holds: both stay.
NOTE_REF, LOST_REF = "memory:notes/plan", "memory:notes/lost"


@dataclass
class Docs:
    """What the write's read of its citations finds: the addresses each namespace holds,
    the namespaces the writer does not read, those of the collection's own documents whose
    label the request's scope does not admit, whether the item's list admits the writer,
    and whether the request reads under an audience, which reads no mirrored copy."""

    heads: dict[str, set[str]] = field(default_factory=dict)
    unread: set[str] = field(default_factory=set)
    unadmitted: set[str] = field(default_factory=set)
    list_admits: bool = True
    audience: bool = False


def _head(namespace: str, uri: str) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "namespace": namespace,
        "version": 1,
        "superseded_at": None,
        "revision": 1,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [],
    }


@pytest.fixture
def docs(monkeypatch: pytest.MonkeyPatch, world: Any) -> Docs:
    state = Docs()

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        return namespace not in state.unread

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def head_reach(org: str, namespace: str, uris: list[str]) -> dict[str, Any]:
        held = state.heads.get(namespace, set())
        return {u: _head(namespace, u) for u in uris if u in held}

    async def scope(org: str, names: Any) -> Any:
        return None

    def admits(row: Any, scope: Any) -> bool:
        return row["source_uri"] not in state.unadmitted

    async def prepare(org: str, names: Any, **_: Any) -> Any:
        # A request cut to an audience gets the plain plan, which reads no copy.
        return SimpleNamespace(
            org=ORG,
            marked=not state.audience,
            failed=False,
            unread=False,
            discovery_sources={(MIRROR, SOURCE): DOCS},
        )

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Admitted]:
        if not state.list_admits:
            return []
        at = datetime(2026, 1, 1, tzinfo=UTC)
        return [
            Admitted(namespace, {"namespace": m, "source_uri": u}, {"ingested_at": at})
            for m, u in copies
            if u in state.heads.get(m, set())
        ]

    async def label_heads_by_keys(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        held = state.heads.get(identity.namespace, set())
        row = {"namespace": identity.namespace, "input_namespaces": [], "reach_removed": []}
        return [{**row, "memory_key": k, "label_set_id": 0} for k in keys if k in held]

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents_repo, "head_reach", head_reach)
    monkeypatch.setattr(document_reads, "label_scope", SimpleNamespace(scope=scope, admits=admits))
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(memory_repo, "label_heads_by_keys", label_heads_by_keys)
    state.heads["notes"] = {"plan"}
    return state


def _declared(*refs: str) -> labels.Declared:
    return labels.Declared(tuple(labels.parse_ref(r) for r in refs))


async def _label(*refs: str) -> LabelSet:
    return await labels.label_for_write(_ctx(PERSON), _declared(*refs))


def _stored(op: str, subject: dict[str, Any]) -> dict[str, Any]:
    """The subject an audit row of `op` stores."""
    stored: dict[str, Any] = json.loads(
        audit_row(op, ORG, "team", PERSON.subject, subject)["subject"]
    )
    return stored


async def test_a_write_keeps_the_documents_its_read_found_and_every_memory_key(
    docs: Docs,
) -> None:
    """Fails when a write whose read found the collection's own document at the cited
    address leaves that reference out of its audit row, which labelled outputs read their
    cited items from, or drops a memory key, found or not."""
    docs.heads[DOCS] = {OWN}
    label = await _label(OWN_REF, NOTE_REF, LOST_REF)
    assert label.items == () and "docs#0" in label.entries
    assert labels.audited_refs(label) == [OWN_REF, NOTE_REF, LOST_REF]
    stored = _stored("memory.set", {"memory_key": "k", **labels.audit_fields(label)})
    assert stored["derived_from"] == [OWN_REF, NOTE_REF, LOST_REF]


async def test_a_found_address_keeps_only_the_namespace_it_was_found_in(docs: Docs) -> None:
    """Fails when a document is kept by its address alone: the same address in a namespace
    the writer does not read was never found, and its reference is left out."""
    docs.heads.update({DOCS: {OWN}, "hidden": {OWN}})
    docs.unread = {"hidden"}
    label = await _label(OWN_REF, f"knowledge:hidden/{OWN}")
    assert labels.audited_refs(label) == [OWN_REF]


def test_a_version_in_the_derived_shadow_is_the_namespaces_own_document() -> None:
    """Fails when a cited document the read finds in its namespace's derived shadow, where
    a labelled version is stored, is not kept as the namespace's own; a copy in a mirror
    at another address is not."""
    refs = tuple(labels.parse_ref(r) for r in (OWN_REF, ITEM_REF))
    rows = [
        {"namespace": naming.shadow_of(DOCS), "source_uri": OWN},
        {"namespace": MIRROR, "source_uri": COPY},
    ]
    assert labels._kept_refs(refs, rows) == (OWN_REF,)


# The copy of the item the mirror holds, and the collection holding the item's address as
# a document of its own.
_COPY_HELD = {MIRROR: {COPY}}
_OWN_HELD = {DOCS: {ITEM}}


@pytest.mark.parametrize(
    ("held", "unresolved"),
    [
        pytest.param({}, {}, id="missing"),
        pytest.param(_COPY_HELD, {"unread": {DOCS}}, id="namespace the writer does not read"),
        pytest.param(_COPY_HELD, {"list_admits": False}, id="item whose list refuses the writer"),
        pytest.param(_COPY_HELD, {"audience": True}, id="read under an audience"),
        pytest.param(_OWN_HELD, {"unadmitted": {ITEM}}, id="own document the scope refuses"),
    ],
)
async def test_a_write_keeps_no_document_its_own_read_did_not_find(
    docs: Docs, held: dict[str, set[str]], unresolved: dict[str, Any]
) -> None:
    """Fails when the audit row of a write keeps the address of a document its own read
    did not resolve: the item's list no longer admits the writer, it reads under an
    audience, or the document is missing. Such a citation adds no item to the label, so
    the per-item rule alone would keep it, and the address can be a per-item item's and
    end in an upstream title's words while `loom.audit_log` outlives the item and every
    erasure. Its memory keys stay."""
    docs.heads.update({name: set(held_at) for name, held_at in held.items()})
    for name, value in unresolved.items():
        setattr(docs, name, value)
    label = await _label(ITEM_REF, GONE_REF, NOTE_REF)
    assert label.items == ()
    assert labels.audited_refs(label) == [NOTE_REF]
    stored = _stored("memory.set", {"memory_key": "k", **labels.audit_fields(label)})
    assert stored["derived_from"] == [NOTE_REF]
    assert "knowledge:" not in json.dumps(stored) and "offboard-ada" not in json.dumps(stored)


async def test_a_write_drawn_from_a_cited_item_keeps_no_document(docs: Docs) -> None:
    """A citation the write's read resolves to an admitted copy puts its item on the
    label, which does not say which reference reached it: the row keeps no document, the
    collection's own included, and every memory key."""
    docs.heads.update({DOCS: {OWN}, MIRROR: {COPY}})
    label = await _label(OWN_REF, ITEM_REF, NOTE_REF)
    assert [i.mirror for i in label.items] == [MIRROR]
    assert labels.audited_refs(label) == [NOTE_REF]


async def test_each_entry_of_a_bulk_write_keeps_what_its_own_read_found(docs: Docs) -> None:
    """Fails when a bulk write's audit row keeps, in an entry of its `labels`, a document
    that entry's read did not find, or any document of an entry drawn from a cited item;
    an entry whose read found the collection's own document keeps it."""
    docs.heads.update({DOCS: {OWN}, MIRROR: {COPY}})
    ctx = _ctx(PERSON, op="memory.bulk_set")
    with labels.one_call():
        read = await labels.entry_label(ctx, _declared(OWN_REF, NOTE_REF))
        unread = await labels.entry_label(ctx, _declared(GONE_REF, NOTE_REF))
        drawn = await labels.entry_label(ctx, _declared(OWN_REF, ITEM_REF, NOTE_REF))
    entries = [("read", read), ("unread", unread), ("drawn", drawn)]
    assert all(isinstance(label, LabelSet) for _, label in entries)
    fields = labels.bulk_audit_fields(entries)  # type: ignore[arg-type]
    stored = _stored("memory.bulk_set", {"count": 3, **fields})
    assert {key: entry["derived_from"] for key, entry in stored["labels"].items()} == {
        "read": [OWN_REF, NOTE_REF],
        "unread": [NOTE_REF],
        "drawn": [NOTE_REF],
    }


async def test_labelled_outputs_list_exactly_the_documents_the_write_kept(
    docs: Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled row's cited items name or count a document its write's own
    read did not find, a missing one or an item whose list refused the writer: the list
    reads them from the write's audit row (`declassify.cited`). The document the read
    found is listed; nothing is counted unreadable."""
    docs.heads.update({DOCS: {OWN}, MIRROR: {COPY}})
    docs.list_admits = False
    label = await _label(OWN_REF, GONE_REF, ITEM_REF)
    stored = _stored("memory.set", {"memory_id": "m1", **labels.audit_fields(label)})

    async def cited(org: str, targets: Any, **_: Any) -> dict[tuple[str, str, str], Any]:
        return {("team", "m1", ""): tuple(stored["derived_from"])}

    async def heads(org: str, wanted: Any, condition: str, params: Any) -> dict[Any, Any]:
        # At listing time the collection still holds its own document alone.
        own = ("knowledge", DOCS, OWN)
        held = declassify_store.Head("loom.documents", DOCS, OWN, "Guide", 1, 1, 0, (), ())
        return {own: held} if own in wanted else {}

    async def kept_at(org: str, pairs: Any, **_: Any) -> list[Any]:
        return list(pairs)

    async def where(params: Any, **_: Any) -> str:
        return "1"

    monkeypatch.setattr(declassify_store, "cited", cited)
    monkeypatch.setattr(declassify_store, "heads", heads)
    monkeypatch.setattr(copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(label_scope, "where", where)
    reader = SimpleNamespace(
        viewer=AsyncMock(return_value=True),
        titles=AsyncMock(side_effect=lambda held: [h.title for h in held]),
    )
    now = naive_utc_now()
    row = declassify_store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", "k"),
        version=1,
        id="m1",
        title="k",
        input_namespaces=("docs#0",),
        reach_removed=(),
        label_set_id=1,
        run="",
        writer=PERSON.subject,
        written_at=now,
        first_written_at=now,
    )
    listed = await labelled_list._derived(ORG, [row], reader)  # type: ignore[arg-type]
    assert listed == {
        ("loom.memory", "team~derived", "m1"): (
            [DerivedItem(kind="knowledge", namespace=DOCS, id=OWN, title="Guide")],
            0,
        )
    }
