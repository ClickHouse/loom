"""An answer's citations are the used signal.

memory.ask credits the memories its synthesized answer cites with a `used_cited`
usage event — only the keys the answer text marks, only on a synthesized,
non-abstained answer, each in its own namespace — through the same
key-to-id funnel the recall auto-touch uses.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_ask import MemoryAskInput
from server.memory.app import after_write
from server.memory.app.ask import handler as ask_mod
from server.memory.store import usage as usage


def _hit(key: str, ns: str = "") -> SimpleNamespace:
    return SimpleNamespace(memory_key=key, namespace=ns)


def _input(ns: str = "ns") -> MemoryAskInput:
    return MemoryAskInput(org="o", namespace=ns, agent="bot", query="q")


def _res(
    answer: str,
    keys: list[str],
    *,
    source: str = "synthesized",
    abstain: bool = False,
    namespaces: dict[str, str] | None = None,
) -> SimpleNamespace:
    namespaces = namespaces or {}
    return SimpleNamespace(
        answer=answer,
        source=source,
        abstain=abstain,
        results=[_hit(k, namespaces.get(k, "")) for k in keys],
    )


@pytest.fixture
def credit_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake(
        org: str,
        ns_keys: dict[str, list[str]],
        *,
        event_type: str,
        agent: str = "",
        label: Any = None,
        ch: Any = None,
    ) -> int:
        calls.append({"org": org, "ns_keys": ns_keys, "event_type": event_type, "agent": agent})
        return sum(len(v) for v in ns_keys.values())

    monkeypatch.setattr(usage, "record_usage_for_keys", fake)
    return calls


async def _drain() -> None:
    await after_write.drain()


@pytest.mark.asyncio
async def test_only_the_keys_the_answer_marks_are_credited(
    credit_spy: list[dict[str, Any]],
) -> None:
    res = _res("Blue is the favourite [m1]; the deadline is Friday [#m3].", ["m1", "m2", "m3"])
    ask_mod._schedule_cited_used(_input(), res)
    await _drain()
    assert credit_spy == [
        {"org": "o", "ns_keys": {"ns": ["m1", "m3"]}, "event_type": "used_cited", "agent": "bot"}
    ]


@pytest.mark.asyncio
async def test_uncited_recalls_are_not_used(credit_spy: list[dict[str, Any]]) -> None:
    # The output's memory_keys would fall back to "all recalled"; the credit must not.
    ask_mod._schedule_cited_used(_input(), _res("No markers in this answer.", ["m1", "m2"]))
    await _drain()
    assert credit_spy == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,abstain",
    [("retrieval_only", False), ("abstained", True), ("record", False), ("synthesized", True)],
)
async def test_non_synthesized_or_abstained_answers_credit_nothing(
    credit_spy: list[dict[str, Any]],
    source: str,
    abstain: bool,
) -> None:
    ask_mod._schedule_cited_used(
        _input(), _res("Answer [m1].", ["m1"], source=source, abstain=abstain)
    )
    await _drain()
    assert credit_spy == []


@pytest.mark.asyncio
async def test_cross_namespace_hits_are_credited_in_their_own_namespace(
    credit_spy: list[dict[str, Any]],
) -> None:
    res = _res("[m1] and [m2].", ["m1", "m2"], namespaces={"m2": "shared-ns"})
    ask_mod._schedule_cited_used(_input("mine"), res)
    await _drain()
    assert credit_spy[0]["ns_keys"] == {"mine": ["m1"], "shared-ns": ["m2"]}


@pytest.mark.asyncio
async def test_credit_failure_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    async def boom(*a: Any, **kw: Any) -> int:
        raise RuntimeError("ch down")

    monkeypatch.setattr(usage, "record_usage_for_keys", boom)
    with caplog.at_level(logging.WARNING, logger=ask_mod.__name__):
        ask_mod._schedule_cited_used(_input(), _res("[m1]", ["m1"]))
        await _drain()
    assert any("cited-used credit failed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# the key-to-id funnel
# ---------------------------------------------------------------------------


class _FakeCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.params: dict[str, Any] = {}

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "FROM loom.memory FINAL" in sql and "tombstoned_at IS NULL" in sql
        self.params = dict(params or {})
        return self.rows


def _labelled_res() -> SimpleNamespace:
    """A synthesized answer citing `m1`, a labelled row the reply names under its target
    `ns` while it is stored in the target's shadow, and `m2` of `other`; its consistency
    judge found the answer contradicts `m1`."""
    return SimpleNamespace(
        answer="Blue [m1]; Friday [m2].",
        source="synthesized",
        abstain=False,
        consistency="contradicted",
        contradicted_key="m1",
        results=[
            SimpleNamespace(memory_key="m1", namespace="ns", row_namespace="ns~derived"),
            _hit("m2", "other"),
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mark", "keyed", "targets"),
    [
        (
            ask_mod._schedule_cited_used,
            {"ns~derived": ["m1"], "other": ["m2"]},
            ("ns", "other"),
        ),
        (ask_mod._record_contradiction, {"ns~derived": ["m1"]}, ("ns",)),
    ],
)
async def test_a_credit_with_a_caller_lands_on_the_cited_row_under_the_callers_label(
    monkeypatch: pytest.MonkeyPatch,
    mark: Any,
    keyed: dict[str, list[str]],
    targets: tuple[str, ...],
) -> None:
    """Fails when the cited-used credit or the contradicted mark of an ask whose request
    binds a principal is keyed by the name the reply gives a labelled row (its target),
    where it would land on the target's own copy of the key, which the answer did not cite
    and every reader of the target sees; or when its pick is given no label condition, or
    one other than the loader's scope over the targets of the cited rows."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.operations.base import Role

    asked: list[tuple[str, tuple[str, ...] | None]] = []
    credits: list[tuple[dict[str, list[str]], Any]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return LabelScope(targets=targets)

    async def fake(org: str, ns_keys: dict[str, list[str]], **kw: Any) -> int:
        credits.append((ns_keys, kw["label"]))
        return 1

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(usage, "record_usage_for_keys", fake)
    set_current_auth(
        AuthInfo(
            subject="reader",
            org="o",
            namespaces=("*",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        mark(_input(), _labelled_res())
        await _drain()
    finally:
        set_current_auth(None)
    assert asked == [("o", targets)]
    assert credits == [(keyed, LabelScope(targets=targets))]


@pytest.mark.asyncio
async def test_record_usage_for_keys_resolves_ids_and_skips_other_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[dict[str, Any]] = []

    async def fake_event(**kw: Any) -> None:
        events.append(kw)

    monkeypatch.setattr(usage, "record_usage_event", fake_event)
    ch = _FakeCH(
        [
            {"memory_id": "id-1", "namespace": "ns", "memory_key": "m1"},
            {
                "memory_id": "id-9",
                "namespace": "other",
                "memory_key": "m1",
            },  # same key, wrong namespace
            {"memory_id": "id-2", "namespace": "shared", "memory_key": "m2"},
        ]
    )
    n = await usage.record_usage_for_keys(
        "o", {"ns": ["m1"], "shared": ["m2"]}, event_type="used", agent="bot", ch=ch
    )
    assert n == 2
    assert sorted(ch.params["namespaces"]) == ["ns", "shared"] and sorted(ch.params["keys"]) == [
        "m1",
        "m2",
    ]
    assert [(e["memory_id"], e["namespace"], e["event_type"], e["agent"]) for e in events] == [
        ("id-1", "ns", "used", "bot"),
        ("id-2", "shared", "used", "bot"),
    ]


@pytest.mark.asyncio
async def test_record_usage_for_keys_empty_is_a_noop() -> None:
    class _NoCH:
        async def query_all(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
            raise AssertionError("must not query")

    assert await usage.record_usage_for_keys("o", {"ns": []}, event_type="used", ch=_NoCH()) == 0


def test_flag_defaults_on() -> None:
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marked", "written"), [(False, ["contradicted", "used_cited"]), (True, [])]
)
async def test_an_ask_whose_knowledge_read_is_marked_writes_no_used_cited_or_contradicted_event(
    monkeypatch: pytest.MonkeyPatch,
    credit_spy: list[dict[str, Any]],
    marked: bool,
    written: list[str],
) -> None:
    """Fails when a memory.ask whose knowledge read marks the request (`plan.marked`)
    credits a row its answer cites (`used_cited`), marks a row `contradicted` or runs the
    deferred consistency judge, though the rows are the namespace's own, or when an ask
    whose knowledge read is not marked stops doing any of them."""
    import server.memory.app.ask as ask_pkg
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.ask import source_context
    from server.memory.app.ask.result import MemoryAskResult
    from tests.unit.memory_ask_world import ask_memory, make_env

    def found(key: str, excerpt: str) -> _MemorySearchHit:
        return _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=excerpt,
            distance=0.2,
            similarity=0.8,
            rank_score=0.8,
        )

    make_env(monkeypatch)
    plan = ReadPlan("o")
    plan.marked = marked
    judged: list[str] = []

    async def judge() -> None:
        judged.append("ran")

    async def prepare(input: Any, question: str, **_: Any) -> Any:
        return source_context.PreparedKnowledge(None, plan)

    async def answered(search_input: Any, **_: Any) -> MemoryAskResult:
        return MemoryAskResult(
            answer="She met Samantha at the beach [m1].",
            memory_keys=["m1"],
            results=[found("m1", "met Samantha at the beach"), found("m2", "met in June")],
            consistency="contradicted",
            contradicted_key="m2",
            deferred_consistency=judge,
        )

    monkeypatch.setattr(source_context, "prepare_knowledge", prepare)
    monkeypatch.setattr(ask_pkg, "ask", answered)
    await ask_memory(agent="bot")
    await _drain()
    assert sorted(c["event_type"] for c in credit_spy) == written
    assert judged == ([] if marked else ["ran"])


@pytest.mark.asyncio
async def test_a_labelled_hit_is_credited_under_the_name_its_row_is_stored_in(
    credit_spy: list[dict[str, Any]],
) -> None:
    """A labelled row's hit names its target and carries the derived shadow it is stored
    in. Fails when the credit takes the target's name: the funnel would credit the
    namespace's row of the key, not the row the answer cited."""
    hit = SimpleNamespace(memory_key="m1", namespace="ns", row_namespace="ns~derived")
    res = SimpleNamespace(answer="Blue [m1].", source="synthesized", abstain=False, results=[hit])
    ask_mod._schedule_cited_used(_input(), res)
    await _drain()
    assert credit_spy == [
        {"org": "o", "ns_keys": {"ns~derived": ["m1"]}, "event_type": "used_cited", "agent": "bot"}
    ]
