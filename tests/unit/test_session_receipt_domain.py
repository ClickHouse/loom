"""A session receipt's pure rules (`server/insights/domain/session_receipt.py`,
`server/memory/domain/session_memory.py`) on one sample session: nine memories in five
reads, three used, one likely used, and a cost of three lines."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from server.insights.domain import session_receipt as receipt
from server.insights.domain.session_receipt import CallFacts, LedgerSum, TurnSum
from server.memory.domain.session_memory import Head, Serving, Signal, served_now, since_of
from server.tasks.domain.session_runs import SessionRun

NS = "acme"
DAY = datetime(2026, 11, 12, tzinfo=UTC)
END = DAY + timedelta(hours=12, minutes=16)
SHA = "a" * 64
OTHER = "b" * 64


def at(clock: str) -> datetime:
    hour, minute = clock.split(":")
    return DAY + timedelta(hours=int(hour), minutes=int(minute))


def serving(key: str, clock: str, *, answer: str = "", **kw: Any) -> Serving:
    fields: dict[str, Any] = {
        "operation": "memory.search",
        "version": 5,
        "content_sha256": SHA,
        "runs": ("R",),
        "own": True,
        "request_id": answer or f"r-{clock}",
    }
    return Serving(
        namespace=NS,
        memory_key=key,
        answer=answer or f"r-{clock}",
        served_at=at(clock),
        **(fields | kw),
    )


def head(memory_id: str, **kw: Any) -> Head:
    fields: dict[str, Any] = {
        "version": 5,
        "status": "active",
        "content_sha256": SHA,
        "gone": False,
        "pinned": False,
        "verified": False,
    }
    return Head(memory_id=memory_id, **(fields | kw))


SAMPLE = [
    *(serving(k, "10:02") for k in ("ch-port", "deploy-freeze", "naming", "owners")),
    *(serving(k, "10:41") for k in ("oauth-retry", "token-ttl")),
    serving("ch-port", "11:05"),
    serving("auth-owner", "11:20", operation="memory.for_file"),
    serving("retry-limits", "11:52"),
]
FACTS = {
    "r-10:02": CallFacts("http", "SessionStart", "session_start", ""),
    "r-10:41": CallFacts("http", "UserPromptSubmit", "topic", "not shown"),
    "r-11:05": CallFacts("http", "PostToolUseFailure", "error", "make test"),
    "r-11:20": CallFacts("http", "PreToolUse", "file", "src/auth.py"),
    "r-11:52": CallFacts("mcp", "", "", ""),
}
HEADS = {(NS, s.memory_key): [head(f"id-{s.memory_key}")] for s in SAMPLE}


def signal(key: str, outcome: str, clock: str = "12:16") -> Signal:
    return Signal(NS, f"id-{key}", outcome, at(clock))


SIGNALS = [
    signal("oauth-retry", "used"),
    signal("auth-owner", "used"),
    signal("retry-limits", "used"),
    signal("ch-port", "likely_used"),
]


def marked(servings: list[Serving], heads: Any, signals: list[Signal]) -> list[str]:
    return [s.outcome for s in served_now(servings, heads, signals)]


# ---- memory


def test_every_serving_has_one_outcome() -> None:
    reads = receipt.reads_of(served_now(SAMPLE, HEADS, SIGNALS), FACTS)
    assert [(r.trigger, r.cause, len(r.items)) for r in reads] == [
        ("session_start", "", 4),
        ("topic", "", 2),  # only a failed command and a file have a cause to show
        ("error", "make test", 1),
        ("file", "src/auth.py", 1),
        ("agent_search", "", 1),
    ]
    assert reads[2].items[0].likely_used and not reads[0].items[0].likely_used
    totals = receipt.totals_of(reads)
    assert totals.model_dump() == {
        "reads": 5,
        "memories": 9,
        "used": 3,
        "likely_used": 1,
        "misled": 0,
        "no_signal": 5,
    }
    # Two reports of one memory still give each serving one outcome: the strongest once.
    both = [*SIGNALS, signal("ch-port", "misled"), signal("ch-port", "used")]
    totals = receipt.totals_of(receipt.reads_of(served_now(SAMPLE, HEADS, both), FACTS))
    assert (totals.used, totals.likely_used, totals.misled, totals.no_signal) == (3, 0, 1, 5)


def test_a_report_marks_the_newest_serving_before_it() -> None:
    twice = [serving("k", "10:00"), serving("k", "11:00"), serving("k", "12:00")]
    heads = {(NS, "k"): [head("id-k")]}
    assert marked(twice, heads, [signal("k", "used", "11:30")]) == ["", "used", ""]
    assert marked(twice, heads, [signal("k", "used", "12:00")]) == ["", "", "used"]
    # A report dated before every serving is still of this session.
    assert marked(twice, heads, [signal("k", "used", "09:00")]) == ["used", "", ""]


def test_a_credit_on_another_head_marks_the_serving() -> None:
    """A report credits the newest id of a key, which another writer of the key may hold."""
    heads = {(NS, "k"): [head("mine"), head("theirs", version=9, content_sha256=OTHER)]}
    credited = [Signal(NS, "theirs", "used", at("12:00"))]
    assert marked([serving("k", "10:00")], heads, credited) == ["used"]
    # The same id in another namespace is another memory.
    elsewhere = [Signal("other", "theirs", "used", at("12:00"))]
    assert marked([serving("k", "10:00")], heads, elsewhere) == [""]


@pytest.mark.parametrize(
    ("served", "heads", "since"),
    [
        ({}, [head("a")], "current"),
        ({}, [head("a", version=9)], "current"),  # a pin writes a version, not a text
        ({}, [head("a", content_sha256=OTHER)], "changed"),
        ({}, [head("a", status="superseded")], "changed"),
        ({}, [head("a", gone=True)], "deleted"),
        ({}, [], "deleted"),
        # Another writer's head holds the served text still.
        ({}, [head("a", version=9, content_sha256=OTHER), head("b")], "current"),
        # A withheld hash: the same version is the same text, and another proves nothing.
        ({"content_sha256": ""}, [head("a")], "current"),
        ({"content_sha256": ""}, [head("a", version=6, pinned=True)], ""),
        ({"content_sha256": "0"}, [head("a", version=6)], ""),
        ({"content_sha256": "", "version": 0}, [head("a", version=0)], ""),
        ({"content_sha256": ""}, [head("a", gone=True)], "deleted"),
    ],
)
def test_since_compares_text_then_version(
    served: dict[str, Any], heads: list[Head], since: str
) -> None:
    assert since_of(serving("k", "10:00", **served), heads) == since


@pytest.mark.parametrize(
    ("operation", "facts", "trigger"),
    [
        (
            "memory.search",
            CallFacts("http", "UserPromptSubmit", "first_prompt", ""),
            "first_prompt",
        ),
        ("context.pack", CallFacts("http", "SessionStart", "", ""), "session_start"),
        ("context.pack", CallFacts("http", "SubagentStart", "", ""), "subagent"),
        ("context.pack", CallFacts("http", "PreCompact", "", ""), "compaction"),
        ("memory.search", CallFacts("http", "PostToolUseFailure", "", ""), "error"),
        ("memory.search", CallFacts("http", "UserPromptSubmit", "", ""), "prompt"),
        ("memory.for_file", CallFacts("http", "PreToolUse", "", ""), "file"),
        ("memory.for_file", CallFacts("mcp", "", "", ""), "agent_search"),
        ("memory.for_file", None, "file"),
        ("memory.search", CallFacts("http", "", "", ""), "unknown"),
        ("memory.search", None, "unknown"),
    ],
)
def test_triggers_of_old_and_new_plugins(
    operation: str, facts: CallFacts | None, trigger: str
) -> None:
    assert receipt.trigger_of(operation, facts) == trigger


# ---- cost


def ledger(part: str, usd: str, **kw: Any) -> LedgerSum:
    fields: dict[str, Any] = {
        "namespace": NS,
        "own": 1,
        "input_tokens": 0,
        "output_tokens": 0,
        "embedding_tokens": 0,
        "unpriced_calls": 0,
        "estimated": False,
        "first_ts": at("10:02"),
        "last_ts": END,
    }
    return LedgerSum(part=part, usd=Decimal(usd), **(fields | kw))


LEDGER = [
    ledger("request", "0.01", input_tokens=41_000, embedding_tokens=9_000),
    ledger(
        "worker",
        "0.03",
        input_tokens=88_000,
        output_tokens=6_000,
        embedding_tokens=12_000,
        estimated=True,
    ),
]
TURNS = [TurnSum(NS, Decimal("4.12"), 1_200_000, 38_000, 0, "claude-code", at("10:02"), END)]


def run(run_id: str, began: str, ended: str | None = None, **metadata: Any) -> SessionRun:
    return SessionRun(NS, run_id, at(began), at(ended) if ended else None, metadata)


def cost(
    runs: list[SessionRun], *, turns: list[TurnSum] = TURNS, rows: list[LedgerSum] = LEDGER
) -> receipt.SessionCost:
    running = receipt.is_running(runs, END, END)
    return receipt.cost_block(rows, turns, runs, running=running, starts_before=False)


def test_the_lines_add_up_to_the_total() -> None:
    block = cost([run("r", "10:02", "12:16", plugin_version="2.0", subagents=0)])
    assert block.partial == []
    assert block.agent_model is not None and block.total is not None
    lines = [block.agent_model, block.loom_requests, block.loom_background]
    for field in ("input_tokens", "output_tokens", "embedding_tokens"):
        assert getattr(block.total, field) == sum(getattr(line, field) for line in lines)
    assert [line.usd for line in (*lines, block.total)] == [4.12, 0.01, 0.03, 4.16]
    assert [line.estimated for line in (*lines, block.total)] == [False, False, True, True]


def test_a_total_without_the_subagent_count_is_partial() -> None:
    closed = {"plugin_version": "2.0"}
    assert cost([]).partial == ["subagents_not_counted"]
    assert cost([run("r", "10:02", "12:16", **closed)]).partial == ["subagents_not_counted"]
    assert cost([run("r", "10:02", "12:16", subagents=2, **closed)]).partial == [
        "subagents_not_counted"
    ]
    assert cost([run("r", "10:02", "12:16", subagents=0, **closed)]).partial == []
    # A close that counted none, then one of a client that could not tell.
    unknown = [
        run("a", "10:02", "11:00", subagents=0, **closed),
        run("b", "11:01", "12:16", subagents=None, **closed),
    ]
    assert cost(unknown).partial == ["subagents_not_counted"]


def test_a_second_run_without_the_key_changes_nothing() -> None:
    plugin = run("plugin", "10:02", "12:00", plugin_version="2.0", subagents=0)
    agents_own = run("own", "11:00", "12:10")
    assert cost([plugin, agents_own]).partial == []


def test_an_open_session_says_it_is_still_running() -> None:
    assert cost([run("r", "10:02", plugin_version="2.0")]).partial == ["session_open"]
    # Closed once and resumed: the later run is open.
    resumed = [
        run("a", "10:02", "11:00", plugin_version="2.0", subagents=0),
        run("b", "11:30", plugin_version="2.0"),
    ]
    assert cost(resumed).partial == ["session_open"]
    # An agent's own open run is not the client's session.
    assert not receipt.is_running([run("own", "11:00")], END, END)


def test_a_closed_one_without_the_count_keeps_its_reason() -> None:
    assert cost([run("r", "10:02", "12:16", plugin_version="1.0")]).partial == [
        "subagents_not_counted"
    ]
    # A client that never closed its run is gone after a day.
    crashed = [run("r", "10:02", plugin_version="2.0")]
    assert not receipt.is_running(crashed, END, END + timedelta(days=2))
    assert receipt.is_running(crashed, END, END + timedelta(hours=23))


def test_no_turns_means_no_total() -> None:
    block = cost([], turns=[])
    assert (block.agent_model, block.total) == (None, None)
    assert block.partial == ["no_agent_turns"]
    assert block.loom_requests.usd == 0.01


def test_unpriced_and_shared_spend_are_named() -> None:
    rows = [*LEDGER, ledger("unplaced", "0.5"), ledger("worker", "0", unpriced_calls=2)]
    block = cost([run("r", "10:02", "12:16", subagents=0)], rows=rows)
    assert block.partial == ["shared_connection", "unpriced_model"]
    assert block.total is not None and block.total.usd == 4.16  # the shared part is in no line


def test_silence_is_the_last_closes_count() -> None:
    gate = {"v": 1, "since": 1, "silent": {"same_topic": 9, "not_confident": 2, "limit": 1}}
    runs = [
        run("a", "10:02", "11:00", recall_gate={"silent": {"same_topic": 4}}),
        run("b", "11:01", "12:16", recall_gate=gate),
        run("own", "11:10", "12:20"),
    ]
    assert receipt.silent_of(runs) == {"same_topic": 9, "not_confident": 2, "limit": 1}
    assert receipt.silent_of([run("own", "11:10")]) is None
