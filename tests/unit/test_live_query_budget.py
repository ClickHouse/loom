"""`live.query` fits its calls to the reply budget: they share it fairly, a call within its
share answers whole, a larger one answers a preview of whole rows with a handle and a
`next` that pages the rest, and a call whose first row cannot fit is refused with the
least budget that serves it. A call's `max_rows` stops its read one row past it, a
request with no budget answers whole, and a handle that cannot be stored drops only the
`next`."""

from __future__ import annotations

import itertools
import json
from collections import Counter
from typing import Any

import pytest

from server.auth import reach as auth_reach
from server.code.domain import units
from server.core import read_envelope
from server.core.read_envelope import Applied, ReplyBudget
from server.live.api.models import LiveCallIn, LiveCallResult, LiveQueryInput, LiveQueryOutput
from server.live.app import query
from server.live.domain import jsonrows, receipts
from server.live.domain.model import Operation
from server.observability import degradations
from server.settings import settings
from tests.fixtures.live.audience import ALONE, GROUP, real_reach
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import MemoryHandles, RowsEngine, serve

_COLUMNS = (("id", "UInt64"), ("pad", "String"))
# A row of the scripted operations as an objects reply writes it, with its separator:
# `, {"id": 1234, "pad": "xx…"}`.
_OBJECT_ROW = len(', {"id": 1234, "pad": ""}')


def _op(op_id: str) -> Operation:
    return ch_operation(op_id, columns=_COLUMNS, params=())


def _rows(n: int, chars: int, *, first: int | None = None) -> list[list[Any]]:
    """`n` rows each adding about `chars` characters to an objects reply; the first
    `first` characters when set."""
    out = []
    for i in range(n):
        size = first if i == 0 and first is not None else chars
        out.append([1000 + i, "x" * max(0, size - _OBJECT_ROW)])
    return out


@pytest.fixture
def engine() -> RowsEngine:
    return RowsEngine()


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> MemoryHandles:
    return MemoryHandles().install(monkeypatch)


def _serve(monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, **results: list[list[Any]]) -> None:
    engine.results.update(results)
    serve(monkeypatch, engine, [_op(name) for name in results])


async def _ask(
    *calls: dict[str, Any],
    chars: int | None = 40_000,
    bound_by: str = "call",
    fenced: bool = False,
    **kw: Any,
) -> LiveQueryOutput:
    request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls], **kw)
    if chars is None:
        return await query.handle_live_query(request)
    budget = ReplyBudget(chars=chars, bound_by=bound_by, fences_copied_text=fenced)  # type: ignore[arg-type]
    with read_envelope.bind_budget(budget):
        return await query.handle_live_query(request)


def _call(name: str, **kw: Any) -> dict[str, Any]:
    return {"op": f"team/events/{name}", "params": {}} | kw


def _size(out: LiveQueryOutput) -> int:
    return units.reply_chars(out.model_dump(mode="json"))


def _whole(c: LiveCallResult, n: int) -> None:
    assert c.status == "ok" and c.row_count == n and c.rows_total == n
    assert not c.truncated and c.cut is None and c.handle is None


def _previewed(c: LiveCallResult, held: MemoryHandles, *, reason: str = "reply_budget") -> None:
    assert c.status == "ok" and c.truncated and c.cut is not None
    assert c.cut.reason == reason
    assert c.handle is not None and c.cut.next is not None
    assert c.cut.next.op == "live.query"
    args = c.cut.next.arguments
    assert args["handle"] == c.handle.id and args["offset"] == c.row_count
    assert held.of(c.handle.id), "the handle's pages are stored"


@pytest.mark.parametrize("large_first", [True, False])
async def test_three_small_calls_answer_whole_beside_a_large_one(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, large_first: bool
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200), small=_rows(10, 200))
    small = [_call("small", id=f"s{i}") for i in range(3)]
    calls = (
        [_call("large", id="big"), *small] if large_first else [*small, _call("large", id="big")]
    )
    out = await _ask(*calls)
    assert _size(out) <= 40_000
    by_id = {c.id: c for c in out.calls}
    for i in range(3):
        _whole(by_id[f"s{i}"], 10)
    big = by_id["big"]
    _previewed(big, held)
    assert 0 < big.row_count < 1000 and big.rows_total == 1000
    assert big.cut is not None and big.cut.remaining == 1000 - big.row_count
    # The preview is whole rows, in order.
    assert isinstance(big.rows, list)
    assert [r["id"] for r in big.rows] == list(range(1000, 1000 + big.row_count))
    assert out.truncated


