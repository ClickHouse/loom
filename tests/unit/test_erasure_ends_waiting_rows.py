"""A completing erasure ends the erasures of its stored scope left waiting for `loom
reconcile`.

Between its governance receipt and its own completed row the erasure reads the waiting
rows of its org and stored scope requested no later than it, and writes as completed
those it erased at least as much as: every person hash the waiting row pins is one its
own row pins, and the waiting row holds no label reach plan or the one its own row holds.
Under the Postgres authority a waiting row also keeps waiting while its Postgres ledger
row lists a shared copy for its ClickHouse steps, or while it is a user's and pins no
person hash; each one ended is completed in the Postgres ledger. Each one ended gets an
`erasure.completed` audit row that names the erasure that ended it. A speaker erasure
ends none, and a read or the write of the waiting rows that fails leaves the completing
erasure open.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import label_reach, saga
from server.erasure.domain.scopes import shown_scope
from tests.unit import speaker_world as sw

ORG = "org-a"
RUN = "00000000-0000-4000-8000-00000000000a"
FIRST = "00000000-0000-4000-8000-00000000000b"
SECOND = "00000000-0000-4000-8000-00000000000c"
REQUESTED = datetime(2026, 3, 4, 5, 6, 7)


def _pins(*hashes: str, **more: Any) -> str:
    """A ledger row `detail` that pins `hashes`, with the keys of `more`."""
    return json.dumps({"person_hashes": list(hashes), **more})


def _plan(plan: Any) -> str:
    return json.dumps({label_reach.PLAN_KEY: plan})


class World:
    """The stores a completing erasure writes, each call recorded in order. `waiting`
    answers `rows`, `shared` what each id's Postgres ledger row lists (heads, entries),
    and `end_waits` each id handed but those of `stopped`, whose rows no longer waited.
    The one call `fails` names, of `waiting`, `shared_erased` and `end_waits`, raises."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.rows: list[dict[str, Any]] = []
        self.shared: dict[str, tuple[list[Any], list[str]]] = {}
        self.stopped: set[str] = set()
        self.fails = ""

        def failing(call: str) -> None:
            if self.fails == call:
                raise RuntimeError(f"{call} failed")

        async def waiting(org: str, scope_type: str, scope_value: str, *, until: datetime) -> Any:
            failing("waiting")
            self.events.append(("waiting", org, scope_type, scope_value, until))
            return [dict(row) for row in self.rows]

        async def end_waits(sagas: Any, completed_at: datetime) -> list[str]:
            failing("end_waits")
            self.events.append(("end_waits", list(sagas), completed_at))
            return [erasure_id for _, erasure_id in sagas if erasure_id not in self.stopped]

        async def shared_erased(org: str, erasure_id: str) -> Any:
            failing("shared_erased")
            self.events.append(("shared_erased", org, erasure_id))
            return self.shared.get(erasure_id, ([], []))

        async def complete(org: str, erasure_id: str, at: datetime) -> None:
            self.events.append(("complete", org, erasure_id, at))

        async def record(change: Any) -> None:
            self.events.append(("receipt",))

        async def checkpoint(**kw: Any) -> None:
            self.events.append(("checkpoint", kw["status"], kw["completed_at"]))

        async def emit(**kw: Any) -> str:
            self.events.append(("audit", kw))
            return ""

        async def nothing(*a: Any, **kw: Any) -> None:
            return None

        monkeypatch.setattr(saga.pg, "enabled", lambda: postgres)
        monkeypatch.setattr(saga.erasure_ledger, "waiting", waiting)
        monkeypatch.setattr(saga.erasure_ledger, "end_waits", end_waits)
        monkeypatch.setattr(saga.erasure_pg_ledger, "shared_erased", shared_erased)
        monkeypatch.setattr(saga.erasure_pg_ledger, "complete", complete)
        monkeypatch.setattr(saga.governance_journal, "record", record)
        monkeypatch.setattr(saga, "checkpoint", checkpoint)
        monkeypatch.setattr(saga.audit, "emit", emit)
        # The completing erasure's own receipt (test_erasure_session_scope.py).
        monkeypatch.setattr(saga.audit, "emit_strict", nothing)
        monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
        monkeypatch.setattr(saga.speaker_saga, "after_saga", nothing)

    def waits(self, erasure_id: str, detail: str = "", requester: str = "ci") -> None:
        self.rows.append({"id": erasure_id, "requester": requester, "detail": detail})

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [event for event in self.events if event[0] == name]

    def ended(self) -> list[str]:
        """The ids handed to `end_waits`, in order."""
        return [erasure_id for event in self.named("end_waits") for _, erasure_id in event[1]]

    def audited(self) -> list[dict[str, Any]]:
        """The audit rows of the erasures ended, not the completing erasure's own."""
        return [kw for _, kw in self.named("audit") if kw["request_id"] != RUN]


