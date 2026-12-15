"""What a legal hold keeps that its sources' retention would delete now: a source target
counts its governance row's pending count, a document target counts when its head is past
the retention of a source its tags name, and a document under the same hold's source
target is counted once. The hold answers carry the count, and a failed count leaves it
null without failing the answer. legal_holds loads governance only inside its handlers."""

from __future__ import annotations

import ast
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.api.models_legal_holds import (
    HoldConflicts,
    HoldTargetInput,
    KnowledgeLegalHoldPlaceInput,
)
from server.knowledge.app import document_state, legal_holds, source_governance
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.source_governance import StoredState
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]
SIDS = {
    "calls": "11111111-2222-4333-8444-555555555555",
    "drive": "22222222-3333-4444-8555-666666666666",
}


def _head(days_old: float, source: str = "calls") -> HeadFacts:
    md = {
        "source_modified_at": (NOW - timedelta(days=days_old)).isoformat(),
        "source_item_type": "meeting_transcript",
    }
    return HeadFacts(1, False, None, "-", "d1", 1, md, (f"source:{source}",))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The four reads hold_conflicts sends: heads, the source list, controls, states."""
    state: dict[str, Any] = {
        "heads": {},
        "retention": {"calls": 30, "drive": 0},
        "pending": {"calls": 214},
    }

    async def head_facts(org: str, namespace: str, keys: Any) -> dict[str, HeadFacts]:
        return {k: state["heads"][k] for k in keys if k in state["heads"]}

    async def list_sources(org: str, namespace: str, **_: Any) -> list[KnowledgeSource]:
        return [
            KnowledgeSource(org=org, namespace=namespace, name=n, kind="recording", source_id=s)
            for n, s in SIDS.items()
        ]

    async def read_controls(org: str, namespace: str, names: Any) -> dict[str, dict[str, Any]]:
        return {
            n: {
                "source_id": SIDS[n],
                "retention_days": state["retention"][n],
                "retention_scope": "",
                "follow_store": 0,
                "recording_links": 0,
                "optout_reaction": "",
                "version": 1,
            }
            for n in names
        }

    async def read_states(org: str, namespace: str, names: Any) -> dict[str, StoredState]:
        return {
            n: StoredState(SIDS[n], {"counts": {"retention_pending": state["pending"][n]}})
            for n in names
            if n in state["pending"]
        }

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(sources_store, "list_sources", list_sources)
    monkeypatch.setattr(store_controls, "read_controls", read_controls)
    monkeypatch.setattr(gov_store, "read_states", read_states)
    monkeypatch.setattr(source_governance, "utc_now", lambda: NOW)
    return state


def _count(targets: list[tuple[str, str]]) -> int:
    found = asyncio.run(source_governance.hold_conflicts(ORG, NS, {"H-1": targets}))
    return found["H-1"].past_retention


def test_a_source_target_counts_its_pending_documents(reads: dict[str, Any]) -> None:
    assert _count([("source", "calls")]) == 214


def test_a_document_target_counts_when_past_its_sources_retention(reads: dict[str, Any]) -> None:
    reads["heads"] = {"zoom://old": _head(31), "zoom://young": _head(29)}
    assert _count([("document", "zoom://old")]) == 1
    assert _count([("document", "zoom://young")]) == 0


def test_a_document_of_a_source_without_retention_counts_nothing(reads: dict[str, Any]) -> None:
    reads["heads"] = {"drive://old": _head(400, "drive")}
    assert _count([("document", "drive://old")]) == 0


def test_a_document_under_the_same_holds_source_target_is_counted_once(
    reads: dict[str, Any],
) -> None:
    reads["heads"] = {"zoom://old": _head(31)}
    assert _count([("source", "calls"), ("document", "zoom://old")]) == 214


def test_each_hold_is_counted_over_its_own_targets(reads: dict[str, Any]) -> None:
    reads["heads"] = {"zoom://old": _head(31)}
    found = asyncio.run(
        source_governance.hold_conflicts(
            ORG, NS, {"H-1": [("source", "calls")], "H-2": [("document", "zoom://old")]}
        )
    )
    assert found == {
        "H-1": HoldConflicts(past_retention=214),
        "H-2": HoldConflicts(past_retention=1),
    }


# ---- through the place handler ----


@pytest.fixture
def placing(monkeypatch: pytest.MonkeyPatch, world: HoldsWorld) -> list[dict[str, Any]]:
    """A build that places holds on a ready fleet, with hold_conflicts recorded."""
    monkeypatch.setattr(legal_holds, "PLACES_HOLDS", True)

    async def ready() -> bool:
        return True

    monkeypatch.setattr(legal_holds, "place_ready", ready)
    world.source("calls")
    world.doc("docs://contract.pdf", "calls", title="Acme MSA")
    calls: list[dict[str, Any]] = []

    async def hold_conflicts(org: str, namespace: str, targets: Any) -> dict[str, HoldConflicts]:
        calls.append(dict(targets))
        return {label: HoldConflicts(past_retention=1) for label in targets}

    monkeypatch.setattr(source_governance, "hold_conflicts", hold_conflicts)
    return calls


def _place(dry_run: bool) -> Any:
    body = KnowledgeLegalHoldPlaceInput(
        org=ORG,
        namespace=NS,
        reason="Matter 14",
        targets=[HoldTargetInput(kind="document", value="docs://contract.pdf")],
        dry_run=dry_run,
    )
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_place(body))


def test_a_place_dry_run_counts_under_the_empty_key(placing: list[dict[str, Any]]) -> None:
    out = _place(dry_run=True)
    assert out.hold.conflicts == HoldConflicts(past_retention=1)
    assert list(placing[0]) == [""]
    assert placing[0][""] == [("document", "docs://contract.pdf")]


def test_a_placed_hold_counts_under_its_label(placing: list[dict[str, Any]]) -> None:
    out = _place(dry_run=False)
    assert out.placed
    assert list(placing[-1]) == [out.hold.hold_id]


def test_a_failed_count_leaves_conflicts_null_and_the_hold_placed(
    placing: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def down(org: str, namespace: str, targets: Any) -> dict[str, HoldConflicts]:
        raise RuntimeError("down")

    monkeypatch.setattr(source_governance, "hold_conflicts", down)
    with caplog.at_level(logging.WARNING):
        out = _place(dry_run=False)
    assert out.placed and out.hold.conflicts is None
    assert sum("conflicts not counted" in r.getMessage() for r in caplog.records) == 1


# ---- import direction ----


def _module_imports(rel: str) -> set[str]:
    names: set[str] = set()
    for node in ast.parse((ROOT / rel).read_text()).body:
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {f"{node.module}.{a.name}" for a in node.names} | {node.module}
    return names


def test_legal_holds_loads_governance_only_inside_its_handlers() -> None:
    assert not any(
        "source_governance" in n for n in _module_imports("server/knowledge/app/legal_holds.py")
    )
    assert "server.knowledge.app.legal_holds" in _module_imports(
        "server/knowledge/app/source_governance.py"
    )
