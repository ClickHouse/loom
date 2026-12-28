"""The fill of a derived shadow's copy and whether a search reads it
(`server/knowledge/app/shadow_copy.py`), CH-free.

A defect these fail on: a search through the copy of a shadow whose target's row does not
say `ready` for the search's model, or whose walk began less than the lag after the
newest beat of a process below the migration, or before it, a live one's among them; a
fill while such a process is live, or before a writer's fleet read kept from then has
lapsed and its write could commit; a filled shadow filled again with no such beat since
its walk began, as by a restarted process, or not filled again after one; a refill that
reads as filled while it runs, or that is not tried again once it failed; a statement
sent before its start and the walk's place are recorded on the target's row, or a walk
whose start is not; a pass that starts a statement past its deadline, or that starts a
shadow's walk over instead of going on from its place; a row marked `ready` before the
re-stamp; one shadow's failed fill costing the others theirs; a fill or re-stamp outside
its query tag; a publication that leaves a shadow marked, or a walk it overlapped that
marks a copy a search reads; a lag a caller's statement bound shortens.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, instances, org_registry, ttl_cache, write_deadline
from server.core.ch import current_query_tag
from server.core.naming import shadow_of
from server.core.vectors.index import copy_fill, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import shadow_copy
from server.knowledge.domain import vector_copy
from server.workers import pass_context

MODEL = "fake-ngram-4"
DOCS, NOTES = shadow_of("docs"), shadow_of("notes")
_MS = 1000
# The lag past a beat of a process below the migration: its live window, the fleet read's
# cache, a write's deadline and its insert's limit, as the fixture sets them.
LAG_S = 100
# The walk of every shadow: two statements, the first a full one.
_UPTO = (("doc://a", 3), ("doc://b", 1))
# How long a pass may run.
_BUDGET_S = 100.0


def _stamp(at_s: float) -> str:
    return vi.stamp_text(datetime.fromtimestamp(at_s, UTC))


class _World:
    """The beats of the processes below the migration, the target rows, the clock (the
    pass's and the store's), and what the walk, the fill, the re-stamp and the row writes
    did, in order."""

    def __init__(self) -> None:
        self.below_live = False
        self.below_beat: float | None = None  # no process below the migration ever beat
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: list[tuple[Any, ...]] = []
        self.failing: set[str] = set()
        self.unread = False
        self.tags: dict[str, set[str]] = {"fill": set(), "restamp": set()}
        self.now = 1_000_000.0
        # The fill statements sent, and the one after which the pass's deadline is past.
        self.statements = 0
        self.spend_at: int | None = None

    def beat(self, ago_s: float) -> None:
        """A process below the migration beat `ago_s` ago."""
        self.below_beat = self.now - ago_s

    def ready(self, org: str, target: str, model: str = MODEL, *, began_ago_s: float = 600) -> None:
        """The target's row says `ready` for `model`, of a walk begun `began_ago_s` ago and
        marked half that ago."""
        marked = self.now - began_ago_s / 2
        self.rows[(org, target)] = {
            "value": vi.READY,
            "detail": {
                "model": model,
                vi.STARTED_AT: _stamp(self.now - began_ago_s),
                vi.READY_AT: _stamp(marked),
            },
            "written": marked,
        }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        assert migration == vector_copy.SHADOW_COPY_MIGRATION
        if w.unread:
            raise RuntimeError("timeout")
        age = 10**12 if w.below_beat is None else int((w.now - w.below_beat) * _MS)
        return age, w.below_live

    async def read_slots(
        spec: Any, slots: list[str], *, org: str | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        assert slots == [methods.SHADOW_COPY_SLOT]
        return [
            {
                "org": o,
                "namespace": ns,
                "slot": slots[0],
                "value": row["value"],
                "detail": dict(row["detail"]),
                "age_ms": int((w.now - row["written"]) * _MS),
            }
            for (o, ns), row in w.rows.items()
            if org in (None, o)
        ]

    async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **kw: Any) -> None:
        """The store's layers: the kept times, the writer's detail, the stamps."""
        assert slot == methods.SHADOW_COPY_SLOT
        assert kw["keep"] == (
            vi.STARTED_AT,
            vi.FILL_STARTED_AT,
            vi.READY_AT,
            shadow_copy.UNMARKED_AT,
        )
        held = w.rows.get((org, ns), {}).get("detail", {})
        stamp = kw.get("stamp", ())
        detail = {k: held[k] for k in kw["keep"] if held.get(k)}
        detail |= json.loads(kw["detail"]) | {k: _stamp(w.now) for k in stamp}
        w.rows[(org, ns)] = {"value": value, "detail": detail, "written": w.now}
        w.events.append(("row", ns, value, detail.get(shadow_copy.CURSOR), stamp))

    async def fill_upto(
        org: str, shadow: str, *, model: str, width: int, after: tuple[str, int]
    ) -> tuple[int, tuple[str, int]] | None:
        assert (model, width) == (MODEL, 8)
        w.tags["fill"].add(current_query_tag())
        if shadow in w.failing:
            raise RuntimeError("timeout")
        if after == shadow_copy.START:
            return copy_fill.FILL_ROWS, _UPTO[0]
        return (1, _UPTO[1]) if after == _UPTO[0] else None

    async def fill_shadow(org: str, shadow: str, *, after: Any, upto: Any, **kw: Any) -> int:
        await kw["started"]()
        w.events.append(("fill", shadow, after))
        w.statements += 1
        w.now += 1
        if w.statements == w.spend_at:
            w.now += _BUDGET_S
        return 2

    async def restamp_shadow(org: str, shadow: str, *, model: str, started: Any) -> int:
        w.tags["restamp"].add(current_query_tag())
        await started()
        w.events.append(("restamp", shadow))
        return 1  # under a batch: none left

    async def copy_width() -> int:
        return 8

    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(instances, "live_window_s", lambda: 30.0)
    monkeypatch.setattr(instances, "FLEET_CACHE_S", 30.0)
    monkeypatch.setattr(write_deadline, "DEADLINE_S", 30.0)
    monkeypatch.setattr(shadow_copy, "unscoped_write_limit_s", lambda: 10.0)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(index_state, "write_slot", write_slot)
    monkeypatch.setattr(shadow_copy.copy_repo, "shadow_fill_upto", fill_upto)
    monkeypatch.setattr(shadow_copy.copy_repo, "fill_shadow", fill_shadow)
    monkeypatch.setattr(shadow_copy.copy_repo, "restamp_shadow", restamp_shadow)
    monkeypatch.setattr(shadow_copy.copy_repo, "copy_width", copy_width)
    monkeypatch.setattr(shadow_copy, "get_client", lambda: object())
    clock = SimpleNamespace(monotonic=lambda: w.now)
    monkeypatch.setattr(shadow_copy, "time", clock)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
    return w


async def _fill(w: _World, counted: set[tuple[str, str]], refused: Any = ()) -> Any:
    """One pass over the counted shadows, begun now, with its budget."""
    return await shadow_copy.fill(MODEL, counted, list(refused), deadline=w.now + _BUDGET_S)


def _started(target: str, at: Any, *, begins: bool = False) -> tuple[Any, ...]:
    stamp = (vi.FILL_STARTED_AT, vi.STARTED_AT) if begins else (vi.FILL_STARTED_AT,)
    return ("row", target, "", list(at), stamp)


def _marked(target: str) -> tuple[Any, ...]:
    return ("row", target, vi.READY, None, (vi.READY_AT,))


def _walked(target: str, shadow: str, start: Any = shadow_copy.START) -> list[tuple[Any, ...]]:
    """The events of a whole walk, re-stamp and mark of one shadow from `start`."""
    out: list[tuple[Any, ...]] = []
    if start == shadow_copy.START:
        out += [_started(target, start, begins=True), ("fill", shadow, start)]
    out += [_started(target, _UPTO[0]), ("fill", shadow, _UPTO[0])]
    return [*out, _started(target, _UPTO[0]), ("restamp", shadow), _marked(target)]


def _row(value: str, *, age_s: float, began_s: float, wrote_s: float) -> dict[str, Any]:
    """A target's row written `age_s` ago, of a walk begun at `began_s` whose mark, or last
    statement for an unfilled row, was stamped at `wrote_s`."""
    wrote = vi.READY_AT if value == vi.READY else vi.FILL_STARTED_AT
    detail = {vi.STARTED_AT: _stamp(began_s), wrote: _stamp(wrote_s), shadow_copy.CURSOR: ["a", 1]}
    return {"value": value, "detail": detail, "age_ms": int(age_s * _MS)}


@pytest.mark.parametrize("value", [vi.READY, ""])
def test_a_copy_is_stale_after_a_beat_less_than_the_lag_before_its_walk_began(
    world: _World, value: str
) -> None:
    """The walk began 1,000 s ago (its row written 400 s after): a process below the
    migration that beat since, or less than the lag before, may have written a chunk the
    walk passed with no copy row; one that beat earlier wrote none after the walk began. A
    row that records no walk's start is stale."""
    row = _row(value, age_s=600, began_s=0, wrote_s=400)
    assert shadow_copy.lag_ms() == LAG_S * _MS
    assert shadow_copy.stale(row, (1_000 + LAG_S) * _MS)
    assert not shadow_copy.stale(row, (1_000 + LAG_S + 1) * _MS)
    assert shadow_copy.stale(row, 5 * _MS)  # a live process's beat
    del row["detail"][vi.STARTED_AT]
    assert shadow_copy.stale(row, 10**12)