@pytest.mark.parametrize("large_first", [True, False])
async def test_a_first_row_past_the_whole_budget_is_refused_and_the_others_answer(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, large_first: bool
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200), small=_rows(10, 200), huge=_rows(1, 50_000))
    small = [_call("small", id=f"s{i}") for i in range(3)]
    calls = (
        [_call("large", id="big"), *small] if large_first else [*small, _call("large", id="big")]
    )
    out = await _ask(*calls, _call("huge", id="wide"))
    assert _size(out) <= 40_000
    by_id = {c.id: c for c in out.calls}
    wide = by_id["wide"]
    assert (wide.status, wide.reason) == ("refused", "reply_budget_too_small")
    assert wide.rewrite is not None
    assert wide.rewrite["min_reply_chars"] >= 50_000 and wide.rewrite["bound_by"] == "call"
    assert str(wide.rewrite["min_reply_chars"]) in wide.rewrite["text"]
    assert wide.rows is None and wide.handle is None
    for i in range(3):
        _whole(by_id[f"s{i}"], 10)
    _previewed(by_id["big"], held)


@pytest.mark.parametrize("wide_first", [True, False])
async def test_a_first_row_past_its_share_answers_no_rows_and_a_handle(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, wide_first: bool
) -> None:
    _serve(monkeypatch, engine, big=_rows(500, 200), wide=_rows(5, 200, first=15_000))
    others = [_call("big", id=f"b{i}") for i in range(4)]
    calls = [_call("wide", id="w"), *others] if wide_first else [*others, _call("wide", id="w")]
    out = await _ask(*calls)
    assert _size(out) <= 40_000
    by_id = {c.id: c for c in out.calls}
    w = by_id["w"]
    assert w.status == "ok" and w.rows == [] and w.row_count == 0
    assert w.truncated and w.handle is not None
    assert w.cut is not None and w.cut.next is not None and w.cut.next.arguments["offset"] == 0
    for i in range(4):
        _previewed(by_id[f"b{i}"], held)


