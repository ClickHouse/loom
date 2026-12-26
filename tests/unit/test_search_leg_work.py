"""The search leg a statement serves: its `log_comment` word, what each leg run read,
the tier that names a cold read, and the leg instruments."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, ch_request_cost, diagnostics, leg_work, request_work, scan_slots
from server.core.ch_statement_text import statement_digest
from server.core.leg_work import LegWork, colder, search_leg
from server.knowledge.app import search
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.docset import DocSetFilter
from server.memory.app.retrieval import SearchQuery, vector_search


def _summary(read_bytes: Any = 0, ms: float = 0.0) -> dict[str, Any]:
    return {"read_bytes": str(read_bytes), "elapsed_ns": str(int(ms * 1_000_000))}


def test_a_leg_run_is_cold_once_a_statement_reached_the_threshold(settings_override) -> None:
    """Fails when a run with no summary, or none that carries a server time, has a tier,
    when the threshold is compared on the run's total time instead of its slowest
    statement, or when a summary missing a field raises."""
    settings_override(vector_cold_read_ms=150)
    work = LegWork("knowledge_vector", search="ab12")
    assert work.tier() is None
    untimed = LegWork("knowledge_vector", search="ab12")
    untimed.note({"read_bytes": "64"})
    assert (untimed.statements, untimed.read_bytes, untimed.tier()) == (1, 64, None)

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
@pytest.mark.parametrize("digest", [False, True])
def test_a_leg_statement_names_the_leg_after_the_request_and_before_the_mark(
    settings_override, digest: bool
) -> None:
    """Fails when the word lands before the op and the request id the readers split off
    by position, before the statement digest that follows them, after the scan slot's
    mark, outside its leg, or under private work."""
    settings_override(ch_log_comment_statement_digest=digest, ch_log_comment_seq_site=False)
    head = "knowledge.search r1"
    if digest:
        head += f" {statement_digest('SELECT 1')}"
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
    assert comment == f"{head} leg:knowledge_vector:ab12cd34 {scan_slots.MARK}"
    assert private == scan_slots.MARK
    assert outside == f"{head} {scan_slots.MARK}"


def test_a_leg_outside_a_request_names_a_search_of_its_own() -> None:
    with search_leg("memory_vector") as work:
        assert leg_work.comment_word() == f"leg:memory_vector:{work.search}"
        assert work.search
    assert leg_work.comment_word() == ""


async def test_the_tasks_a_leg_gathers_add_to_its_run() -> None:
    """Fails when a task started inside a leg loses the leg, or when `in_leg` leaks its
    leg into the caller's context."""

    async def read(ms: float) -> str:
        await asyncio.sleep(0)
        leg_work.note(_summary(10, ms))
        return leg_work.comment_word()

    with search_leg("knowledge_vector") as work:
        await asyncio.gather(read(5), read(9))
    assert (work.statements, work.read_bytes, work.slowest_ms) == (2, 20, 9.0)

    lexical, vector = await asyncio.gather(
        leg_work.in_leg("memory_lexical", read(1)), leg_work.in_leg("memory_vector", read(1))
    )
    assert lexical.startswith("leg:memory_lexical:") and vector.startswith("leg:memory_vector:")
    assert leg_work.comment_word() == ""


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


def test_shared_work_started_inside_a_leg_is_no_part_of_it(settings_override) -> None:
    """Fails when a fill other requests read (`shared_work`) or join (`shared_context`),
    started inside a leg, names the leg in its comment or adds to its run: one search would
    be charged for a process-wide load, and a slow load would name its tier cold."""
    settings_override(ch_log_comment_statement_digest=False, ch_log_comment_seq_site=False)
    result = SimpleNamespace(summary=_summary(64, 900))

    def statement() -> str:
        ch_request_cost.note_result_summary(result)
        return str(ch.statement_settings("SELECT 1")["log_comment"])

    tag = ch.query_tag_var.set("knowledge.search r1")
    try:
        with search_leg("knowledge_vector") as work:
            with ch.shared_work():
                inline = statement()
            joined = ch.shared_context().run(statement)
            assert leg_work.comment_word() == f"leg:knowledge_vector:{work.search}"
    finally:
        ch.query_tag_var.reset(tag)
    assert inline == joined == "knowledge.search r1"
    assert (work.statements, work.tier()) == (0, None)


async def test_searches_beside_each_other_keep_their_own_runs(settings_override) -> None:
    """Fails when one search's statements reach the run of a search beside it, so another
    organization's cold read would name this answer's tier."""
    settings_override(vector_cold_read_ms=150)

    async def search(nonce: str, ms: float, statements: int) -> LegWork:
        with request_work.bind(request_work.RequestWork(ch_nonce=nonce)):
            with search_leg("knowledge_vector") as work:
                for _ in range(statements):
                    await asyncio.sleep(0)  # the other search's statements run between
                    ch_request_cost.note_result_summary(SimpleNamespace(summary=_summary(8, ms)))
        return work

    cold, warm = await asyncio.gather(search("aa11", 400, 2), search("bb22", 5, 3))
    assert (cold.search, cold.statements, cold.read_bytes, cold.tier()) == ("aa11", 2, 16, "cold")
    assert (warm.search, warm.statements, warm.read_bytes, warm.tier()) == ("bb22", 3, 24, "warm")


