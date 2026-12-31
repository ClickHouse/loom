"""The label a held value's row takes on the write paths, and the scope the decisions on
the values a write's text holds are read under: a labelled document's held rows carry
its label through a single write (`commit_text`) and a bulk write's store; knowledge.add
builds its caller's label scope once and both decides over the document at the address
and reads its decisions under it, as knowledge.upsert does under the scope it is given; a
bulk write's batch reads them, and carries a kept placeholder's row, under the caller's
label scope it decides over its heads with, and a source worker's batch, which decides
over its heads as read, under none; and a relabel in place takes the document's held
rows to its new label, a failure there logged and the relabelled head left standing.

A defect these fail on: a labelled version's held row stored unlabelled, whose decision
every writer at the address then follows; a write whose screen reads decisions under
another scope than the one it decides over the head with; and a relabel that leaves the
held rows on the old label, so the document's new readers lose its decisions.

The credential-shaped value is joined from parts while a test runs.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import document_gate, item_links_write, screening, source_claims
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import writes as kh
from server.knowledge.domain import screen
from server.knowledge.store import held_items
from server.settings import settings
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _doc
from tests.unit.test_knowledge_writes import _Store

CLOUD = "AKIA" + "Q7" * 8
KEY = b"k" * 32
LABEL = {"label_set_id": 7, "reach_removed": ["ops#5:public"]}
COLUMNS = {**LABEL, "input_namespaces": ["ops"], "derived_from_run": ""}


@dataclass
class _Held:
    """What the held-value store was asked: the rows inserted, and the scope of each read
    of the decisions and of the rows a text keeps."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[LabelScope | None] = field(default_factory=list)
    kept: list[LabelScope | None] = field(default_factory=list)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> _Held:
    """Every replica screens and the deployment holds a value it finds; the hold key is
    stubbed, and the held-value store records what it is asked and holds no row."""
    h = _Held()

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return KEY

    async def decisions(org: str, ns: str, uris: Any, *, scope: Any, **_: Any) -> Any:
        h.decisions.append(scope)
        return {}

    async def kept(org: str, ns: str, uri: str, refs: Any, *, scope: Any, **_: Any) -> Any:
        h.kept.append(scope)
        return []

    async def insert(rows: list[dict[str, Any]], **_: Any) -> int:
        h.rows.extend(rows)
        return 1

    async def none(*_: Any, **__: Any) -> Any:
        return []

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "hold")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    monkeypatch.setattr(held_items, "held_by_ref", kept)
    monkeypatch.setattr(held_items, "insert_held", insert)
    monkeypatch.setattr(held_items, "stored_rows", none)
    monkeypatch.setattr(held_items, "retire_absent", none)
    return h


def _label(row: dict[str, Any]) -> tuple[int, list[str], int]:
    return (row["label_set_id"], row["reach_removed"], row["label_carried"])


def _placeholder(uri: str = "doc-a") -> str:
    """The placeholder an earlier write of another value left in the document at `uri`."""
    ref = screen.ref(screen.span_key(KEY, "an earlier value"), screen.document_key("o", "n", uri))
    return f"[secret held: cloud_key {ref}]"