async def test_many_cut_calls_each_keep_the_rows_their_share_covers(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """The handle and `next` of each cut call are measured before any is stored, so the
    first fill does not pass the budget by them and no preview is emptied for them."""
    _serve(monkeypatch, engine, large=_rows(1000, 300))
    calls = [_call("large", id=f"c{i}") for i in range(16)]
    out = await _ask(*calls, chars=48_000, bound_by="transport_ceiling")
    assert _size(out) <= 48_000
    for c in out.calls:
        _previewed(c, held, reason="transport_ceiling")
        assert c.row_count >= 1 and len(c.rows or ()) == c.row_count
    assert len({c.row_count for c in out.calls}) == 1, "equal needs get equal shares"


async def test_max_rows_reads_one_row_past_it_and_cuts_with_no_next(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, small=_rows(50, 40))
    out = await _ask(_call("small", max_rows=10))
    [c] = out.calls
    assert c.row_count == 10 and c.truncated and c.rows_total_at_least == 11
    assert c.rows_total is None
    assert c.cut is not None and c.cut.reason == "limit" and c.cut.next is None
    assert c.handle is None and not held.inserted
    assert engine.read[engine.calls[-1].id] == 11
    assert c.receipt is not None and c.receipt.rows == 10

    out = await _ask(_call("small"))
    _whole(out.calls[0], 50)


async def test_a_transport_ceiling_names_itself_as_the_cut(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    out = await _ask(_call("large"), bound_by="transport_ceiling")
    [c] = out.calls
    assert c.cut is not None and c.cut.reason == "transport_ceiling" and c.cut.next is not None


async def test_a_clamped_budget_is_measured_with_the_clamp_the_transport_adds(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    budget = ReplyBudget(chars=20_000, bound_by="transport_ceiling", clamped_from=900_000)
    with read_envelope.bind_budget(budget):
        out = await query.handle_live_query(
            LiveQueryInput(org="acme", calls=[LiveCallIn(**_call("large"))])
        )
    payload = out.model_dump(mode="json")
    clamp = Applied(
        field="reply_chars", requested=900_000, served=20_000, setting="mcp_reply_max_chars"
    )
    payload["applied"].append(clamp.model_dump(exclude_none=True))
    assert units.reply_chars(payload) <= 20_000


async def test_a_request_with_no_budget_answers_every_row(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200), small=_rows(10, 200))
    out = await _ask(_call("large"), _call("small"), chars=None)
    _whole(out.calls[0], 1000)
    _whole(out.calls[1], 10)
    assert not held.inserted


async def test_an_unstored_handle_leaves_the_cut_without_next(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    held.fail = RuntimeError("insert refused")
    degradations.begin()
    out = await _ask(_call("large"))
    [c] = out.calls
    assert c.status == "ok" and c.truncated and 0 < c.row_count < 1000
    assert c.cut is not None and c.cut.next is None and c.handle is None
    assert any("live_handle_unstored" in n for n in degradations.current())


async def test_a_cut_stored_for_its_next_names_every_row_its_leg_read_for_receipts(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """An answer's read receipts are written from the legs it names (`_live_legs`). A cut
    whose rest is stored in a handle names every row its leg read: the handle holds them
    for this caller alone, and a page read of it runs no leg and names none. A cut whose
    rest could not be stored names only the rows its reply carries."""
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    out = await _ask(_call("large"))
    [c] = out.calls
    _previewed(c, held)
    assert c.handle is not None and [leg.rows for leg in out._live_legs] == [1000]
    page = LiveQueryInput(org="acme", handle=c.handle.id, offset=c.row_count)
    with read_envelope.bind_budget(ReplyBudget(chars=40_000, bound_by="call")):
        paged = await query.handle_live_query(page)
    assert paged.calls[0].status == "ok" and paged.calls[0].row_count > 0
    assert paged._live_legs == ()
    held.fail = RuntimeError("insert refused")
    out = await _ask(_call("large"))
    [c] = out.calls
    assert c.handle is None and [leg.rows for leg in out._live_legs] == [c.row_count]


async def test_a_cut_for_an_audience_pages_only_for_that_audience(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """The handle is stored under the audience's principal set, so the `next` of a cut
    names the audience: sent as it says, it pages the rows, and sent without the audience
    it answers as an unknown handle."""
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    real_reach(monkeypatch)
    with auth_reach.bound(GROUP):
        out = await _ask(_call("large"))
    [c] = out.calls
    _previewed(c, held)
    assert c.cut is not None and c.cut.next is not None
    args = c.cut.next.arguments
    assert args["audience"] == "group:g"
    page = LiveQueryInput(org="acme", **args)
    with auth_reach.bound(GROUP), read_envelope.bind_budget(ReplyBudget(chars=40_000)):
        paged = await query.handle_live_query(page)
    assert paged.calls[0].status == "ok" and paged.calls[0].row_count > 0
    assert isinstance(paged.calls[0].rows, list)
    assert paged.calls[0].rows[0]["id"] == 1000 + c.row_count
    with auth_reach.bound(ALONE), read_envelope.bind_budget(ReplyBudget(chars=40_000)):
        alone = await query.handle_live_query(page)
    assert (alone.calls[0].status, alone.calls[0].reason) == ("not_found", "handle_not_found")


async def test_a_label_equal_to_an_automatic_id_takes_no_other_calls_receipts(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """The first call takes the automatic id `c0` and the second is labelled `c0`; the
    reply budget refuses the second. Each leg is matched to its call by its place in the
    request, so the refused call's leg names nothing, and the first's names its own."""
    _serve(monkeypatch, engine, large=_rows(1000, 200), huge=_rows(1, 50_000))
    out = await _ask(_call("large"), _call("huge", id="c0"))
    assert [c.id for c in out.calls] == ["c0", "c0"]
    assert out.calls[1].reason == "reply_budget_too_small"
    assert [(leg.operation_id, leg.rows) for leg in out._live_legs] == [("large", 1000)]


@pytest.mark.parametrize(("fleet", "bound"), [(False, 1 << 30), (True, 1024 * 1024)])
async def test_no_handle_is_stored_behind_the_fleet_or_past_the_org_bound(
    monkeypatch: pytest.MonkeyPatch,
    engine: RowsEngine,
    held: MemoryHandles,
    fleet: bool,
    bound: int,
) -> None:
    _serve(monkeypatch, engine, large=_rows(8000, 200))
    held.fleet = fleet
    monkeypatch.setattr(settings, "live_handle_max_bytes_per_org", bound)
    out = await _ask(_call("large"))
    [c] = out.calls
    assert c.truncated and c.cut is not None and c.cut.next is None and c.handle is None
    assert not held.inserted


async def test_a_long_handle_life_is_clamped_before_the_envelope_is_measured(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    _serve(monkeypatch, engine, large=_rows(1000, 200))
    monkeypatch.setattr(settings, "live_handle_ttl_s", 600)
    seen: list[list[Applied]] = []
    measure = query._envelope_chars

    def envelope(
        request_id: str, ids: Any, calls: Any, applied: list[Applied], budget: ReplyBudget
    ) -> int:
        seen.append(list(applied))
        return measure(request_id, ids, calls, applied, budget)

    async def router(*_: Any) -> LiveCallResult:
        return LiveCallResult(id="", op="team/composite/rr", status="ok")

    monkeypatch.setattr(query, "_envelope_chars", envelope)
    monkeypatch.setattr(query, "_ROUTERS", {"composite": router})
    out = await _ask(_call("large"), {"op": "team/composite/rr", "params": {}}, handle_ttl_s=3600)
    clamp = Applied(field="handle_ttl_s", requested=3600, served=600, setting="live_handle_ttl_s")
    assert seen == [[clamp]]
    assert out.applied == [clamp]
    big = out.calls[0]
    assert big.handle is not None
    life = (big.handle.expires_at - held.now()).total_seconds()
    assert 590 < life <= 600


async def test_plan_with_no_leg_rows_over_budget_does_not_raise() -> None:
    entry = LiveCallResult(
        id="r", op="team/composite/rr", status="ok", rewrite={"text": "x" * 5000}
    )
    out = LiveQueryOutput(request_id="req", calls=[entry])
    fitted = await query._plan(out, [], ReplyBudget(chars=1_000, bound_by="call"), store=None)
    assert fitted.calls == [entry]


async def test_plan_passes(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """Each row is written as JSON once, by the builder: the planner sizes the reply from
    the measured rows, measures the whole reply at most five times, and never hashes the
    rows again."""
    _serve(monkeypatch, engine, many=_rows(100_000, 40))
    calls: Counter[str] = Counter()
    dumps, reply_chars = json.dumps, units.reply_chars

    def counted_dumps(*a: Any, **kw: Any) -> str:
        calls["dumps"] += 1
        return dumps(*a, **kw)

    def counted_reply_chars(payload: Any) -> int:
        calls["reply_chars"] += 1
        return reply_chars(payload)

    def no_rehash(*_: Any) -> str:
        calls["rows_sha256"] += 1
        raise AssertionError("the rows are hashed as they are read")

    monkeypatch.setattr(json, "dumps", counted_dumps)
    monkeypatch.setattr(units, "reply_chars", counted_reply_chars)
    monkeypatch.setattr(jsonrows, "rows_sha256", no_rehash)
    monkeypatch.setattr(receipts, "rows_sha256", no_rehash)
    out = await _ask(_call("many"))
    [c] = out.calls
    assert c.truncated and c.handle is not None
    # A row each in the builder, then a handful: the stored pages, the measures.
    assert 100_000 <= calls["dumps"] <= 100_000 + 64
    assert calls["reply_chars"] <= 5
    assert calls["rows_sha256"] == 0


@pytest.mark.parametrize("copied", [False, True], ids=["no_class", "external"])
async def test_a_fenced_plan_writes_only_the_rows_a_reply_can_hold(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, copied: bool
) -> None:
    """Over MCP the planner adds to each row what the fence adds to it, measured on rows it
    writes for that: only the rows a reply of the budget can hold, not every row the call
    read, and none at all of a call whose columns can carry no class. Both calls are
    measured in one pass, and the reply fits its budget fenced."""
    from server.memory.domain import prompt_fence

    columns: tuple[tuple[str, str], ...] = (("id", "UInt64"), ("title", "String"))
    if copied:
        columns = (*columns, ("source_class", "String"))
    for name in ("many", "more"):
        engine.results[name] = [
            [1000 + i, f"Refunds {i} " + "x" * 40, *(["external"] if copied else [])]
            for i in range(20_000)
        ]
    serve(
        monkeypatch, engine, [ch_operation(n, columns=columns, params=()) for n in engine.results]
    )
    counted: Counter[str] = Counter()
    reply_chars, add_fences = units.reply_chars, query._add_fences

    def counted_reply_chars(payload: Any) -> int:
        counted["reply_chars"] += 1
        return reply_chars(payload)

    def counted_add_fences(done: Any, chars: int) -> bool:
        counted["passes"] += 1
        return add_fences(done, chars)

    monkeypatch.setattr(units, "reply_chars", counted_reply_chars)
    monkeypatch.setattr(query, "_add_fences", counted_add_fences)
    out = await _ask(_call("many"), _call("more"), chars=12_000, fenced=True)
    assert counted["passes"] == 1
    assert all(c.truncated and 0 < c.row_count < 20_000 for c in out.calls)
    # Two for each row of each call a reply of 12,000 characters can hold unfenced, rows of
    # at least 50 characters, then the measures.
    assert counted["reply_chars"] <= (2 * 2 * 12_000 // 50 + 5 if copied else 5)
    monkeypatch.setattr(units, "reply_chars", reply_chars)
    payload, count = prompt_fence.fence_untrusted(out.model_dump(mode="json"), "0" * 8)
    assert bool(count) is copied
    note = len(prompt_fence.UNTRUSTED_NOTE) + 1 if count else 0
    assert units.reply_chars(payload) + note <= 12_000


@pytest.mark.parametrize("fmt", ["objects", "table"])
@pytest.mark.parametrize(
    ("columns", "beside"),
    [
        (("scenario", "owner"), "Ship on Friday"),
        (("memory_key", "owner"), "deploy/order"),
        (("owner_basis", "owner"), "asserted"),
    ],
    ids=["a_decision_s_row", "a_row_that_names_its_memory", "a_person_beside_a_basis"],
)
async def test_a_fenced_plan_counts_the_markers_around_a_row_s_people(
    monkeypatch: pytest.MonkeyPatch,
    engine: RowsEngine,
    held: MemoryHandles,
    fmt: str,
    columns: tuple[str, str],
    beside: str,
) -> None:
    """A call whose rows name no class and hold a decision's people field: on a row that
    holds a `scenario`, names its memory or names a basis, the fence wraps the person, in
    rows of objects and in a table's. Over MCP the planner adds those markers to each
    row's size, so the call keeps fewer rows than it does unfenced and the reply fits its
    budget as it is sent. Fails when no person is fenced, or when the fenced reply is over
    the budget."""
    from server.memory.domain import prompt_fence

    typed = (("id", "UInt64"), *((name, "String") for name in columns))
    engine.results["people"] = [[1000 + i, beside, f"Ana Ruiz {i} " + "x" * 40] for i in range(900)]
    serve(monkeypatch, engine, [ch_operation("people", columns=typed, params=())])
    plain = await _ask(_call("people", format=fmt), chars=12_000)
    out = await _ask(_call("people", format=fmt), chars=12_000, fenced=True)
    [c], [unfenced] = out.calls, plain.calls
    assert c.truncated and 0 < c.row_count < unfenced.row_count
    payload, count = prompt_fence.fence_untrusted(out.model_dump(mode="json"), "0" * 8)
    assert count == c.row_count
    assert units.reply_chars(payload) + len(prompt_fence.UNTRUSTED_NOTE) + 1 <= 12_000


@pytest.mark.parametrize("fmt", ["objects", "table"])
async def test_a_fenced_plan_counts_the_markers_around_a_column_its_key_scopes(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, fmt: str
) -> None:
    """A call whose rows name a copied class and hold a column the fence reads as text only
    under `rows` (`excerpt`): the fence wraps it in rows of objects and in a table's, where
    the class every row shares is lifted into `constants`. Over MCP the planner adds those
    markers to each row's size, so the call keeps fewer rows than it does unfenced and the
    reply fits its budget as it is sent. Fails when a row's excerpt is sent unfenced, or
    when the fenced reply is over the budget."""
    from server.memory.domain import prompt_fence

    typed = (("id", "UInt64"), ("excerpt", "String"), ("source_class", "String"))
    engine.results["notes"] = [
        [1000 + i, f"Refunds {i} " + "x" * 40, "external"] for i in range(900)
    ]
    serve(monkeypatch, engine, [ch_operation("notes", columns=typed, params=())])
    assert prompt_fence.may_fence_rows([name for name, _ in typed], [])
    plain = await _ask(_call("notes", format=fmt), chars=12_000)
    out = await _ask(_call("notes", format=fmt), chars=12_000, fenced=True)
    [c], [unfenced] = out.calls, plain.calls
    assert c.truncated and 0 < c.row_count < unfenced.row_count
    payload, count = prompt_fence.fence_untrusted(out.model_dump(mode="json"), "0" * 8)
    assert count == c.row_count
    assert units.reply_chars(payload) + len(prompt_fence.UNTRUSTED_NOTE) + 1 <= 12_000


async def test_fence_sizes_keep_the_unfenced_size_of_a_row_no_reply_can_hold() -> None:
    """A row is fenced to be measured only while the rows before it and it fit the budget
    unfenced, and the first always, whose size a refusal names: each such row adds what its
    fence adds, and every row after them keeps its unfenced size."""
    from server.live.domain import formats
    from server.memory.domain import prompt_fence

    columns = (("id", "UInt64"), ("title", "String"), ("source_class", "String"))
    rows = [(i, f"Refunds {i} " + "x" * 40, "external") for i in range(50)]
    table = jsonrows.table_of(columns, rows, exact=True)

    def call() -> query._Done:
        base = LiveCallResult(id="c0", op="team/events/many", status="ok")
        d = query._Done(at=0, base=base, table=table, fmt="objects")
        sizes = formats.row_sizes(table, "objects", {})
        d.prefix = list(itertools.accumulate(sizes, initial=0))
        return d

    unfenced = call().prefix
    whole = formats.render(table, "objects", len(rows), {}).rows
    fenced_rows, _ = prompt_fence.fence_untrusted(whole, "0" * 8)
    fences = [
        units.reply_chars(new) - units.reply_chars(row)
        for new, row in zip(fenced_rows, whole, strict=True)
    ]
    for chars, reach in ((1, 1), (unfenced[10], 10), (unfenced[10] + 1, 10)):
        d = call()
        assert query._add_fences([d], chars)
        for k in range(reach + 1):
            assert d.prefix[k] == unfenced[k] + sum(fences[:k]), (chars, k)
        for k in range(reach, len(rows) + 1):
            assert d.prefix[k] - d.prefix[reach] == unfenced[k] - unfenced[reach], (chars, k)


def _over_mcp(calls: list[dict[str, Any]], chars: int) -> ReplyBudget:
    """The budget of an MCP call of `calls` that sends `explain`, so its reply is sent
    whole with every value its dump holds, on a connection that lists no `loom_query`, so
    each `next` is named through `loom_op`."""
    from types import SimpleNamespace

    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_outcome
    from server.transport.lean_results import sent_form
    from server.transport.mcp_op import LOOM_OP_TOOL_NAME
    from server.transport.next_render import Listing
    from server.transport.reply_budget import reply_budget

    arguments = {"calls": calls, "reply_chars": chars, "explain": True}
    listing = Listing("mcp", frozenset({LOOM_OP_TOOL_NAME}), writes=False)
    call = SimpleNamespace(
        op=OPERATIONS_BY_NAME["live.query"],
        arguments=arguments,
        listing=lambda: listing,
        source=None,
    )
    return reply_budget(
        chars,
        None,
        mcp=True,
        sent_form=sent_form(LiveQueryOutput, arguments),
        sent_adds=mcp_outcome.reply_adds(call),
    )


def _text_chars(out: LiveQueryOutput, budget: ReplyBudget) -> int:
    """The text block MCP writes for `out`, the transport's measure of the reply
    (`lean_results.tool_text`): its coverage sentence on a line before the JSON, and the
    JSON as sent, fenced where it holds copied text."""
    from server.transport.lean_results import tool_text

    return len(tool_text(LiveQueryOutput, budget.as_sent(out.model_dump(mode="json"))))


async def test_over_mcp_each_cut_calls_next_is_measured_as_loom_op_names_it(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """Fails when a cut call's `next` is measured as dumped: a connection that lists no
    `loom_query` names it through `loom_op`, which writes it 34 characters longer, and a
    reply sent whole, as for a call with `explain`, keeps every value its dump holds, so
    16 cut calls pass the budget by some 500 characters and the transport drops a call
    with no `next`. Every call keeps its `next`, and the text MCP writes fits beside the
    room a page keeps for the mentor's hint."""
    from server.core.read_envelope import PAGE_MARGIN_CHARS
    from server.transport.mcp_op import LOOM_OP_TOOL_NAME

    _serve(monkeypatch, engine, large=_rows(1000, 40))
    calls = [_call("large", id=f"c{i}") for i in range(16)]
    budget = _over_mcp(calls, 30_000)
    request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
    with read_envelope.bind_budget(budget):
        out = await query.handle_live_query(request)
    for c in out.calls:
        _previewed(c, held)
    sent = budget.as_sent(out.model_dump(mode="json"))
    assert sent["calls"][0]["cut"]["next"]["tool"] == LOOM_OP_TOOL_NAME
    assert _text_chars(out, budget) + PAGE_MARGIN_CHARS <= 30_000


async def test_over_mcp_the_coverage_line_before_the_json_is_measured(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """Fails when the reply is measured without the coverage sentence MCP writes on a line
    before the JSON (`lean_results.tool_text`), which names the live source each call
    read: one call of small table rows from a source with a long name fills its share to
    within that line of the budget, and the transport cuts the reply again, dropping the
    call with no `next`. The call keeps its `next`, and the text MCP writes fits beside
    the room a page keeps for the mentor's hint."""
    from server.core.read_envelope import PAGE_MARGIN_CHARS

    source = "warehouse_orders_by_region_and_day_for_the_finance_team"
    engine.results["large"] = [[1000 + i, "x"] for i in range(5000)]
    serve(monkeypatch, engine, [_op("large")], source=source)
    calls = [{"op": f"team/{source}/large", "params": {}, "format": "table"}]
    chars = 12_000
    budget = _over_mcp(calls, chars)
    request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
    with read_envelope.bind_budget(budget):
        out = await query.handle_live_query(request)
    [c] = out.calls
    _previewed(c, held)
    assert out.coverage is not None and source in (out.coverage.summary or "")
    assert _text_chars(out, budget) + PAGE_MARGIN_CHARS <= chars


# The longest hint the mentor gives (`mentor_rules.HINT_CHARS`), under a code longer than
# any it names, as MCP adds it to a reply: two keys of the JSON (`mcp_op_result`).
def _largest_hint() -> dict[str, str]:
    from server.insights.app.mentor_rules import HINT_CHARS

    return {"hint": ("Page the rest with its next call. " * 8)[:HINT_CHARS], "hint_code": "h" * 40}


async def test_over_mcp_a_csv_call_whose_cells_hold_a_fence_marker_counts_the_note(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """A csv text names no class, so nothing in it is fenced, but a cell that holds a data
    fence marker, as text a source kept from a fenced read does, makes MCP write the line
    that says what the markers mean before the JSON (`lean_results.tool_text`). Fails when
    the reply is measured without that line: the call fills its share to within the room a
    page keeps, and the line and the longest mentor hint then pass the budget. The measure
    is the text MCP writes, and that text with the longest hint fits the budget."""
    from server.memory.domain import prompt_fence
    from server.transport.lean_results import tool_text

    marker = prompt_fence.fenced_line("text", "kept from a fenced read")
    assert prompt_fence.has_fence(marker)
    _serve(monkeypatch, engine, large=[[1000 + i, f"{marker} {i}"] for i in range(2000)])
    calls = [_call("large", format="csv")]
    chars = 12_000
    budget = _over_mcp(calls, chars)
    request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
    with read_envelope.bind_budget(budget):
        out = await query.handle_live_query(request)
    [c] = out.calls
    _previewed(c, held)
    sent = budget.as_sent(out.model_dump(mode="json"))
    assert prompt_fence.fence_untrusted(sent, "0" * 8)[1] == 0, "a csv text is not fenced"
    text = tool_text(LiveQueryOutput, sent)
    assert text.startswith(prompt_fence.UNTRUSTED_NOTE)
    assert query._measure(out, budget) == len(text)
    assert len(tool_text(LiveQueryOutput, {**sent, **_largest_hint()})) <= chars


async def test_over_mcp_a_csv_call_refused_for_a_marked_first_row_serves_it_at_its_least(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """A csv call whose first row holds a data fence marker is refused under a budget its
    first row passes, naming the least budget that serves it. Fails when the skeleton
    that sets that least is measured without the line MCP writes on the markers, which
    the filled reply counts: sent back at that least, the reply ends one line over and
    the call is cut to no rows, with a `next` that reads from where it started. At its
    least the call serves its first row, and the text MCP writes fits beside the room a
    page keeps."""
    from server.core.read_envelope import PAGE_MARGIN_CHARS
    from server.memory.domain import prompt_fence

    marker = prompt_fence.fenced_line("text", "kept from a fenced read")
    rows = [[1000, f"{marker} " + "x" * 4000], *([1001 + i, "y"] for i in range(50))]
    _serve(monkeypatch, engine, large=rows)
    calls = [_call("large", format="csv")]

    async def ask(chars: int) -> tuple[LiveQueryOutput, ReplyBudget]:
        budget = _over_mcp(calls, chars)
        request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
        with read_envelope.bind_budget(budget):
            return await query.handle_live_query(request), budget

    out, _ = await ask(2000)
    [c] = out.calls
    assert (c.status, c.reason) == ("refused", "reply_budget_too_small")
    assert c.rewrite is not None
    least = c.rewrite["min_reply_chars"]
    assert len(str(least)) == len("2000"), "the echoed reply_chars keeps its length"
    out, budget = await ask(least)
    [c] = out.calls
    assert c.status == "ok" and c.row_count >= 1, (c.row_count, c.cut)
    assert _text_chars(out, budget) + PAGE_MARGIN_CHARS <= least


@pytest.mark.parametrize("second", ["marker", "fenced"])
async def test_over_mcp_a_refusal_counts_the_note_a_row_its_least_reaches_needs(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles, second: str
) -> None:
    """A call whose first row passes the budget is refused with the least budget that
    serves it. A reply of that least can hold the second row too, and a marker in it, or
    a copied cell the fence fences, makes MCP write the line that says what the markers
    mean. Fails when the least is measured with only the rows the refused budget
    reached: sent back at that least, the skeleton takes that line and the call is
    refused again. At its least the call serves its first row, and the text MCP writes
    fits beside the room a page keeps."""
    from server.core.read_envelope import PAGE_MARGIN_CHARS
    from server.memory.domain import prompt_fence

    if second == "marker":
        marker = prompt_fence.fenced_line("text", "kept from a fenced read")
        rows = [[1000, "x" * 4000], [1001, marker], *([1002 + i, "y"] for i in range(50))]
        _serve(monkeypatch, engine, large=rows)
        calls = [_call("large", format="csv")]
    else:
        columns = (("id", "UInt64"), ("title", "String"), ("source_class", "String"))
        engine.results["copied"] = [
            [1000, "x" * 4000, "asserted"],
            [1001, "Words a source wrote", "external"],
            *([1002 + i, "y", "asserted"] for i in range(50)),
        ]
        serve(monkeypatch, engine, [ch_operation("copied", columns=columns, params=())])
        calls = [_call("copied", format="table")]

    async def ask(chars: int) -> tuple[LiveQueryOutput, ReplyBudget]:
        budget = _over_mcp(calls, chars)
        request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
        with read_envelope.bind_budget(budget):
            return await query.handle_live_query(request), budget

    out, _ = await ask(2000)
    [c] = out.calls
    assert (c.status, c.reason) == ("refused", "reply_budget_too_small")
    assert c.rewrite is not None
    least = c.rewrite["min_reply_chars"]
    assert len(str(least)) == len("2000"), "the echoed reply_chars keeps its length"
    out, budget = await ask(least)
    [c] = out.calls
    assert c.status == "ok" and c.row_count >= 1, (c.status, c.rewrite)
    assert _text_chars(out, budget) + PAGE_MARGIN_CHARS <= least


async def test_over_mcp_a_refusal_counts_no_note_when_no_row_its_least_reaches_needs_one(
    monkeypatch: pytest.MonkeyPatch, engine: RowsEngine, held: MemoryHandles
) -> None:
    """A call whose first row passes the budget is refused with the least budget that
    serves it. When no row a reply of that least can hold is copied or holds a marker,
    MCP writes no line on the markers, so the least does not count it: it is
    `NOTE_LINE_CHARS` short of the least of the same call whose second row is copied.
    Fails when the least counts that line for rows that need none. At its least the call
    serves its first row, and the text MCP writes fits beside the room a page keeps."""
    from server.core.read_envelope import PAGE_MARGIN_CHARS
    from server.memory.domain import prompt_fence

    columns = (("id", "UInt64"), ("title", "String"), ("source_class", "String"))
    # The same rows under names of one length, but for the class of the second, which
    # only "copied" fences.
    for name, second in (("copied", "external"), ("stated", "derived")):
        engine.results[name] = [
            [1000, "x" * 4000, "asserted"],
            [1001, "Words a source wrote", second],
            *([1002 + i, "y", "asserted"] for i in range(50)),
        ]
    serve(
        monkeypatch, engine, [ch_operation(n, columns=columns, params=()) for n in engine.results]
    )

    async def ask(name: str, chars: int) -> tuple[LiveQueryOutput, ReplyBudget]:
        calls = [_call(name, format="table")]
        budget = _over_mcp(calls, chars)
        request = LiveQueryInput(org="acme", calls=[LiveCallIn(**c) for c in calls])
        with read_envelope.bind_budget(budget):
            return await query.handle_live_query(request), budget

    leasts = {}
    for name in ("copied", "stated"):
        out, _ = await ask(name, 2000)
        [c] = out.calls
        assert (c.status, c.reason) == ("refused", "reply_budget_too_small")
        assert c.rewrite is not None
        leasts[name] = c.rewrite["min_reply_chars"]
    assert leasts["copied"] - leasts["stated"] == units.NOTE_LINE_CHARS
    out, budget = await ask("stated", leasts["stated"])
    [c] = out.calls
    assert c.status == "ok" and c.row_count >= 1, (c.status, c.rewrite)
    sent = budget.as_sent(out.model_dump(mode="json"))
    assert prompt_fence.fence_untrusted(sent, "0" * 8)[1] == 0, "nothing it serves is fenced"
    assert _text_chars(out, budget) + PAGE_MARGIN_CHARS <= leasts["stated"]
