"""A provider call that worked for several sessions is one bill: it is shared out by input
tokens so the shares add up to it, and each share is a worker row marked as an estimate."""

from __future__ import annotations

import random
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

import pytest

from server.observability import cost_accumulator, events
from server.workers import cost_event
from server.workers.cost_event import SpendPart, emit_split_cost_events, parts_of_rows
from tests.unit.test_worker_ledger_rows import _Emitter
from tests.unit.test_worker_ledger_rows import emitter as emitter

WHOLE = SpendPart("acme", "ns")
A = SpendPart("acme", "ns", agent="a", user_id="u", session_id="s1", run_id="r1", input_tokens=3)
B = SpendPart("acme", "ns", agent="a", user_id="u", session_id="s2", run_id="r2", input_tokens=1)

_COLUMNS = ("input_tokens", "output_tokens", "embedding_tokens", "llm_calls", "unpriced_calls")
_MODEL_COUNTS = ("calls", "input", "cache_read", "cache_write", "output", "unpriced")


def _book(
    emitter: _Emitter, parts: Sequence[SpendPart], spend: Callable[[], object]
) -> list[events.AgentEvent]:
    """The rows written for what `spend` reports, shared among `parts`."""
    with cost_accumulator.isolated_op() as acc:
        spend()
        emit_split_cost_events(
            lambda: parts, whole=WHOLE, operation="worker.x", started=time.monotonic()
        )
        assert acc.cost_usd == 0 and not acc.by_model and not acc.embed_by_model  # drained
    booked, emitter.events = emitter.events, []
    return booked


def _random_spend(rng: random.Random) -> None:
    for _ in range(rng.randint(1, 8)):
        cost_accumulator.report_llm(
            rng.choice(("gpt-4.1-mini", "claude-sonnet-5", "unlisted-llm")),
            rng.randint(1, 5_000),
            rng.randint(0, 900),
            cache_read=rng.choice((0, rng.randint(1, 9_000))),
            cache_write_5m=rng.choice((0, rng.randint(1, 900))),
        )
        cost_accumulator.report_embed(
            rng.choice(("text-embedding-3-large", "unlisted-embedder")), rng.randint(1, 9_000)
        )
    cost_accumulator.report_charge("gpt-4.1-mini", rng.random())


def _counts(rows: Sequence[events.AgentEvent]) -> Counter[Any]:
    """The rows' counts added up, each model's own among them."""
    out: Counter[Any] = Counter()
    for row in rows:
        out.update({c: getattr(row, c) for c in _COLUMNS})
        for m in row.cost_by_model:
            out.update({(m.model, c): getattr(m, c) for c in _MODEL_COUNTS})
    return out


@pytest.mark.parametrize("seed", range(40))
def test_the_parts_add_up_to_the_bill(emitter: _Emitter, seed: int) -> None:
    rng = random.Random(seed)
    parts = [
        SpendPart("acme", "ns", session_id=f"s{i}", input_tokens=rng.choice((0, rng.randint(1, 9))))
        for i in range(rng.randint(2, 7))
    ]
    (bill,) = _book(emitter, [WHOLE], lambda: _random_spend(random.Random(seed)))
    shares = _book(emitter, parts, lambda: _random_spend(random.Random(seed)))
    assert _counts(shares) == _counts([bill])
    # In micro-dollars as the cost column stores them, which truncates.
    assert sum(events._micros(row.upstream_cost_usd) for row in shares) == sum(
        round(m.cost_usd * 1_000_000) for m in bill.cost_by_model
    )


def test_a_share_follows_the_parts_input_tokens(emitter: _Emitter) -> None:
    rows = _book(
        emitter, [A, B], lambda: cost_accumulator.report_embed("text-embedding-3-large", 8)
    )
    assert [(r.session_id, r.run_id, r.agent, r.user_id, r.embedding_tokens) for r in rows] == [
        ("s1", "r1", "a", "u", 6),
        ("s2", "r2", "a", "u", 2),
    ]
    assert [r.args for r in rows] == [{"split": "estimated"}] * 2


def test_one_part_keeps_the_bill_and_no_mark(emitter: _Emitter) -> None:
    (row,) = _book(emitter, [A], lambda: cost_accumulator.report_llm("gpt-4.1-mini", 1_001, 7))
    assert (row.session_id, row.run_id, row.args) == ("s1", "r1", {})
    assert (row.input_tokens, row.output_tokens, row.llm_calls) == (1_001, 7, 1)
    assert row.upstream_cost_usd == cost_accumulator.llm_cost_usd("gpt-4.1-mini", 1_001, 7)


