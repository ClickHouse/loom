"""Every surface that serves a memory reads its stage the same way: memory.get and the
list carry `said_by` and `stage`, the listing filters on the SQL twin, the stack and session
start leave undecided rows out, and the loom_search lines print one label under one legend.
Statements run on clickhouse-local against the real `loom.memory` table."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain import memory_stage, served_label
from server.memory.store.rows import Identity, MemoryRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ASSISTANT = ["source:claude-code", "source_role:assistant"]
HEDGE = " — floated by the assistant; the user said maybe later"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _insert(*rows: tuple[str, str, list[str], int, int]) -> str:
    """`loom.memory` rows: (key, memory_type, tags, pinned, recall_count), each value the
    key's text with the hedge, as memory.set encodes it."""
    values = ", ".join(
        f"('o', 'ns', 'x', '-', '-', '{key}', '{mtype}', '{json.dumps(key + HEDGE)}', {tags}, "
        f"1, {pinned}, {recalls})"
        for key, mtype, tags, pinned, recalls in rows
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_type, value, tags, version, pinned, recall_count) VALUES {values}"
    )


ROWS = _insert(
    ("idea", "preference", ASSISTANT, 0, 3),
    ("pinned_idea", "decision", [*ASSISTANT, "decision:proposed"], 1, 3),
    ("direct", "semantic", [], 0, 3),
    ("adopted", "decision", memory_stage.adopted_tags([*ASSISTANT, "decision:proposed"]), 0, 3),
)


@pytest.fixture
async def kept(tmp_path: Path) -> KeptCH:
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_usage_totals"), ddl("memory_reinforcement"))
    await kept.execute(ROWS)
    return kept


@needs_clickhouse
async def test_list_undecided_only_where(kept: KeptCH) -> None:
    from server.memory.store import reads

    ident = Identity(org="o", namespace="ns", agent="x")
    rows = await reads.list_by_namespace(ident, scope=WHOLE_NAMESPACE, undecided_only=True, ch=kept)
    assert [r.memory_key for r in rows] == ["idea"]
    count = await reads.count_by_namespace(
        ident, scope=WHOLE_NAMESPACE, undecided_only=True, ch=kept
    )
    assert count == 1
    others = await reads.list_by_namespace(
        ident, scope=WHOLE_NAMESPACE, exclude_undecided=True, ch=kept
    )
    assert sorted(r.memory_key for r in others) == ["adopted", "direct", "pinned_idea"]


@needs_clickhouse
async def test_the_stack_serves_no_undecided_row(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    async def same_rows(_org: str, rows: list[Any]) -> tuple[list[Any], int]:
        return rows, 0

    async def no_guidance(_org: str, rows: list[Any]) -> list[Any]:
        return [None] * len(rows)

    monkeypatch.setattr(stack, "current_file_rows", same_rows)
    monkeypatch.setattr(stack, "recall_guidance_for_rows", no_guidance)
    fill = stack._StackFill(budget=4000)
    await stack._stack_recent(kept, MemoryStackInput(org="o", namespace="ns", agent="x"), fill)
    served = {e.memory_key: e.value for e in fill.entries}
    # the pinned idea is the pinned section's; the recent one leaves the idea out
    assert sorted(served) == ["adopted", "direct"]
    # every row the stack serves prints the option alone (`decided_value`)
    assert served == {"adopted": json.dumps("adopted"), "direct": json.dumps("direct")}


def _row(**kw: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "memory_key": "idea",
        "memory_type": "decision",
        "user_id": "-",
        "session_id": "-",
        "pinned": False,
        "expires_at": None,
        "value": "Move CI caching to a Redis sidecar" + HEDGE,
        "confidence": 1,
        "version": 1,
        "created_at": datetime.now(UTC).replace(tzinfo=None),
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "tags": [*ASSISTANT, "decision:proposed"],
    }
    return MemoryRow(**(fields | kw))


def test_memory_get_carries_stage_and_kept_tags() -> None:
    from server.memory.app.get_output import row_output

    def get(row: MemoryRow) -> Any:
        return row_output(row, sha="a" * 64, canonical_key=None, duplicate_of="", superseded_by="")

    out = get(_row())
    assert (out.said_by, out.stage) == ("assistant", "undecided")
    assert out.kept_tags == memory_stage.adopted_tags(_row().tags)
    # the JSON value is the stored text: `stage` says how to read it
    assert out.value == "Move CI caching to a Redis sidecar" + HEDGE
    # a pinned idea reads decided and still carries the tags a person's edit keeps
    pinned = get(_row(pinned=True))
    assert pinned.stage == "decided" and pinned.kept_tags == out.kept_tags
    decided = get(_row(tags=[*ASSISTANT[:1], "source_role:user"]))
    assert (decided.said_by, decided.stage, decided.kept_tags) == ("user", "decided", [])


def _plain_lines(hits: list[dict[str, Any]]) -> list[str]:
    from server.transport.mcp_tools import _memory_section_lines

    return _memory_section_lines({}, hits, 10)


def test_loom_search_lines_print_one_label_under_one_legend() -> None:
    guidance = {"next_step": "validate_lead"}
    hits = [
        {
            "memory_key": "ci_cache_redis_sidecar",
            "namespace": "app",
            "memory_type": "decision",
            "content_excerpt": "Move CI caching to a Redis sidecar" + HEDGE,
            "stage": "undecided",
            "said_by": "assistant",
            "use_guidance": guidance,
        },
        {
            "memory_key": "pinned_idea",
            "namespace": "app",
            "memory_type": "decision",
            "content_excerpt": "Pin exact versions" + HEDGE,
            "stage": "decided",
            "said_by": "assistant",
            "use_guidance": guidance,
        },
        {
            "memory_key": "other_idea",
            "namespace": "app",
            "memory_type": "preference",
            "content_excerpt": "Squash every merge",
            "stage": "undecided",
            "said_by": "assistant",
        },
    ]
    lines = _plain_lines(hits)
    assert lines[:3] == [
        "\nMemory hits:",
        served_label.legend(["(undecided, said=assistant)"]),
        "  - [ci_cache_redis_sidecar] (ns=app) (undecided, said=assistant) "
        "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later",
    ]
    # a decided row prints the option alone, with its step
    assert lines[3] == "  - [pinned_idea] (ns=app) Pin exact versions [use: validate_lead]"
    assert sum(served_label.SAID_PART in line for line in lines) == 1
    # no label, no legend
    assert not any("undecided" in line for line in _plain_lines(hits[1:2]))