def _run(scope_type: str = "user_id", scope_value: str = "u1", detail: str = "") -> saga._Run:
    return saga._Run(
        input=ErasureRequestInput(
            org=ORG, scope_type=scope_type, scope_value=scope_value, requester="ci"
        ),
        row={  # type: ignore[typeddict-item]
            "id": RUN,
            "org": ORG,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": "ci",
            "actor": "human:ci",
            "attempts": 1,
            "requested_at": REQUESTED,
            "detail": detail,
        },
        erasure_id=RUN,
        run_id=RUN,
        requested_at=REQUESTED,
        completed=set(),
        scope_value=scope_value,
    )


async def test_a_completing_erasure_ends_a_waiting_one_before_its_own_completed_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call sits after the completed checkpoint, where no later run does
    it again, or before the receipt, or is missing; and when it reads another scope or
    another time than the row's, or hands on the run's own id."""
    world = World(monkeypatch)
    world.waits(RUN)  # the run's own row is never one it ends
    world.waits(FIRST)
    out = await saga._record_completed(_run())
    assert out.status == "completed" and out.completed_at is not None
    assert world.events[:4] == [
        ("receipt",),
        ("waiting", ORG, "user_id", "u1", REQUESTED),
        ("end_waits", [(ORG, FIRST)], out.completed_at),
        ("audit", world.audited()[0]),
    ]
    assert world.events[4] == ("checkpoint", "completed", out.completed_at)
    assert world.named("complete") == []  # no Postgres authority


async def test_a_completing_erasure_with_no_waiting_row_writes_nothing_for_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch)
    out = await saga._record_completed(_run())
    assert out.status == "completed"
    assert world.named("waiting") and world.ended() == [] and world.audited() == []
    assert world.named("checkpoint") == [("checkpoint", "completed", out.completed_at)]


@pytest.mark.parametrize(
    ("mine", "theirs", "ends"),
    [
        (_pins("h1", "h2"), _pins("h2"), True),
        (_pins("h1", "h2"), _pins("h2", "h1"), True),
        (_pins("h1"), _pins(), True),
        (_pins("h1"), "", True),
        (_pins("h1"), _pins("h2"), False),
        (_pins("h1"), _pins("h1", "h2"), False),
        ("", _pins("h2"), False),
        # Unreadable, so nothing shows what it pins.
        (_pins("h1"), "not json", False),
        (_pins("h1"), "[1]", False),
        (_pins("h1"), json.dumps({"person_hashes": "h1"}), False),
    ],
)
async def test_a_waiting_erasure_that_pins_another_hash_keeps_waiting(
    monkeypatch: pytest.MonkeyPatch, mine: str, theirs: str, ends: bool
) -> None:
    """A waiting row is ended only when every person hash it pins is one the completing
    row pins; one whose `detail` cannot be read keeps waiting. The row beside it, which
    pins none, is ended either way."""
    world = World(monkeypatch)
    world.waits(FIRST, theirs)
    world.waits(SECOND)
    await saga._record_completed(_run(detail=mine))
    assert world.ended() == ([FIRST, SECOND] if ends else [SECOND])
    assert [kw["request_id"] for kw in world.audited()] == world.ended()


@pytest.mark.parametrize(
    ("mine", "theirs", "ends"),
    [
        (_plan({"b": [1, 2]}), _plan({"b": [1, 2]}), True),
        # Equal as decoded JSON, however each writer spaced it.
        (_plan({"b": [1, 2]}), '{"label_reach":{"b":[1,2]}}', True),
        (_plan("org"), _plan("org"), True),
        (_plan({"b": [1, 2]}), "", True),
        (_plan({"b": [1, 2]}), json.dumps({"reached": ["b"]}), True),
        (_plan({"b": [1, 2]}), _plan({"b": [1]}), False),
        (_plan({"b": [1, 2]}), _plan("org"), False),
        ("", _plan({"b": [1]}), False),
        (_plan({"b": [1, 2]}), "{", False),
    ],
)
async def test_a_waiting_erasure_with_another_label_reach_plan_keeps_waiting(
    monkeypatch: pytest.MonkeyPatch, mine: str, theirs: str, ends: bool
) -> None:
    """A waiting namespace row is ended only when it holds no label reach plan or the
    plan the completing row holds."""
    world = World(monkeypatch)
    world.waits(FIRST, theirs)
    world.waits(SECOND)
    await saga._record_completed(_run("namespace", "a", detail=mine))
    assert world.ended() == ([FIRST, SECOND] if ends else [SECOND])


async def test_a_speaker_erasure_ends_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A speaker erasure reads no waiting row: its saga owes its removal requests."""
    world = World(monkeypatch)
    world.waits(FIRST)
    scope = sw.stored(sw.request(emails=["ci@git.example"], namespaces=["a"]), org=ORG)
    await saga._end_waits(_run("speaker", scope), REQUESTED)
    assert world.events == []
    await saga._end_waits(_run("session", '{"namespace": "a", "session_id": "s1"}'), REQUESTED)
    assert world.ended() == [FIRST]