# -- the leg each search's statements name ------------------------------------------------


class _Sent:
    """Answers every statement with no rows, and a count of the keys a filtered scan
    ranks the copy rows of with none, keeping the leg word each was sent with."""

    def __init__(self) -> None:
        self.words: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        self.words.append(leg_work.comment_word())
        return [{"n": 0}] if "SELECT count() AS n" in sql else []

    def legs(self) -> list[str]:
        """The leg each statement sent inside one named, in order: a cache fill shared
        beyond the search names none."""
        return [word.split(":")[1] for word in self.words if word]


async def test_a_memory_search_names_its_fact_and_lexical_legs(settings_override) -> None:
    """Fails when the fact read or the lexical pool of `memory.search` runs outside its
    leg, whose CPU the leg probe then never reports."""
    # no key-reuse or patch-part probe before the fact read
    settings_override(memory_search_key_axis="off", vector_search_quantized_codes=False)
    ch_ = _Sent()
    q = SearchQuery(
        org="acme",
        namespace="ns",
        scope="private",
        agent="bot",
        embedding_model="m",
        query_vec=[0.1] * 8,
        top_k=10,
        query_text="deploy window",
        search_mode="hybrid",
        execution_planes=["fact", "lexical"],
    )
    await vector_search(q, ch=ch_)  # type: ignore[arg-type]
    assert sorted(ch_.legs()) == ["memory_lexical", "memory_vector"]


@pytest.mark.parametrize(
    ("read", "over", "leg"),
    [
        ("hybrid_search", {}, "knowledge_vector"),
        ("hybrid_search", {"docset": DocSetFilter(contains="kiln")}, "knowledge_literal"),
        ("hybrid_search", {"every_token": ["kiln"]}, "knowledge_literal"),
        ("lexical_search", {}, "knowledge_lexical"),
        ("lexical_search", {"every_token": ["kiln"]}, "knowledge_literal"),
        ("literal_scan", {"literals": ("parseconfig",)}, "knowledge_literal"),
        ("recent_page", {"recent": True}, "knowledge_lexical"),
        ("recent_page", {"recent": True, "every_token": ["kiln"]}, "knowledge_literal"),
    ],
)
async def test_each_document_search_names_its_leg(
    read: str, over: dict[str, Any], leg: str
) -> None:
    """Fails when a document search's statements run outside its leg, or when a search
    under a literal filter (`contains`, every word) is not named the literal leg."""
    q = HybridSearchQuery(
        org="acme",
        namespaces=("docs",),
        embedding_model="m",
        query_vec=[0.1] * 4,
        top_k=5,
        tokens=["kiln", "firing"],
        idfs=[1.5, 2.5],
        avgdl=120.0,
        **over,
    )
    ch_ = _Sent()
    await getattr(search, read)(q, ch=ch_)
    assert ch_.legs() and set(ch_.legs()) == {leg}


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

    monkeypatch.setattr(leg_work, "_INSTRUMENTS", {})
    monkeypatch.setattr(metrics, "get_meter", lambda name: Meter())
    return made, seen


def _broken(monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry import metrics

    def get_meter(name: str) -> Any:
        raise RuntimeError("no meter")

    monkeypatch.setattr(leg_work, "_INSTRUMENTS", {})
    monkeypatch.setattr(metrics, "get_meter", get_meter)


def test_a_vector_leg_run_records_what_it_read(meter, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the histogram's name or unit differs from the telemetry reference, when
    a run with no summary or a private one records, or when a meter that raises fails the
    search."""
    made, seen = meter
    work = LegWork("knowledge_literal", search="ab12")
    leg_work.record_rescore_bytes(work)
    work.note(_summary(4096, 2))
    with diagnostics.private_work():
        leg_work.record_rescore_bytes(work)
    assert seen == []

    leg_work.record_rescore_bytes(work)
    assert [(m["name"], m["unit"]) for m in made] == [("loom.search.rescore_bytes", "By")]
    assert seen == [(4096, {"leg": "knowledge_literal"})]

    _broken(monkeypatch)
    leg_work.record_rescore_bytes(work)


def test_a_capped_search_is_counted_once_a_request_under_its_name(
    meter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counter's name or unit differs from the telemetry reference, when
    a request's second capped search counts again, or when a meter that raises fails the
    search."""
    made, seen = meter
    # Outside a request each search counts.
    leg_work.count_lexical_capped()
    leg_work.count_lexical_capped()
    assert [(m["name"], m["unit"]) for m in made] == [("loom.search.lexical_capped", "{search}")]
    assert [amount for amount, _ in seen] == [1, 1]
    for _ in range(2):
        with request_work.bind(request_work.RequestWork()):
            leg_work.count_lexical_capped()
            leg_work.count_lexical_capped()
    assert [amount for amount, _ in seen] == [1, 1, 1, 1]

    _broken(monkeypatch)
    leg_work.count_lexical_capped()