def test_an_unpriced_call_marks_every_part(emitter: _Emitter) -> None:
    """The call is counted on one part alone, so only the mark tells the other session that
    its dollars leave a call out."""
    rows = _book(emitter, [A, B], lambda: cost_accumulator.report_llm("unlisted-llm", 400, 40))
    assert [(r.input_tokens, r.unpriced_calls) for r in rows] == [(300, 1), (100, 0)]
    assert [r.args for r in rows] == [{"split": "estimated_unpriced"}] * 2


def test_a_part_with_no_share_writes_no_row(emitter: _Emitter) -> None:
    rows = _book(emitter, [A, B], lambda: cost_accumulator.report_embed("fake-ngram-1024", 1))
    assert [(r.session_id, r.embedding_tokens) for r in rows] == [("s1", 1)]


def test_a_row_names_no_model_it_has_no_share_of(emitter: _Emitter) -> None:
    """`cost.summary` by model counts a row as an op of every model it names."""

    def spend() -> None:
        cost_accumulator.report_llm("gpt-4.1-mini", 1_000, 100)
        cost_accumulator.report_llm("fake-llm", 1, 0)
        cost_accumulator.report_embed("text-embedding-3-large", 1_000)
        cost_accumulator.report_embed("fake-ngram-1024", 1)

    large, small = _book(emitter, [A, B], spend)
    assert {m.model for m in small.cost_by_model} == {"gpt-4.1-mini", "text-embedding-3-large"}
    assert {m.model for m in large.cost_by_model} == {
        "gpt-4.1-mini",
        "fake-llm",
        "text-embedding-3-large",
        "fake-ngram-1024",
    }


@pytest.mark.parametrize(("length", "weights"), [(400, [1, 1]), (401, [101, 101])])
def test_a_large_call_is_weighed_by_length(
    monkeypatch: pytest.MonkeyPatch, length: int, weights: list[int]
) -> None:
    """Counting the tokens of a batch of thousands would hold the event loop, so past a
    bound no text of the call is counted: one measure weighs every part."""
    monkeypatch.setattr("server.embedding._provider.count_tokens", lambda text: 1)
    monkeypatch.setattr(cost_event, "_COUNTED_CHARS", 800)
    rows = [{"org": "acme", "namespace": "ns", "session_id": s} for s in ("s1", "s2")]
    parts = parts_of_rows(rows, lambda i: ["x" * length])
    assert [p.input_tokens for p in parts] == weights


def test_a_bill_of_many_parts_names_the_heaviest(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The emitter's queue drops the rows it cannot hold, so a bill makes a bounded number and
    they still add up to it."""
    monkeypatch.setattr(cost_event, "_MAX_PARTS", 3)
    parts = [SpendPart("acme", "ns", session_id=f"s{n}", input_tokens=n) for n in (1, 40, 2, 50, 7)]
    rows = _book(emitter, parts, lambda: cost_accumulator.report_embed("fake-ngram-1024", 100))
    assert [(r.namespace, r.session_id, r.embedding_tokens) for r in rows] == [
        ("ns", "s50", 50),
        ("ns", "s40", 40),
        ("ns", "-", 10),
    ]
    monkeypatch.setattr(cost_event, "_MAX_PARTS", 5)
    rows = _book(emitter, parts, lambda: cost_accumulator.report_embed("fake-ngram-1024", 100))
    assert [r.embedding_tokens for r in rows] == [1, 40, 2, 50, 7]


def test_a_bill_with_no_parts_books_the_whole(emitter: _Emitter) -> None:
    (row,) = _book(emitter, [], lambda: cost_accumulator.report_embed("fake-ngram-1024", 100))
    assert (row.org, row.namespace, row.session_id, row.embedding_tokens) == (
        "acme",
        "ns",
        "-",
        100,
    )


def test_a_failed_weighing_books_the_whole(emitter: _Emitter) -> None:
    def parts() -> list[SpendPart]:
        raise RuntimeError("a row without its text")

    with cost_accumulator.isolated_op():
        cost_accumulator.report_embed("text-embedding-3-large", 900)
        emit_split_cost_events(parts, whole=WHOLE, operation="worker.x", started=0.0)
    (row,) = emitter.events
    assert (row.org, row.namespace, row.session_id, row.run_id) == ("acme", "ns", "-", "")
    assert row.embedding_tokens == 900 and row.args == {"split": "estimated"}