@pytest.mark.parametrize("call", ["waiting", "shared_erased", "end_waits"])
async def test_a_wait_that_cannot_be_ended_leaves_the_completing_erasure_open(
    monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """A read of the waiting rows or of a waiting row's Postgres list, or the write of the
    waiting rows, that fails raises before the completed checkpoint, so the erasure's
    next run ends them; nothing is completed in Postgres or audited for them. Fails on a
    handler that answers no row for a failed read, or that goes on past a failed write."""
    world = World(monkeypatch, postgres=True)
    world.waits(FIRST, _pins())
    world.fails = call
    with pytest.raises(RuntimeError, match=f"{call} failed"):
        await saga._record_completed(_run())
    assert world.named("receipt")
    assert bool(world.named("waiting")) == (call != "waiting")
    assert not world.named("end_waits")
    assert not world.named("checkpoint") and not world.named("complete")
    assert world.named("audit") == []


@pytest.mark.parametrize("postgres", [True, False])
async def test_under_postgres_the_ended_erasure_is_completed_in_its_ledger(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Under the Postgres authority the policy read lists the Postgres ledger's open
    rows, so each erasure ended is completed there, at the completing erasure's time and
    before its own completed row; with no Postgres authority no ledger row is written."""
    world = World(monkeypatch, postgres=postgres)
    world.waits(FIRST, _pins())
    out = await saga._record_completed(_run(detail=_pins("h1")))
    assert world.ended() == [FIRST]
    if not postgres:
        assert world.named("complete") == [] and world.named("shared_erased") == []
        return
    ended = ("complete", ORG, FIRST, out.completed_at)
    assert world.named("complete") == [ended, ("complete", ORG, RUN, out.completed_at)]
    order = [event[0] for event in world.events]
    assert order.index("end_waits") < world.events.index(ended) < order.index("checkpoint")


async def test_an_erasure_whose_row_stopped_waiting_before_the_write_is_left_as_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`end_waits` answers the ids whose rows read completed at the time handed, and a row
    that stopped waiting any other way is not among them: only an id it answers is
    completed in the Postgres ledger and gets an audit row."""
    world = World(monkeypatch, postgres=True)
    world.waits(FIRST, _pins())
    world.waits(SECOND, _pins())
    world.stopped = {FIRST}
    out = await saga._record_completed(_run())
    assert world.ended() == [FIRST, SECOND]
    assert world.named("complete") == [
        ("complete", ORG, SECOND, out.completed_at),
        ("complete", ORG, RUN, out.completed_at),
    ]
    assert [kw["request_id"] for kw in world.audited()] == [SECOND]


@pytest.mark.parametrize("listed", [([("a", "k", 3)], []), ([], ["a/k"])])
async def test_under_postgres_a_waiting_erasure_whose_ledger_row_lists_a_shared_head_keeps_waiting(
    monkeypatch: pytest.MonkeyPatch, listed: tuple[list[Any], list[str]]
) -> None:
    """The ClickHouse steps of the waiting erasure delete by the shared heads and summary
    entries its Postgres ledger row lists, which no later erasure reads: such a row keeps
    waiting, and its list is not emptied. Fails when the read is dropped or its answer
    ignored; with no Postgres authority no list exists and none is read."""
    world = World(monkeypatch, postgres=True)
    world.waits(FIRST, _pins())
    world.waits(SECOND, _pins())
    world.shared[FIRST] = listed
    out = await saga._record_completed(_run())
    assert world.named("shared_erased") == [
        ("shared_erased", ORG, FIRST),
        ("shared_erased", ORG, SECOND),
    ]
    assert world.ended() == [SECOND]
    assert ("complete", ORG, FIRST, out.completed_at) not in world.events
    assert ("complete", ORG, SECOND, out.completed_at) in world.events

    without = World(monkeypatch, postgres=False)
    without.waits(FIRST, _pins())
    without.shared[FIRST] = listed
    await saga._record_completed(_run())
    assert without.named("shared_erased") == [] and without.ended() == [FIRST]


@pytest.mark.parametrize("postgres", [True, False])
async def test_under_postgres_a_waiting_user_erasure_that_pins_no_hash_keeps_waiting(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Under the Postgres authority the Postgres ledger row of a user erasure may hold a
    pin its ClickHouse row lacks, so a waiting user row that pins none keeps waiting
    there; a waiting namespace row pins none under either authority and is ended."""
    world = World(monkeypatch, postgres=postgres)
    world.waits(FIRST)
    world.waits(SECOND, _pins())
    await saga._record_completed(_run(detail=_pins("h1")))
    assert world.ended() == ([SECOND] if postgres else [FIRST, SECOND])

    namespace = World(monkeypatch, postgres=postgres)
    namespace.waits(FIRST)
    await saga._record_completed(_run("namespace", "a"))
    assert namespace.ended() == [FIRST]


async def test_an_ended_erasure_gets_an_audit_row_that_names_the_erasure_that_ended_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One `erasure.completed` row for each erasure ended, under its own id and
    requester, with the scope as an erasure's audit rows show it and the actor of the
    completing run; none for a row that keeps waiting."""
    world = World(monkeypatch)
    mirror = "acl-" + "0" * 24  # a reserved name, which no audit row shows
    scope = json.dumps({"namespaces": ["a", mirror], "external": False})
    world.waits(FIRST, requester="first-requester")
    world.waits(SECOND, _plan({"b": [1]}))
    await saga._record_completed(_run("namespace_list", scope))
    assert world.audited() == [
        {
            "event_type": "erasure.completed",
            "org": ORG,
            "namespace": "-",
            "actor": "human:ci",
            "subject": {
                "erasure_id": FIRST,
                "scope_type": "namespace_list",
                "scope_value": shown_scope("namespace_list", scope),
                "requester": "first-requester",
                "ended_by": RUN,
            },
            "request_id": FIRST,
        }
    ]
    assert mirror not in world.audited()[0]["subject"]["scope_value"]
