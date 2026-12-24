"""A derivation reads no labelled row and its derived row carries its sources' removals.

A defect this fails on: a worker that sends a shadow row's text to a model, derives from a
row with removals before every build carries them, or writes a derived row without the
removals of the rows it read, so a reader a removal hides a source from is served what
was built from it.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import naming
from server.memory.app import labels as derivations
from server.memory.domain.labels import carried, derivable, remap_entries

PLAIN = {"namespace": "team", "label_set_id": 0, "reach_removed": []}
SHADOW = {"namespace": naming.shadow_of("team"), "label_set_id": 7, "reach_removed": []}
REMOVED = {"namespace": "team", "label_set_id": 0, "reach_removed": ["ops#5:public"]}


def test_a_derivation_leaves_out_shadow_rows_and_before_the_gate_rows_with_removals() -> None:
    assert derivable([PLAIN, SHADOW, REMOVED], gated=True) == ([PLAIN, REMOVED], 1)
    assert derivable([PLAIN, SHADOW, REMOVED], gated=False) == ([PLAIN], 2)
    # A labelled row read in its target's name is left out on its set id alone.
    assert derivable([{**PLAIN, "label_set_id": 3}], gated=True) == ([], 1)
    # A row read without its label columns is one of a target with no label.
    assert derivable([{"namespace": "team"}], gated=False) == ([{"namespace": "team"}], 0)


def test_a_derived_row_carries_the_sorted_union_of_its_sources_removals() -> None:
    rows = [
        {"reach_removed": ["ops#5:public", "hr#2:everyone"]},
        {"reach_removed": ["ops#5:public"]},
        {"reach_removed": None},
        {},
    ]
    assert carried(rows) == ("hr#2:everyone", "ops#5:public")
    assert carried([]) == ()


def test_entries_move_to_the_namespaces_they_land_as_with_their_rules() -> None:
    holders = {"ops": "ops-legacy#9", "hr": "people#0"}
    entries = ["ops#5", "hr#2:everyone", "fin#1", "user:alice@example.com", "ops#4:public"]
    assert remap_entries(entries, holders) == (
        "fin#1",
        "ops-legacy#9",
        "ops-legacy#9:public",
        "people#0:everyone",
        "user:alice@example.com",
    )


def test_derive_from_counts_what_it_leaves_out_per_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import metrics

    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        metrics, "count_labels_derivation_skipped", lambda w, n: counted.append((w, n))
    )
    assert derivations.derive_from("w", [PLAIN, SHADOW, REMOVED], gated=False) == [PLAIN]
    assert derivations.derive_from("w", [PLAIN], gated=False) == [PLAIN]
    assert counted == [("w", 2)]


def test_a_pass_leaves_a_shadow_namespace_out() -> None:
    assert derivations.skips_namespace("w", naming.shadow_of("team"))
    assert not derivations.skips_namespace("w", "team")


async def test_the_titler_titles_from_plain_turns_and_stores_their_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread with a labelled turn and a turn that carries removals: the model reads the
    other turns only, and the stored title carries their removals."""
    from datetime import datetime

    from server.knowledge.workers import conversation_titler as titler

    turns = [
        {**PLAIN, "role": "user", "content": "plain question"},
        {**PLAIN, "label_set_id": 4, "role": "user", "content": "labelled question"},
        {**REMOVED, "role": "assistant", "content": "answer"},
    ]
    asked: list[str] = []
    stored: list[dict[str, Any]] = []

    async def opening(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return turns

    async def ask(row: Any, llm: Any, snippet: str) -> str:
        asked.append(snippet)
        return "A plain title"

    async def insert(row: dict[str, Any]) -> None:
        stored.append(row)

    monkeypatch.setattr(titler.conversation_repo, "opening_turns", opening)
    monkeypatch.setattr(titler.conversation_repo, "insert_thread", insert)
    monkeypatch.setattr(titler, "_ask_title", ask)
    row: Any = {
        "org": "o",
        "namespace": "team",
        "thread_id": "t1",
        "agent": "a",
        "user_id": "-",
        "run_id": "",
        "created_at": datetime(2026, 1, 1),
    }
    out = await titler._make_title(row, titler.ConversationTitlerConfig(), None, gated=True)
    assert out == "titled"
    assert asked == ["user: plain question\nassistant: answer"]
    assert stored[0]["title"] == "A plain title"
    assert stored[0]["reach_removed"] == ["ops#5:public"]
    # Before the gate the turn with removals is left out too, and the title carries none.
    asked.clear(), stored.clear()
    await titler._make_title(row, titler.ConversationTitlerConfig(), None, gated=False)
    assert asked == ["user: plain question"] and stored[0]["reach_removed"] == []


def test_the_extractor_reads_no_shadow_candidate() -> None:
    """The candidate read leaves derived shadows out, and phase two returns the label
    columns `derive_from` reads."""
    import inspect

    from server.memory.store import entities

    assert "endsWith(m.namespace, {shadow_suffix:String})" in inspect.getsource(
        entities.find_unentitied_keys
    )
    source = inspect.getsource(entities.read_unentitied_rows)
    assert "label_set_id" in source and "reach_removed" in source


async def test_the_profile_fold_sends_no_row_that_carries_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.workers import profile_consolidation as fold

    seen: list[list[str]] = []

    async def facts(**_: Any) -> list[dict[str, Any]]:
        return [
            {**PLAIN, "memory_id": "m1", "memory_key": "user_a", "value": '"tea"', "since": ""},
            {**REMOVED, "memory_id": "m2", "memory_key": "user_b", "value": '"x"', "since": ""},
        ]

    def render(rows: list[dict[str, Any]]) -> str:
        seen.append([r["memory_id"] for r in rows])
        return ""  # nothing to fold: the pass stops before the model

    monkeypatch.setattr(fold, "user_facts", facts)
    monkeypatch.setattr(fold, "render_fold_input", render)
    cfg = fold.ProfileConsolidationConfig()
    row = {"org": "o", "namespace": "team", "user_id": "u"}
    assert await fold._consolidate_identity(None, row, cfg) is False
    assert seen == [["m1"]]
    # A shadow namespace is never folded.
    seen.clear()
    assert (
        await fold._consolidate_identity(None, {**row, "namespace": SHADOW["namespace"]}, cfg)
        is False
    )
    assert seen == []
