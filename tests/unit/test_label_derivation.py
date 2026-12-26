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
from server.memory.domain.labels import derivable, remap_entries, removals_of, stale_entry
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE

PLAIN = {"namespace": "team", "label_set_id": 0, "reach_removed": []}
SHADOW = {"namespace": naming.shadow_of("team"), "label_set_id": 7, "reach_removed": []}
REMOVED = {"namespace": "team", "label_set_id": 0, "reach_removed": ["ops#5:public"]}


def test_a_derivation_leaves_out_shadow_rows_and_before_the_gate_rows_with_removals() -> None:
    assert derivable([PLAIN, SHADOW, REMOVED], gated=True) == ([PLAIN, REMOVED], 1)
    assert derivable([PLAIN, SHADOW, REMOVED], gated=False) == ([PLAIN], 2)
    # A labelled row read in its target's name is left out on its set id alone.
    assert derivable([{**PLAIN, "label_set_id": 3}], gated=True) == ([], 1)


@pytest.mark.parametrize("column", ["namespace", "label_set_id", "reach_removed"])
def test_a_row_read_without_a_label_column_is_refused_not_taken_as_plain(column: str) -> None:
    row = {c: v for c, v in REMOVED.items() if c != column}
    with pytest.raises(KeyError):
        derivable([row], gated=False)


def test_a_derived_row_carries_the_sorted_union_of_its_sources_removals() -> None:
    rows = [
        {"reach_removed": ["ops#5:public", "hr#2:everyone"]},
        {"reach_removed": ["ops#5:public"]},
        {"reach_removed": None},
    ]
    assert removals_of(rows) == ("hr#2:everyone", "ops#5:public")
    assert removals_of([]) == ()
    with pytest.raises(KeyError):
        removals_of([{}])


def test_entries_move_to_the_holders_they_land_as_with_their_rules() -> None:
    """Only an entry at the incarnation a holder names moves; one of another incarnation,
    which no reader holds, keeps its name."""
    holders = {"ops#5": "ops-legacy#9", "hr#2": "people#0"}
    entries = [
        "ops#5",
        "hr#2:everyone",
        "fin#1",
        "user:alice@example.com",
        "ops#5:public",
        "ops#4:public",
    ]
    assert remap_entries(entries, holders) == (
        "fin#1",
        "ops#4:public",
        "ops-legacy#9",
        "ops-legacy#9:public",
        "people#0:everyone",
        "user:alice@example.com",
    )


def test_an_entry_of_an_erased_incarnation_is_stale() -> None:
    """`ops` was erased and made again (incarnation 7): a row labelled `ops#5`, or carrying
    a removal of it, is read by no one, and so is one naming a namespace the map lacks."""
    current = {"ops": 7, "hr": 2}
    assert stale_entry(["ops#7", "hr#2:everyone", "user:alice@example.com"], current) == ""
    assert stale_entry(["hr#2", "ops#5"], current) == "ops#5"
    assert stale_entry(["ops#5:everyone"], current) == "ops#5:everyone"
    assert stale_entry(["fin#0"], current) == "fin#0"


def test_derive_from_counts_what_it_leaves_out_per_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import metrics

    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        metrics, "count_labels_derivation_skipped", lambda w, n: counted.append((w, n))
    )
    assert derivations.derive_from("w", [PLAIN, SHADOW, REMOVED], gated=False) == [PLAIN]
    assert derivations.derive_from("w", [PLAIN], gated=False) == [PLAIN]
    assert counted == [("w", 2)]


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


class _TitlerCH:
    """The titler pass's ClickHouse reads: the candidate threads, no stored thread row,
    and each thread's opening turns by its id."""

    def __init__(self, turns: dict[str, list[dict[str, Any]]]) -> None:
        self.turns = turns

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if "GROUP BY c.org" in sql:
            return [
                {"org": "o", "namespace": "team", "thread_id": t, "agent": "a", "n": 5}
                for t in self.turns
            ]
        return self.turns.get(str(params.get("tid")), [])