@pytest.mark.parametrize("value", [vi.READY, ""])
def test_a_walk_begun_before_a_publication_is_stale_whatever_the_beats(value: str) -> None:
    """A walk that began before a publication marked its row unfilled, or as it did, copied
    the rows behind its place into the copy the publication replaced; one begun after it
    copies into the copy a search reads."""
    row = _row(value, age_s=600, began_s=100, wrote_s=400)
    for unmarked_s, is_stale in [(99, False), (100, True), (300, True)]:
        row["detail"][shadow_copy.UNMARKED_AT] = _stamp(unmarked_s)
        assert shadow_copy.stale(row, 10**12) is is_stale, unmarked_s


async def test_a_search_reads_a_shadow_through_its_copy_once_marked_for_its_model(
    world: _World,
) -> None:
    """A search reads a shadow's copy where its target's row says `ready` in the org's
    values and, read with the beats, for its model and not stale; a read of them is kept
    its period."""
    world.ready("o", "docs")
    world.ready("o", "wiki", "older-model")
    world.ready("o", "kb")
    values = index_state.SlotValues(
        {(ns, methods.SHADOW_COPY_SLOT): vi.READY for ns in ("docs", "wiki")}
    )
    targets = ["docs", "kb", "notes", "wiki"]
    assert await shadow_copy.filled("o", values, targets, model=MODEL) == {"docs"}
    assert await shadow_copy.filled("o", None, ["docs"], model=MODEL) == set()  # unread

    world.beat(1)  # kept from the read before until its period ends
    assert await shadow_copy.filled("o", values, targets, model=MODEL) == {"docs"}
    world.now += vi.STATE_CACHE_SECONDS
    assert await shadow_copy.filled("o", values, targets, model=MODEL) == set()


