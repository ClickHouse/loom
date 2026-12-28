"""What a source's turns count of the documents change notifications saw first: a turn a
notification requested adds what it wrote to the hint's count, a scheduled turn to the
poll's, and nothing else adds to either; a request is a notification's only while it has
the stamp the notification recorded. Run on the in-memory registry of
tests/unit/test_knowledge_source_sync.py."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest

from server.knowledge.app import source_push, source_sync, sources
from server.knowledge.domain.source_push import HINT_REQUEST, count_hint, hint_share
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

STAMP = "2026-12-01T09:00:00.000001+00:00"
LATER = "2026-12-01T09:05:00.000001+00:00"
HINTED = {"requested_at": STAMP, "full": False, HINT_REQUEST: STAMP}


@pytest.mark.parametrize(
    ("trigger", "counts"),
    [
        ("hint", {"first_by_hint": 7, "first_by_poll": 5}),
        ("schedule", {"first_by_hint": 3, "first_by_poll": 9}),
        ("request", {"first_by_hint": 3, "first_by_poll": 5}),
        ("full", {"first_by_hint": 3, "first_by_poll": 5}),
        ("qualify", {"first_by_hint": 3, "first_by_poll": 5}),
    ],
)
def test_only_a_hint_or_the_schedule_counts(trigger: str, counts: dict[str, int]) -> None:
    assert count_hint({"first_by_hint": 3, "first_by_poll": 5}, trigger, 4) == counts


@pytest.mark.parametrize("held", [None, [], "3", {"first_by_hint": "3", "first_by_poll": True}])
def test_a_count_the_state_does_not_hold_as_a_number_reads_zero(held: object) -> None:
    assert count_hint(held, "hint", 2) == {"first_by_hint": 2, "first_by_poll": 0}


def test_the_share_is_rounded_and_none_before_any_count() -> None:
    assert hint_share({"first_by_hint": 1, "first_by_poll": 2}) == 0.333
    assert hint_share({"first_by_hint": 0, "first_by_poll": 4}) == 0.0
    assert hint_share({"first_by_hint": 0, "first_by_poll": 0}) is None
    assert hint_share(None) is None


def _turn(changed: int) -> source_sync.TurnResult:
    turn = source_sync.TurnResult()
    turn.changed = changed
    return turn


def _read(**detail: object) -> dict[str, str]:
    return {"detail": json.dumps(detail)}


def test_a_hinted_turn_counts_and_a_later_request_is_not_the_hints(world: _World) -> None:
    """Fails when a turn a notification requested counts nowhere, or when a person's
    request made after it counts as the notification's: the state still names the stamp
    the notification recorded, and only the request of that stamp is a hint's."""
    src = world.sources[0]
    world.states[src.name] = {"detail": json.dumps(HINTED), "state_value": ""}
    [record] = asyncio.run(source_sync._write_state(src, _read(**HINTED), _turn(3)))
    detail = _detail(world)
    assert not {"requested_at", "full"} & set(detail)
    assert detail["hints"] == {"first_by_hint": 3, "first_by_poll": 0}
    assert (record.trigger, record.hint_first, record.poll_first) == ("hint", 3, 0)
    # A scheduled turn adds to the poll's count once a hint has started counting.
    [record] = asyncio.run(source_sync._write_state(src, _read(), _turn(2)))
    assert _detail(world)["hints"] == {"first_by_hint": 3, "first_by_poll": 2}
    assert (record.trigger, record.hint_first, record.poll_first) == ("schedule", 0, 2)
    # A person's request adds to neither.
    person = {**_detail(world), "requested_at": LATER, "full": True}
    world.states[src.name] = {"detail": json.dumps(person)}
    [record] = asyncio.run(source_sync._write_state(src, _read(**person), _turn(5)))
    assert _detail(world)["hints"] == {"first_by_hint": 3, "first_by_poll": 2}
    assert (record.trigger, record.hint_first, record.poll_first) == ("full", 0, 0)


def test_a_source_no_hint_reached_keeps_no_counts(world: _World) -> None:
    src = world.sources[0]
    [record] = asyncio.run(source_sync._write_state(src, _read(), _turn(4)))
    assert "hints" not in _detail(world)
    # The pass record still says what the poll wrote.
    assert (record.trigger, record.poll_first) == ("schedule", 4)