async def test_a_titler_pass_derives_from_plain_turns_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A titler pass with the scripted provider over two threads: one with a plain turn
    that carries removals beside a labelled turn and a turn of the shadow is titled from
    the plain turn alone and stores its removals; one whose turns are all labelled makes
    no model call and stores no title. Each turn left out is counted under the titler."""
    import server.core.ch as chmod
    import server.llm.client as llm_client
    from server.knowledge.workers import conversation_titler as titler
    from server.observability import metrics
    from tests.unit.llm_fake import ScriptedLLM

    labelled = {**PLAIN, "label_set_id": 4}
    ch = _TitlerCH(
        {
            "mixed": [
                {**REMOVED, "role": "user", "content": "plain question"},
                {**labelled, "role": "user", "content": "labelled question"},
                {**SHADOW, "role": "assistant", "content": "shadow answer"},
            ],
            "labelled": [
                {**labelled, "role": "user", "content": "labelled question"},
                {**SHADOW, "role": "assistant", "content": "shadow answer"},
            ],
        }
    )
    # A model name that is not the titler's own skip of a fake client.
    llm = ScriptedLLM(["A plain title"], model="scripted-title")
    stored: list[dict[str, Any]] = []
    skipped: list[tuple[str, int]] = []

    async def gated() -> bool:
        return True

    async def insert(row: dict[str, Any], **_: Any) -> None:
        stored.append(row)

    monkeypatch.setattr(chmod, "get_client", lambda: ch)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: llm)
    monkeypatch.setattr(derivations, "derivation_gated", gated)
    monkeypatch.setattr(titler.conversation_repo, "insert_thread", insert)
    monkeypatch.setattr(
        metrics, "count_labels_derivation_skipped", lambda w, n: skipped.append((w, n))
    )
    result = await titler.run_pass()
    assert result.titled == 1
    assert [c.user for c in llm.calls] == ["user: plain question"]
    assert [(r["thread_id"], r["title"], r["reach_removed"]) for r in stored] == [
        ("mixed", "A plain title", ["ops#5:public"])
    ]
    assert skipped == [(titler.WORKER, 2), (titler.WORKER, 2)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_extractor_takes_no_shadow_row_and_no_row_with_removals() -> None:
    """On the real table: of a plain row, a shadow row and a row that carries removals, the
    candidate read takes the plain one alone, and phase two returns the label columns
    `derive_from` reads."""
    from server.memory.store import entities

    cols = (
        "org, namespace, agent, user_id, session_id, memory_id, memory_key, memory_type, "
        "value, status, version, label_set_id, reach_removed"
    )
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        f"INSERT INTO loom.memory ({cols}) VALUES "
        "('o', 'team', 'a', '-', '-', generateUUIDv4(), 'tea', 'semantic', 'v', 'active', 1, "
        "0, []), "
        "('o', 'team~derived', 'a', '-', '-', generateUUIDv4(), 'plan', 'semantic', 'v', "
        "'active', 1, 7, []), "
        "('o', 'team', 'a', '-', '-', generateUUIDv4(), 'pay', 'semantic', 'v', 'active', 1, "
        "0, ['ops#5:public'])",
    )
    keys = await entities.find_unentitied_keys(batch_size=10, ch=ch, exclude_orgs=frozenset())
    assert [(k["namespace"], k["memory_key"]) for k in keys] == [("team", "tea")]
    rows = await entities.read_unentitied_rows(keys, ch=ch)
    assert [(r["memory_key"], r["label_set_id"], r["reach_removed"]) for r in rows] == [
        ("tea", 0, [])
    ]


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


class _Record:
    """A driver record as asyncpg returns one: columns by key, no `get`, and no Mapping."""

    def __init__(self, **columns: Any) -> None:
        self._columns = columns

    def __getitem__(self, key: str) -> Any:
        return self._columns[key]

    def keys(self) -> Any:
        return self._columns.keys()


async def test_postgres_thread_titles_read_driver_records_through_the_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every plain title is served, and one whose removal lapsed for the reader is not."""
    from server.core import label_scope, pg
    from server.core.label_scope import LabelScope
    from server.knowledge.store import pg_threads

    def thread(thread_id: str, removed: list[str]) -> _Record:
        return _Record(
            namespace="team",
            thread_id=thread_id,
            title=f"title {thread_id}",
            label_set_id=0,
            reach_removed=removed,
        )

    async def fetch(*_: Any) -> list[_Record]:
        return [thread("t1", []), thread("t2", ["ops#5:public"])]

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=("team",), unheld={"team": ("ops#5:public",)})

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(label_scope, "scope", scope)
    titles = await pg_threads.titles("o", [("team", "t1"), ("team", "t2")])
    assert titles == {("team", "t1"): "title t1"}