async def test_a_beat_after_a_shadows_walk_began_closes_its_copy_to_searches(
    world: _World,
) -> None:
    """A process below the migration that beat since a shadow's walk began, as in a
    rollback after the fill, or less than the lag before it, may have written a chunk the
    copy lacks: its search scans its chunks at once, before any fill, live or not; one
    that beat earlier changes nothing. Unread beats or rows read no copy, and that answer
    is not kept."""
    world.ready("o", "docs", began_ago_s=600)
    values = index_state.SlotValues({("docs", methods.SHADOW_COPY_SLOT): vi.READY})

    async def read() -> set[str]:
        ttl_cache.clear_all()
        return await shadow_copy.filled("o", values, ["docs"], model=MODEL)

    for ago_s, read_through in [(600 + LAG_S + 1, True), (600 + LAG_S - 1, False), (300, False)]:
        world.beat(ago_s)
        assert await read() == ({"docs"} if read_through else set()), ago_s
    world.below_beat = None
    world.unread = True
    assert await read() == set()
    world.unread = False
    assert await shadow_copy.filled("o", values, ["docs"], model=MODEL) == {"docs"}


def test_the_place_a_fill_goes_on_from() -> None:
    """A row of another model, or none, starts the walk; a `ready` row of the model needs
    no fill; an unfilled one goes on from its place."""
    at = {"value": "", "detail": {"model": MODEL, shadow_copy.CURSOR: ["doc://a", 3]}}
    assert shadow_copy.place(None, MODEL) == shadow_copy.START
    assert shadow_copy.place({"value": vi.READY, "detail": {"model": MODEL}}, MODEL) is None
    assert shadow_copy.place({"value": vi.READY, "detail": {"model": "m-1"}}, MODEL) == (
        shadow_copy.START
    )
    assert shadow_copy.place(at, MODEL) == ("doc://a", 3)
    assert shadow_copy.place(at, "m-1") == shadow_copy.START
    assert shadow_copy.place({"value": "", "detail": {"model": MODEL}}, MODEL) == (
        shadow_copy.START
    )