def test_an_incomplete_turn_keeps_the_hints_request(world: _World) -> None:
    src = world.sources[0]
    world.states[src.name] = {"detail": json.dumps(HINTED), "state_value": ""}
    turn = _turn(1)
    turn.complete = False
    asyncio.run(source_sync._write_state(src, _read(**HINTED), turn))
    detail = _detail(world)
    assert (detail["requested_at"], detail[HINT_REQUEST]) == (STAMP, STAMP)


def test_a_request_is_a_hints_only_with_the_stamp_the_hint_recorded() -> None:
    """Fails when the stamp a served request left, as a turn of an older build leaves it,
    or a person's request over a waiting hint's (`sources.ask_turn`), starts a turn
    counted as a notification's."""
    assert source_sync._trigger({HINT_REQUEST: STAMP}, _turn(0)) == "schedule"
    assert source_sync._trigger({**HINTED, "full": True}, _turn(0)) == "hint"
    person = {**HINTED, **sources._asked(full=False)}
    assert source_sync._trigger(person, _turn(0)) == "request"
    assert source_sync._trigger({**HINTED, **sources._asked(full=True)}, _turn(0)) == "full"


def test_a_lifecycle_hint_during_a_turn_leaves_a_full_request_for_the_next_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a lifecycle hint that arrives while a turn serves a plain request makes
    that request full on its stamp: the turn's end clears the request it started with, and
    the full turn the hint asked for never runs."""
    src = world.sources[0]
    world.states[src.name] = {"detail": json.dumps(HINTED), "state_value": ""}
    started = _read(**HINTED)  # the request worker cleared the marker as the turn started

    @asynccontextmanager
    async def fenced(name: str) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda uncertain: None

    async def no_erasure(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(source_push, "fenced", fenced)
    monkeypatch.setattr(sources, "erasure_open", no_erasure)
    asyncio.run(source_push.request_sync(src, full=True))
    asyncio.run(source_sync._write_state(src, started, _turn(1)))
    detail = _detail(world)
    assert detail["full"] is True and detail["requested_at"] > STAMP
    # The full request is the hint's, and its marker waits for the request worker.
    assert detail[HINT_REQUEST] == detail["requested_at"]
    assert asyncio.run(source_sync.request_markers.read(src.org, src.namespace, src.name))


def test_a_mirrored_namespace_row_keeps_the_hints_stamp_with_its_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the namespace row of a source whose copies are in a mirror drops the
    stamp a notification recorded while its request waits, or keeps the request once a
    complete turn served it."""
    from server.knowledge.domain.sources import MIRRORED_ACCESS
    from tests.unit.test_knowledge_source_sync import _source

    writes: dict[str, dict[str, object]] = {}

    async def write_state(org: str, namespace: str, name: str, **kw: object) -> None:
        writes[namespace] = kw["detail"]  # type: ignore[assignment]

    monkeypatch.setattr(source_sync.store, "write_state", write_state)
    src = _source(access=MIRRORED_ACCESS)
    stored = {"detail": json.dumps(HINTED)}
    turn = _turn(0)
    turn.complete = False
    asyncio.run(source_sync._write_mirrored_state(src, _read(**HINTED), turn, stored, {}))
    assert writes[src.namespace][HINT_REQUEST] == STAMP
    asyncio.run(source_sync._write_mirrored_state(src, _read(**HINTED), _turn(0), stored, {}))
    assert not {"requested_at", "full"} & set(writes[src.namespace])


_HINT_AT = "2026-12-01T09:00:00+00:00"


@pytest.mark.parametrize(("admin", "shown"), [(True, (_HINT_AT, 0.42)), (False, ("", None))])
def test_list_and_inspect_answer_the_hint_fields_to_a_namespace_admin_alone(
    monkeypatch: pytest.MonkeyPatch, admin: bool, shown: tuple[str, float | None]
) -> None:
    """Fails when a reader who is not a namespace administrator is answered when a
    notification last asked for a sync, or the share its syncs wrote."""
    from server.knowledge.domain.sources import KnowledgeSource
    from tests.unit.test_worker_source_listing import NS, ORG, _Caller, _seen

    src = KnowledgeSource(
        org=ORG, namespace=NS, name="decks", kind="linear", source_id="33333333-3333-4333-8333-3"
    )
    state = {
        "status": "ok",
        "push_delivered_at": _HINT_AT,
        "hints": {"first_by_hint": 21, "first_by_poll": 29},
    }
    [seen] = _seen(monkeypatch, [src], _Caller(admin=admin), states={"decks": state})
    for answer in (seen.listed, seen.inspected):
        assert (answer.sync.last_hint_at, answer.sync.hint_share) == shown