def test_a_labelled_documents_single_write_gives_its_held_rows_its_label(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    store = _Store(monkeypatch)
    body = KnowledgeUpsertInput(org="o", namespace="n", source_uri="doc-a", content=f"k {CLOUD}")
    body._label_columns = dict(COLUMNS)
    asyncio.run(kh.handle_knowledge_upsert(body))
    (doc,) = store.documents
    assert (doc["label_set_id"], doc["reach_removed"]) == (7, ["ops#5:public"])
    (row,) = held.rows
    assert (row["revision"], *_label(row)) == (doc["revision"], 7, ["ops#5:public"], 1)


def test_a_labelled_entry_of_a_bulk_write_gives_its_held_rows_its_label(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    store = _Store(monkeypatch)
    entries = [
        {"source_uri": "doc-a", "content": f"k {CLOUD}"},
        {"source_uri": "doc-b", "content": f"k {CLOUD} too"},
    ]
    body = KnowledgeBulkAddInput.model_validate({"org": "o", "namespace": "n", "entries": entries})
    body.entries[0]._label_columns = dict(COLUMNS)
    asyncio.run(kh.handle_knowledge_bulk_add(body))
    docs = {d["source_uri"]: d for d in store.documents}
    assert (docs["doc-a"]["label_set_id"], docs["doc-b"]["label_set_id"]) == (7, 0)
    rows = {r["source_uri"]: _label(r) for r in held.rows}
    assert rows == {"doc-a": (7, ["ops#5:public"], 1), "doc-b": (0, [], 1)}


def _caller(monkeypatch: pytest.MonkeyPatch) -> tuple[LabelScope, list[str]]:
    """The caller's label scope of the target, which lacks a removal entry; each build of
    it recorded by its targets."""
    scope = LabelScope(targets=("n",), org="o", unheld={"n": ("ops#5:public",)})
    built: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        built.extend(targets or ())
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    return scope, built


def _decided_under(monkeypatch: pytest.MonkeyPatch) -> list[LabelScope | None]:
    """The scope each prepared write decides over the head with (`prepare_text`)."""
    seen: list[LabelScope | None] = []
    real = kh.prepare_text

    async def prepare(*args: Any, **kw: Any) -> Any:
        seen.append(kw.get("scope"))
        return await real(*args, **kw)

    monkeypatch.setattr(kh, "prepare_text", prepare)
    return seen


def test_an_add_reads_its_decisions_under_the_scope_it_decides_over_the_head_with(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    """knowledge.add builds its caller's label scope once: a document at the address that
    scope leaves out is decided over as none, and its decisions are none either."""
    _Store(monkeypatch)
    scope, built = _caller(monkeypatch)
    decided = _decided_under(monkeypatch)
    body = KnowledgeAddInput(org="o", namespace="n", source_uri="doc-a", content=f"k {CLOUD}")
    asyncio.run(kh.handle_knowledge_add(body))
    assert built == ["n"]
    assert decided == [scope] and held.decisions == [scope]
    assert decided[0] is held.decisions[0]


def test_an_upsert_reads_its_decisions_and_carries_under_the_scope_it_is_given(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    _Store(monkeypatch)
    scope, _ = _caller(monkeypatch)
    content = f"k {CLOUD} and {_placeholder()}"
    body = KnowledgeUpsertInput(org="o", namespace="n", source_uri="doc-a", content=content)
    asyncio.run(kh.handle_knowledge_upsert(body, scope=scope))
    assert held.decisions == [scope] and held.kept == [scope]


def test_a_bulk_batch_reads_its_decisions_and_carries_as_it_decides_over_its_heads(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    """knowledge.bulk_add decides over each entry's head under its caller's label scope
    of the target (`_Bulk.seen`): its screen reads the decisions, and its store carries a
    kept placeholder's row, under that same scope, so a document at an address the scope
    leaves out is none to both."""
    _Store(monkeypatch)
    scope, built = _caller(monkeypatch)
    entries = [{"source_uri": "doc-a", "content": f"k {CLOUD} and {_placeholder()}"}]
    body = KnowledgeBulkAddInput.model_validate({"org": "o", "namespace": "n", "entries": entries})
    asyncio.run(kh.handle_knowledge_bulk_add(body))
    assert built == ["n"]
    assert held.decisions == [scope] and held.kept == [scope]


def test_a_source_workers_batch_carries_its_kept_rows_under_no_scope(
    monkeypatch: pytest.MonkeyPatch, held: _Held
) -> None:
    """A source worker's batch decides over each head as read, and brings the worker's
    own screen of each entry: it builds no caller's label scope, and its store carries a
    kept placeholder's row under none, reading every row at the address."""
    _Store(monkeypatch)
    _, built = _caller(monkeypatch)

    @contextlib.asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        yield

    text = f"k {_placeholder()}"
    screened = screening.Screened(text, "", "", screen.NO_EDITS, (), (), (), (), 0, 0, False)
    batch = kh.SourceBatch(
        author="worker",
        review_route=turns.WORKER_PUT_BATCH,
        commit_guard=guard,
        screens={"doc-a": screened},
    )
    entries = [{"source_uri": "doc-a", "content": text}]
    body = KnowledgeBulkAddInput.model_validate({"org": "o", "namespace": "n", "entries": entries})
    asyncio.run(kh.store_source_batch(body, batch))
    assert built == []
    assert held.decisions == [] and held.kept == [None]


@pytest.fixture
def relabelled(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A relabel in place of a head of label set 9 whose claim is free and whose head has
    not moved, each step it takes recorded in order."""
    steps: list[Any] = []

    @contextlib.asynccontextmanager
    async def claim(*_: Any, **__: Any) -> AsyncIterator[bool]:
        yield True

    async def heads(org: str, ns: str, rows: dict[str, Any]) -> Any:
        return SimpleNamespace(rows=rows)

    async def admit(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(held=False)

    async def store_edit(now: Any, row: Any, *_: Any, **__: Any) -> None:
        steps.append(("row", row["label_set_id"]))

    async def relabel(org: str, ns: str, uri: str, *, was: Any, label: Any) -> None:
        steps.append(("held", was.label_set_id, label["label_set_id"]))

    async def owner(org: str, ns: str, uri: str, label: Any) -> None:
        steps.append(("owned", label["label_set_id"]))

    monkeypatch.setattr(source_claims, "claim_source", claim)
    monkeypatch.setattr(source_claims, "heads_under_claim", heads)
    monkeypatch.setattr(document_gate, "admit", admit)
    monkeypatch.setattr(kh, "_store_edit", store_edit)
    monkeypatch.setattr(held_items, "relabel", relabel)
    monkeypatch.setattr(item_links_write, "relabel_owner", owner)
    return steps


def test_a_relabel_in_place_takes_the_held_rows_to_the_new_label(relabelled: list[Any]) -> None:
    live = _doc(label_set_id=9, reach_removed=["ops#5:public"])
    label = {"label_set_id": 4, "reach_removed": [], "input_namespaces": ["ops"]}
    assert asyncio.run(kh.relabel_in_place(live, label))
    assert relabelled == [("row", 4), ("held", 9, 4), ("owned", 4)]


def test_a_relabel_whose_held_rows_fail_is_logged_and_stands(
    relabelled: list[Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(*_: Any, **__: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(held_items, "relabel", fails)
    label = {"label_set_id": 4, "reach_removed": []}
    with caplog.at_level("WARNING", logger=kh.log.name):
        assert asyncio.run(kh.relabel_in_place(_doc(label_set_id=9), label))
    assert relabelled == [("row", 4), ("owned", 4)]
    assert "keep its old label: ConnectionError" in caplog.text