async def test_each_unmarked_shadow_is_filled_then_restamped_then_marked(world: _World) -> None:
    """Each statement's start is recorded on the target's row before it is sent, with the
    walk's place, the row staying unmarked, the walk's start with its first statement, and
    the row says `ready` once the re-stamp is done."""
    counted = {("o", DOCS), ("held", NOTES)}
    done = await _fill(world, counted, ["held"])
    assert dict(done.outcome) == {shadow_copy.FILLED: 1}
    assert not done.waiting and not done.pending
    assert world.events == _walked("docs", DOCS)
    assert world.tags == {"fill": {shadow_copy.FILL_TAG}, "restamp": {shadow_copy.RESTAMP_TAG}}
    detail = world.rows[("o", "docs")]["detail"]
    assert vi.stamp_ms(detail[vi.STARTED_AT]) < vi.stamp_ms(detail[vi.READY_AT])


async def test_a_walk_with_no_statement_records_its_start_with_its_mark(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(*_: Any, **__: Any) -> int:
        return 0

    async def no_range(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(shadow_copy.copy_repo, "shadow_fill_upto", no_range)
    monkeypatch.setattr(shadow_copy.copy_repo, "restamp_shadow", nothing)
    assert dict((await _fill(world, {("o", DOCS)})).outcome) == {shadow_copy.FILLED: 1}
    assert world.events == [("row", "docs", vi.READY, None, (vi.READY_AT, vi.STARTED_AT))]


@pytest.mark.parametrize("live, age_s", [(True, 10**6), (False, LAG_S - 1)])
async def test_nothing_is_filled_while_a_writer_may_still_skip_a_shadows_copy(
    world: _World, live: bool, age_s: int
) -> None:
    """While a process below the migration is live, and until a writer's fleet read kept
    from then has lapsed (its live window, then the read's life) and its write could
    commit (its deadline, then its insert's limit), a shadow's chunk may still be written
    with no copy row."""
    world.below_live = live
    world.beat(age_s)
    done = await _fill(world, {("o", DOCS)})
    assert done.waiting and dict(done.outcome) == {shadow_copy.WAITING: 1}
    assert world.events == []


async def test_a_stale_shadow_is_walked_again_from_the_start(world: _World) -> None:
    """A process below the migration that beat less than the lag before a shadow's walk
    began, or since, may have written its chunks with no copy row: it is walked again from
    the start, its first statement writing its row unfilled with the new walk's start,
    which no such beat makes stale."""
    world.ready("o", "docs", began_ago_s=600)
    world.beat(300)
    assert dict((await _fill(world, {("o", DOCS)})).outcome) == {shadow_copy.FILLED: 1}
    assert world.events == _walked("docs", DOCS)

    world.events.clear()
    world.now += 60
    assert dict((await _fill(world, {("o", DOCS)})).outcome) == {}
    assert world.events == []


async def test_a_restarted_process_refills_no_shadow_an_older_beat_left_whole(
    world: _World,
) -> None:
    """Whichever process looks, and however soon after a beat of a process below the
    migration, a shadow whose walk began more than the lag after that beat is left alone:
    a restart or a lease move after a rollout costs no refill."""
    world.ready("o", "docs", began_ago_s=600)
    world.beat(600 + LAG_S + 1)
    for _ in range(2):
        ttl_cache.clear_all()
        assert dict((await _fill(world, {("o", DOCS)})).outcome) == {}
    assert world.events == []


async def test_a_failed_refill_is_tried_again_at_the_next_pass(world: _World) -> None:
    """A refill that fails before its first statement leaves the row as it was, stale
    however long after, so the shadow stays scanned and is tried again, with no new beat
    of a process below."""
    world.ready("o", "docs", began_ago_s=600)
    world.beat(300)
    world.failing = {DOCS}
    done = await _fill(world, {("o", DOCS)})
    assert dict(done.outcome) == {shadow_copy.FAILED: 1} and done.pending
    assert world.events == []
    values = index_state.SlotValues({("docs", methods.SHADOW_COPY_SLOT): vi.READY})
    assert await shadow_copy.filled("o", values, ["docs"], model=MODEL) == set()

    world.failing.clear()
    world.events.clear()
    world.now += 900
    assert dict((await _fill(world, {("o", DOCS)})).outcome) == {shadow_copy.FILLED: 1}
    assert world.events == _walked("docs", DOCS)


async def test_a_pass_stops_at_its_deadline_and_the_next_goes_on_from_the_place(
    world: _World,
) -> None:
    """The deadline is checked before each statement: a shadow it stops keeps its place on
    its row, the start of the last statement it sent, and is left unfilled, and the next
    pass goes on from that place, its walk's start kept."""
    world.spend_at = 2  # the walk's last statement passes it, before the re-stamp
    done = await _fill(world, {("o", DOCS), ("o", NOTES)})
    assert dict(done.outcome) == {shadow_copy.PENDING: 2} and done.pending
    assert world.events == [
        _started("docs", shadow_copy.START, begins=True),
        ("fill", DOCS, shadow_copy.START),
        _started("docs", _UPTO[0]),
        ("fill", DOCS, _UPTO[0]),
    ]
    row = world.rows[("o", "docs")]
    assert (row["value"], row["detail"]["model"]) == ("", MODEL)
    assert row["detail"][shadow_copy.CURSOR] == list(_UPTO[0])
    began = row["detail"][vi.STARTED_AT]

    world.spend_at = None
    world.events.clear()
    world.now += 900
    done = await _fill(world, {("o", DOCS)})
    assert dict(done.outcome) == {shadow_copy.FILLED: 1} and not done.pending
    assert world.events == _walked("docs", DOCS, start=_UPTO[0])
    assert world.rows[("o", "docs")]["detail"][vi.STARTED_AT] == began


async def test_a_beat_during_an_unfinished_walk_starts_it_over(world: _World) -> None:
    """A process below the migration that beat after a walk began may have written a
    chunk behind its place with no copy row: the walk starts over rather than going on."""
    world.spend_at = 1
    await _fill(world, {("o", DOCS)})
    world.events.clear()
    world.now += 900
    world.beat(800)  # after the walk began, and gone since
    assert dict((await _fill(world, {("o", DOCS)})).outcome) == {shadow_copy.FILLED: 1}
    assert world.events == _walked("docs", DOCS)


async def test_a_stopped_pass_stops_the_fill(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pass_context, "stop_requested", lambda: True)
    with pytest.raises(pass_context.PassStopped):
        await _fill(world, {("o", DOCS)})
    assert world.events == []


async def test_one_shadows_failed_fill_costs_no_other_its_fill(world: _World) -> None:
    world.failing = {DOCS}
    done = await _fill(world, {("o", DOCS), ("o", NOTES)})
    assert dict(done.outcome) == {shadow_copy.FAILED: 1, shadow_copy.FILLED: 1} and done.pending
    assert _marked("docs") not in world.events
    assert world.events[-1] == _marked("notes")


async def test_a_pass_with_no_shadow_reads_nothing(world: _World) -> None:
    world.below_live = True  # would wait, were a shadow counted
    done = await _fill(world, set())
    assert dict(done.outcome) == {} and not done.waiting


async def test_a_publication_unmarks_every_shadow_and_keeps_its_times(world: _World) -> None:
    """The copy an embedding rebuild publishes holds no shadow's rows: every row that says
    `ready` or keeps a place is emptied, its times kept for an erasure's wait."""
    world.ready("o", "docs")
    world.rows[("o", "notes")] = {
        "value": "",
        "detail": {"model": MODEL, "cursor": ["a", 1]},
        "written": world.now,
    }
    world.rows[("o", "wiki")] = {"value": "", "detail": {}, "written": world.now}
    await shadow_copy.unmark(actor="process:embedding-rebuild")
    unmarked = (shadow_copy.UNMARKED_AT,)
    assert world.events == [
        ("row", "docs", "", None, unmarked),
        ("row", "notes", "", None, unmarked),
    ]
    assert set(world.rows[("o", "docs")]["detail"]) == {
        vi.STARTED_AT,
        vi.READY_AT,
        shadow_copy.UNMARKED_AT,
    }


async def test_a_walk_a_publication_overlapped_marks_no_copy_a_search_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A publication between two statements of a pass empties the copy: the rows behind the
    place of a walk under way, and of one that goes on from a place kept before, went into
    the copy it replaced. Each walk still ends `ready`, which no search reads, and the next
    pass walks both from the start, whose marks a search reads."""
    world.rows[("o", "notes")] = {
        "value": "",
        "detail": {
            "model": MODEL,
            shadow_copy.CURSOR: list(_UPTO[0]),
            vi.STARTED_AT: _stamp(world.now - 600),
            vi.FILL_STARTED_AT: _stamp(world.now - 500),
        },
        "written": world.now - 500,
    }
    fill_shadow = shadow_copy.copy_repo.fill_shadow

    async def published_after_the_first(*args: Any, **kw: Any) -> int:
        copied = await fill_shadow(*args, **kw)
        if world.statements == 1:
            await shadow_copy.unmark(actor="process:embedding-rebuild")
        return copied

    monkeypatch.setattr(shadow_copy.copy_repo, "fill_shadow", published_after_the_first)
    counted = {("o", DOCS), ("o", NOTES)}
    assert dict((await _fill(world, counted)).outcome) == {shadow_copy.FILLED: 2}
    assert {world.rows[("o", t)]["value"] for t in ("docs", "notes")} == {vi.READY}
    values = index_state.SlotValues(
        {(t, methods.SHADOW_COPY_SLOT): vi.READY for t in ("docs", "notes")}
    )
    assert await shadow_copy.filled("o", values, ["docs", "notes"], model=MODEL) == set()

    world.events.clear()
    world.now += 900
    ttl_cache.clear_all()
    assert dict((await _fill(world, counted)).outcome) == {shadow_copy.FILLED: 2}
    assert world.events == [*_walked("docs", DOCS), *_walked("notes", NOTES)]
    assert await shadow_copy.filled("o", values, ["docs", "notes"], model=MODEL) == {
        "docs",
        "notes",
    }


def test_the_lag_is_the_writers_whatever_bound_the_callers_scope_sets() -> None:
    """The lag bounds another process's write, which runs under its own limit: a statement
    bound the caller's scope sets, as a search's, does not shorten it."""
    lag = shadow_copy.lag_ms()
    with ch.statement_timeout(1):
        assert ch.write_limit_s() == 1
        assert shadow_copy.lag_ms() == lag
