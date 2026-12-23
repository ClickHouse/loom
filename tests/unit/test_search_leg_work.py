"""The search leg a statement serves: its `log_comment` word, what each leg run read,
the tier that names a cold read, and the leg instruments."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, ch_request_cost, diagnostics, request_work, scan_slots, search_legs
from server.core.search_legs import LegWork, colder, search_leg


def _summary(read_bytes: Any = 0, ms: float = 0.0) -> dict[str, Any]:
    return {"read_bytes": str(read_bytes), "elapsed_ns": str(int(ms * 1_000_000))}


def test_a_leg_run_is_cold_once_a_statement_reached_the_threshold(settings_override) -> None:
    """Fails when a run with no summary has a tier, when the threshold is compared on the
    run's total time instead of its slowest statement, or when a summary missing a field
    raises."""
    settings_override(vector_cold_read_ms=150)
    work = LegWork("knowledge_vector", search="ab12")
    assert work.tier() is None

    work.note(_summary(100, 100))
    work.note(_summary(50, 149))
    assert (work.statements, work.read_bytes, work.tier()) == (2, 150, "warm")

    work.note({"read_bytes": "not a number"})
    assert (work.statements, work.read_bytes, work.tier()) == (3, 150, "warm")

    work.note(_summary(0, 150))
    assert work.tier() == "cold"


def test_merged_reads_take_the_colder_tier() -> None:
    assert colder([None, "warm", "cold"]) == "cold"
    assert colder(["warm", None]) == "warm"
    assert colder([None, None]) is None
    assert colder([]) is None


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A statement counted on a scan slot, which ends its comment with the slot's mark."""
    statement = SimpleNamespace(threads=2, deadline=time.monotonic() + 60)
    monkeypatch.setattr(scan_slots, "running", lambda: statement)


@pytest.mark.usefixtures("counted")
def test_a_leg_statement_names_the_leg_after_the_request_and_before_the_mark(
    settings_override,
) -> None:
    """Fails when the word lands before the op and the request id the readers split off
    by position, after the scan slot's mark, outside its leg, or under private work."""
    settings_override(ch_log_comment_statement_digest=False, ch_log_comment_seq_site=False)
    tag = ch.query_tag_var.set("knowledge.search r1")
    try:
        with request_work.bind(request_work.RequestWork(ch_nonce="ab12cd34")):
            with search_leg("knowledge_vector") as work:
                comment = ch.statement_settings("SELECT 1")["log_comment"]
                with diagnostics.private_work():
                    private = ch.statement_settings("SELECT 1")["log_comment"]
            outside = ch.statement_settings("SELECT 1")["log_comment"]
    finally:
        ch.query_tag_var.reset(tag)
    assert work.search == "ab12cd34"
    assert comment == f"knowledge.search r1 leg:knowledge_vector:ab12cd34 {scan_slots.MARK}"
    assert private == scan_slots.MARK
    assert outside == f"knowledge.search r1 {scan_slots.MARK}"


def test_a_leg_outside_a_request_names_a_search_of_its_own() -> None:
    with search_leg("memory_vector") as work:
        assert search_legs.comment_word() == f"leg:memory_vector:{work.search}"
        assert work.search
    assert search_legs.comment_word() == ""


async def test_the_tasks_a_leg_gathers_add_to_its_run() -> None:
    """Fails when a task started inside a leg loses the leg, or when `in_leg` leaks its
    leg into the caller's context."""

    async def read(ms: float) -> str:
        await asyncio.sleep(0)
        search_legs.note(_summary(10, ms))
        return search_legs.comment_word()

    with search_leg("knowledge_vector") as work:
        await asyncio.gather(read(5), read(9))
    assert (work.statements, work.read_bytes, work.slowest_ms) == (2, 20, 9.0)

    lexical, vector = await asyncio.gather(
        search_legs.in_leg("memory_lexical", read(1)), search_legs.in_leg("memory_vector", read(1))
    )
    assert lexical.startswith("leg:memory_lexical:") and vector.startswith("leg:memory_vector:")
    assert search_legs.comment_word() == ""


def test_a_statement_summary_reaches_the_leg_under_private_work_too() -> None:
    """Fails when a statement outside a leg fails or changes what the request counts, or
    when private work drops the summary the caller's tier is read from."""
    result = SimpleNamespace(summary=_summary(64, 3))
    assert ch_request_cost.note_result_summary(result)["read_bytes"] == 64

    with search_leg("knowledge_vector") as work:
        with diagnostics.private_work():
            assert ch_request_cost.note_result_summary(result) == {}
        assert ch_request_cost.note_result_summary(SimpleNamespace(summary=None)) == {}
    assert (work.statements, work.read_bytes) == (1, 64)


class _Instrument:
    def __init__(self, seen: list[tuple[int, Any]]) -> None:
        self.seen = seen

    def record(self, amount: int, attributes: Any = None) -> None:
        self.seen.append((amount, attributes))

    def add(self, amount: int, attributes: Any = None) -> None:
        self.seen.append((amount, attributes))


@pytest.fixture
def meter(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], list[tuple[int, Any]]]:
    """The instruments the legs make, and what each recorded."""
    from opentelemetry import metrics

    made: list[dict[str, Any]] = []
    seen: list[tuple[int, Any]] = []

    class Meter:
        def create_histogram(self, **kwargs: Any) -> _Instrument:
            made.append(kwargs)
            return _Instrument(seen)

        def create_counter(self, **kwargs: Any) -> _Instrument:
            made.append(kwargs)
            return _Instrument(seen)

    monkeypatch.setattr(search_legs, "_INSTRUMENTS", {})
    monkeypatch.setattr(metrics, "get_meter", lambda name: Meter())
    return made, seen


def _broken(monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry import metrics

    def get_meter(name: str) -> Any:
        raise RuntimeError("no meter")

    monkeypatch.setattr(search_legs, "_INSTRUMENTS", {})
    monkeypatch.setattr(metrics, "get_meter", get_meter)


def test_a_vector_leg_run_records_what_it_read(meter, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the histogram's name or unit differs from the telemetry reference, when
    a run with no summary or a private one records, or when a meter that raises fails the
    search."""
    made, seen = meter
    work = LegWork("knowledge_literal", search="ab12")
    search_legs.record_rescore_bytes(work)
    work.note(_summary(4096, 2))
    with diagnostics.private_work():
        search_legs.record_rescore_bytes(work)
    assert seen == []

    search_legs.record_rescore_bytes(work)
    assert [(m["name"], m["unit"]) for m in made] == [("loom.search.rescore_bytes", "By")]
    assert seen == [(4096, {"leg": "knowledge_literal"})]

    _broken(monkeypatch)
    search_legs.record_rescore_bytes(work)


def test_a_capped_search_is_counted_once_a_request_under_its_name(
    meter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counter's name or unit differs from the telemetry reference, when
    a request's second capped search counts again, or when a meter that raises fails the
    search."""
    made, seen = meter
    # Outside a request each search counts.
    search_legs.count_lexical_capped()
    search_legs.count_lexical_capped()
    assert [(m["name"], m["unit"]) for m in made] == [("loom.search.lexical_capped", "{search}")]
    assert [amount for amount, _ in seen] == [1, 1]
    for _ in range(2):
        with request_work.bind(request_work.RequestWork()):
            search_legs.count_lexical_capped()
            search_legs.count_lexical_capped()
    assert [amount for amount, _ in seen] == [1, 1, 1, 1]

    _broken(monkeypatch)
    search_legs.count_lexical_capped()
