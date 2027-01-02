"""What a narrowing does with each kept decision it splits
(`server.memory.app.decision_narrowing`), its store calls replaced: the mirror's copies
come first; then the part that holds every version moves with the id when nothing stays,
or the decision is purged whole, or the collection's side is settled and each copy joined
to what stays; and the purge and the settle read the decision again under its review lease
first."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import control_state, pg
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.hashing import sha256_value
from server.knowledge.app import assigned_sources, source_narrowing
from server.knowledge.domain.addresses import decision_address
from server.memory.app import (
    decision_moves,
    decision_rederive,
    decision_review,
    decision_scope_keys,
)
from server.memory.app import decision_narrowing as dn
from server.memory.app.decision_moves import Found
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import (
    after_key,
    disambiguated,
    item_scope,
    under_origin,
)
from server.memory.domain.decision_split import Part, SplitPlan, VersionSplit
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.lineage import EXTRACTOR_WRITER, LineageEdge, Quote, extractor_key
from server.memory.domain.redaction_lineage import RecordStamp, Version, statement_hashes
from server.memory.store import pg_memory
from server.memory.store.decision_moves import CitedVersion, KeyHistory
from server.memory.store.records import KindRecord
from server.observability import degradations
from server.settings import settings
from tests.unit.test_decision_moves import _Control

pytestmark = pytest.mark.asyncio

COLLECTION = "team"
MIRROR = "team-items"
KEY = "decision:storage_retries"
WIDE = (COLLECTION, "wiki/w")
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
SOURCE_ID = "src-1"


@pytest.fixture(autouse=True)
def link_holders(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """No decision's link names a mirror key unless a case puts its holders in the map."""
    from server.knowledge.app import item_links_read

    holders: dict[str, Any] = {}

    async def lineage_holders(_org: str, address: str) -> list[tuple[str, str]]:
        found = holders.get(address, [])
        if isinstance(found, Exception):
            raise found
        return list(found)

    monkeypatch.setattr(item_links_read, "lineage_holders", lineage_holders)
    return holders


@pytest.fixture(autouse=True)
def control(monkeypatch: pytest.MonkeyPatch) -> _Control:
    """The control state a move keeps its stamps in (`decision_moves._keep_stamps`)."""
    held = _Control()
    monkeypatch.setattr(control_state, "control_state", lambda ch=None: held)
    return held


@pytest.fixture(autouse=True)
def moved_to(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """No key of the mirror holds the decision's ids beyond those a run derives unless a
    case puts it in the set (`store.keys_of_ids`)."""
    keys: set[str] = set()

    async def keys_of_ids(*_a: Any, **_k: Any) -> set[str]:
        return set(keys)

    monkeypatch.setattr(dn.store, "keys_of_ids", keys_of_ids)
    return keys


async def _move_keeper(change: Any, read: Any, keeper: str, seen: Any) -> str:
    """`_move_keeper` with the decision's ids read as `_narrow_one` reads them once."""
    return await dn._move_keeper(change, read, keeper, seen, await dn._own(change, read))


async def _keeper_key(change: Any, read: Any, keeper: str) -> Any:
    return await dn._keeper_key(change, read, keeper, await dn._own(change, read))


async def _moves_left(change: Any, read: Any, keeper: str | None) -> str:
    return await dn._moves_left(change, read, keeper, await dn._own(change, read))


async def _rows_at(change: Any, read: Any, keys: list[str]) -> Any:
    return await dn._rows_at(change, read, keys, await dn._own(change, read))


def _split(rid: str, action: Any, *origins: str, wide: tuple[Any, ...] = ()) -> VersionSplit:
    return VersionSplit(rid, action, tuple(origins), wide)


def _part(origin: str, *rids: str, edges: tuple[Any, ...] = ()) -> Part:
    return Part(origin, tuple(rids), edges)


def _version(rid: str, hours: float) -> Any:
    at = T0 + timedelta(hours=hours)
    return SimpleNamespace(version_id=rid, said_at=at, ingested_at=at, proposal=False)


def _read(
    plan: SplitPlan, versions: list[Any] | None = None, edges: list[Any] | None = None
) -> Any:
    head = SimpleNamespace(memory_id="m-1", version=3, sensitivity="", tags=())
    return dn._Read(KEY, head, versions or [], edges or [], frozenset(), plan)  # type: ignore[arg-type]


def _queued(**sources: Any) -> decision_rederive.Queueing:
    return decision_rederive.Queueing("c", T0, sources, {}, on_fail="move")


def _held(*rids: str, active: str) -> list[Any]:
    """Versions `rids`, `active` the active one."""
    return [
        SimpleNamespace(
            version_id=r, proposal=False, status="active" if r == active else "superseded"
        )
        for r in rids
    ]


CHANGE = dn._Change("acme", COLLECTION, MIRROR, "drive", SOURCE_ID, "narrowed:s:2")
# The edit check itself, which the `calls` fixture replaces.
_EDITS = dn._edits


@dataclass
class _Calls:
    steps: list[str] = field(default_factory=list)
    refuse: str = ""
    behind: bool = False
    settle: str = ""
    staying: frozenset[str] = frozenset()
    purge: str = ""
    seen: tuple[int, int] = (3, 1)
    queueing: decision_rederive.Queueing | None = None
    head_edit: bool = False
    replaced: bool = False
    edit_reads: int = 0


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    out = _Calls()

    async def records(*_a: Any) -> dict[str, Any]:
        return {}

    async def fork(
        _change: Any, _read: Any, part: Part, _held: Any, _target: Any = None, **_k: Any
    ) -> tuple[str, str]:
        out.steps.append(f"fork {part.origin}")
        return (out.refuse, "") if out.refuse else ("", f"{KEY}~{part.origin}")

    async def move_keeper(_change: Any, _read: Any, keeper: str, *_a: Any) -> str:
        out.steps.append(f"move {keeper}")
        return ""

    async def settle(_change: Any, _read: Any, seen: Any) -> tuple[str, frozenset[str]]:
        out.steps.append(f"settle {seen}")
        return out.settle, out.staying

    async def purge_whole(_change: Any, _read: Any, seen: Any) -> str:
        out.steps.append(f"purge {seen}")
        return out.purge

    async def join(_change: Any, _read: Any, part: Part, fork_key: str, staying: Any) -> None:
        out.steps.append(f"join {part.origin} {fork_key} {sorted(staying)}")

    async def mutations_behind() -> bool:
        return out.behind

    async def reviewed_state(*_a: Any) -> tuple[int, int]:
        return out.seen

    async def for_change(*_a: Any, **_k: Any) -> Any:
        return out.queueing

    async def edits(*_a: Any) -> tuple[bool, bool]:
        out.edit_reads += 1
        return out.head_edit, out.head_edit or out.replaced

    async def no_moves_left(*_a: Any) -> str:
        return ""

    async def own(_change: Any, read: Any) -> dn._Own:
        return dn._Own({str(read.head.memory_id)}, set())

    monkeypatch.setattr(dn, "_records", records)
    monkeypatch.setattr(dn, "_edits", edits)
    monkeypatch.setattr(dn, "_moves_left", no_moves_left)
    monkeypatch.setattr(dn, "_own", own)
    monkeypatch.setattr(dn, "_fork", fork)
    monkeypatch.setattr(dn, "_move_keeper", move_keeper)
    monkeypatch.setattr(dn, "_settle", settle)
    monkeypatch.setattr(dn, "_purge_whole", purge_whole)
    monkeypatch.setattr(dn, "_join", join)
    monkeypatch.setattr(dn.decision_purge, "mutations_behind", mutations_behind)
    monkeypatch.setattr(dn.decision_review, "reviewed_state", reviewed_state)
    monkeypatch.setattr(dn.decision_rederive, "for_change", for_change)
    return out


async def test_the_other_parts_are_copied_before_the_keeper_moves(calls: _Calls) -> None:
    plan = SplitPlan(
        (_split("r1", "move", "a", "b"),), (_part("a", "r1"), _part("b", "r1")), keeper="a"
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("moved", "")
    assert calls.steps == ["fork b", "move a"]


async def test_a_decision_no_part_holds_whole_is_copied_then_purged_as_it_was_seen(
    calls: _Calls,
) -> None:
    plan = SplitPlan(
        (_split("r1", "move", "a"), _split("r2", "move", "b")),
        (_part("a", "r1"), _part("b", "r2")),
        keeper=None,
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("moved", "")
    assert calls.steps == ["fork a", "fork b", "purge (3, 1)"]


@pytest.mark.parametrize("why", ["changed", "busy", "purging"])
async def test_a_whole_purge_that_stops_leaves_the_decision(calls: _Calls, why: str) -> None:
    calls.purge = why
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper=None)
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("none", why)


async def test_what_stays_is_settled_after_the_copies_and_each_copy_joined(
    calls: _Calls,
) -> None:
    calls.staying = frozenset({"r1"})
    plan = SplitPlan(
        (_split("r1", "stay"), _split("r2", "move", "a")), (_part("a", "r2"),), keeper=None
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("split", "")
    assert calls.steps == ["fork a", "settle (3, 1)", f"join a {KEY}~a ['r1']"]


@pytest.mark.parametrize("why", ["changed", "busy"])
async def test_a_settle_that_stops_leaves_the_copies_unjoined(calls: _Calls, why: str) -> None:
    calls.settle = why
    plan = SplitPlan(
        (_split("r1", "stay"), _split("r2", "move", "a")), (_part("a", "r2"),), keeper=None
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("none", why)
    assert calls.steps == ["fork a", "settle (3, 1)"]


async def test_a_refused_copy_leaves_the_collections_decision_as_it_is(calls: _Calls) -> None:
    calls.refuse = "refused"
    plan = SplitPlan(
        (_split("r1", "move", "a", "b"),), (_part("a", "r1"), _part("b", "r1")), keeper="a"
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("none", "refused")
    assert calls.steps == ["fork b"]


async def test_a_split_that_keeps_a_version_waits_while_mutations_are_behind(
    calls: _Calls,
) -> None:
    calls.behind = True
    plan = SplitPlan(
        (_split("r1", "stay"), _split("r2", "move", "a")), (_part("a", "r2"),), keeper=None
    )
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("none", "busy")
    assert calls.steps == []


async def test_a_decision_whose_head_moved_since_its_read_is_left_uncopied(
    calls: _Calls,
) -> None:
    calls.seen = (4, 1)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper="a")
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("none", "changed")
    assert calls.steps == []


async def test_a_version_no_source_may_state_again_leaves_and_the_part_holding_it_moves(
    calls: _Calls,
) -> None:
    """The decision's one version is to be stated again from another source that told
    nobody a model reads it: it cannot be, so nothing stays and the part that holds it
    moves with the id, never purged or joined to a purged decision."""
    calls.queueing = decision_rederive.Queueing("c", T0, {}, {"r1": "notice"}, on_fail="move")
    plan = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("moved", "")
    assert calls.steps == ["move a"]


async def test_a_version_queued_to_be_stated_again_stays(calls: _Calls) -> None:
    calls.queueing, calls.staying = _queued(r1=(WIDE,)), frozenset({"r1"})
    plan = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    assert await dn._narrow_one(CHANGE, _read(plan)) == ("split", "")
    assert calls.steps == ["fork a", "settle (3, 1)", f"join a {KEY}~a ['r1']"]


async def test_a_version_stated_again_already_does_not_leave() -> None:
    plan = SplitPlan(
        (
            _split("r1", "rederive", "a", wide=(WIDE,)),
            _split("r2", "rederive", "a", wide=(WIDE,)),
            _split("r3", "move", "a"),
        ),
        (_part("a", "r1", "r2", "r3"),),
        "a",
    )
    q = decision_rederive.Queueing("c", T0, {}, {"r2": "cap"}, frozenset({"r1"}))
    assert dn._leaving(plan, q) == {"r2", "r3"}
    assert dn._leaving(plan, None) == {"r1", "r2", "r3"}


SETTLED = SplitPlan(
    (_split("r1", "stay"), _split("r2", "move", "a")), (_part("a", "r2"),), keeper=None
)


@pytest.mark.parametrize(
    ("plan", "active", "queued"),
    [
        (
            SplitPlan(
                (_split("r1", "move", "a"), _split("r2", "move", "b")),
                (_part("a", "r1"), _part("b", "r2")),
                keeper=None,
            ),
            "r2",
            False,
        ),
        (SETTLED, "r2", False),
        (
            SplitPlan(
                (_split("r1", "stay"), _split("r2", "rederive", "a", wide=(WIDE,))),
                (_part("a", "r2"),),
                keeper=None,
            ),
            "r2",
            True,
        ),
    ],
    ids=["purged whole", "its active version leaving", "its active version stripped"],
)
async def test_a_split_that_would_lose_a_writers_own_edit_leaves_the_decision(
    calls: _Calls, plan: SplitPlan, active: str, queued: bool
) -> None:
    """The head states an edit no record holds, which no copy carries: purged whole, or
    settled with its active version leaving or stripped to be stated again, so that the
    row moves off it, the edit would be gone from both stores. The decision is left
    `edited`, nothing copied."""
    calls.queueing = _queued(r2=(WIDE,)) if queued else None
    calls.head_edit = True
    assert await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active=active))) == (
        "none",
        "edited",
    )
    assert calls.steps == []


@pytest.mark.parametrize(
    "left", ["", "busy", "refused"], ids=["removed", "not confirmed", "a write there since"]
)
async def test_a_decision_holding_an_edit_is_left_edited_whatever_a_moves_removal_answers(
    calls: _Calls, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """A split that would lose a writer's own edit leaves the decision `edited`, for a
    person to act on. Fails when what an earlier run's move of it left in the mirror is
    not removed first (`_moves_left`): those rows would stay there under the decision's
    memory id until that person acts. Whether their removal is confirmed or not, or a
    write made there since keeps them, the edit is read and the decision left `edited`:
    what the mirror holds never takes the place of that reason. With no edit, the
    decision is left `busy` or `refused` while those rows stay, nothing copied."""
    asked: list[str | None] = []

    async def moves_left(_change: Any, _read: Any, keeper: str | None, *_a: Any) -> str:
        asked.append(keeper)
        return left

    monkeypatch.setattr(dn, "_moves_left", moves_left)
    calls.head_edit = True
    plan = SplitPlan(
        (_split("r1", "move", "a"), _split("r2", "move", "b")),
        (_part("a", "r1"), _part("b", "r2")),
        keeper=None,
    )
    got = await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active="r2")))
    assert (got, asked) == (("none", "edited"), [None])
    assert (calls.steps, calls.edit_reads) == ([], 1)
    calls.head_edit = False
    got = await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active="r2")))
    assert got == (("none", left) if left else ("moved", ""))
    assert calls.steps == ([] if left else ["fork a", "fork b", "purge (3, 1)"])


@pytest.mark.parametrize(
    "left", ["", "busy", "refused"], ids=["removed", "not confirmed", "a write there since"]
)
async def test_an_edit_not_read_yet_leaves_the_decision_busy_whatever_a_moves_removal_answers(
    calls: _Calls, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """The Postgres authority's journal holds a memory version of the decision that
    ClickHouse lacks, so whether its split would lose a writer's own edit cannot be read
    yet (`_edits` raises OverloadedError). Fails when the decision is left `refused`
    because a write made since keeps what an earlier move of it left in the mirror,
    where a run without that row leaves it `busy`: `refused` waits for a person, so the
    retirement of the copies would not wait for the edit to be read. The decision is left
    `busy` whatever `_moves_left` answers, after it ran, nothing copied."""
    asked: list[str | None] = []

    async def moves_left(_change: Any, _read: Any, keeper: str | None, *_a: Any) -> str:
        asked.append(keeper)
        return left

    async def journal_ahead(*_a: Any) -> tuple[bool, bool]:
        raise OverloadedError("a version of the decision is not in ClickHouse yet")

    monkeypatch.setattr(dn, "_moves_left", moves_left)
    monkeypatch.setattr(dn, "_edits", journal_ahead)
    plan = SplitPlan(
        (_split("r1", "move", "a"), _split("r2", "move", "b")),
        (_part("a", "r1"), _part("b", "r2")),
        keeper=None,
    )
    got = await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active="r2")))
    assert (got, asked, calls.steps) == (("none", "busy"), [None], [])


@pytest.mark.parametrize(
    ("plan", "active", "steps"),
    [
        (
            SplitPlan((_split("r1", "move", "a", "b"),), (_part("a", "r1"), _part("b", "r1")), "a"),
            "r1",
            ["fork b", "move a"],
        ),
        (SETTLED, "r1", ["fork a", "settle (3, 1)", f"join a {KEY}~a ['r1']"]),
    ],
    ids=["moved whole", "its active version staying"],
)
async def test_a_writers_own_edit_is_split_when_it_moves_whole_or_its_row_stays(
    calls: _Calls, plan: SplitPlan, active: str, steps: list[str]
) -> None:
    """A move under the decision's id takes its memory versions, the edit among them, and
    a settle that keeps the active version leaves the row as it is: either split goes on,
    and neither reads the edits."""
    calls.staying, calls.head_edit = frozenset({"r1"}), True
    assert (await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active=active))))[1] == ""
    assert calls.steps == steps
    assert calls.edit_reads == 0


@pytest.mark.parametrize(
    ("plan", "outcome", "steps"),
    [
        (
            SplitPlan(
                (_split("r1", "move", "a"), _split("r2", "move", "b")),
                (_part("a", "r1"), _part("b", "r2")),
                keeper=None,
            ),
            ("none", "edited"),
            [],
        ),
        (SETTLED, ("split", ""), ["fork a", "settle (3, 1)", f"join a {KEY}~a ['r1']"]),
    ],
    ids=["purged whole", "settled"],
)
async def test_a_whole_purge_that_would_lose_an_edit_a_later_version_replaced_leaves_it(
    calls: _Calls, plan: SplitPlan, outcome: tuple[str, str], steps: list[str]
) -> None:
    """An earlier memory version holds a writer's own edit that a recorded version
    replaced: a whole purge would delete it and no copy holds it, so the decision is left
    `edited` with nothing copied. A settle purges only the memory versions of the
    versions that leave, so it goes on."""
    calls.replaced, calls.staying = True, frozenset({"r1"})
    assert await dn._narrow_one(CHANGE, _read(plan, _held("r1", "r2", active="r1"))) == outcome
    assert calls.steps == steps


def _stamp(rid: str, first: int, outcome: str) -> RecordStamp:
    body = {"category": "storage", "scenario": "retries", "outcome": outcome}
    return RecordStamp(rid, first, json.dumps(body), SCHEMA_NAME)


def _said(stamp: RecordStamp) -> str:
    """The content hash of the row the extractor writes for the record `stamp`."""
    return sha256_value(memory_value(json.loads(stamp.record_json)))


# The decision's active version, and a later one the extractor retired, whose record stays
# tombstoned and whose memory version keeps its text.
ACTIVE = _stamp("r1", 10, "We retry three times.")
RETIRED = _stamp("r2", 20, "We retry five times.")
EDIT = sha256_value("Writes retry five times, a person wrote.")


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The key's memory versions (`history`), those a redaction replaced (`redacted`) and
    its records in any state with their current fields (`stamps`), as `_edits` reads them."""
    held: dict[str, Any] = {"history": [], "redacted": set(), "stamps": [ACTIVE, RETIRED]}

    async def key_history(org: str, namespace: str, key: str) -> KeyHistory:
        assert (org, namespace, key) == ("acme", COLLECTION, KEY)
        return KeyHistory(list(held["history"]), frozenset(held["redacted"]), frozenset({"m-1"}))

    async def kind_records(
        key: tuple[str, ...], schemas: list[str], *, current: bool = False
    ) -> list[RecordStamp]:
        assert key == ("acme", COLLECTION, *EXTRACTOR_WRITER, KEY)
        assert schemas == [SCHEMA_NAME] and current
        return list(held["stamps"])

    monkeypatch.setattr(dn.store, "key_history", key_history)
    monkeypatch.setattr(dn, "kind_records", kind_records)
    return held


async def test_a_head_no_record_states_holds_a_writers_own_edit(
    stored: dict[str, Any],
) -> None:
    """Fails when a head stating a record's text, a version the extractor retired
    included, reads as an edit, or one stating text no record states, or whose hash
    cannot be read, reads as none."""

    async def edited(sha: str | None) -> bool:
        head = SimpleNamespace(memory_id="m-1", content_sha256=sha, value=None)
        return (await dn._edits(CHANGE, dataclasses.replace(_read(SETTLED), head=head)))[0]

    assert not await edited(_said(ACTIVE))
    assert not await edited(_said(RETIRED))
    assert await edited(EDIT)
    assert await edited(None)


async def test_a_memory_version_no_record_holds_is_a_writers_own_edit(
    stored: dict[str, Any],
) -> None:
    """The extractor retired the later version, moving the row back to the first, which a
    person then pinned. Fails when the retired version's memory version, read with its
    tombstoned record, or a pin's copy reads as an edit, or when a person's text no record
    states reads as none, unless a redaction replaced it."""
    head = SimpleNamespace(memory_id="m-1", content_sha256=_said(ACTIVE), value=None)
    read = dataclasses.replace(_read(SETTLED), head=head)
    stored["history"] = [
        Version(10, _said(ACTIVE)),
        Version(20, _said(RETIRED)),
        Version(30, _said(ACTIVE)),
        Version(40, _said(ACTIVE)),
    ]
    assert await dn._edits(CHANGE, read) == (False, False)
    stored["stamps"] = [ACTIVE]
    assert await dn._edits(CHANGE, read) == (False, True)
    stored["stamps"] = [ACTIVE, RETIRED]
    stored["history"].append(Version(25, EDIT))
    assert await dn._edits(CHANGE, read) == (False, True)
    stored["redacted"] = {25}
    assert await dn._edits(CHANGE, read) == (False, False)


async def test_a_memory_version_the_journal_holds_alone_leaves_the_decision_busy(
    stored: dict[str, Any], calls: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a memory version not yet delivered to ClickHouse, which
    the versions are read from, may hold a writer's own edit. Fails when it goes unjudged,
    so a whole purge deletes it, rather than leaving the decision `busy` for a later run,
    or when a journal ClickHouse has caught up with holds the decision."""
    journal: list[Version] = [Version(10, _said(ACTIVE)), Version(30, EDIT)]
    asked: list[tuple[Any, list[str]]] = []

    async def key_versions(key: Any, memory_ids: list[str]) -> list[Version]:
        asked.append((key, memory_ids))
        return list(journal)

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", key_versions)
    monkeypatch.setattr(dn, "_edits", _EDITS)
    head = SimpleNamespace(memory_id="m-2", version=3, content_sha256=_said(ACTIVE), value=None)
    plan = SplitPlan(
        (_split("r1", "move", "a"), _split("r2", "move", "b")),
        (_part("a", "r1"), _part("b", "r2")),
        keeper=None,
    )
    read = dataclasses.replace(_read(plan, _held("r1", "r2", active="r1")), head=head)
    stored["history"] = [Version(10, _said(ACTIVE))]
    assert await dn._narrow_one(CHANGE, read) == ("none", "busy")
    assert calls.steps == []
    assert asked == [(("acme", *extractor_key(COLLECTION, KEY)), ["m-1", "m-2"])]
    journal.pop()
    assert await dn._edits(CHANGE, read) == (False, False)


@contextlib.asynccontextmanager
async def _lease(*_a: Any, **_k: Any) -> AsyncIterator[None]:
    yield


@pytest.fixture
def leased(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The review lease held, the decision read again (`fresh`), its state (`seen`), the
    queueing under the lease, and what the purge and the settle wrote (`wrote`)."""
    held: dict[str, Any] = {"seen": (3, 1), "queueing": None, "wrote": [], "fresh": None}

    async def reviewed_state(*_a: Any) -> tuple[int, int]:
        return held["seen"]

    async def read(*_a: Any) -> dict[str, Any]:
        return {KEY: held["fresh"]}

    async def edges_of(_org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {k: [] for k in keys}

    async def for_change(*_a: Any, **_k: Any) -> Any:
        return held["queueing"]

    async def purge_moved(_org: str, _ns: str, heads: dict[str, Any]) -> set[str]:
        held["wrote"].append(f"purge {sorted(heads)}")
        return set(heads)

    async def unexpected(*_a: Any, **_k: Any) -> None:
        held["wrote"].append("settled")

    monkeypatch.setattr(dn.decision_review, "review_lease", _lease)
    monkeypatch.setattr(dn.decision_review, "reviewed_state", reviewed_state)
    monkeypatch.setattr(dn, "_read", read)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(dn.decision_rederive, "for_change", for_change)
    monkeypatch.setattr(dn.decision_moves, "purge_moved", purge_moved)
    monkeypatch.setattr(dn.decision_purge, "settle_versions", unexpected)
    return held


MOVING = SplitPlan(
    (_split("r1", "move", "a"), _split("r2", "move", "b")),
    (_part("a", "r1"), _part("b", "r2")),
    keeper=None,
)


async def test_a_whole_purge_reads_the_decision_again_under_its_lease(
    leased: dict[str, Any],
) -> None:
    read = _read(MOVING)
    leased["fresh"] = read
    assert await dn._purge_whole(CHANGE, read, (3, 1)) == ""
    assert leased["wrote"] == [f"purge {[KEY]}"]


def _fresh_change() -> dn._Change:
    """A change of its own, whose count of documents left unasked starts empty."""
    return dn._Change("acme", COLLECTION, MIRROR, "drive", SOURCE_ID, "narrowed:s:2")


@pytest.mark.parametrize(
    ("confirmed", "reached"),
    [(True, True), (True, False), (False, True)],
    ids=["confirmed", "ask not sent", "unconfirmed"],
)
async def test_a_whole_purge_asks_the_other_sources_documents_to_mine_again_once_confirmed(
    leased: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    confirmed: bool,
    reached: bool,
) -> None:
    """The purge takes another source's edge with the decision: that document, never one
    of the source's, is asked to be mined again once the purge is confirmed, and not
    beside a purge still running, which counts it on the run instead, since no later run
    holds its edge to ask it; so does an ask that did not reach it. No log line names it,
    the run being private work."""
    asked: list[Any] = []

    async def purge_moved(_org: str, _ns: str, heads: dict[str, Any]) -> set[str]:
        return set(heads) if confirmed else set()

    async def mine_again(_org: str, namespace: str, key: str, edges: list[Any]) -> frozenset[Any]:
        asked.append((namespace, key, list(edges)))
        return frozenset() if reached else frozenset(e.address for e in edges)

    monkeypatch.setattr(dn.decision_moves, "purge_moved", purge_moved)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    own = SimpleNamespace(address=(COLLECTION, "drive/a"), state="live")
    wide = SimpleNamespace(address=WIDE, state="live")
    head = SimpleNamespace(memory_id="m-1", version=3, tags=())
    read = dn._Read(KEY, head, [], [own, wide], frozenset({own.address}), MOVING)  # type: ignore[arg-type]
    leased["fresh"] = read
    change = _fresh_change()
    with caplog.at_level(logging.DEBUG, logger=dn.__name__):
        assert await dn._purge_whole(change, read, (3, 1)) == ("" if confirmed else "purging")
    assert asked == ([(COLLECTION, KEY, [wide])] if confirmed else [])
    assert change.unasked == (set() if confirmed and reached else {WIDE})
    assert "wiki/w" not in caplog.text


async def test_a_whole_purge_asks_before_the_rows_of_the_change_end(
    leased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge is confirmed, then ending the rows the change queued for the decision
    raises: the other source's document was asked already, since the purge took its edge
    and no later run finds it."""
    asked: list[Any] = []

    async def mine_again(_org: str, namespace: str, key: str, edges: list[Any]) -> frozenset[Any]:
        asked.append((namespace, key, list(edges)))
        return frozenset()

    async def purged_whole(*_a: Any, head: Any) -> None:
        assert head is read.head  # the receipt takes its label from the head read
        raise OverloadedError("a mutation is short of memory", retry_after_s=1)

    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    monkeypatch.setattr(dn.decision_rederive, "purged_whole", purged_whole)
    own = SimpleNamespace(address=(COLLECTION, "drive/a"), state="live")
    wide = SimpleNamespace(address=WIDE, state="live")
    head = SimpleNamespace(memory_id="m-1", version=3, tags=())
    read = dn._Read(KEY, head, [], [own, wide], frozenset({own.address}), MOVING)  # type: ignore[arg-type]
    leased["fresh"], leased["queueing"] = read, _queued()
    assert await dn._purge_whole(CHANGE, read, (3, 1)) == "busy"
    assert leased["wrote"] == [f"purge {[KEY]}"]
    assert asked == [(COLLECTION, KEY, [wide])]


@pytest.mark.parametrize("change", ["reviewed", "revised", "split"])
async def test_a_decision_changed_since_its_copies_is_never_purged(
    leased: dict[str, Any], change: str
) -> None:
    """A confirm since the copies (a review record more), a write (another head version)
    or a new version or edge (another split) leaves the decision as it is."""
    read = _read(MOVING)
    leased["fresh"] = read
    if change == "reviewed":
        leased["seen"] = (3, 2)
    elif change == "revised":
        leased["seen"] = (4, 1)
    else:
        leased["fresh"] = _read(
            SplitPlan((*MOVING.versions, _split("r3", "stay")), MOVING.parts, keeper=None)
        )
    assert await dn._purge_whole(CHANGE, read, (3, 1)) == "changed"
    assert leased["wrote"] == []


async def test_a_settle_that_finds_no_version_left_to_stay_writes_nothing(
    leased: dict[str, Any],
) -> None:
    """The version that was to be stated again can no longer be, under the lease: the
    decision is left for the next run, which moves it, never purged in place."""
    plan = SplitPlan(
        (_split("r1", "rederive", "a", wide=(WIDE,)), _split("r2", "move", "a")),
        (_part("a", "r1", "r2"),),
        keeper="a",
    )
    read = _read(plan)
    leased["fresh"] = read
    leased["queueing"] = decision_rederive.Queueing("c", T0, {}, {"r1": "cap"}, on_fail="move")
    assert await dn._settle(CHANGE, read, (3, 1)) == ("changed", frozenset())
    assert leased["wrote"] == []


async def test_a_settle_asks_the_documents_of_another_source_whose_edges_it_dropped_to_mine_again(
    leased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settle drops another source's edge that supports only a version that leaves
    with the source's: that document, never one of the source's, is asked to be mined
    again once the edges are dropped, as a whole purge asks, and counted on the run when
    the ask did not reach it. The settle and the removal's receipt after the purge each
    take the head read again under the lease, whose label their audit rows carry."""
    steps: list[Any] = []
    own = SimpleNamespace(address=(COLLECTION, "drive/a"), state="live")
    wide = SimpleNamespace(address=WIDE, state="live")
    head = SimpleNamespace(memory_id="m-1", version=3, tags=())
    read = dn._Read(KEY, head, [], [own, wide], frozenset({own.address}), SETTLED)  # type: ignore[arg-type]
    leased["fresh"], leased["queueing"] = read, _queued()

    def narrowing_plan(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(rederived=(), dropped=(own, wide))

    async def wrote(name: str, *_a: Any, **_k: Any) -> None:
        steps.append(name)

    async def settle(_org: str, _key: Any, _plan: Any, *, row: Any) -> None:
        assert row is head  # the settle's audit row takes its label from the head read
        steps.append("settle")

    async def after_purge(_org: str, _key: Any, q: Any, *_a: Any, head: Any) -> None:
        assert head is read.head  # the receipt takes its label from the head read
        steps.append(("receipt", q))

    async def drop_edges(_org: str, edges: list[Any], **_k: Any) -> None:
        steps.append(("drop", edges))

    async def mine_again(_org: str, namespace: str, key: str, edges: list[Any]) -> frozenset[Any]:
        steps.append(("mine", namespace, key, edges))
        return frozenset(e.address for e in edges)

    monkeypatch.setattr(dn, "narrowing_plan", narrowing_plan)
    monkeypatch.setattr(dn.decision_purge, "settle_versions", settle)
    monkeypatch.setattr(dn.decision_purge, "purge_versions", functools.partial(wrote, "purge"))
    monkeypatch.setattr(dn.decision_rederive, "after_purge", after_purge)
    monkeypatch.setattr(dn.decision_sources, "drop_edges", drop_edges)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    monkeypatch.setattr(dn, "_links", functools.partial(wrote, "links"))
    change = _fresh_change()
    assert await dn._settle(change, read, (3, 1)) == ("", frozenset({"r1"}))
    assert change.unasked == {WIDE}
    assert steps == [
        "settle",
        "purge",
        ("receipt", leased["queueing"]),
        ("drop", [own, wide]),
        ("mine", COLLECTION, KEY, [wide]),
        "links",
    ]


def _moves(monkeypatch: pytest.MonkeyPatch, outcome: str = "", *, busy: bool = False) -> list[Any]:
    """What the keeper's move does, in order: the move asked, what its first step takes
    off under the lease its copy holds, the copy, which answers `outcome`, and the
    documents asked to be mined again. With `busy`, the proposals' delete raises, which
    the move answers `busy`, as its copy step does. Every live server writes a
    narrowing's key forms."""
    steps: list[Any] = []

    async def keys_ready() -> bool:
        return True

    async def drop_edges(_org: str, edges: list[Any], **_k: Any) -> None:
        steps.append(("drop", edges))

    async def delete_proposals(_org: str, key: Any, ids: list[str]) -> None:
        if busy:
            raise OverloadedError("a mutation is short of memory", retry_after_s=1)
        steps.append(("proposals", key, ids))

    async def move(_org: str, key: str, *, before_copy: Any, **kw: Any) -> Any:
        steps.append(("move", key, kw))
        try:
            left = await before_copy()
        except OverloadedError:
            return SimpleNamespace(left="busy")
        if left:
            return SimpleNamespace(left=left)
        steps.append(("copied", key))
        return SimpleNamespace(left=outcome)

    async def mine_again(_org: str, namespace: str, key: str, edges: list[Any]) -> frozenset[Any]:
        if edges:
            steps.append(("mine", namespace, key, list(edges)))
        return frozenset()

    async def no_keys(*_a: Any, **_k: Any) -> dict[str, set[str]]:
        return {}

    async def no_record(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(dn.decision_sources, "drop_edges", drop_edges)
    monkeypatch.setattr(dn.purge_store, "delete_proposals", delete_proposals)
    monkeypatch.setattr(dn.purge_store, "incarnations", no_keys)
    monkeypatch.setattr(dn.purge_store, "record_ids", no_keys)
    monkeypatch.setattr(dn, "active_record", no_record)
    monkeypatch.setattr(dn.decision_gates, "narrowing_keys_ready", keys_ready)
    monkeypatch.setattr(dn.decision_moves, "move", move)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    return steps


@pytest.mark.parametrize(
    ("outcome", "asked"),
    [("", True), ("refused", True), ("purging", False)],
    ids=["moved", "stopped at its copy", "purge unconfirmed"],
)
async def test_the_keeper_moves_with_only_its_own_edges_and_proposals(
    leased: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    asked: bool,
) -> None:
    """Every edge and proposal of a document outside the keeper's part is taken off
    inside the move, under the review lease its copy holds, as that lease reads them:
    another part's, another source's in any state, and one of the source's documents that
    supports no version, whose proposal, stated since the split was read, would otherwise
    show its text to the keeper's readers. The other source's documents are then asked to
    be mined again, whatever the copy did, but not beside a purge still running: the run
    counts each document with a live edge left unasked, since no later run holds it, and
    no log line names it."""
    own = SimpleNamespace(address=(COLLECTION, "drive/a"), state="live")
    other = SimpleNamespace(address=(COLLECTION, "drive/b"), state="live")
    proposing = SimpleNamespace(address=(COLLECTION, "drive/c"), state="live")
    wide = SimpleNamespace(address=WIDE, state="live")
    refused = SimpleNamespace(address=(COLLECTION, "wiki/old"), state="refused")
    gone = SimpleNamespace(address=(COLLECTION, "wiki/gone"), state="deleted")
    plan = SplitPlan(
        (_split("r1", "rederive", "a", "b", wide=(WIDE,)),),
        (_part("a", "r1", edges=(own,)), _part("b", "r1", edges=(other,))),
        keeper="a",
    )

    def proposal(rid: str, address: tuple[str, str]) -> Any:
        return SimpleNamespace(
            version_id=rid, proposal=True, edges=(SimpleNamespace(address=address),)
        )

    versions = [
        SimpleNamespace(version_id="r1", proposal=False, edges=()),
        proposal("p-own", own.address),
        proposal("p-other", proposing.address),
        proposal("p-wide", WIDE),
    ]
    head = SimpleNamespace(memory_id="m-1", version=3)

    items = frozenset({own.address, other.address, proposing.address})

    def read(held: list[Any], edges: list[Any]) -> Any:
        return dn._Read(KEY, head, held, edges, items, plan)  # type: ignore[arg-type]

    steps = _moves(monkeypatch, outcome)
    leased["fresh"] = read(versions, [own, other, proposing, wide, refused, gone])
    stale = read(versions[:2], [own, other, wide, refused, gone])
    change = _fresh_change()
    with caplog.at_level(logging.DEBUG, logger=dn.__name__):
        assert await _move_keeper(change, stale, "a", (3, 1)) == outcome
    assert change.unasked == (set() if asked else {WIDE})
    assert "wiki/w" not in caplog.text
    assert steps == [
        (
            "move",
            KEY,
            {
                "from_store": COLLECTION,
                "to_store": MIRROR,
                "to_key": under_origin(KEY, f"a#{SOURCE_ID}"),
                "set_keys": {"scope": f"a#{SOURCE_ID}", "origin_item": f"a#{SOURCE_ID}"},
            },
        ),
        ("proposals", extractor_key(COLLECTION, KEY), ["p-other", "p-wide"]),
        ("drop", [other, proposing, wide, refused]),
        ("copied", KEY),
        *([("mine", COLLECTION, KEY, [wide, refused])] if asked else []),
    ]


async def test_a_keeper_whose_proposals_could_not_be_deleted_keeps_every_edge(
    leased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proposals of documents outside the keeper's part go before their edges: a
    delete that fails leaves the move `busy` with every edge in place, so the next run
    finds the other source's document again, never its edge gone with no ask sent."""
    own = SimpleNamespace(address=(COLLECTION, "drive/a"), state="live")
    wide = SimpleNamespace(address=WIDE, state="live")
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1", edges=(own,)),), "a")
    versions = [
        SimpleNamespace(version_id="r1", proposal=False, edges=()),
        SimpleNamespace(version_id="p-wide", proposal=True, edges=(wide,)),
    ]
    head = SimpleNamespace(memory_id="m-1", version=3)
    read = dn._Read(KEY, head, versions, [own, wide], frozenset({own.address}), plan)  # type: ignore[arg-type]
    leased["fresh"] = read
    steps = _moves(monkeypatch, busy=True)
    assert await _move_keeper(CHANGE, read, "a", (3, 1)) == "busy"
    assert [s[0] for s in steps] == ["move"]


@pytest.mark.parametrize("since", ["reviewed", "stays"])
async def test_a_keeper_whose_decision_changed_under_its_lease_is_left(
    leased: dict[str, Any], monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """A confirm since the split was read, or a version that now stays, queued to be
    stated again under the change, found under the lease the move's copy holds, leaves
    the decision in the collection: nothing taken off it, nothing copied."""
    plan = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    read = _read(plan)
    leased["fresh"] = read
    if since == "reviewed":
        leased["seen"] = (3, 2)
    else:
        leased["queueing"] = _queued(r1=(WIDE,))
    steps = _moves(monkeypatch)
    assert await _move_keeper(CHANGE, read, "a", (3, 1)) == "changed"
    assert [s[0] for s in steps] == ["move"]


def _mirror_heads(monkeypatch: pytest.MonkeyPatch, heads: dict[str, tuple[str, bool]]) -> None:
    """The mirror's heads as the store's keyed read answers them (key -> memory id and
    whether the row is a tombstone), a tombstone only when tombstones are asked for, so
    `decision_moves.extractor_heads` reads them as it reads the store."""

    async def rows(
        idents: list[Any], *, sequential: bool = False, include_tombstoned: bool = False
    ) -> dict[Any, Any]:
        assert sequential
        out = {}
        for ident in idents:
            assert ident[1] == MIRROR
            if ident[-1] in heads:
                memory_id, tombstone = heads[ident[-1]]
                if include_tombstoned or not tombstone:
                    out[ident] = SimpleNamespace(memory_id=memory_id, version=5)
        return out

    monkeypatch.setattr(dn.decision_moves, "memory_rows_by_identity_keys", rows)


_ORIGIN = f"a#{SOURCE_ID}"
_UNDER = under_origin(KEY, _ORIGIN)
_BESIDE = disambiguated(_UNDER, item_scope(COLLECTION, MIRROR, _ORIGIN, _ORIGIN))


@pytest.mark.parametrize(
    (
        "memory_key",
        "ids",
        "recs",
        "collection_holds",
        "want",
        "ready",
        "left",
        "reads",
        "edged",
        "heads",
        "why",
        "theirs",
    ),
    [
        (KEY, {}, {}, False, _UNDER, True, [], True, {}, {}, "", None),
        (f"{KEY}~s0123abcd", {}, {}, False, _UNDER, True, [], True, {}, {}, "", None),
        (_UNDER, {}, {}, False, _UNDER, True, [], False, {}, {}, "", None),
        (KEY, {_UNDER: {"m-1"}}, {_UNDER: {"r1"}}, False, _UNDER, True, [], True, {}, {}, "", None),
        (KEY, {_UNDER: {"m-0"}}, {}, False, _UNDER, True, [], True, {}, {}, "", None),
        (KEY, {}, {_UNDER: {"r0"}}, False, _UNDER, True, [], True, {}, {}, "", None),
        (KEY, {_UNDER: {"m-mined"}}, {}, False, _BESIDE, True, [], False, {}, {}, "", None),
        (KEY, {}, {_UNDER: {"c9"}}, False, _BESIDE, True, [], False, {}, {}, "", None),
        (KEY, {}, {}, True, _BESIDE, True, [], True, {}, {}, "", None),
        (KEY, {_BESIDE: {"m-1"}}, {}, False, _BESIDE, True, [], False, {}, {}, "", None),
        (KEY, {}, {_BESIDE: {"r0"}}, False, _BESIDE, True, [], False, {}, {}, "", None),
        (KEY, {KEY: {"m-1"}}, {KEY: {"r1"}}, False, KEY, True, [], False, {}, {}, "", None),
        (
            f"{KEY}~s0123abcd",
            {},
            {f"{KEY}~s0123abcd": {"r0"}},
            False,
            f"{KEY}~s0123abcd",
            True,
            [],
            False,
            {},
            {},
            "",
            None,
        ),
        (KEY, {}, {}, False, KEY, False, [], False, {}, {}, "", None),
        (f"{KEY}~s0123abcd", {}, {}, True, f"{KEY}~s0123abcd", False, [], False, {}, {}, "", None),
        (KEY, {_BESIDE: {"m-1"}}, {}, False, _BESIDE, False, [], False, {}, {}, "", None),
        (
            KEY,
            {_UNDER: {"m-1"}},
            {_UNDER: {"r1"}},
            False,
            _UNDER,
            False,
            [],
            True,
            {},
            {},
            "",
            None,
        ),
        (
            KEY,
            {_UNDER: {"m-1"}},
            {_UNDER: {"r1"}},
            True,
            _BESIDE,
            True,
            [_UNDER],
            True,
            {},
            {},
            "",
            None,
        ),
        (
            KEY,
            {_UNDER: {"m-1", "m-mined"}},
            {},
            False,
            _BESIDE,
            True,
            [_UNDER],
            False,
            {},
            {},
            "",
            None,
        ),
        (
            KEY,
            {KEY: {"m-1"}, _UNDER: {"m-1"}},
            {},
            False,
            _UNDER,
            True,
            [KEY, _UNDER],
            True,
            {},
            {},
            "",
            None,
        ),
        (
            KEY,
            {_UNDER: {"m-1"}},
            {_UNDER: {"r1"}},
            True,
            KEY,
            False,
            [_UNDER],
            True,
            {},
            {},
            "",
            None,
        ),
        (KEY, {}, {}, False, _UNDER, True, [], True, {_UNDER: "m-1"}, {}, "", None),
        (
            KEY,
            {_BESIDE: {"m-mined"}},
            {},
            False,
            _UNDER,
            True,
            [_BESIDE],
            True,
            {_BESIDE: "m-1"},
            {},
            "",
            None,
        ),
        (
            KEY,
            {_BESIDE: {"m-mined"}},
            {},
            True,
            _BESIDE,
            True,
            [_BESIDE],
            True,
            {_BESIDE: "m-1"},
            {_BESIDE: "m-mined"},
            "refused",
            None,
        ),
        (KEY, {}, {}, False, _BESIDE, True, [], False, {_UNDER: "m-9"}, {}, "", None),
        (
            f"{KEY}~s0123abcd",
            {},
            {},
            False,
            _BESIDE,
            True,
            [],
            False,
            {_UNDER: "m-9"},
            {},
            "",
            None,
        ),
        (KEY, {}, {}, True, _BESIDE, True, [_BESIDE], True, {_BESIDE: "m-9"}, {}, "", {"m-9"}),
        (KEY, {}, {}, False, KEY, False, [KEY], False, {KEY: "m-9"}, {}, "", {"m-9"}),
        (
            KEY,
            {KEY: {"m-mined"}},
            {},
            False,
            KEY,
            False,
            [],
            False,
            {},
            {KEY: "m-mined"},
            "refused",
            None,
        ),
        (
            KEY,
            {_BESIDE: {"m-mined"}},
            {},
            True,
            _BESIDE,
            True,
            [_BESIDE],
            True,
            {_BESIDE: "m-1"},
            {},
            "",
            {"m-mined"},
        ),
        (
            KEY,
            {_BESIDE: {"m-mined"}},
            {},
            True,
            _BESIDE,
            True,
            [_BESIDE],
            True,
            {},
            {},
            "",
            {"m-mined"},
        ),
        (KEY, {KEY: {"m-mined"}}, {}, False, KEY, False, [KEY], False, {}, {}, "", {"m-mined"}),
        (KEY, {}, {_BESIDE: {"r-mined"}}, True, _BESIDE, True, [_BESIDE], True, {}, {}, "", set()),
    ],
    ids=[
        "free",
        "a scope's key",
        "a widened item's key",
        "an earlier move's",
        "an earlier incarnation's",
        "a retired record's",
        "mined there",
        "a mined record there",
        "the collection holds it",
        "an earlier move beside",
        "a retired record beside",
        "a move begun at its own key",
        "a move begun at its own scope's key",
        "before the mark",
        "a scope's key before the mark",
        "a move begun beside, before the mark",
        "a move begun under the key, before the mark",
        "a move under the key the collection took since",
        "a move under the key written over since",
        "a move begun at its own key and under the key",
        "a move under the key the collection took since, before the mark",
        "an earlier move's edges alone",
        "a move beside a key another decision took since, its edges alone left there",
        "a move beside a key taken since, another decision's row there",
        "another decision's edges alone under the key",
        "a twin's edges alone under the key, from a scope's key",
        "the collection holds the key, another decision's edges alone beside it",
        "another decision's edges alone at its own key, before the mark",
        "another decision's row at its own key, before the mark",
        "a move beside a key taken since, another decision's history and edges alone there",
        "the collection holds the key, another decision's history alone beside it",
        "another decision's history alone at its own key, before the mark",
        "the collection holds the key, another decision's records alone beside it",
    ],
)
async def test_the_keeper_moves_to_the_key_its_list_origin_derives(
    monkeypatch: pytest.MonkeyPatch,
    memory_key: str,
    ids: dict[str, set[str]],
    recs: dict[str, set[str]],
    collection_holds: bool,
    want: str,
    ready: bool,
    left: list[str],
    reads: bool,
    edged: dict[str, str],
    heads: dict[str, str],
    why: str,
    theirs: set[str] | None,
) -> None:
    """The keeper's key is the decision's base key under its part's list origin, the key a
    mining of the item's copy derives: from a plain key, from one a scope disambiguated
    (`~s`), and from a per-item key a widening moved into the collection alike, never a
    second digest after the first. That key disambiguated by the part's scope when another
    decision holds it, in the mirror or in the collection, or when an earlier run's move
    wrote beside it; the key itself when an earlier run's move wrote there. What the
    mirror holds is the decision's own by any memory id or record id the collection's key
    holds: an earlier incarnation's (`m-0`) and a retired record's (`r0`) too. Until every
    live server writes that key (the narrowing keys mark), the decision moves under its
    own key, as an older build moves it, so that build never reads the move as a part's
    copy. A move an earlier run began goes on where it wrote, whatever the mark, while no
    other decision holds that key: at the decision's own key, beside the key, or under it,
    its rows or its edges alone there. Where moves left the decision's rows at two keys,
    both are named for removal and the move starts afresh where a new move goes: a
    removal by the decision's memory id takes its head at the other key too under the
    Postgres authority, and a move going on there would find a history with no head
    (`busy` for good). One at a key taken since goes where a new move
    goes: the key while it is free, else beside it, or, before the mark, the decision's own
    key. Another decision holds a key by its rows or by its live edges alone, as a twin's
    removal whose rows went leaves them: a copy there would share those edges' sort key at
    the document both cite. When the key a new move would take is another decision's, the
    answer is `refused` while its row stands there; where only its history, records or
    edges are, with no row, the key is named for removal too, to be purged before the move
    (`theirs`: the memory ids of theirs there, none for records alone). Fails when what
    such a move wrote at a key this one does not go on at, or at one another decision
    holds too, is not named for removal: its rows or edges would stay in the mirror under
    the decision's memory id once the moved decision is purged from the collection; or
    when the key another decision holds is not named for removal with nothing in the way,
    so the move lands beside the other decision's edges; or when what another decision
    left with no row is `refused`, which retires the decision's copies for good."""
    asked: list[tuple[str, str]] = []

    def held(namespace: str, keys: list[str], mirror: Any, own: set[str]) -> Any:
        if namespace == COLLECTION:
            assert keys == [memory_key]
            return {memory_key: own}
        assert (namespace, keys) == (MIRROR, sorted({memory_key, _UNDER, _BESIDE}))
        return mirror

    async def keys_ready() -> bool:
        return ready

    async def incarnations(_org: str, namespace: str, keys: list[str], **_k: Any) -> Any:
        return held(namespace, keys, ids, {"m-0", "m-1"})

    async def record_ids(_org: str, namespace: str, keys: list[str], **_k: Any) -> Any:
        return held(namespace, keys, recs, {"r0", "r1"})

    async def active_record(_org: str, namespace: str, _schema: str, key: str, **_k: Any) -> Any:
        asked.append((namespace, key))
        return object() if collection_holds else None

    async def edges_of(_org: str, keys: list[Any]) -> dict[Any, list[LineageEdge]]:
        assert [k[4] for k in keys] == sorted({memory_key, _UNDER, _BESIDE})
        # Each at one document, which a twin's copy cites too.
        return {
            extractor_key(MIRROR, k): [
                dataclasses.replace(
                    _edge("drive/a", "r1"), key=extractor_key(MIRROR, k), memory_id=memory_id
                )
            ]
            for k, memory_id in edged.items()
        }

    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", record_ids)

    _mirror_heads(monkeypatch, {k: (memory_id, False) for k, memory_id in heads.items()})
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(dn, "active_record", active_record)
    monkeypatch.setattr(dn.decision_gates, "narrowing_keys_ready", keys_ready)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    head = SimpleNamespace(memory_id="m-1", version=3)
    read = dn._Read(memory_key, head, [], [], frozenset(), plan)  # type: ignore[arg-type]
    got = await _keeper_key(CHANGE, read, "a")
    assert got[:3] == (want, left, why)
    assert (None if why or want not in got.found.other else got.found.other[want]) == theirs
    # The collection is read for the key under the list origin only while no other
    # decision of the mirror holds it and the move may go there.
    assert asked == ([(COLLECTION, _UNDER)] if reads else [])


@pytest.mark.parametrize(
    ("taken", "left"), [(False, "refused"), (True, "busy")], ids=["the same key", "taken since"]
)
async def test_a_keeper_refused_at_a_key_taken_since_its_read_is_busy(
    monkeypatch: pytest.MonkeyPatch, taken: bool, left: str
) -> None:
    """A move refused at its key is read again: when the key the keeper moves to changed
    since the read before the move's lease (a mining wrote there meanwhile), the decision
    is `busy`, for the next run to move it to the key it reads then, never left `refused`
    for a person; a refusal at the same key (the mirror's blacklist, say) stands."""
    keys = iter([_UNDER, _BESIDE if taken else _UNDER])
    asked: list[str] = []

    async def keeper_key(*_a: Any) -> dn._KeeperKey:
        return dn._KeeperKey(next(keys), [], "", dn._AtKeys(set(), {}, set(), {}))

    async def own(*_a: Any) -> dn._Own:
        return dn._Own(set(), set())

    async def move(_org: str, _key: str, **kw: Any) -> Any:
        asked.append(kw["to_key"])
        return SimpleNamespace(left="refused")

    async def mine_again(*_a: Any) -> frozenset[Any]:
        return frozenset()

    monkeypatch.setattr(dn, "_keeper_key", keeper_key)
    monkeypatch.setattr(dn, "_own", own)
    monkeypatch.setattr(dn.decision_moves, "move", move)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == left
    assert asked == [_UNDER]


def _theirs_at(
    monkeypatch: pytest.MonkeyPatch,
    at: str,
    theirs: str,
    mine: dict[str, str],
    *,
    purged: str = "",
) -> list[str]:
    """Fakes for `_move_keeper`, the steps it asks in order. Another decision holds `at`
    in the mirror by `theirs`: its `row` or its `tombstone` (`m-mined`); its `edges` alone
    or its `history` alone, what its removal left unconfirmed; its records and live edges
    with no row or version, what a memory retention window leaves (`retention`); its
    `records` alone, which name no memory id; or the `kept` edges a twin's stopped move
    copied there, whose removal was not confirmed before the twin left (`m-twin`). The
    decision's own rows or edges sit at the keys of `mine`. A purge of what another
    decision left answers `purged`."""
    asked: list[str] = []
    edge_of_theirs = {
        "edges": ("m-mined", "live"),
        "retention": ("m-mined", "live"),
        "kept": ("m-twin", "kept"),
    }

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {KEY: {"m-1"}}
        held = {k: {"m-1"} for k, kind in mine.items() if kind == "rows"}
        if theirs in ("row", "tombstone", "history"):
            held.setdefault(at, set()).add("m-mined")
        return held

    async def record_ids(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {KEY: {"r1"}}
        return {at: {"r-mined"}} if theirs in ("retention", "records") else {}

    def edge_of(key: str, memory_id: str, state: str = "live") -> LineageEdge:
        return dataclasses.replace(
            _edge("drive/a", "r1"), key=extractor_key(MIRROR, key), memory_id=memory_id, state=state
        )

    async def edges_of(_org: str, keys: list[Any]) -> dict[Any, list[LineageEdge]]:
        edges = {k: [edge_of(k, "m-1")] for k, kind in mine.items() if kind == "edges"}
        if theirs in edge_of_theirs:
            edges.setdefault(at, []).append(edge_of(at, *edge_of_theirs[theirs]))
        return {extractor_key(MIRROR, k): of_key for k, of_key in edges.items()}

    async def active_record(*_a: Any, **_k: Any) -> Any:
        return object()

    async def remove_moved(_org: str, _copies: Any, **kw: Any) -> str:
        asked.append(f"remove {kw['to_key']}")
        return ""

    async def purge_left(_org: str, namespace: str, key: str, memory_ids: Any, **kw: Any) -> str:
        copy = kw["copy"]
        assert (namespace, copy.store, copy.key, copy.memory_id, copy.ids) == (
            MIRROR,
            COLLECTION,
            KEY,
            "m-1",
            {"m-1"},
        )
        assert (copy.stamps.stored, copy.stamps.of) == ({}, {})
        asked.append(f"purge {key} {sorted(memory_ids)}")
        return purged

    async def move(_org: str, _key: str, **kw: Any) -> Any:
        asked.append(f"move {kw['to_key']}")
        return SimpleNamespace(left="")

    async def mine_again(*_a: Any) -> frozenset[Any]:
        return frozenset()

    if theirs in ("row", "tombstone"):
        _mirror_heads(monkeypatch, {at: ("m-mined", theirs == "tombstone")})
    else:
        _mirror_heads(monkeypatch, {})
    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", record_ids)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(dn, "active_record", active_record)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    monkeypatch.setattr(dn.decision_moves, "purge_left", purge_left)
    monkeypatch.setattr(dn.decision_moves, "move", move)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    return asked


def _keys_ready(monkeypatch: pytest.MonkeyPatch, ready: bool) -> None:
    async def keys_ready() -> bool:
        return ready

    monkeypatch.setattr(dn.decision_gates, "narrowing_keys_ready", keys_ready)


@pytest.mark.parametrize(
    ("ready", "at", "theirs"),
    [
        (True, _BESIDE, "row"),
        (True, _BESIDE, "tombstone"),
        (False, KEY, "row"),
        (False, KEY, "tombstone"),
    ],
    ids=[
        "beside a key the collection holds, another decision's row",
        "beside a key the collection holds, another decision's tombstone",
        "at its own key before the mark, another decision's row",
        "at its own key before the mark, another decision's tombstone",
    ],
)
async def test_a_keeper_never_moves_to_a_key_another_decision_holds(
    monkeypatch: pytest.MonkeyPatch, ready: bool, at: str, theirs: str
) -> None:
    """The key a new move takes is another decision's: beside the part's key, which the
    collection holds, or the decision's own key before the narrowing keys mark. While that
    decision's row stands there, a retired one's tombstone too, read as the move itself
    reads the key, the decision is `refused` and nothing is moved or purged. Fails when
    the move is asked, which the other decision's row refuses, or when the tombstone is
    read as no row, which purges that decision's records and edges there and then moves
    beside its tombstone."""
    _keys_ready(monkeypatch, ready)
    asked = _theirs_at(monkeypatch, at, theirs, {})
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == "refused"
    assert asked == []


@pytest.mark.parametrize(
    ("ready", "at", "theirs", "ids", "purged"),
    [
        (True, _BESIDE, "edges", ["m-mined"], ""),
        (True, _BESIDE, "history", ["m-mined"], ""),
        (True, _BESIDE, "retention", ["m-mined"], ""),
        (True, _BESIDE, "records", [], ""),
        (True, _BESIDE, "kept", ["m-twin"], ""),
        (False, KEY, "retention", ["m-mined"], ""),
        (False, KEY, "kept", ["m-twin"], ""),
        (True, _BESIDE, "retention", ["m-mined"], "busy"),
        (False, KEY, "kept", ["m-twin"], "busy"),
    ],
    ids=[
        "beside, another decision's edges alone",
        "beside, another decision's history alone",
        "beside, a retention window's leftovers",
        "beside, another decision's records alone",
        "beside, a departed twin's kept edges",
        "at its own key before the mark, a retention window's leftovers",
        "at its own key before the mark, a departed twin's kept edges",
        "beside, a retention window's leftovers, the purge not confirmed",
        "at its own key before the mark, a departed twin's kept edges, the purge not confirmed",
    ],
)
async def test_a_keeper_purges_what_another_decision_left_at_its_key_then_moves(
    monkeypatch: pytest.MonkeyPatch,
    ready: bool,
    at: str,
    theirs: str,
    ids: list[str],
    purged: str,
) -> None:
    """The key a new move takes holds another decision's history, records or edges with
    no row: what its removal left unconfirmed, what a memory retention window leaves (it
    deletes the key's rows and versions but no record or edge), or the kept edges a twin's
    stopped move copied before the twin left. No removal may ever come back to such a key,
    so the move purges it first, under the leases of the memory ids it carries, then moves
    there; `busy` while that purge is not confirmed, nothing moved. Fails when the
    decision is left `busy` with nothing purged: every run then answers `busy` again, its
    copies retire once the split waits no longer, and the decision stays in the
    collection, readable to every reader of it, its split owed for good."""
    _keys_ready(monkeypatch, ready)
    asked = _theirs_at(monkeypatch, at, theirs, {}, purged=purged)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == purged
    assert asked == [f"purge {at} {ids}"] + ([] if purged else [f"move {at}"])


@pytest.mark.parametrize(
    ("stamp", "last", "layout"),
    [
        (70, "", "beside"),
        (70, "busy", "beside"),
        (None, "", "beside"),
        (70, "", "alone"),
        (70, "", "none"),
    ],
    ids=[
        "a stamp, every key clear",
        "a stamp, a key left",
        "no stamp",
        "no key beside",
        "no key to clear",
    ],
)
async def test_the_copies_a_move_left_are_cleared_with_its_stamp_read_once_and_dropped_last(
    monkeypatch: pytest.MonkeyPatch, control: _Control, stamp: int | None, last: str, layout: str
) -> None:
    """Moves of the decision whole stopped and left copies at three keys of the mirror, two
    beside another decision's leftovers, purged whole (`decision_moves.purge_left`), and one
    of its own between them, removed (`decision_moves.remove_moved`). Fails when a purge or
    a removal is not given every memory id the collection's key holds, read here already,
    whichever the key holds; when one is not given the one stamp read before any key is
    cleared (`decision_moves.copies_of`), whose raise by one carry the next must see; when
    the stamp is deleted before every key is clear: a key left `busy` would then find none
    at the next run and carry no ask filed on its copy; or when a call with no key to clear
    reads or deletes it: a move going on at the copy an earlier move landed keeps that
    stamp (`decision_moves._move_stamps`), and with none it would copy again a request a
    redaction of that copy deleted. The stamp is deleted, as read, once every key is clear,
    after a lone removal too, stays while a key is left, and stays untouched with no key
    to clear."""
    first, own, second = "decision:a", "decision:b", "decision:c"
    keys = {"beside": [first, own, second], "alone": [own], "none": []}[layout]
    other = {first: {"m-x"}, second: {"m-y"}} if layout == "beside" else {}
    found = dn._AtKeys(
        set(keys), other, {"m-1", "m-0"}, {k: {"m-1", *other.get(k, ())} for k in keys}
    )
    key = f"decision_move_stamp:{CHANGE.org}/m-1"
    if stamp is not None:
        body = {"from": COLLECTION, "since": stamp}
        control.keys[key] = control_state.Versioned(key, 1, "g", "", body)
    stored = dict(control.keys)
    steps: list[tuple[Any, ...]] = []
    seen: list[Any] = []
    read_copies, drop_stamp = dn.decision_moves.copies_of, dn.decision_moves.drop_move_stamp

    async def heads(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def copies_of(*a: Any, **k: Any) -> Any:
        steps.append(("stamp",))
        return await read_copies(*a, **k)

    def used(copy: Any) -> dict[str, int]:
        assert (copy.store, copy.key, copy.memory_id) == (COLLECTION, KEY, "m-1")
        assert copy.ids == {"m-1", "m-0"}
        seen.append(copy.stamps)
        return dict(copy.stamps.stored)

    async def purge_left(_org: str, namespace: str, key: str, ids: Any, *, copy: Any) -> str:
        assert namespace == MIRROR
        steps.append(("purge", key, used(copy)))
        return last if key == second else ""

    async def remove_moved(_org: str, copies: Any, **kw: Any) -> str:
        steps.append(("remove", kw["to_key"], used(copies)))
        return ""

    async def drop_move_stamp(*a: Any) -> None:
        steps.append(("drop",))
        await drop_stamp(*a)

    monkeypatch.setattr(dn.decision_moves, "extractor_heads", heads)
    monkeypatch.setattr(dn.decision_moves, "copies_of", copies_of)
    monkeypatch.setattr(dn.decision_moves, "purge_left", purge_left)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    monkeypatch.setattr(dn.decision_moves, "drop_move_stamp", drop_move_stamp)
    read = _read(SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a"))
    assert await dn._remove_moved(CHANGE, read, keys, found) == last
    since = {} if stamp is None else {"m-1": dn.decision_moves._Stamp(stamp)}
    cleared = {
        "beside": [("purge", first, since), ("remove", own, since), ("purge", second, since)],
        "alone": [("remove", own, since)],
        "none": [],
    }[layout]
    read_once = [("stamp",)] if keys else []
    dropped = [("drop",)] if keys and not last else []
    assert steps == [*read_once, *cleared, *dropped]
    assert all(stamps is seen[0] for stamps in seen)
    assert control.keys == (stored if last or not keys else {})


async def test_a_key_left_busy_carries_at_the_next_run_with_the_stamp_a_removal_kept(
    monkeypatch: pytest.MonkeyPatch, control: _Control
) -> None:
    """A stopped move of the decision whole left copies at three keys of the mirror, its own
    between two beside other decisions' leftovers. The first run purges the first whole,
    whose carry raises the move's stamp; removes its own copy (the real
    `decision_moves.remove_moved`, over fakes below its stamp handling); and finds the last
    `busy` (another holds a lease of the leftovers' ids), while an agent files an ask on
    the copy there. Fails when the removal carries with a stamp other than the raised one,
    or deletes it: the next run then reads none, counts every request of that copy, carries
    none, and the key stays `busy` for good. The raised stamp stays stored through the
    first run; the next carries the ask with it, clears the key and only then deletes the
    stamp."""
    first, own, second = "decision:a", "decision:b", "decision:c"
    stamp_key = f"decision_move_stamp:{CHANGE.org}/m-1"
    body = {"from": COLLECTION, "since": 70}
    control.keys[stamp_key] = control_state.Versioned(stamp_key, 1, "g", "", body)
    other = {first: {"m-x"}, second: {"m-y"}}
    every = {k: {"m-1", *other.get(k, ())} for k in (first, own, second)}
    busy = {second}
    carried: list[tuple[str, int | None]] = []
    removed: list[tuple[str, dict[str, int]]] = []

    async def heads(_org: str, namespace: str, keys: list[str], **_k: Any) -> dict[str, Any]:
        head = SimpleNamespace(memory_id="m-1", version=3)
        return {KEY: head} if namespace == COLLECTION and KEY in keys else {}

    async def strays(_org: str, ids: Any, **_k: Any) -> Any:
        return dn.decision_moves._CopyLeft(rows=set(ids))

    @contextlib.asynccontextmanager
    async def leased(_org: str, ids: Any, **_k: Any) -> AsyncIterator[dict[str, str]]:
        yield {}

    async def remove_held(_org: str, ids: Any, *, stamps: Any, **kw: Any) -> Any:
        removed.append((kw["renamed"][KEY], {i: s.of(MIRROR) for i, s in stamps.used.items()}))
        return dn.decision_moves._Strays()

    async def purge_left(_org: str, _ns: str, at: str, _ids: Any, *, copy: Any) -> str:
        stamps = copy.stamps
        since = stamps.used["m-1"].of(MIRROR) if "m-1" in stamps.used else None
        if at in busy:
            busy.discard(at)
            return "busy"
        if at == second and since is None:
            return "busy"  # every request of the copy counted, the ask filed on it not carried
        carried.append((at, since))
        if at == first:
            await dn.decision_moves._raise_stamps(CHANGE.org, stamps, {"m-1": 90}, namespace=MIRROR)
        return ""

    monkeypatch.setattr(dn.decision_moves, "extractor_heads", heads)
    monkeypatch.setattr(dn.decision_moves, "_strays", strays)
    monkeypatch.setattr(dn.decision_moves, "_leased", leased)
    monkeypatch.setattr(dn.decision_moves, "_remove_held_strays", remove_held)
    monkeypatch.setattr(dn.decision_moves, "purge_left", purge_left)
    read = _read(SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a"))
    found = dn._AtKeys({first, own, second}, other, {"m-1"}, every)
    assert await dn._remove_moved(CHANGE, read, found.held, found) == "busy"
    assert (carried, removed) == ([(first, 70)], [(own, {"m-1": 90})])
    raised = {"from": COLLECTION, "since": 70, "raised": {MIRROR: 90}}
    assert [v.body for v in control.keys.values()] == [raised]
    found = dn._AtKeys({second}, {second: other[second]}, {"m-1"}, {second: every[second]})
    assert await dn._remove_moved(CHANGE, read, found.held, found) == ""
    assert carried == [(first, 70), (second, 90)]
    assert control.keys == {}


@pytest.mark.parametrize(
    ("beside", "redacted"),
    [(False, False), (True, False), (True, True)],
    ids=["its own copy", "beside leftovers too", "redacted at the collection"],
)
async def test_a_carry_at_one_key_takes_the_asks_of_every_id_a_later_key_counts(
    monkeypatch: pytest.MonkeyPatch, control: _Control, beside: bool, redacted: bool
) -> None:
    """Stopped moves of the decision whole left two copies in the mirror: the first beside
    another decision's leftovers, holding only the earlier incarnation of the collection's
    key (`m-0`), the second holding it and the head's (`m-1`), itself alone or beside
    leftovers too. Since the move's stamp, agents filed an ask under each id. Fails when a
    key's check counts and carries only the ids the key holds: the first key's carry takes
    the ask under `m-0` and raises the stamp past the ask under `m-1`, which the second
    key's check, counting from the raised stamp, no longer sees, and its purge deletes. The
    real `purge_left` and `remove_moved` run over a purge that checks the requests with the
    real check (`decision_purge._asks_held`) and deletes them by the key's ids, as the store
    does: every ask filed since the stamp lands in the collection, the mirror keeps none,
    and the stamp is deleted once both keys are clear. Where the collection's key holds a
    redacted version (`decision_moves._redacted`), read once, at the first key, nothing is
    carried at either key: the first key's raise above every version, in the one value the
    narrowing passes on, is what the second key's check counts from, so both keys go with
    every request on them."""
    first, second = "decision:a", "decision:b"
    stamp_key = f"decision_move_stamp:{CHANGE.org}/m-1"
    body = {"from": COLLECTION, "since": 70}
    control.keys[stamp_key] = control_state.Versioned(stamp_key, 1, "g", "", body)
    held = {first: {"m-0", "m-x"}, second: {"m-0", "m-1", *(["m-y"] if beside else [])}}
    asks: dict[str, set[tuple[str, str, int]]] = {
        MIRROR: {
            ("copied", "m-1", 10),
            ("asked on the earlier copy", "m-0", 80),
            ("asked on the copy", "m-1", 85),
            ("asked of the other", "m-x", 80),
        },
        COLLECTION: {("copied", "m-1", 10)},
    }
    carried: list[tuple[list[str], int]] = []

    async def heads(_org: str, namespace: str, keys: Any, **_k: Any) -> dict[str, Any]:
        head = SimpleNamespace(memory_id="m-1", version=3)
        return {KEY: head} if namespace == COLLECTION and KEY in keys else {}

    async def strays(_org: str, ids: Any, **_k: Any) -> Any:
        return dn.decision_moves._CopyLeft(rows=set(ids))

    @contextlib.asynccontextmanager
    async def leased(_org: str, ids: Any, **_k: Any) -> AsyncIterator[dict[str, str]]:
        yield {}

    async def not_held_in(
        _org: str, namespace: str, held_in: str, ids: Any, *, since: Any
    ) -> set[str]:
        assert (namespace, held_in) == (MIRROR, COLLECTION)
        return {
            i
            for a, i, v in asks[MIRROR]
            if i in ids and v > since[i] and (a, i, v) not in asks[COLLECTION]
        }

    async def purge_keys(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        at = {key[4]: held[key[4]] for key in keys}
        await dn.decision_moves.decision_purge._asks_held(
            org, MIRROR, kw["asks_in"], at, since=kw["asks_since"], of=kw["asks_of"]
        )
        gone = set().union(*at.values())
        asks[MIRROR] = {(a, i, v) for a, i, v in asks[MIRROR] if i not in gone}
        return list(keys)

    async def copy_asks(_org: str, ids: Any, **kw: Any) -> bool:
        assert (kw["from_namespace"], kw["to_namespace"], kw["to_key"]) == (
            MIRROR,
            COLLECTION,
            KEY,
        )
        since, until = kw["since"], kw["until"]
        carried.append((sorted(ids), since))
        asks[COLLECTION] |= {
            (a, i, v) for a, i, v in asks[MIRROR] if i in ids and since < v <= until
        }
        return True

    async def request_stamp(_org: str, namespace: str) -> int:
        assert namespace == MIRROR
        return 90

    redactions: list[tuple[str, list[str]]] = []

    async def redacted_keys(_org: str, namespace: str, keys: Any, **_k: Any) -> set[str]:
        redactions.append((namespace, sorted(keys)))
        return set(keys) if redacted else set()

    async def no_labels(*_a: Any) -> list[Any]:
        return []

    async def not_named(*_a: Any) -> bool:
        return False

    moves = dn.decision_moves
    monkeypatch.setattr(moves, "extractor_heads", heads)
    monkeypatch.setattr(moves, "_strays", strays)
    monkeypatch.setattr(moves, "_leased", leased)
    monkeypatch.setattr(moves.decision_purge, "purge_keys", purge_keys)
    monkeypatch.setattr(moves.decision_purge, "request_stamp", request_stamp)
    monkeypatch.setattr(moves.store, "redacted_keys", redacted_keys)
    monkeypatch.setattr(moves.store, "copy_change_requests", copy_asks)
    monkeypatch.setattr(moves.change_requests, "labelled_asks", no_labels)
    monkeypatch.setattr(moves.change_requests, "not_held_in", not_held_in)
    monkeypatch.setattr(moves.decision_lineage_links, "key_named", not_named)
    read = _read(SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a"))
    other = {k: of_key - {"m-0", "m-1"} for k, of_key in held.items()}
    found = dn._AtKeys(set(held), {k: ids for k, ids in other.items() if ids}, {"m-0", "m-1"}, held)
    assert await dn._remove_moved(CHANGE, read, found.held, found) == ""
    assert redactions == [(COLLECTION, [KEY])]
    if redacted:
        assert (asks, carried) == ({MIRROR: set(), COLLECTION: {("copied", "m-1", 10)}}, [])
    else:
        assert asks == {
            MIRROR: set(),
            COLLECTION: {
                ("copied", "m-1", 10),
                ("asked on the earlier copy", "m-0", 80),
                ("asked on the copy", "m-1", 85),
            },
        }
        assert carried == [(["m-0", "m-1"], 70)]
    assert control.keys == {}


@pytest.mark.parametrize(
    ("mine", "theirs", "steps", "left"),
    [
        ("rows", "row", [], "refused"),
        ("edges", "tombstone", [], "refused"),
        ("rows", "edges", [f"purge {_BESIDE} ['m-mined']"], "busy"),
        ("edges", "history", [f"purge {_BESIDE} ['m-mined']"], "busy"),
    ],
    ids=[
        "its rows under the key, another decision's row beside it",
        "its edges under the key, another decision's tombstone beside it",
        "its rows under the key, another decision's edges alone beside it",
        "its edges under the key, another decision's history alone beside it",
    ],
)
async def test_a_keeper_kept_from_a_key_removes_what_its_earlier_move_left_first(
    monkeypatch: pytest.MonkeyPatch, mine: str, theirs: str, steps: list[str], left: str
) -> None:
    """An earlier run's move of the decision stopped under the part's list origin key,
    which the collection holds since, and beside it another decision holds the key.
    Fails when the decision is left `refused`, or `busy` for a purge beside it not
    confirmed, before what the earlier move wrote under the key is asked to be removed: a
    `refused` decision is retired, so its rows or edges there would stay in the mirror
    under its memory id, which no later run finds again. The removal is asked first, no
    move is, and the answer names what stands in the way beside."""
    _keys_ready(monkeypatch, True)
    asked = _theirs_at(monkeypatch, _BESIDE, theirs, {_UNDER: mine}, purged="busy")
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == left
    assert asked == [f"remove {_UNDER}", *steps]


@pytest.mark.parametrize(
    ("mine", "theirs", "ids"),
    [
        ("rows", "history", ["m-1", "m-mined"]),
        ("rows", "edges", ["m-1", "m-mined"]),
        ("edges", "kept", ["m-1", "m-twin"]),
        ("edges", "records", ["m-1"]),
    ],
    ids=[
        "its rows and another decision's history",
        "its rows and another decision's edges",
        "its edges and a departed twin's kept edges",
        "its edges and another decision's records",
    ],
)
async def test_a_keeper_at_a_key_holding_its_own_and_another_decisions_leftovers_purges_it_whole(
    monkeypatch: pytest.MonkeyPatch, mine: str, theirs: str, ids: list[str]
) -> None:
    """An earlier run's move of the decision stopped beside the part's list origin key,
    which the collection holds, where another decision left its history, records or edges
    with no row, so the key is both the one the move goes on at and one to clear first.
    The key is purged whole, under the leases of every memory id there, before the move
    goes on at it. Fails when the decision's own removal runs there instead: its purge
    takes the other decision's leftovers under the decision's lease alone and names this
    decision in each link held to theirs, and the move then lands beside what is left."""
    _keys_ready(monkeypatch, True)
    asked = _theirs_at(monkeypatch, _BESIDE, theirs, {_BESIDE: mine})
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == ""
    assert asked == [f"purge {_BESIDE} {ids}", f"move {_BESIDE}"]


_HOLDER = (MIRROR, decision_address(MIRROR, "decision:holder"))


async def test_a_key_a_link_still_names_after_its_purge_keeps_every_later_move_busy(
    monkeypatch: pytest.MonkeyPatch, link_holders: dict[str, Any]
) -> None:
    """The key the keeper moves to held another decision's edges, and a decision's
    `restates` link names it. The purge there confirms with that holder's set not sent
    (its lease busy), so it answers `busy`; on the next run the key reads empty, with
    nothing to clear. Fails when that run moves the decision there: the holder's link
    would name a decision it never stated. The move waits while the link stands and while
    the holders cannot be read, then goes on once the holder's set is sent."""
    _keys_ready(monkeypatch, True)
    address = decision_address(MIRROR, _BESIDE)
    link_holders[address] = [_HOLDER]
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    asked = _theirs_at(monkeypatch, _BESIDE, "edges", {}, purged="busy")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == "busy"
    assert asked == [f"purge {_BESIDE} ['m-mined']"]
    asked = _theirs_at(monkeypatch, _BESIDE, "nothing", {})
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == "busy"
    link_holders[address] = OverloadedError("lineage read refused")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == "busy"
    assert asked == []
    del link_holders[address]
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == ""
    assert asked == [f"move {_BESIDE}"]


async def test_a_move_going_on_where_its_own_rows_are_reads_no_links(
    monkeypatch: pytest.MonkeyPatch, link_holders: dict[str, Any]
) -> None:
    """An earlier run's move of the decision stopped beside the part's key, where its rows
    are: a link naming that key may be one the move renamed to its copy, so the move goes
    on there whatever the links. Fails when such a link keeps the move `busy` for good."""
    _keys_ready(monkeypatch, True)
    link_holders[decision_address(MIRROR, _BESIDE)] = [_HOLDER]
    asked = _theirs_at(monkeypatch, _BESIDE, "nothing", {_BESIDE: "rows"})
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == ""
    assert asked == [f"move {_BESIDE}"]


async def test_decisions_of_one_base_key_narrow_one_after_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision and its twin a scope disambiguated (`K`, `K~s…`) derive the same mirror
    keys for a part of one list origin, and a move judges the key it writes at under its
    own decision's lease alone. Fails when a run narrows the two at once: both read the
    key free and both copies land there, beside each other's rows. Decisions of other base
    keys still narrow at once, each outcome is answered in the order of the keys, and one
    that raises answers its error without stopping its twin."""
    twin, other = f"{KEY}~s0123abcd", "decision:other"
    keys = [KEY, other, twin]
    running: dict[str, int] = {}
    most: dict[str, int] = {}
    overlapped: set[str] = set()

    async def started(_change: Any, read: Any, _spent: Any) -> tuple[str, str]:
        base = read.memory_key.partition("~")[0]
        running[base] = running.get(base, 0) + 1
        most[base] = max(most.get(base, 0), running[base])
        if len([b for b, n in running.items() if n]) > 1:
            overlapped.update(b for b, n in running.items() if n)
        for _ in range(3):
            await asyncio.sleep(0)
        running[base] -= 1
        if read.memory_key == KEY:
            raise OverloadedError("busy")
        return "moved", read.memory_key

    monkeypatch.setattr(dn, "_started", started)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    reads = {k: dataclasses.replace(_read(plan), memory_key=k) for k in keys}
    got = await dn._split_all(CHANGE, reads, keys, lambda: False)
    assert isinstance(got[0], OverloadedError)
    assert got[1:] == [("moved", other), ("moved", twin)]
    assert most == {KEY: 1, other: 1}
    assert overlapped == {KEY, other}


@pytest.mark.parametrize(
    "left", ["", "busy", "refused"], ids=["removed", "not confirmed", "a write there since"]
)
async def test_a_keeper_moved_beside_removes_what_an_earlier_move_left_under_the_key_first(
    monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """An earlier run's move stopped under the part's list origin key, which the
    collection holds since, so this move goes beside it. Fails when the move goes on
    without removing what the earlier one left under the key: once the decision is purged
    from the collection, those rows stay in the mirror under its memory id, which no
    removal finds again. While that removal is not confirmed the decision is left `busy`,
    and `refused` while a write made there since keeps the rows; nothing is moved."""
    steps: list[tuple[str, str]] = []

    async def keys_ready() -> bool:
        return True

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        return {KEY: {"m-1"}} if namespace == COLLECTION else {_UNDER: {"m-1"}}

    async def record_ids(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        return {KEY: {"r1"}} if namespace == COLLECTION else {_UNDER: {"r1"}}

    async def active_record(*_a: Any, **_k: Any) -> Any:
        return object()

    async def remove_moved(_org: str, _copies: Any, **kw: Any) -> str:
        steps.append(("remove", kw["to_key"]))
        return left

    async def move(_org: str, _key: str, **kw: Any) -> Any:
        steps.append(("move", kw["to_key"]))
        return SimpleNamespace(left="")

    async def mine_again(*_a: Any) -> frozenset[Any]:
        return frozenset()

    async def no_edges(*_a: Any) -> dict[Any, list[LineageEdge]]:
        return {}

    monkeypatch.setattr(dn.decision_gates, "narrowing_keys_ready", keys_ready)
    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", record_ids)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", no_edges)
    monkeypatch.setattr(dn, "active_record", active_record)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    monkeypatch.setattr(dn.decision_moves, "move", move)
    monkeypatch.setattr(dn.decision_moves, "mine_again", mine_again)
    plan = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), "a")
    assert await _move_keeper(_fresh_change(), _read(plan), "a", (3, 1)) == left
    assert steps == [("remove", _UNDER), *([] if left else [("move", _BESIDE)])]


@pytest.mark.parametrize("everywhere", [True, False], ids=["at every key", "the keeper's alone"])
@pytest.mark.parametrize("keeper", ["a", None], ids=["a part keeps the id", "none does"])
async def test_a_run_removes_what_a_move_left_at_keys_no_move_of_it_goes_on_at(
    monkeypatch: pytest.MonkeyPatch, keeper: str | None, everywhere: bool
) -> None:
    """Moves of the decision whole left its rows in the mirror at every key a move may
    write (the decision's own, and under and beside each part's list origin key), or
    under the keeper's list origin key alone. Before it copies a part, the run removes
    every one of them, the keeper's too: a removal by the decision's memory id takes its
    head at every key under the Postgres authority, so the move going on at the keeper's
    key would find a history with no head there. The keeper's key alone is left for its
    move to go on at while a part keeps the decision's id (`_keeper_key`), and removed
    while none does. Fails when a key holding the decision's memory id is left beside one
    removed, or when the keeper's key alone is removed under the move about to go on
    there."""
    other = f"b#{SOURCE_ID}"
    b_under = under_origin(KEY, other)
    b_beside = disambiguated(b_under, item_scope(COLLECTION, MIRROR, other, other))
    read_keys: list[list[str]] = []
    removed: list[str] = []

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {KEY: {"m-1"}}
        read_keys.append(list(keys))
        return {k: {"m-1"} for k in keys if everywhere or k == _UNDER}

    async def no_keys(*_a: Any) -> dict[str, set[str]]:
        return {}

    async def remove_moved(_org: str, _copies: Any, **kw: Any) -> str:
        removed.append(kw["to_key"])
        return ""

    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", no_keys)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", no_keys)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    plan = SplitPlan(
        (_split("r1", "move", "a"), _split("r2", "move", "b")),
        (_part("a", "r1"), _part("b", "r2")),
        keeper="a",
    )
    assert await _moves_left(CHANGE, _read(plan), keeper) == ""
    every = sorted({KEY, _UNDER, _BESIDE, b_under, b_beside})
    want = every if everywhere else [] if keeper else [_UNDER]
    assert (read_keys, removed) == ([every], want)


@pytest.mark.parametrize("b_too", [False, True], ids=["there alone", "and under b's key"])
@pytest.mark.parametrize("keeper", ["b", None], ids=["the new part keeps the id", "none does"])
async def test_a_move_left_under_a_part_gone_from_the_plan_is_removed(
    monkeypatch: pytest.MonkeyPatch, moved_to: set[str], keeper: str | None, b_too: bool
) -> None:
    """A run moved the decision whole as the part of `a` and stopped, its copy's removal
    not confirmed, under `a`'s list origin; `a`'s item then left the plan (it is gone, or
    no longer supports the decision), and the next run's plan holds the part of `b`, under
    whose key a later move may have stopped too. Fails when the rows the stopped move left
    stay under `a`'s key, which no part of the plan derives: the mirror then holds the
    decision's memory id while the collection does, and once the decision moves, at two
    keys. The key of the part that keeps the id, which its move goes on at
    (`_keeper_key`), is left to it only while no other key holds the decision's rows."""
    other = f"b#{SOURCE_ID}"
    b_under = under_origin(KEY, other)
    b_beside = disambiguated(b_under, item_scope(COLLECTION, MIRROR, other, other))
    moved_to.update({_UNDER, b_under} if b_too else {_UNDER})
    removed: list[str] = []

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {KEY: {"m-1"}}
        return {k: {"m-1"} for k in keys if k in moved_to}

    async def no_keys(*_a: Any) -> dict[str, set[str]]:
        return {}

    async def remove_moved(_org: str, _copies: Any, **kw: Any) -> str:
        removed.append(kw["to_key"])
        return ""

    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", no_keys)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", no_keys)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    plan = SplitPlan((_split("r1", "move", "b"),), (_part("b", "r1"),), keeper="b")
    assert await _moves_left(CHANGE, _read(plan), keeper) == ""
    assert removed == (sorted({_UNDER, b_under}) if b_too else [_UNDER])
    assert b_beside not in removed


@pytest.mark.parametrize(
    ("latest", "staying", "link"),
    [
        ("r2", {"r1", "r2"}, (MIRROR, "restates", COLLECTION)),
        # r2 was to be stated again but could not be: it left, and the copy said later.
        ("r2", {"r1"}, (MIRROR, "revises", COLLECTION)),
        ("r1", {"r2"}, (COLLECTION, "revises", MIRROR)),
    ],
)
async def test_a_copy_joins_by_what_stayed(
    monkeypatch: pytest.MonkeyPatch, latest: str, staying: set[str], link: tuple[str, ...]
) -> None:
    linked: list[tuple[str, str, str]] = []

    async def link_scope(_org: str, namespace: str, _key: str, scope_link: Any) -> None:
        target = scope_link.to_address.removeprefix("decision:").split("/", 1)[0]
        linked.append((namespace, scope_link.relation, target))

    monkeypatch.setattr(dn.decision_lineage_links, "link_scope", link_scope)
    plan = SplitPlan((), (), keeper=None)
    read = _read(plan, versions=[_version("r1", 1), _version("r2", 2)])
    await dn._join(CHANGE, read, _part("a", latest), f"{KEY}~a", staying)
    assert linked == [link]


@pytest.mark.parametrize("supported", [True, False], ids=["edges", "none"])
async def test_nothing_is_split_before_every_server_reads_a_scoped_key(
    monkeypatch: pytest.MonkeyPatch, supported: bool
) -> None:
    """Before the scope gate opens, a run reads only whether a decision holds a live or
    kept edge from the source's documents, one key at most: one does, and the run
    answers `waiting`, which holds the source's copies; none does, and it answers as a
    run that left nothing, so a source with no decision to split is not held."""
    asked: list[Any] = []

    async def not_ready() -> bool:
        return False

    async def unexpected(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("read before the gate")

    async def mirror_of() -> str:
        raise AssertionError("mirror made before the gate")

    async def source_keys(
        org: str, namespace: str, source: str, states: Any, *, limit: int
    ) -> list[str]:
        asked.append((org, namespace, source, sorted(states), limit))
        return [KEY] if supported else []

    monkeypatch.setattr(dn.decision_gates, "scope_ready", not_ready)
    monkeypatch.setattr(dn.decision_moves, "narrowing_of", unexpected)
    monkeypatch.setattr(dn.decision_moves, "retire_unreviewed", unexpected)
    monkeypatch.setattr(dn.leases, "take", unexpected)
    monkeypatch.setattr(dn.store, "source_keys", source_keys)
    out = await dn.narrow(
        "acme",
        collection=COLLECTION,
        mirror_of=mirror_of,
        source_name="drive",
        source_id=SOURCE_ID,
        change_id="c",
        spent=lambda: False,
    )
    assert out == dn.Narrowed(waiting=supported)
    assert asked == [("acme", COLLECTION, "drive", ["kept", "live"], 1)]


@pytest.fixture
def narrowing(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`narrow` with its reads replaced: the decisions read (`reads`) and those found
    whose versions read none (`unread`), each a person stands behind unless `frozen` names
    it with '', the mirrors made, the unreviewed ones retired whole (`unreviewed`, with whether the run's time was spent then) and those
    another source supports (`shared`, likewise), the splits started, and each decision's
    outcome and the documents its split leaves unasked (`unasked`) by key, and those the
    shared retire leaves unasked (`shared_unasked`). A person stood behind
    `decision:since` after the run's read."""
    held: dict[str, Any] = {
        "reads": {},
        "frozen": {},
        "unread": [],
        "made": [],
        "unreviewed": [],
        "shared": [],
        "started": [],
        "outcomes": {},
        "unasked": {},
        "shared_unasked": [],
    }

    async def ready() -> bool:
        return True

    async def narrowing_of(*_a: Any) -> tuple[dict[str, str], dict[str, Any]]:
        found = {
            k: Found(r.head, r.edges, held["frozen"].get(k, "pinned"))
            for k, r in held["reads"].items()
        }
        unread: Any = SimpleNamespace(memory_id="m-u")
        found |= {k: Found(unread, [], held["frozen"].get(k, "pinned")) for k in held["unread"]}
        unreviewed = {"decision:gone": "m-gone", "decision:held": "m-held", "decision:since": "m-s"}
        return unreviewed, found

    async def retire(
        _org: str, _ns: str, _source: str, ids: dict[str, str], *, spent: Any
    ) -> tuple[list[str], dict[str, str]]:
        held["unreviewed"].append((dict(ids), spent()))
        return ["decision:gone"], {"decision:held": "left", "decision:since": "kept"}

    async def retire_shared(
        _org: str, _ns: str, _source: str, ids: dict[str, str], *, spent: Any, unasked: set[Any]
    ) -> tuple[list[str], dict[str, str]]:
        held["shared"].append((dict(ids), spent()))
        unasked.update(held["shared_unasked"])
        return sorted(ids), {}

    async def read(*_a: Any) -> dict[str, Any]:
        return held["reads"]

    async def schema(*_a: Any) -> None:
        return None

    async def narrow_one(change: Any, read: Any) -> Any:
        held["started"].append(read.memory_key)
        change.unasked.update(held["unasked"].get(read.memory_key, ()))
        outcome = held["outcomes"][read.memory_key]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def take(name: str, **_k: Any) -> Any:
        held["leases"].append(name)
        return held["lease"]

    held["leases"], held["lease"] = [], SimpleNamespace(renewed=_lease)
    monkeypatch.setattr(dn.decision_gates, "scope_ready", ready)
    monkeypatch.setattr(dn.leases, "take", take)
    monkeypatch.setattr(dn.decision_moves, "retire_unreviewed", retire)
    monkeypatch.setattr(dn.decision_moves, "narrowing_of", narrowing_of)
    monkeypatch.setattr(dn.decision_moves, "retire_shared", retire_shared)
    monkeypatch.setattr(dn, "_read", read)
    monkeypatch.setattr(dn, "ensure_kind_schema", schema)
    monkeypatch.setattr(dn, "_narrow_one", narrow_one)
    return held


async def _narrow(held: dict[str, Any], *, spent: bool = False) -> dn.Narrowed:
    async def mirror_of() -> str:
        held["made"].append(MIRROR)
        return MIRROR

    return await dn.narrow(
        "acme",
        collection=COLLECTION,
        mirror_of=mirror_of,
        source_name="drive",
        source_id=SOURCE_ID,
        change_id="c",
        spent=lambda: spent,
    )


async def test_each_decision_is_reported_by_what_its_split_did(
    narrowing: dict[str, Any],
) -> None:
    """Each decision is named by what its split did, one that waits on a mirror row no
    record states as `unrecorded`."""
    moving = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper="a")
    keys = [
        "decision:kept",
        "decision:moved",
        "decision:busy",
        "decision:broken",
        "decision:unrecorded",
    ]
    narrowing["reads"] = {k: dataclasses.replace(_read(moving), memory_key=k) for k in keys}
    narrowing["outcomes"] = {
        "decision:kept": ("split", ""),
        "decision:moved": ("moved", ""),
        "decision:busy": ("none", "busy"),
        "decision:broken": RuntimeError("the store refused"),
        "decision:unrecorded": ("none", dn.UNRECORDED),
    }
    out = await _narrow(narrowing)
    assert narrowing["made"] == [MIRROR]
    assert narrowing["leases"] == [f"decision_narrowing:acme:{COLLECTION}:drive"]
    assert (out.retired, out.split, out.moved) == (
        ["decision:gone"],
        ["decision:kept"],
        ["decision:moved"],
    )
    assert out.left == {
        "decision:held": "left",
        "decision:since": "kept",
        "decision:busy": "busy",
        "decision:broken": "failed",
        "decision:unrecorded": "unrecorded",
    }
    unreviewed = {"decision:gone": "m-gone", "decision:held": "m-held", "decision:since": "m-s"}
    assert narrowing["unreviewed"] == [(unreviewed, False)]


async def test_a_run_counts_each_document_its_splits_left_unasked_once(
    narrowing: dict[str, Any],
) -> None:
    """Fails when the run's count of other sources' documents left unasked beside a purge
    not confirmed, or by an ask that did not reach them, misses one, or counts twice a
    document two decisions' purges, or a retire and a purge, left."""
    moving = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper="a")
    keys = ["decision:a", "decision:b"]
    narrowing["reads"] = {k: dataclasses.replace(_read(moving), memory_key=k) for k in keys}
    narrowing["outcomes"] = dict.fromkeys(keys, ("none", "purging"))
    narrowing["unasked"] = {"decision:a": [WIDE, (COLLECTION, "wiki/x")], "decision:b": [WIDE]}
    wrote = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    narrowing["reads"]["decision:wrote"] = dataclasses.replace(
        _read(wrote), memory_key="decision:wrote"
    )
    narrowing["frozen"] = {"decision:wrote": ""}
    narrowing["shared_unasked"] = [WIDE, (COLLECTION, "wiki/y")]
    out = await _narrow(narrowing)
    assert narrowing["shared"] == [({"decision:wrote": "m-1"}, False)]
    assert out.unasked == 3
    assert {k: out.left[k] for k in keys} == dict.fromkeys(keys, "purging")


async def test_no_mirror_is_made_when_no_kept_decision_is_split(
    narrowing: dict[str, Any],
) -> None:
    unaffected = SplitPlan((_split("r1", "stay"),), (), keeper=None)
    narrowing["reads"] = {
        "decision:kept": dataclasses.replace(_read(unaffected), memory_key="decision:kept")
    }
    out = await _narrow(narrowing)
    assert narrowing["made"] == [] and (out.split, out.moved) == ([], [])


async def test_no_retire_or_split_starts_once_the_runs_time_is_spent(
    narrowing: dict[str, Any],
) -> None:
    """Each kept decision whose split has not started when the run's time is spent is
    left `later`, for the next run: none is started, so none is cut part way. The retires
    are handed the same bound (`decision_moves`, which starts none past it)."""
    moving = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper="a")
    wrote = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    keys = ["decision:a", "decision:b"]
    narrowing["reads"] = {k: dataclasses.replace(_read(moving), memory_key=k) for k in keys}
    narrowing["reads"]["decision:wrote"] = dataclasses.replace(
        _read(wrote), memory_key="decision:wrote"
    )
    narrowing["frozen"] = {"decision:wrote": ""}
    out = await _narrow(narrowing, spent=True)
    assert narrowing["started"] == [] and (out.split, out.moved) == ([], [])
    assert [spent for _ids, spent in narrowing["unreviewed"] + narrowing["shared"]] == [True] * 2
    assert out.left == {
        "decision:held": "left",
        "decision:since": "kept",
        "decision:a": "later",
        "decision:b": "later",
    }


async def test_an_unreviewed_decision_another_source_supports_retires_when_an_item_wrote_it(
    narrowing: dict[str, Any],
) -> None:
    """An unreviewed decision another source supports retires, never split, so the
    collection keeps none of an item's words, when an item wrote a version the other source
    keeps live, when a later version only an item supports would move, or when its versions
    read none, so which of them an item gave is not known; one whose version the item only
    supports, in the other source's words, is left as it is. A document the retire's ask
    did not reach is counted, with no split to run."""
    wrote = SplitPlan((_split("r1", "rederive", "a", wide=(WIDE,)),), (_part("a", "r1"),), "a")
    revised = SplitPlan(
        (_split("r1", "stay", wide=(WIDE,)), _split("r2", "move", "a")), (_part("a", "r2"),), None
    )
    supports = SplitPlan((_split("r1", "stay", "a", wide=(WIDE,)),), (_part("a", "r1"),), None)
    plans = {"decision:wrote": wrote, "decision:revised": revised, "decision:supports": supports}
    narrowing["reads"] = {k: dataclasses.replace(_read(p), memory_key=k) for k, p in plans.items()}
    narrowing["unread"] = ["decision:unread"]
    narrowing["frozen"] = dict.fromkeys([*plans, "decision:unread"], "")
    narrowing["shared_unasked"] = [WIDE]
    out = await _narrow(narrowing)
    shared = {"decision:revised": "m-1", "decision:unread": "m-u", "decision:wrote": "m-1"}
    assert narrowing["shared"] == [(shared, False)]
    assert out.retired == ["decision:gone", *sorted(shared)]
    assert out.left == {"decision:held": "left", "decision:since": "kept"}
    assert out.unasked == 1
    assert (narrowing["started"], narrowing["made"]) == ([], [])


async def test_a_kept_decision_whose_versions_read_none_is_left_for_a_person(
    narrowing: dict[str, Any],
) -> None:
    """A decision a person stands behind that the run's read of the lineage found whose
    versions read none, the extractor holding no active record of it, keeps the source's
    edges: it is named `unread`, never passed over as though nothing were left, and no
    rerun splits it until a record of it is written, so it is final, as a decision left
    for a person is, never holding the copies or running the owed split each scan."""
    narrowing["unread"] = ["decision:unread"]
    out = await _narrow(narrowing)
    assert out.left == {
        "decision:held": "left",
        "decision:since": "kept",
        "decision:unread": "unread",
    }
    assert narrowing["started"] == [] and narrowing["shared"] == []
    left = dn.Narrowed(left={"decision:unread": "unread"})
    assert left.final and not left.rerun_may_split and not left.settled


@pytest.mark.parametrize(
    ("left", "final"),
    [
        ({"decision:a": "edited", "decision:b": "refused", "decision:c": "unread"}, True),
        ({"decision:a": "edited", "decision:b": "busy"}, False),
        ({}, False),
    ],
    ids=["only final reasons", "one a rerun may split", "none left"],
)
async def test_a_run_is_final_only_when_each_decision_left_waits_for_a_person(
    left: dict[str, str], final: bool
) -> None:
    """Fails when a run is read as final, or as settled, while it left a decision, one
    left for a person included, so the split stops being owed and its count with it."""
    assert dn.Narrowed(left=left).final is final
    assert dn.Narrowed(left=left).settled is (not left)
    assert not dn.Narrowed(waiting=True).settled and not dn.Narrowed(running=True).settled


async def test_a_run_that_finds_another_holding_the_source_does_nothing(
    narrowing: dict[str, Any],
) -> None:
    """Two runs of a source's split, the switch's and its retirement's, never work on its
    decisions at once: the second reads and writes nothing and answers `running`."""
    narrowing["lease"] = None
    out = await _narrow(narrowing)
    assert out == dn.Narrowed(running=True) and narrowing["made"] == []


def _preview_reads(*keys: str) -> dict[str, Any]:
    """The kept decisions `keys`, each with one version that moves: `decision:removed`
    carries a removal entry (`restricted`), `decision:high` is sensitive."""
    moving = SplitPlan((_split("r1", "move", "a"),), (_part("a", "r1"),), keeper="a")
    versions = [
        SimpleNamespace(
            version_id="r1", proposal=False, status="active", texts={"scenario": "retry storage"}
        )
    ]
    return {
        k: dataclasses.replace(
            _read(moving, versions),
            memory_key=k,
            head=SimpleNamespace(
                memory_id=f"m-{k}",
                namespace=COLLECTION,
                reach_removed=["restricted"] if k == "decision:removed" else [],
                sensitivity="high" if k == "decision:high" else "",
            ),
        )
        for k in keys
    }


def _previewed(
    monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any], unheld: tuple[str, ...]
) -> list[str]:
    """`dn.preview`'s reads stubbed to find `reads`, under a scope of the collection that
    leaves out the rows carrying an entry of `unheld`; the reads it made, in order."""
    made: list[str] = []

    async def narrowing_preview(*_a: Any) -> tuple[Any, dict[str, Found]]:
        made.append("lineage")
        found = {k: Found(r.head, r.edges, "pinned") for k, r in reads.items()}
        return dn.MoveCounts(len(found), 0), found

    async def read(*_a: Any) -> dict[str, Any]:
        made.append("versions")
        return reads

    async def scope(_org: str, targets: Any) -> Any:
        made.append("scope")
        return dn.label_scope.LabelScope(
            targets=tuple(targets), unheld={COLLECTION: unheld} if unheld else {}
        )

    monkeypatch.setattr(dn.decision_moves, "narrowing_preview", narrowing_preview)
    monkeypatch.setattr(dn, "_read", read)
    monkeypatch.setattr(dn.label_scope, "scope", scope)
    return made


@pytest.mark.parametrize("decision", ["absent", "hidden"])
async def test_a_preview_counts_and_lists_nothing_for_a_caller_whose_labels_leave_a_row_out(
    monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Two worlds that differ only in a kept decision carrying a removal entry the caller
    does not hold. Fails when the preview counts or lists that decision (move 2 and its key
    in one world, move 1 in the other), or reads the lineage before deciding: the scope,
    which leaves a row of the collection out in both worlds, decides it first."""
    keys = ["decision:open", *(["decision:removed"] if decision == "hidden" else [])]
    made = _previewed(monkeypatch, _preview_reads(*keys), unheld=("restricted",))
    assert await dn.preview("acme", COLLECTION, "drive") is None
    assert made == ["scope"]


async def test_a_preview_for_a_caller_served_every_row_keeps_no_scenario_of_a_sensitive_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller whose scope serves every row of the collection is answered the
    scenario of a sensitive decision, or not answered a decision's count, key or record
    ids."""
    _previewed(monkeypatch, _preview_reads("decision:open", "decision:high"), unheld=())
    assert await dn.preview("acme", COLLECTION, "drive") == (
        dn.MoveCounts(2, 0),
        [
            dn.Affected("decision:high", "", ("r1",), (), ()),
            dn.Affected("decision:open", "retry storage", ("r1",), (), ()),
        ],
    )


async def test_a_settle_judges_the_changes_cap_under_its_lock(
    leased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The room under the change's cap is read and taken under the change's lock, so the
    decisions one run settles at once never queue past it together."""
    change = dn._Change("acme", COLLECTION, MIRROR, "drive", SOURCE_ID, "narrowed:s:2")
    plan = SplitPlan(
        (_split("r1", "rederive", "a", wide=(WIDE,)), _split("r2", "stay")),
        (_part("a", "r1"),),
        keeper=None,
    )
    read = _read(plan)
    leased["fresh"] = read
    locked: list[bool] = []
    moved: list[Any] = []

    async def for_change(*_a: Any, **_k: Any) -> Any:
        locked.append(change.queueing.locked())
        return decision_rederive.Queueing("c", T0, {}, {"r1": "cap"}, on_fail="move")

    def narrowing_plan(*_a: Any, **kw: Any) -> Any:
        moved.append(kw["moved"])
        raise PreconditionFailedError("the record moved")

    monkeypatch.setattr(dn.decision_rederive, "for_change", for_change)
    monkeypatch.setattr(dn, "narrowing_plan", narrowing_plan)
    assert await dn._settle(change, read, (3, 1)) == ("changed", frozenset())
    assert (locked, moved) == ([True], [frozenset({"r1"})])
    assert not change.queueing.locked()


def _edge(
    source_uri: str = "drive/a", *record_ids: str, quoted: tuple[str, ...] = ("",)
) -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=extractor_key(COLLECTION, KEY),
        doc_namespace=COLLECTION,
        source_uri=source_uri,
        memory_id="m-1",
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=tuple(
            Quote(f"We retry ({rid or 'any'}).", None, "", None, None, None, "", record_id=rid)
            for rid in quoted
        ),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name="drive",
        version=5,
        record_ids=record_ids,
    )


async def test_an_edge_naming_none_of_the_copys_versions_is_not_copied() -> None:
    """An edge that names only a proposal would read, with no version named, as
    supporting the copy's active version; one that names no version supports the active
    one as before; one that names a copied version names its copy, and keeps its quote
    and the untagged one, but not the proposal's quote, which, untagged, would read as
    the active version's words."""
    target = extractor_key(MIRROR, f"{KEY}~a")
    ids = {"r1": "c1"}
    assert dn._copied_edge(_edge("drive/a", "p1"), target, "m-2", "a", ids) is None
    assert dn._copied_edge(_edge("drive/a", quoted=("p1",)), target, "m-2", "a", ids) is None
    untagged = dn._copied_edge(_edge("drive/a"), target, "m-2", "a", ids)
    assert untagged is not None and untagged.record_ids == ()
    edge = _edge("drive/a", "r1", "p1", quoted=("r1", "p1", ""))
    named = dn._copied_edge(edge, target, "m-2", "a", ids)
    assert named is not None
    assert (named.key, named.memory_id, named.scope, named.record_ids) == (
        target,
        "m-2",
        "a",
        ("c1",),
    )
    assert [(q.record_id, q.text) for q in named.quotes] == [
        ("c1", "We retry (r1)."),
        ("", "We retry (any)."),
    ]


def _record(rid: str, key: str, hours: float, outcome: str, **fields: Any) -> KindRecord:
    at = (T0 + timedelta(hours=hours)).replace(tzinfo=None)
    body = {"category": "storage", "scenario": "retries", "outcome": outcome, **fields}
    return KindRecord(key, EXTRACTOR_WRITER, rid, json.dumps(body), at, valid_at=at)


@dataclass
class _Mirror:
    """The mirror's side of a copy: its records, served heads by key and edges, the write
    that fails (`fail_at`, by how many records it holds), the edges dropped, how many
    times a served head was read (`reads`) and whether the key lookup misses a record at
    the disambiguated key (`missed`), as a replica behind does; the collection's records of
    the decision (`held`) and the memory ids its key held before its head's (`earlier`);
    and whether every live server writes a narrowing's key forms (`keys_ready`, the
    narrowing keys mark)."""

    held: dict[str, KindRecord] = field(default_factory=dict)
    earlier: set[str] = field(default_factory=set)
    records: dict[str, KindRecord] = field(default_factory=dict)
    heads: dict[str, Any] = field(default_factory=dict)
    edges: list[LineageEdge] = field(default_factory=list)
    fail_at: int | None = None
    dropped: list[LineageEdge] = field(default_factory=list)
    reads: int = 0
    missed: bool = False
    keys_ready: bool = True
    # Memory ids the mirror's history holds at a key beside its head's, a key with no head
    # included.
    history: dict[str, set[str]] = field(default_factory=dict)
    # The memory versions of each key, oldest first, with what each row cites
    # (`store.key_citations`), and the keys read so.
    versions: dict[str, list[CitedVersion]] = field(default_factory=dict)
    cited_reads: list[str] = field(default_factory=list)


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    out = _Mirror()

    async def keys_ready() -> bool:
        return out.keys_ready

    async def recorded_key(_org: str, key: str, scope: Any) -> tuple[str, None]:
        # As the write path's lookup: the disambiguated key once the mirror records there.
        moved = disambiguated(key, scope)
        held = not out.missed and any(r.memory_key == moved for r in out.records.values())
        return (moved if held else key), None

    async def records(_org: str, namespace: str, key: str) -> dict[str, KindRecord]:
        if namespace == COLLECTION:
            return dict(out.held)
        assert namespace == MIRROR
        return {r: rec for r, rec in out.records.items() if rec.memory_key == key}

    async def served_head(_org: str, key: Any) -> Any:
        out.reads += 1
        return out.heads.get(key[-1])

    async def copy_version(
        _org: str, namespace: str, key: str, record: dict[str, Any], **kw: Any
    ) -> Any:
        assert namespace == MIRROR
        if out.fail_at == len(out.records):
            raise RuntimeError("the run stopped")
        head = out.heads.get(key)
        if kw["if_match_sha256"] != ("absent" if head is None else head.value):
            raise PreconditionFailedError("the key moved")
        rid = f"c{len(out.records) + 1}"
        at = kw["said_at"].replace(tzinfo=None)
        out.records[rid] = KindRecord(
            key, EXTRACTOR_WRITER, rid, json.dumps(record), at, valid_at=at
        )
        out.heads[key] = SimpleNamespace(
            memory_id="m-copy",
            value=f"served:{rid}",
            content_sha256=_states(record),
            source_resource_id=kw["source_resource_id"],
        )
        _versioned(out, key, _states(record), "m-copy", kw["source_resource_id"])
        return SimpleNamespace(record_id=rid, row={"memory_id": "m-copy", "value": f"served:{rid}"})

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def copied(*_a: Any, **_k: Any) -> bool:
        return True

    async def edges_of(_org: str, keys: list[Any]) -> dict[Any, list[LineageEdge]]:
        return {k: [e for e in out.edges if e.key == k] for k in keys}

    async def drop_edges(_org: str, edges: list[LineageEdge], **_k: Any) -> None:
        out.dropped += edges
        out.edges = [e for e in out.edges if e not in edges]

    async def write_edges(edges: list[LineageEdge]) -> None:
        out.edges += edges

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {k: {HEAD.memory_id, *out.earlier} for k in keys}
        heads = {k: {out.heads[k].memory_id} for k in keys if out.heads.get(k) is not None}
        return {
            k: heads.get(k, set()) | out.history.get(k, set())
            for k in keys
            if k in heads or out.history.get(k)
        }

    async def key_citations(_org: str, namespace: str, key: str) -> list[CitedVersion]:
        assert namespace == MIRROR
        out.cited_reads.append(key)
        return list(out.versions.get(key, []))

    async def record_ids(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        if namespace == COLLECTION:
            return {k: set(out.held) for k in keys}
        at = {k: {r for r, rec in out.records.items() if rec.memory_key == k} for k in keys}
        return {k: rids for k, rids in at.items() if rids}

    monkeypatch.setattr(dn.decision_gates, "narrowing_keys_ready", keys_ready)
    monkeypatch.setattr(dn.store, "key_citations", key_citations)
    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", record_ids)
    monkeypatch.setattr(dn, "recorded_key", recorded_key)
    monkeypatch.setattr(dn, "_records", records)
    monkeypatch.setattr(dn, "_served_head", served_head)
    monkeypatch.setattr(dn, "copy_version", copy_version)
    monkeypatch.setattr(dn, "served_sha256", lambda head: head.value)
    monkeypatch.setattr(dn, "served_row_value", lambda row: row["value"])
    monkeypatch.setattr(dn, "served_content_sha256", lambda value: value)
    monkeypatch.setattr(dn, "carried_pin", nothing)
    monkeypatch.setattr(dn, "stored_label", lambda *_a: None)
    monkeypatch.setattr(dn, "row_label", lambda _row: ((), ()))
    monkeypatch.setattr(dn, "kept_class", lambda *_a: None)
    monkeypatch.setattr(dn.store, "copy_reviews", copied)
    monkeypatch.setattr(dn.decision_review, "project_copied", nothing)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", edges_of)
    monkeypatch.setattr(dn.decision_sources, "drop_edges", drop_edges)
    monkeypatch.setattr(dn.decision_sources, "write_edges", write_edges)
    return out


def _versioned(mirror: _Mirror, key: str, sha: str, memory_id: str, cites: str) -> None:
    """A memory version of `key` in the mirror's history, after the ones there."""
    held = mirror.versions.setdefault(key, [])
    held.append(CitedVersion(len(held) + 1, sha, memory_id, cites))


HEAD = SimpleNamespace(memory_id="m-1", version=3, tags=(), source_resource_id="")
# How a mining of the item's copy in the mirror cites the section it read.
_MINED = f"knowledge:{MIRROR}/drive/a#{SOURCE_ID}#Retries"
HELD = {
    "r1": _record("r1", KEY, 1, "We retry three times."),
    "r2": _record("r2", KEY, 2, "We retry five times."),
}


def _states(record: dict[str, Any] | KindRecord) -> str:
    """The content hash of the row the extractor writes for `record`, which that record's
    statement hashes hold (`_head_unstated`)."""
    fields = json.loads(record.record_json) if isinstance(record, KindRecord) else record
    return sha256_value(memory_value(fields))


def _forked(*rids: str) -> tuple[dn._Read, Part]:
    part = Part("drive/a", rids, (_edge("drive/a", *rids),))
    plan = SplitPlan(tuple(_split(r, "move", "drive/a") for r in rids), (part,), "drive/a")
    read = dn._Read(KEY, HEAD, [], list(part.edges), frozenset(), plan)  # type: ignore[arg-type]
    return read, part


async def _fork_part(
    read: dn._Read, part: Part, target: dn._Target | None = None
) -> tuple[str, str]:
    """`dn._fork` of `part` under CHANGE, from HELD, with what the collection's key held."""
    return await dn._fork(CHANGE, read, part, HELD, target, own=await dn._own(CHANGE, read))


def _copied(mirror: _Mirror) -> list[str]:
    return [json.loads(r.record_json)["outcome"] for r in mirror.records.values()]


async def test_a_copy_cut_off_after_its_first_version_is_finished_by_the_next_run(
    mirror: _Mirror,
) -> None:
    """The run stops after the copy's first version, before its edges: the next run goes
    on from it over its served hash, never refused for the key its own copy holds."""
    read, part = _forked("r1", "r2")
    mirror.fail_at = 1
    with pytest.raises(RuntimeError):
        await _fork_part(read, part)
    assert _copied(mirror) == ["We retry three times."] and mirror.edges == []
    mirror.fail_at = None
    left, fork_key = await _fork_part(read, part)
    assert (left, mirror.dropped) == ("", [])
    assert _copied(mirror) == ["We retry three times.", "We retry five times."]
    (edge,) = mirror.edges
    assert (edge.key, edge.memory_id, edge.record_ids) == (
        extractor_key(MIRROR, fork_key),
        "m-copy",
        ("c1", "c2"),
    )
    item = f"drive/a#{SOURCE_ID}"
    assert all(
        (json.loads(r.record_json)["scope"], json.loads(r.record_json)["origin_item"])
        == (item, item)
        for r in mirror.records.values()
    )
    assert fork_key == under_origin(KEY, item) and edge.scope == item


def _decision_write(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], Any]:
    """The narrowing's copy run through the decision write itself (`decision.copy_version`,
    its row write stood in for) down to the record write, over a recording client: the
    rows written and that client."""
    from server.memory.app import decision
    from server.memory.app import records as records_app
    from server.memory.domain.decision_schema import SCHEMA_FIELDS
    from tests.unit.ch_fake import RecordingCH

    declared = [
        {
            "field_name": f["name"],
            "field_type": f["type"],
            "required": bool(f.get("required")),
            "enum_values": list(f.get("enum_values") or []),
        }
        for f in SCHEMA_FIELDS
    ]
    ch = RecordingCH(strict=False)
    rows: list[Any] = []
    tracked = dn.copy_version

    async def active_schema(org: str, namespace: str, name: str) -> tuple[Any, ...]:
        return "s1", declared, {str(f["field_name"]): f for f in declared}, ""

    async def save(row: Any) -> Any:
        rows.append(row)
        return SimpleNamespace(_row={"memory_id": "m-copy", "value": row.value})

    async def checked(*args: Any, **kw: Any) -> tuple[str, list[str]]:
        return "low", []

    async def no(*args: Any, **kw: Any) -> bool:
        return False

    async def through(org: str, namespace: str, key: str, record: Any, **kw: Any) -> Any:
        await decision.copy_version(org, namespace, key, record, **kw)
        return await tracked(org, namespace, key, record, **kw)

    monkeypatch.setattr(dn, "copy_version", through)
    monkeypatch.setattr(decision, "set_kind_row", save)
    monkeypatch.setattr(decision, "checked_text", checked)
    monkeypatch.setattr(decision, "ensure_kind_schema", no)
    monkeypatch.setattr(decision, "tombstone_kind_records", no)
    monkeypatch.setattr(decision.decision_gates, "revision_ready", no)
    monkeypatch.setattr(
        decision.records, "decision_record_lock", lambda *_a: contextlib.nullcontext()
    )
    monkeypatch.setattr(records_app, "_active_schema", active_schema)
    monkeypatch.setattr(records_app, "get_client", lambda: ch)
    return rows, ch


async def test_a_copy_of_a_version_that_stores_a_refused_value_reaches_the_record_write(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part's version stores values its fields refuse. The narrowing copies it through
    the decision write itself (`decision.copy_version`, its row write stood in for) down
    to the record write, over a recording client: one row write, then a record with
    those fields `absent`, its other values as stored and the item's address as its
    scope. Fails when the copy is refused for a stored value, which leaves the decision
    never copied, or stores one."""
    rows, ch = _decision_write(monkeypatch)
    held = {
        "r1": _record(
            "r1",
            KEY,
            1,
            "We retry three times.",
            reasoning="Two were too few",
            confidence="inf",
            run_id="r\ud800",
        )
    }
    read, part = _forked("r1")
    own = await dn._own(CHANGE, read)
    assert (await dn._fork(CHANGE, read, part, held, own=own))[0] == ""
    assert len(rows) == 1
    (record,) = ch.inserted("loom.memory_records")
    stored = json.loads(record["record_json"])
    assert (stored["confidence"], stored["run_id"]) == (None, None)
    assert (stored["outcome"], stored["reasoning"]) == ("We retry three times.", "Two were too few")
    assert stored["scope"] == stored["origin_item"] == f"drive/a#{SOURCE_ID}"
    states = {f["field_name"]: f["value_state"] for f in ch.inserted("loom.memory_record_fields")}
    assert (states["confidence"], states["run_id"]) == ("absent", "absent")
    assert (states["outcome"], states["scope"]) == ("value", "value")


async def test_a_copy_over_a_refused_success_or_category_keeps_the_copied_rows_tags(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrowing's copy is written with the tags of the row it copies. Over a version
    whose `success` and `category` their fields refuse, the copy stores both `absent`
    and its row keeps the success and category tags of the copied row. Fails when the
    copy drops or adds a tag."""
    rows, ch = _decision_write(monkeypatch)
    tags = ("decision", "decision:category:storage", "decision:outcome-known", "decision:success")
    held = {
        "r1": _record(
            "r1", KEY, 1, "We retry three times.", category="sto\ud800rage", success="maybe"
        )
    }
    read, part = _forked("r1")
    read = dataclasses.replace(read, head=SimpleNamespace(**(vars(HEAD) | {"tags": tags})))
    own = await dn._own(CHANGE, read)
    assert (await dn._fork(CHANGE, read, part, held, own=own))[0] == ""
    (row,) = rows
    assert row.tags == list(tags)
    (record,) = ch.inserted("loom.memory_records")
    stored = json.loads(record["record_json"])
    assert (stored["success"], stored["category"]) == (None, None)


async def test_a_copy_its_part_outgrew_gains_the_new_version_and_its_edge_names_it(
    mirror: _Mirror,
) -> None:
    """A run copies the part's one version, then leaves the decision `changed`; its
    item's edge then supports a version mined since. The next run copies that version
    over the copy and rewrites the edge to name both, so the collection's purge of it
    leaves it in the mirror."""
    read, part = _forked("r1")
    assert (await _fork_part(read, part))[0] == ""
    (first,) = mirror.edges
    assert first.record_ids == ("c1",)
    read, part = _forked("r1", "r2")
    assert (await _fork_part(read, part))[0] == ""
    assert _copied(mirror) == ["We retry three times.", "We retry five times."]
    assert mirror.dropped == [first]
    (edge,) = mirror.edges
    assert edge.record_ids == ("c1", "c2")


async def test_a_repeat_over_a_whole_copy_writes_nothing_again(mirror: _Mirror) -> None:
    read, part = _forked("r1", "r2")
    assert (await _fork_part(read, part))[0] == ""
    edges = list(mirror.edges)
    assert (await _fork_part(read, part))[0] == ""
    assert len(mirror.records) == 2 and mirror.edges == edges and mirror.dropped == []


@pytest.mark.parametrize(
    ("hours", "outcome"),
    [(1, "We keep one replica."), (2, "We retry five times.")],
    ids=["another decision", "a copy the part no longer starts with"],
)
async def test_a_key_holding_anything_else_refuses_the_copy(
    mirror: _Mirror, hours: float, outcome: str
) -> None:
    """The copy's key holds another decision's version, or a copy whose first version the
    part no longer starts with: nothing is written over it."""
    read, part = _forked("r1", "r2")
    mirror.records["x1"] = _record("x1", under_origin(KEY, f"drive/a#{SOURCE_ID}"), hours, outcome)
    mirror.heads[under_origin(KEY, f"drive/a#{SOURCE_ID}")] = SimpleNamespace(
        memory_id="m-other", value="served:x1", source_resource_id=""
    )
    assert await _fork_part(read, part) == ("refused", "")
    assert list(mirror.records) == ["x1"] and mirror.edges == []


@pytest.mark.parametrize("lookup", ["found", "missed"])
@pytest.mark.parametrize(
    "mined",
    ["served", "retired first", "edge dropped since", "withdrawn since", "records gone since"],
)
async def test_a_key_holding_what_the_mirror_mined_from_the_items_copy_takes_the_copy_beside_it(
    mirror: _Mirror, mined: str, lookup: str
) -> None:
    """A split run after the copies retired finds at the part's key the decision the
    mirror mined from the item's copy, whose list names no origin, served or retired by
    the cascade, which keeps its records and turns its edge `retired`. Fails when the copy
    is refused, which leaves the part's versions readable to the whole collection, when it
    is written over the mined decision, or when a repeat does not find it again, whether
    or not the key lookup finds the copy's records and whatever mining did to the mined
    decision since: a copy made a second time at the part's key, or a repeat refused, a
    reason no rerun changes."""
    read, part = _forked("r1", "r2")
    mirror.missed = lookup == "missed"
    item = f"drive/a#{SOURCE_ID}"
    mined_key = under_origin(KEY, item)
    retired = mined == "retired first"
    mirror.records["x1"] = _record("x1", mined_key, 3, "We retry twice.")
    # The cascade's retire tombstones the row, which then serves no head.
    served = SimpleNamespace(memory_id="m-mined", value="served:x1", source_resource_id=_MINED)
    mirror.heads[mined_key] = None if retired else served
    mined_edge = dataclasses.replace(
        _edge(item, "x1"),
        key=extractor_key(MIRROR, mined_key),
        doc_namespace=MIRROR,
        memory_id="m-mined",
        state="retired" if retired else "live",
    )
    mirror.edges.append(mined_edge)
    beside = disambiguated(mined_key, item_scope(COLLECTION, MIRROR, item, item))
    assert await _fork_part(read, part) == ("", beside)
    assert [r.memory_key for r in mirror.records.values()] == [mined_key, beside, beside]
    assert _copied(mirror) == ["We retry twice.", "We retry three times.", "We retry five times."]
    if mined == "edge dropped since":
        mirror.edges.remove(mined_edge)
    if mined in ("withdrawn since", "records gone since"):
        mirror.heads[mined_key] = None
    if mined == "records gone since":
        del mirror.records["x1"]
    records, edges = dict(mirror.records), list(mirror.edges)
    assert await _fork_part(read, part) == ("", beside)
    assert (mirror.records, mirror.edges, mirror.dropped) == (records, edges, [])


async def test_a_key_the_key_lookup_disambiguated_is_the_parts_whatever_it_holds(
    mirror: _Mirror,
) -> None:
    """The write path's key lookup names the part's disambiguated key, where the mirror
    mined the item's copy. Fails when the copy goes to a key disambiguated twice rather
    than being refused there."""
    read, part = _forked("r1", "r2")
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under_origin(KEY, item), item_scope(COLLECTION, MIRROR, item, item))
    mirror.records["x1"] = _record("x1", beside, 3, "We retry twice.")
    mirror.heads[beside] = SimpleNamespace(
        memory_id="m-mined", value="served:x1", source_resource_id=_MINED
    )
    mined_edge = dataclasses.replace(
        _edge(item, "x1"),
        key=extractor_key(MIRROR, beside),
        doc_namespace=MIRROR,
        memory_id="m-mined",
    )
    mirror.edges.append(mined_edge)
    assert await _fork_part(read, part) == ("refused", "")
    assert list(mirror.records) == ["x1"] and mirror.edges == [mined_edge]


def _key_beside() -> str:
    """The key the key lookup chooses for the copy of the part of `drive/a` once the
    mirror records a decision there (`recorded_key`): the key under the part's list origin,
    disambiguated by the item's scope."""
    item = f"drive/a#{SOURCE_ID}"
    return disambiguated(under_origin(KEY, item), item_scope(COLLECTION, MIRROR, item, item))


def _empty(mirror: _Mirror) -> None:
    mirror.records.clear()
    mirror.heads.clear()
    mirror.edges.clear()
    mirror.versions.clear()


async def _switch_answers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    split: Callable[..., Awaitable[dn.Narrowed]],
) -> tuple[list[str], list[str]]:
    """The notes the switch's own run answers (`assigned_sources._narrow_decisions`), its
    split being `split`, and the log lines written while it runs."""
    monkeypatch.setattr(source_narrowing, "split_decisions", split)
    caplog.clear()
    with caplog.at_level(logging.DEBUG), degradations.scoped() as noted:
        await assigned_sources._narrow_decisions(SimpleNamespace(), T0.isoformat())  # type: ignore[arg-type]
    return [str(n) for n in noted], [r.getMessage() for r in caplog.records]


async def test_a_copy_a_mirror_row_refuses_is_named_in_no_switch_answer(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The key the lookup chose for the part holds the decision the mirror mined from the
    item's copy (`_mined_at`), a row only the item's list reads, so an admin of the
    collection may not be admitted to it: the copy is refused there and the decision stays
    as it is. Fails when the switch's note names the refused decision, or differs, beside
    another decision left `edited`, from the note of a run with no such row, which copies
    the part and splits the decision; or when the refused decision left alone is noted
    otherwise than one left `busy`."""
    read, part = _forked("r1", "r2")
    _mined_at(mirror, _key_beside(), edge=True)
    why, _ = await _fork_part(read, part)
    assert why == "refused" and list(mirror.records) == ["x1"]
    edited = "decision:edited"

    async def notes(out: dn.Narrowed) -> list[str]:
        async def split(*_a: Any) -> dn.Narrowed:
            return out

        return (await _switch_answers(monkeypatch, caplog, split))[0]

    hidden = await notes(dn.Narrowed(left={KEY: why, edited: "edited"}))
    alone = await notes(dn.Narrowed(left={KEY: why}))
    # The same copy in a mirror with no such row: the part is copied and the decision split.
    _empty(mirror)
    assert (await _fork_part(read, part))[0] == ""
    without = await notes(dn.Narrowed(split=[KEY], left={edited: "edited"}))
    busy = await notes(dn.Narrowed(left={KEY: "busy"}))
    noted = [f"knowledge.source.worker_assign: decisions_left (edited: {edited})"]
    assert hidden == without == noted
    assert alone == busy == ["knowledge.source.worker_assign: decisions_left"]


async def test_a_run_a_mirror_row_refuses_answers_and_logs_as_one_with_no_such_row(
    mirror: _Mirror,
    runs: _Runs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The narrowing's own run (`_narrow`, each kept decision through `_narrow_one`) over
    three kept decisions and an unreviewed one: one with a version that stays whose part's
    copy key holds the decision the mirror mined from the item's copy (`_mined_at`), one
    whose split would lose a writer's own edit, one whose review read fails, which the run
    logs, and an unreviewed one another source supports, retired, whose document the run
    could not ask to be mined again. Fails when the switch's notes (`decisions_left`,
    `documents_unasked`) or the log lines differ from those of the same run over a mirror
    with no such row, where the first decision is copied and split."""
    edited, failing, shared = "decision:edited", "decision:failing", "decision:shared"
    heads = {
        KEY: HEAD,
        edited: SimpleNamespace(memory_id="m-e", version=3, tags=(), source_resource_id=""),
        failing: SimpleNamespace(memory_id="m-f", version=3, tags=(), source_resource_id=""),
    }
    part = Part("drive/a", ("r2",), (_edge("drive/a", "r2"),))
    plan = SplitPlan((_split("r1", "stay"), _split("r2", "move", "drive/a")), (part,), None)
    reads = {k: dn._Read(k, h, [], list(part.edges), frozenset(), plan) for k, h in heads.items()}  # type: ignore[arg-type]
    found = {k: Found(h, list(part.edges), frozen="pinned") for k, h in heads.items()}  # type: ignore[arg-type]
    found[shared] = Found(SimpleNamespace(memory_id="m-s"), [])  # type: ignore[arg-type]
    mirror.held = dict(HELD)
    other_doc = (COLLECTION, "wiki/other")

    async def narrowing_of(*_a: Any) -> tuple[dict[str, Any], dict[str, Found]]:
        return {}, found

    async def retire_unreviewed(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return [], {}

    async def retire_shared(
        _org: str, _ns: str, _src: str, ids: dict[str, str], **kw: Any
    ) -> tuple[list[str], dict[str, str]]:
        kw["unasked"].add(other_doc)  # its ask did not reach the document
        return sorted(ids), {}

    async def read_kept(*_a: Any) -> dict[str, dn._Read]:
        return dict(reads)

    async def reviewed_state(_org: str, _ns: str, memory_id: str) -> tuple[int, int]:
        if memory_id == "m-f":
            raise RuntimeError("the review read failed")
        return 3, 1

    async def edits(_change: Any, read: dn._Read) -> tuple[bool, bool]:
        return read.memory_key == edited, read.memory_key == edited

    async def no_schema(*_a: Any) -> None:
        return None

    async def mirror_of() -> str:
        return MIRROR

    monkeypatch.setattr(decision_moves, "narrowing_of", narrowing_of)
    monkeypatch.setattr(decision_moves, "retire_unreviewed", retire_unreviewed)
    monkeypatch.setattr(decision_moves, "retire_shared", retire_shared)
    monkeypatch.setattr(dn, "_read", read_kept)
    monkeypatch.setattr(dn, "ensure_kind_schema", no_schema)
    monkeypatch.setattr(decision_review, "reviewed_state", reviewed_state)
    monkeypatch.setattr(dn, "_edits", edits)
    narrowed: list[dn.Narrowed] = []

    async def split(*_a: Any) -> dn.Narrowed:
        narrowed.append(
            await dn._narrow(
                "acme", COLLECTION, mirror_of, "drive", SOURCE_ID, "narrowed:s:2", lambda: False
            )
        )
        return narrowed[-1]

    _mined_at(mirror, _key_beside(), edge=True)
    hidden = await _switch_answers(monkeypatch, caplog, split)
    assert list(mirror.records) == ["x1"] and runs.steps == []
    _empty(mirror)
    without = await _switch_answers(monkeypatch, caplog, split)
    assert runs.steps == ["settle", f"join {under_origin(KEY, f'drive/a#{SOURCE_ID}')}"]
    assert [(r.retired, r.split, r.left, r.unasked) for r in narrowed] == [
        ([shared], [], {edited: "edited", failing: "failed", KEY: "refused"}, 1),
        ([shared], [KEY], {edited: "edited", failing: "failed"}, 1),
    ]
    assert hidden[1] == without[1], "a log line differs between the two runs"
    notes = [
        f"knowledge.source.worker_assign: decisions_left (edited: {edited})",
        "knowledge.source.worker_assign: documents_unasked (1 document)",
    ]
    logged = [f"decision {COLLECTION}/{failing} not split: the review read failed"]
    assert hidden == without == (notes, logged)


def _move_left_written_over(mirror: _Mirror, _removal: _Removal, *, holding: bool) -> None:
    """What a move of the decision whole that an earlier run began left at the key under
    its part's list origin, its copy's removal not confirmed: the decision's records under
    their ids and its row under its memory id, at a version the collection's key holds.
    With `holding`, a write made there since over that row, at a version the collection's
    key does not hold, which keeps the rows (`decision_moves.remove_moved` answers
    `refused`)."""
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.records = {rid: r._replace(memory_key=under) for rid, r in HELD.items()}
    mirror.heads[under] = SimpleNamespace(
        memory_id=HEAD.memory_id,
        version=9 if holding else HEAD.version,
        value="served:r2",
        content_sha256=_states(HELD["r2"]),
        source_resource_id="",
    )


def _move_left_unconfirmed(mirror: _Mirror, removal: _Removal, *, holding: bool) -> None:
    """What a move of the decision whole left at the key under its part's list origin
    (`_move_left_written_over`, with no write since). With `holding`, its removal is not
    confirmed in time (`decision_moves.remove_moved` answers `busy`)."""
    _move_left_written_over(mirror, removal, holding=False)
    removal.confirms = not holding


def _copy_cut_written_over(mirror: _Mirror, _removal: _Removal, *, holding: bool) -> None:
    """The keeping part's copy an earlier run began at the key under its list origin, cut
    off after its first version: that version's record and a row stating it. With
    `holding`, a row another writer wrote over the copy since, stating a text none of the
    part's versions states, with no record, which the copy waits on (`_waits`,
    `unrecorded`)."""
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    copy = HELD["r1"]._replace(memory_key=under, record_id="c1")
    mirror.records = {"c1": copy}
    stated = _record("e1", under, 2, "We retry four times.") if holding else copy
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-copy",
        value="served:c1",
        content_sha256=_states(stated),
        source_resource_id="",
    )


def _copy_cut_revised_by_mining(mirror: _Mirror, _removal: _Removal, *, holding: bool) -> None:
    """The keeping part's copy an earlier run began at the key under its list origin, cut
    off after its first version, before its edges (`_copy_cut_at_first`). With `holding`,
    a mining of the item's copy revised it since, its row citing the mirror's document,
    its record and its edge there (`_revised_by_mining`), a record past the copy's
    (`refused`)."""
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    if holding:
        _revised_by_mining(mirror, under, "edge", "m-copy")


_STAYING = Part("drive/a", ("r2",), (_edge("drive/a", "r2"),))


_STAYS = SplitPlan((_split("r1", "stay"), _split("r2", "move", "drive/a")), (_STAYING,), None)


@pytest.mark.parametrize(
    ("plan", "mirrored"),
    [
        (_STAYS, _move_left_written_over),
        (_STAYS, _move_left_unconfirmed),
        (_forked("r1", "r2")[0].plan, _copy_cut_written_over),
        (_forked("r1", "r2")[0].plan, _copy_cut_revised_by_mining),
    ],
    ids=[
        "a write over what a move left",
        "what a move left not removed in time",
        "a row over the keeping part's copy",
        "a mining's revision of the keeping part's copy",
    ],
)
async def test_a_mirror_row_leaves_a_decision_whose_split_would_lose_an_edit_named_edited(
    mirror: _Mirror,
    runs: _Runs,
    removal: _Removal,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    plan: SplitPlan,
    mirrored: Callable[..., None],
) -> None:
    """The switch's own run over a kept decision whose head holds a writer's own edit that
    its split would lose: a version stays and the row moves off the version it serves, or
    nothing stays and the keeping part's copy an earlier run began is taken, so the
    decision would be purged whole. The mirror holds what an earlier run of the split left
    at the part's key, and, in one run, what holds the split there, which the switch's
    admin may not be admitted to: a row another writer wrote since over what a move of the
    decision left, whose removal it keeps (`refused`), or over the keeping part's copy,
    which then waits on a record (`unrecorded`), or a mining's revision of that copy,
    whose row, record and edge name the mirror's document, its record past the copy's
    (`refused`), or what a move left whose removal is not confirmed in time (`busy`).
    Fails when the switch's answer differs between the two runs: the mirror would leave
    unnamed a decision named `edited` in the run without it. Both runs leave the decision
    `edited`, named, with nothing copied, moved or purged in the collection."""
    mirror.held = dict(HELD)
    edges = list(plan.parts[0].edges)
    read = dn._Read(KEY, HEAD, [], edges, frozenset(), plan)  # type: ignore[arg-type]

    async def narrowing_of(*_a: Any) -> tuple[dict[str, Any], dict[str, Found]]:
        return {}, {KEY: Found(HEAD, edges, frozen="pinned")}  # type: ignore[arg-type]

    async def retire_unreviewed(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return [], {}

    async def read_kept(*_a: Any) -> dict[str, dn._Read]:
        return {KEY: read}

    async def edits(*_a: Any) -> tuple[bool, bool]:
        return True, True

    async def versions(_org: str, namespace: str, memory_key: str, **_k: Any) -> list[int]:
        assert (namespace, memory_key) == (COLLECTION, KEY)
        return [1, 2, int(HEAD.version)]

    async def no_schema(*_a: Any) -> None:
        return None

    async def mirror_of() -> str:
        return MIRROR

    monkeypatch.setattr(decision_moves, "narrowing_of", narrowing_of)
    monkeypatch.setattr(decision_moves, "retire_unreviewed", retire_unreviewed)
    monkeypatch.setattr(dn, "_read", read_kept)
    monkeypatch.setattr(dn, "_edits", edits)
    monkeypatch.setattr("server.memory.store.decision_moves.memory_versions", versions)
    monkeypatch.setattr(dn, "ensure_kind_schema", no_schema)
    # A removal not confirmed is given up after one try rather than the real wait.
    monkeypatch.setattr(decision_moves, "PURGE_WAIT_S", 0.2)
    narrowed: list[dn.Narrowed] = []

    async def split(*_a: Any) -> dn.Narrowed:
        narrowed.append(
            await dn._narrow(
                "acme", COLLECTION, mirror_of, "drive", SOURCE_ID, "narrowed:s:2", lambda: False
            )
        )
        return narrowed[-1]

    answers = []
    for holding in (True, False):
        _empty(mirror)
        mirrored(mirror, removal, holding=holding)
        records = dict(mirror.records)
        answers.append(await _switch_answers(monkeypatch, caplog, split))
        assert mirror.records == records
    noted = [f"knowledge.source.worker_assign: decisions_left (edited: {KEY})"]
    assert answers[0] == answers[1] == (noted, [])
    assert [r.left for r in narrowed] == [{KEY: "edited"}, {KEY: "edited"}]
    assert runs.steps == []


async def test_a_copy_another_writer_moved_since_its_read_is_refused(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version written over the copy's served hash, which another writer moved since it
    was read, is refused, and no edge is written."""
    read, part = _forked("r1", "r2")
    mirror.fail_at = 1
    with pytest.raises(RuntimeError):
        await _fork_part(read, part)
    mirror.fail_at = None

    async def read_before(*_a: Any) -> Any:
        return SimpleNamespace(
            memory_id="m-copy",
            value="served:read-before",
            content_sha256=_states(mirror.records["c1"]),
            source_resource_id="",
        )

    monkeypatch.setattr(dn, "_served_head", read_before)
    assert await _fork_part(read, part) == ("refused", "")
    assert len(mirror.records) == 1 and mirror.edges == []


async def test_a_copy_whose_review_records_were_written_short_gets_no_edge(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's review records were written short: it gets no edge, so it never reads
    as whole and the next run copies them again."""
    read, part = _forked("r1")

    async def short(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(dn.store, "copy_reviews", short)
    with pytest.raises(RuntimeError, match="written short"):
        await _fork_part(read, part)
    assert len(mirror.records) == 1 and mirror.edges == []


async def test_a_copy_keeps_review_text_only_on_its_own_versions(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the review records' copy is not given the text of the part's version, as
    decided and as proposed, or is given another part's: the reason or note a person
    wrote about a version of another part would reach the copy's readers."""
    asked: list[Any] = []

    async def copied(*_a: Any, **kw: Any) -> bool:
        asked.append(kw["hashes"])
        return True

    monkeypatch.setattr(dn.store, "copy_reviews", copied)
    read, part = _forked("r1")
    assert (await _fork_part(read, part))[0] == ""
    own = statement_hashes(HELD["r1"].record_json, SCHEMA_NAME)
    assert asked == [own] and len(own) == 2
    assert own.isdisjoint(statement_hashes(HELD["r2"].record_json, SCHEMA_NAME))


@dataclass
class _Runs:
    """The collection's side of `_narrow_one` over the mirror's real copies: how the
    versions to be stated again are queued, what the settle answers, and what the settle,
    the whole purge, the keeper's move and the joins were asked (`steps`)."""

    queueing: decision_rederive.Queueing | None = None
    settle: str = ""
    steps: list[str] = field(default_factory=list)


@pytest.fixture
def runs(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> _Runs:
    out = _Runs()

    async def reviewed_state(*_a: Any) -> tuple[int, int]:
        return (3, 1)

    async def for_change(*_a: Any, **_k: Any) -> Any:
        return out.queueing

    async def mutations_behind() -> bool:
        return False

    async def settle(_change: Any, _read: Any, _seen: Any) -> tuple[str, frozenset[str]]:
        out.steps.append("settle")
        return (out.settle, frozenset()) if out.settle else ("", frozenset({"r1"}))

    async def purge_whole(*_a: Any) -> str:
        out.steps.append("purge")
        return ""

    async def move_keeper(_change: Any, _read: Any, keeper: str, *_a: Any) -> str:
        out.steps.append(f"move {keeper}")
        return ""

    async def join(_change: Any, _read: Any, _part: Part, fork_key: str, _s: Any) -> None:
        out.steps.append(f"join {fork_key}")

    async def edits(*_a: Any) -> tuple[bool, bool]:
        return False, False

    monkeypatch.setattr(dn.decision_review, "reviewed_state", reviewed_state)
    monkeypatch.setattr(dn.decision_rederive, "for_change", for_change)
    monkeypatch.setattr(dn.decision_purge, "mutations_behind", mutations_behind)
    monkeypatch.setattr(dn, "_edits", edits)
    monkeypatch.setattr(dn, "_settle", settle)
    monkeypatch.setattr(dn, "_purge_whole", purge_whole)
    monkeypatch.setattr(dn, "_move_keeper", move_keeper)
    monkeypatch.setattr(dn, "_join", join)
    return out


def _shared(*rids: str) -> dn._Read:
    """A decision whose first version an item wrote while another source supports it too,
    the others only the item's, one part of the item's versions `rids`, its keeper."""
    part = Part("drive/a", rids, (_edge("drive/a", "r1", "r2"),))
    splits = tuple(
        _split(r, "rederive", "drive/a", wide=(WIDE,))
        if r == "r1"
        else _split(r, "move", "drive/a")
        for r in rids
    )
    plan = SplitPlan(splits, (part,), "drive/a")
    return dn._Read(KEY, HEAD, [], list(part.edges), frozenset(), plan)  # type: ignore[arg-type]


async def test_a_copy_an_earlier_run_made_of_the_keepers_part_is_taken_never_made_again(
    mirror: _Mirror, runs: _Runs
) -> None:
    """A run copies the decision's one part, then its settle finds the decision changed;
    by the next run the version to be stated again no longer can be, so nothing stays:
    the copy is taken as it is, read once, and the collection's decision purged, never
    moved into the mirror beside it."""
    mirror.held = dict(HELD)
    runs.queueing, runs.settle = _queued(r1=(WIDE,)), "changed"
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("none", "changed")
    copies, edges = dict(mirror.records), list(mirror.edges)
    runs.queueing, mirror.reads = None, 0
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("moved", "")
    assert runs.steps == ["settle", "purge"]
    assert mirror.reads == 1
    assert (mirror.records, mirror.edges, mirror.dropped) == (copies, edges, [])


@pytest.mark.parametrize(
    "left",
    ["records", "both", "row", "earlier row"],
    ids=["its records", "its row too", "its row, no record", "an earlier id's row, no record"],
)
async def test_a_move_an_earlier_run_began_goes_on_never_taken_for_a_copy(
    mirror: _Mirror, runs: _Runs, left: str
) -> None:
    """A move of the decision whole that stopped partway leaves at the key under its
    part's list origin the decision's own records, under their ids, and, once it copied
    the versions, the decision's row under its memory id, or that row alone, as a move
    stopped after its versions and before its records, which it writes last, leaves it;
    a move stopped after the first of the versions it copies one by one leaves a row
    under a memory id the collection's key held before its head's. The next run moves
    the decision again, landing on them, and never takes them for a copy of the part: no
    copy is refused, written over them or waits on them, and no purge drops the rows and
    the links the move carries."""
    mirror.held = dict(HELD)
    at = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    if left in ("records", "both"):
        mirror.records = {rid: r._replace(memory_key=at) for rid, r in HELD.items()}
    if left != "records":
        mirror.earlier = {"m-0"}
        mirror.heads[at] = SimpleNamespace(
            memory_id="m-0" if left == "earlier row" else HEAD.memory_id,
            value="served:r1",
            source_resource_id="",
        )
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("moved", "")
    assert runs.steps == ["move drive/a"]
    held = ["r1", "r2"] if left in ("records", "both") else []
    assert sorted(mirror.records) == held and mirror.edges == []


@pytest.mark.parametrize(
    "left", ["", "busy", "refused"], ids=["removed", "not confirmed", "a write there since"]
)
@pytest.mark.parametrize(
    "what", ["records", "row", "edges"], ids=["its records", "its row too", "its edges alone"]
)
@pytest.mark.parametrize("own_key", [False, True], ids=["under the part's key", "at its own key"])
async def test_what_a_move_left_in_the_mirror_is_removed_before_a_split_copies_a_part(
    mirror: _Mirror,
    runs: _Runs,
    monkeypatch: pytest.MonkeyPatch,
    own_key: bool,
    what: str,
    left: str,
) -> None:
    """A move of the decision whole stopped in the mirror, its copy's removal not
    confirmed: under its part's list origin key, or at the decision's own key, where every
    move begun before the narrowing keys mark writes. It left the decision's records, its
    row too, or only its edges, as a removal whose rows went and whose edges are not yet
    written `deleted` leaves them. By the next run a version stays, so the part is copied.
    Fails when the copy is written onto what the move left, refused over it, or made
    beside it: the mirror would keep the decision's memory id, in its row, its records or
    an edge, while the collection holds it. The move's rows are removed first, at the key
    it wrote, and while their removal is not confirmed the decision is left `busy`, or
    `refused` while a write made there since keeps them, nothing copied."""
    mirror.held = dict(HELD)
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    at = KEY if own_key else under
    if what == "edges":
        mirror.edges = [
            dataclasses.replace(_edge("drive/a", "r1", "r2"), key=(extractor_key(MIRROR, at)))
        ]
    else:
        mirror.records = {rid: r._replace(memory_key=at) for rid, r in HELD.items()}
    if what == "row":
        mirror.heads[at] = SimpleNamespace(
            memory_id=HEAD.memory_id, value="served:r2", source_resource_id=""
        )
    runs.queueing = _queued(r1=(WIDE,))
    before = (sorted(mirror.records), list(mirror.edges))
    asked: list[tuple[Any, ...]] = []

    async def remove_moved(org: str, copies: Any, **kw: Any) -> str:
        assert (copies.stamps.moved_from, copies.stamps.stored) == (COLLECTION, {})
        asked.append((org, copies.store, copies.key, kw))
        if not left:
            mirror.records = {r: c for r, c in mirror.records.items() if c.memory_key != at}
            mirror.heads.pop(at, None)
            mirror.edges = [e for e in mirror.edges if e.key != extractor_key(MIRROR, at)]
        return left

    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    got = await dn._narrow_one(CHANGE, _shared("r1", "r2"))
    if not left:
        assert [h.memory_id for h in mirror.heads.values()] == ["m-copy"]
        assert [(e.key[4], e.memory_id) for e in mirror.edges] == [(under, "m-copy")]
        assert {r.memory_key for r in mirror.records.values()} == {under}
        assert not set(mirror.records) & set(HELD)
        assert (got, runs.steps) == (("split", ""), ["settle", f"join {under}"])
        assert _copied(mirror) == ["We retry three times.", "We retry five times."]
    else:
        assert (got, runs.steps) == (("none", left), [])
        assert (sorted(mirror.records), mirror.edges) == before
    assert asked == [("acme", COLLECTION, KEY, {"to_store": MIRROR, "to_key": at})]


@dataclass
class _Removal:
    """The collection's side of `decision_moves.remove_moved` over the `mirror` fixture's
    rows: the edges it wrote `deleted` (`deleted`, by key and memory id) and the keys it
    purged (`purged`)."""

    deleted: list[tuple[str, str]] = field(default_factory=list)
    purged: list[str] = field(default_factory=list)
    # Whether a purge is confirmed (`decision_purge.purge_keys` answers the keys it took).
    confirms: bool = True


@pytest.fixture
def removal(mirror: _Mirror, monkeypatch: pytest.MonkeyPatch) -> _Removal:
    """`decision_moves.remove_moved` run for real, the collection holding the decision
    `HEAD` at `KEY`."""
    out = _Removal()
    m = dn.decision_moves

    @contextlib.asynccontextmanager
    async def lease(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    async def heads(_org: str, namespace: str, keys: Any, **_k: Any) -> dict[str, Any]:
        if namespace == COLLECTION:
            return {k: HEAD for k in keys if k == KEY}
        return {k: mirror.heads[k] for k in keys if mirror.heads.get(k) is not None}

    async def set_edge_state(edges: list[LineageEdge], **kw: Any) -> int:
        assert (kw["state"], kw["cause"]) == ("deleted", "moved")
        out.deleted += [(e.key[4], e.memory_id) for e in edges]
        mirror.edges = [
            dataclasses.replace(e, state="deleted", source_uri="") if e in edges else e
            for e in mirror.edges
        ]
        return len(edges)

    async def purge_keys(_org: str, keys: list[Any], **_k: Any) -> list[Any]:
        out.purged += [k[4] for k in keys]
        return list(keys) if out.confirms else []

    monkeypatch.setattr(m, "review_lease", lease)
    monkeypatch.setattr(m, "extractor_heads", heads)
    monkeypatch.setattr(m.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(m.decision_purge, "purge_keys", purge_keys)
    return out


def _mined_beside_edge(mirror: _Mirror) -> tuple[str, str]:
    """The state a keeper move to the part's key leaves once its copy's removal purged the
    rows and stopped before the edges went, and the mirror then mined the item's copy at
    that key under a new memory id: the decision's live edge there beside the mined
    decision's record, row and edge. The key, and that key disambiguated by the part's
    scope."""
    item = f"drive/a#{SOURCE_ID}"
    under = under_origin(KEY, item)
    mirror.records["x1"] = _record("x1", under, 3, "We retry twice.")
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-mined", value="served:x1", source_resource_id=_MINED
    )
    mirror.edges = [
        dataclasses.replace(_edge("drive/a", "r1", "r2"), key=extractor_key(MIRROR, under)),
        dataclasses.replace(
            _edge(item, "x1"),
            key=extractor_key(MIRROR, under),
            doc_namespace=MIRROR,
            memory_id="m-mined",
        ),
    ]
    return under, disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))


async def test_edges_a_move_left_where_the_mirror_mined_since_are_written_deleted_and_the_part_copied(
    mirror: _Mirror, runs: _Runs, removal: _Removal
) -> None:
    """A keeper move to the part's key stopped, its copy's removal purged the rows and
    stopped before the edges went, and the mirror then mined the item's copy at that key.
    The next run, a version staying, copies the part. Fails when the removal answers
    `refused` there, which leaves the decision unsplit, readable to every reader of the
    collection, at every later run; when it purges the key, which deletes the mined
    decision; or when the decision's edge stays live under its memory id in the mirror.
    The decision's edge there is written `deleted`, and the part copied beside the mined
    decision."""
    mirror.held = dict(HELD)
    under, beside = _mined_beside_edge(mirror)
    runs.queueing = _queued(r1=(WIDE,))
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("split", "")
    assert (removal.deleted, removal.purged) == ([(under, "m-1")], [])
    assert runs.steps == ["settle", f"join {beside}"]
    assert {k: h.memory_id for k, h in mirror.heads.items()} == {
        under: "m-mined",
        beside: "m-copy",
    }
    assert [(e.key[4], e.memory_id, e.state) for e in mirror.edges] == [
        (under, "m-1", "deleted"),
        (under, "m-mined", "live"),
        (beside, "m-copy", "live"),
    ]


async def test_a_keeper_move_beside_a_key_the_mirror_mined_since_writes_its_edges_there_deleted(
    mirror: _Mirror, removal: _Removal
) -> None:
    """The same state, nothing staying by the next run: the keeper moves beside the key,
    and what its earlier move left there is removed first. Fails when that removal answers
    `refused`, which leaves the decision unmoved at every later run, or purges the key."""
    under, beside = _mined_beside_edge(mirror)
    read, _ = _forked("r1", "r2")
    to_key, left_at, why, found = await _keeper_key(CHANGE, read, "drive/a")
    assert (to_key, left_at, why) == (beside, [under], "")
    assert await dn._remove_moved(CHANGE, read, left_at, found) == ""
    assert (removal.deleted, removal.purged) == ([(under, "m-1")], [])


@pytest.mark.parametrize("state", ["live", "kept", "retired", "deleted"])
async def test_only_a_live_or_kept_edge_marks_a_key_the_decisions_own(
    mirror: _Mirror, state: str
) -> None:
    """Fails when a `retired` or `deleted` edge under the decision's memory id at a key
    the mirror holds no row of is read as what a move left there, which would ask a
    removal of nothing at every run, or when a live or kept one is not."""
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.edges = [
        dataclasses.replace(
            _edge("drive/a", "r1", "r2"), key=extractor_key(MIRROR, under), state=state
        )
    ]
    read, _ = _forked("r1", "r2")
    held = {under} if state in ("live", "kept") else set()
    assert (await _rows_at(CHANGE, read, [under]))[:2] == (held, {})


def _scoped_part() -> tuple[dn._Read, Part, str, str]:
    """A decision at a scope's key (`~s`) with one part, and the part's key in either form:
    under the base key (`under_origin`) and after the whole key (`after_key`)."""
    scoped = f"{KEY}~s0123abcd"
    part = Part("drive/a", ("r1", "r2"), (_edge("drive/a", "r1", "r2"),))
    plan = SplitPlan(tuple(_split(r, "move", "drive/a") for r in ("r1", "r2")), (part,), None)
    read = dn._Read(scoped, HEAD, [], list(part.edges), frozenset(), plan)  # type: ignore[arg-type]
    origin = f"drive/a#{SOURCE_ID}"
    return read, part, under_origin(scoped, origin), after_key(scoped, origin)


@pytest.mark.parametrize("ready", [True, False], ids=["after the mark", "before it"])
async def test_a_split_begun_at_the_other_key_form_goes_on_from_its_copy(
    mirror: _Mirror, ready: bool
) -> None:
    """A copy of a part of a decision at a scope's key (`~s`) begun at the other key form,
    the digest after the whole key (an older build's, before the narrowing keys mark) or
    under the base key (this build's, after it), is gone on from where it is, never made
    again at the key the run derives beside it, which would leave two decisions of the
    part."""
    mirror.keys_ready = ready
    read, part, under, after = _scoped_part()
    began = after if ready else under
    mirror.records = {"c1": _record("c1", began, 1, "We retry three times.")}
    mirror.heads[began] = SimpleNamespace(
        memory_id="m-copy",
        value="served:c1",
        content_sha256=_states(mirror.records["c1"]),
        source_resource_id="",
    )
    assert await _fork_part(read, part) == ("", began)
    assert {r.memory_key for r in mirror.records.values()} == {began}
    assert _copied(mirror) == ["We retry three times.", "We retry five times."]


async def test_a_part_is_not_copied_to_a_key_a_link_still_names(
    mirror: _Mirror, link_holders: dict[str, Any]
) -> None:
    """The key a part's first copy goes to is named by a decision's `restates` link, as a
    purge there confirmed with that holder's set not sent leaves it. Fails when the copy
    is written: the link would name a decision it never stated. The part waits (`busy`)
    while the link stands and while the holders cannot be read, writing nothing; once the
    holder's set is sent it is copied, and a repeat over that copy reads no links, which
    may name the copy itself."""
    read, part, under, _after = _scoped_part()
    address = decision_address(MIRROR, under)
    link_holders[address] = [_HOLDER]
    assert await _fork_part(read, part) == ("busy", "")
    link_holders[address] = OverloadedError("lineage read refused")
    assert await _fork_part(read, part) == ("busy", "")
    assert (mirror.records, mirror.heads) == ({}, {})
    del link_holders[address]
    assert await _fork_part(read, part) == ("", under)
    link_holders[address] = [_HOLDER]
    assert await _fork_part(read, part) == ("", under)
    assert {r.memory_key for r in mirror.records.values()} == {under}


async def test_a_mined_head_with_no_record_at_the_other_key_form_is_no_copy_of_the_part(
    mirror: _Mirror,
) -> None:
    """At the other key form a mining of the item's copy wrote a decision whose record has
    not landed (its row comes first, or a Postgres record send is pending): a head and no
    record. Fails when that is taken for a split begun there: the part's versions are
    written over the mined decision and the decision's review records copied onto its id.
    The part is copied at the key the run derives, and the mined decision is left as it
    is."""
    read, part, under, after = _scoped_part()
    mirror.heads[after] = SimpleNamespace(
        memory_id="m-mined", value="served:mined", source_resource_id=_MINED
    )
    assert await _fork_part(read, part) == ("", under)
    assert {r.memory_key for r in mirror.records.values()} == {under}
    assert mirror.heads[after].memory_id == "m-mined"


def _reviews_onto(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The memory ids the decision's review records are copied onto, in order."""
    onto: list[str] = []

    async def copy_reviews(*_a: Any, to_memory_id: str, **_k: Any) -> bool:
        onto.append(to_memory_id)
        return True

    monkeypatch.setattr(dn.store, "copy_reviews", copy_reviews)
    return onto


def _unlanded(monkeypatch: pytest.MonkeyPatch, *sent: KindRecord) -> list[str]:
    """Postgres on, its authority holding the extractor's records `sent` at their keys of
    the mirror, whose sends to ClickHouse are pending (`kind_records`): the keys read, in
    order."""
    read: list[str] = []

    async def kind_records(
        key: tuple[str, ...], schemas: list[str], *, current: bool = False
    ) -> list[RecordStamp]:
        assert key[:5] == ("acme", MIRROR, *EXTRACTOR_WRITER) and current
        assert schemas == [SCHEMA_NAME]
        read.append(key[5])
        at = [r for r in sent if r.memory_key == key[5]]
        return [RecordStamp(r.record_id, n, r.record_json, SCHEMA_NAME) for n, r in enumerate(at)]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(dn, "kind_records", kind_records)
    return read


@pytest.mark.parametrize("postgres", [False, True], ids=["ClickHouse alone", "Postgres"])
@pytest.mark.parametrize("cut", [0, 1], ids=["its first version", "its second"])
async def test_a_copy_cut_off_between_a_versions_row_and_its_record_is_finished(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, cut: int, postgres: bool
) -> None:
    """A decision no widening moved: a run copying the part stopped after writing a
    version's row and before its record, which no store holds, the Postgres authority
    and its pending sends included, so the key serves a row stating that version and
    holds the records of the versions before it, and no edge. Fails when the next run
    waits on that row for good: no record will ever state it, the decision staying
    readable to the whole collection. The run writes that version again over the row,
    with its record, then the rest, the review records and the edges."""
    if postgres:
        _unlanded(monkeypatch)
    read, part = _forked("r1", "r2")
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await _fork_part(read, part) == ("", fork_key)
    whole, edges = _copied(mirror), list(mirror.edges)
    mirror.records = dict(list(mirror.records.items())[:cut])
    mirror.edges = []
    stated = HELD["r1"] if cut == 0 else HELD["r2"]
    mirror.heads[fork_key] = SimpleNamespace(
        memory_id="m-copy",
        value="served:cut",
        content_sha256=_states(stated),
        source_resource_id="",
    )
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == ("", fork_key)
    assert _copied(mirror) == whole
    assert {r.memory_key for r in mirror.records.values()} == {fork_key}
    assert (mirror.edges, onto) == (edges, ["m-copy"])


async def test_a_copy_holding_every_versions_record_takes_its_edges_over_an_edited_row(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The part's copy holds a record of each of its versions, and no edge, a run having
    stopped before writing them, and its row states a text no record does, another
    writer's since. Fails when the run waits on that row for good: a copy that holds every
    version writes none, only the review records and the edges onto its own id."""
    read, part = _forked("r1", "r2")
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await _fork_part(read, part) == ("", fork_key)
    held, edges = dict(mirror.records), list(mirror.edges)
    mirror.edges = []
    mirror.heads[fork_key].content_sha256 = _states(_record("e1", fork_key, 2, "Edited."))
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == ("", fork_key)
    assert (mirror.records, mirror.edges, onto) == (held, edges, ["m-copy"])


async def test_a_widened_decisions_copy_cut_off_after_its_first_record_is_finished(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision a widening moved into the collection, whose head cites the mirror: its
    part's copy holds its first version's record, and its row states the second version,
    whose record write failed. Fails when the run waits on that row for good. The key
    holds a record of the copy, so the run goes on from it as it does for any decision,
    writing the second version again over the row, with its record."""
    read, part = _forked("r1", "r2")
    widened = SimpleNamespace(memory_id="m-1", version=3, tags=(), source_resource_id=_MINED)
    read = dataclasses.replace(read, head=widened)
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await _fork_part(read, part) == ("", fork_key)
    whole, edges = _copied(mirror), list(mirror.edges)
    mirror.records = dict(list(mirror.records.items())[:1])
    mirror.edges = []
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == ("", fork_key)
    assert (_copied(mirror), mirror.edges, onto) == (whole, edges, ["m-copy"])


async def test_a_copy_before_the_mark_goes_on_beside_a_widened_minings_row_with_no_record(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the narrowing keys mark, a decision a widening moved into the collection has
    its part copied whole after its key (`after_key`); since, a mining of the item's copy
    wrote its row under the base key (`under_origin`), the other form, and its record has
    not landed. Fails when the run takes that row for the copy and waits on it, for good
    if the mining's record never lands: the key the run derives holds the copy, which the
    run goes on from, taking only the review records."""
    read, part, under, after = _scoped_part()
    widened = SimpleNamespace(memory_id="m-1", version=3, tags=(), source_resource_id=_MINED)
    read = dataclasses.replace(read, head=widened)
    mirror.keys_ready = False
    assert await _fork_part(read, part) == ("", after)
    held, edges = dict(mirror.records), list(mirror.edges)
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-mined",
        value="served:x1",
        content_sha256=_states(HELD["r1"]),
        source_resource_id=_MINED,
    )
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == ("", after)
    assert (mirror.records, mirror.edges, onto) == (held, edges, ["m-copy"])
    assert mirror.heads[under].memory_id == "m-mined"


async def test_a_copy_whose_row_states_none_of_the_parts_versions_is_waited_for(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse alone, a decision no widening moved: the part's copy holds its first
    version's record, and its row states a text none of the part's versions does, which
    another writer wrote over the copy with no record. Fails when the run writes the next
    version over that row, losing that text. The part waits (`unrecorded`), writing
    nothing."""
    read, part = _forked("r1", "r2")
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await _fork_part(read, part) == ("", fork_key)
    mirror.records = dict(list(mirror.records.items())[:1])
    mirror.edges = []
    edited = _record("e1", fork_key, 2, "We retry four times.")
    mirror.heads[fork_key] = SimpleNamespace(
        memory_id="m-copy",
        value="served:edited",
        content_sha256=_states(edited),
        source_resource_id="",
    )
    held, onto = dict(mirror.records), _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == (dn.UNRECORDED, "")
    assert (mirror.records, mirror.edges, onto) == (held, [], [])


@pytest.mark.parametrize(
    "text", ["We retry twice.", "We retry three times."], ids=["its own text", "the part's"]
)
@pytest.mark.parametrize("lookup", [False, True], ids=["the part's key", "the lookup's key"])
async def test_a_head_with_no_record_at_the_parts_key_is_waited_for_never_copied_over(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, lookup: bool, text: str
) -> None:
    """A decision a widening moved into the collection, whose head cites the mirror, so
    no citation tells a mined decision from a copy of its part. At the key the part's copy
    goes to (the key under its list origin, or the one the key lookup disambiguated, as
    for a decision narrowed back to its own list origin), a mining of the item's copy
    wrote its row, stating a text of its own or the part's first version's, and its
    record has not landed. Fails when that head is taken for a copy the part starts from,
    or for the part's first copy cut off before its record: the part's versions are
    written over the mined decision and the decision's review records copied onto its
    id. The part waits (`unrecorded`), writing nothing; once the mined record and edge
    land, the part is copied beside it, or refused at the lookup's key, and the mined
    decision is left as it is."""
    item = f"drive/a#{SOURCE_ID}"
    under = under_origin(KEY, item)
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    at = beside if lookup else under
    if lookup:

        async def recorded_key(*_a: Any) -> tuple[str, None]:
            return beside, None

        monkeypatch.setattr(dn, "recorded_key", recorded_key)
    read, part = _forked("r1", "r2")
    widened = SimpleNamespace(memory_id="m-1", version=3, tags=(), source_resource_id=_MINED)
    read = dataclasses.replace(read, head=widened)
    onto = _reviews_onto(monkeypatch)
    mined = _record("x1", at, 3, text)
    mirror.heads[at] = SimpleNamespace(
        memory_id="m-mined",
        value="served:x1",
        content_sha256=_states(mined),
        source_resource_id=_MINED,
    )
    assert await _fork_part(read, part) == (dn.UNRECORDED, "")
    assert (mirror.records, mirror.edges, onto) == ({}, [], [])
    assert mirror.heads[at].memory_id == "m-mined"
    mirror.records["x1"] = mined
    mined_edge = dataclasses.replace(
        _edge(item, "x1"), key=extractor_key(MIRROR, at), doc_namespace=MIRROR, memory_id="m-mined"
    )
    mirror.edges.append(mined_edge)
    if lookup:
        assert await _fork_part(read, part) == ("refused", "")
        assert (list(mirror.records), onto) == (["x1"], [])
    else:
        assert await _fork_part(read, part) == ("", beside)
        assert [r.memory_key for r in mirror.records.values()] == [under, beside, beside]
        assert onto == ["m-copy"]
    assert mirror.heads[at].memory_id == "m-mined" and mirror.edges[0] == mined_edge


async def test_a_mined_head_with_no_record_at_the_parts_key_takes_the_copy_beside_it_at_once(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision no widening moved: at the part's key a mining of the item's copy wrote
    its row, citing the mirror's document, and its record has not landed. Fails when the
    part waits on it, or is copied over it: a row that names a document of the mirror is
    a mined decision whatever its records (`_mined`), so the part is copied beside it at
    once, and the mined decision is left as it is."""
    item = f"drive/a#{SOURCE_ID}"
    under = under_origin(KEY, item)
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    read, part = _forked("r1", "r2")
    onto = _reviews_onto(monkeypatch)
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-mined", value="served:x1", source_resource_id=_MINED
    )
    assert await _fork_part(read, part) == ("", beside)
    assert {r.memory_key for r in mirror.records.values()} == {beside}
    assert (mirror.heads[under].memory_id, onto) == ("m-mined", ["m-copy"])


@pytest.mark.parametrize("landed", [(), ("c1",)], ids=["no record", "the first record"])
async def test_a_copy_whose_postgres_record_sends_are_pending_is_waited_for_never_copied_again(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, landed: tuple[str, ...]
) -> None:
    """A run copied the part whole under Postgres, and the sends to ClickHouse of its
    records failed, every one or the last one's: the key serves the copy's head, which
    states the part's last version, and holds its edges, and ClickHouse none of its
    records or the first one alone. Fails when the next run takes that head for a copy
    the part starts from, or for one cut off after its first version, and writes the
    part's versions over it again, which leaves the key two records of a version once
    the sends land, a duplicate `_whole` then accepts. The part waits (`unrecorded`),
    writing nothing; once the records land, the copy is whole and the repeat copies only
    review records."""
    read, part = _forked("r1", "r2")
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await _fork_part(read, part) == ("", fork_key)
    sent, edges = dict(mirror.records), list(mirror.edges)
    mirror.records = {rid: sent[rid] for rid in landed}
    _unlanded(monkeypatch, *sent.values())
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == (dn.UNRECORDED, "")
    assert list(mirror.records) == list(landed)
    assert (mirror.edges, mirror.dropped, onto) == (edges, [], [])
    mirror.records = dict(sent)
    assert await _fork_part(read, part) == ("", fork_key)
    assert (mirror.records, mirror.edges, mirror.dropped) == (sent, edges, [])
    assert onto == ["m-copy"]


@pytest.mark.parametrize("ready", [True, False], ids=["after the mark", "before it"])
async def test_a_copy_at_the_other_key_form_whose_records_have_not_landed_is_waited_for(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """A split begun at the other key form copied the part whole there, and the sends of
    its records have not landed: that key serves the copy's head and holds its edges, and
    ClickHouse no record. Fails when the run copies the part again at the key it derives,
    which leaves two decisions of the part once the sends land. The part waits
    (`unrecorded`) there, writing nothing; once the records land it goes on from that
    copy."""
    read, part, under, after = _scoped_part()
    mirror.keys_ready = not ready
    began = after if ready else under
    assert await _fork_part(read, part) == ("", began)
    sent, edges = dict(mirror.records), list(mirror.edges)
    mirror.keys_ready = ready
    mirror.records = {}
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == (dn.UNRECORDED, "")
    assert (mirror.records, list(mirror.heads), onto) == ({}, [began], [])
    mirror.records = dict(sent)
    assert await _fork_part(read, part) == ("", began)
    assert (mirror.records, mirror.edges, list(mirror.heads)) == (sent, edges, [began])


@pytest.mark.parametrize("ready", [True, False], ids=["after the mark", "before it"])
async def test_of_two_rows_no_record_states_the_one_at_the_runs_own_key_form_is_gone_on_from(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """ClickHouse alone, a decision no widening moved: both key forms of the part serve a
    row stating its first version that no record states, as a copy cut off between its
    row and its record leaves. Fails when the run takes the row at the form the mark does
    not name over the one at the form it does, or touches the other: the copy goes on at
    the run's own form, writing over that row's served hash, with the review records onto
    its id."""
    read, part, under, after = _scoped_part()
    mirror.keys_ready = ready
    own_form, other = (under, after) if ready else (after, under)
    for key, memory_id in ((own_form, "m-own"), (other, "m-other")):
        mirror.heads[key] = SimpleNamespace(
            memory_id=memory_id,
            value=f"served:{memory_id}",
            content_sha256=_states(HELD["r1"]),
            source_resource_id="",
        )
    onto = _reviews_onto(monkeypatch)
    assert await _fork_part(read, part) == ("", own_form)
    assert onto == ["m-own"] and mirror.heads[other].memory_id == "m-other"
    assert [c.memory_key for c in mirror.records.values()] == [own_form, own_form]


@pytest.mark.parametrize("cites", ["", _MINED], ids=["a copy's", "a mining's"])
async def test_a_keeper_waits_on_a_row_no_record_states_at_its_parts_key_unless_mined(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, cites: str
) -> None:
    """Nothing stays, so the part holding every version would keep the decision's id; at
    that part's key a row stands with no record, stating the part's first version: a copy
    an earlier run made of the part under Postgres, its record send pending, or a
    mining's that names the mirror's document. Fails when the decision moves whole beside
    a copy, which leaves two decisions of the part once its send lands: the earlier copy
    is taken (`_copied_before`) and the part waits there (`unrecorded`). A mined row is
    no earlier copy: `_copied_before` passes it over."""
    read, part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-row",
        value="served:row",
        content_sha256=_states(HELD["r1"]),
        source_resource_id=cites,
    )
    _unlanded(monkeypatch, HELD["r1"]._replace(memory_key=under, record_id="c1"))
    earlier = await dn._copied_before(CHANGE, read, part, HELD, await dn._own(CHANGE, read))
    if cites:
        assert earlier is None
        return
    assert earlier is not None and (earlier[0].key, earlier[1]) == (under, dn.UNRECORDED)
    assert await _fork_part(read, part, earlier[0]) == (dn.UNRECORDED, "")
    assert (mirror.records, mirror.heads[under].memory_id) == ({}, "m-row")


async def test_a_keeper_waits_on_a_row_no_record_states_before_an_edit_is_judged(
    calls: _Calls, mirror: _Mirror
) -> None:
    """Nothing stays, the keeping part's key serves a row no record there states, mined by
    no one and stating none of the part's versions, and the decision's head holds a
    writer's own edit. Such a row may be another writer's, and without it the decision
    moves whole, its edit with it. Fails when the decision is left `edited`, a reason
    that waits for a person and that the switch names, while the row's record is what it
    waits for: the name would turn on that row. The decision is left `unrecorded` before
    any edit is read, and nothing is copied or moved."""
    read, part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.held = dict(HELD)
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-row", value="served:row", source_resource_id=""
    )
    calls.head_edit = True
    assert await dn._narrow_one(CHANGE, read) == ("none", dn.UNRECORDED)
    assert (calls.steps, calls.edit_reads) == ([], 0)
    assert (mirror.records, mirror.heads[under].memory_id) == ({}, "m-row")
    del mirror.heads[under]
    assert await dn._narrow_one(CHANGE, read) == ("moved", "")
    assert (calls.steps, calls.edit_reads) == (["move drive/a"], 0)


async def test_a_keepers_whole_copy_whose_row_no_record_states_takes_review_records_only(
    mirror: _Mirror, runs: _Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run copied the decision's one part whole, then its settle found the decision
    changed; since, the copy's row came to state a text no record there states. By the
    next run nothing stays. Fails when the decision is left `unrecorded` on that row: a
    whole copy, with the part's edges and a record of each version, is the part's, and is
    taken as it is, getting only the review records, and the collection's decision is
    purged."""
    mirror.held = dict(HELD)
    runs.queueing, runs.settle = _queued(r1=(WIDE,)), "changed"
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("none", "changed")
    copies, edges = dict(mirror.records), list(mirror.edges)
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.heads[fork_key].content_sha256 = _states(_record("e1", fork_key, 2, "Edited."))
    runs.queueing = None
    onto = _reviews_onto(monkeypatch)
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("moved", "")
    assert runs.steps == ["settle", "purge"]
    assert (mirror.records, mirror.edges, onto) == (copies, edges, ["m-copy"])


async def test_a_keepers_copy_cut_off_under_postgres_is_finished_reading_its_records_once(
    mirror: _Mirror, runs: _Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a run copied the decision's one part and its settle found the
    decision changed; the copy has since lost its second version's record, which no store
    holds, as a copy cut off between that version's row and its record leaves it. By the
    next run nothing stays. Fails when the run waits on the copy's row, or reads the
    authority's records at its key twice, once to judge the keeping part's copy and again
    to copy: the copy is finished and the collection's decision purged."""
    mirror.held = dict(HELD)
    runs.queueing, runs.settle = _queued(r1=(WIDE,)), "changed"
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("none", "changed")
    whole, edges = _copied(mirror), list(mirror.edges)
    mirror.records = dict(list(mirror.records.items())[:1])
    mirror.edges = []
    read = _unlanded(monkeypatch)

    async def no_rows(*_a: Any) -> list[Any]:
        return []

    async def no_heads(*_a: Any) -> dict[str, set[str]]:
        return {}

    monkeypatch.setattr(pg_memory, "identities_at_keys", no_rows)
    monkeypatch.setattr(pg_memory, "head_keys_by_ids", no_heads)
    runs.queueing = None
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("moved", "")
    assert runs.steps == ["settle", "purge"]
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert (_copied(mirror), mirror.edges, read) == (whole, edges, [fork_key])


def _mined_at(mirror: _Mirror, at: str, *, edge: bool) -> None:
    """A decision the mirror mined from the item's copy at `at`, with its record, stating
    the part's first version said when it was: its row cites the copy, and its edge there
    has landed or not yet."""
    mirror.records["x1"] = _record("x1", at, 1, "We retry three times.")
    mirror.heads[at] = SimpleNamespace(
        memory_id="m-mined", value="served:x1", source_resource_id=_MINED
    )
    _versioned(mirror, at, _states(mirror.records["x1"]), "m-mined", _MINED)
    if edge:
        mirror.edges.append(
            dataclasses.replace(
                _edge(f"drive/a#{SOURCE_ID}", "x1"),
                key=extractor_key(MIRROR, at),
                doc_namespace=MIRROR,
                memory_id="m-mined",
            )
        )


@pytest.mark.parametrize("edge", [True, False], ids=["its edge landed", "before its edge"])
@pytest.mark.parametrize("form", ["under", "after"], ids=["the run's key form", "the other"])
async def test_a_mined_decision_with_the_parts_texts_and_times_is_no_copy_of_the_part(
    mirror: _Mirror, form: str, edge: bool
) -> None:
    """The mirror mined the item's copy at the part's key, in the form the run derives or
    the other one, and the mined decision's record states the part's first version, said
    when it was. Fails when it is taken for a copy of the part a split began there, by
    texts and times alone: the part's next version is written over the mined decision, and
    a purge of the collection's decision follows as if a copy held it. The part is copied
    at a key of its own (beside the mined one, or at the key the run derives) and the
    mined decision is left as it is, whether or not its edge has landed."""
    read, part, under, after = _scoped_part()
    at = under if form == "under" else after
    _mined_at(mirror, at, edge=edge)
    edges = list(mirror.edges)
    item = f"drive/a#{SOURCE_ID}"
    want = (
        disambiguated(under, item_scope(COLLECTION, MIRROR, item, item)) if at == under else under
    )
    assert await _fork_part(read, part) == ("", want)
    assert mirror.heads[at].memory_id == "m-mined"
    assert [r.memory_key for r in mirror.records.values()] == [at, want, want]
    assert mirror.edges[: len(edges)] == edges and mirror.dropped == []


@pytest.mark.parametrize("edge", [True, False], ids=["its edge landed", "before its edge"])
async def test_no_part_is_copied_onto_a_mined_decision_at_the_key_the_lookup_chose(
    mirror: _Mirror, edge: bool
) -> None:
    """The key lookup (`recorded_key`) chose the part's key disambiguated by its scope,
    where the mirror holds a record, and the decision there is one the mirror mined,
    stating the part's first version said when it was. Fails when the part is copied over
    it. The fork refuses and the mined decision is left as it is."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    _mined_at(mirror, beside, edge=edge)
    edges = list(mirror.edges)
    assert await _fork_part(read, part) == ("refused", "")
    assert mirror.heads[beside].memory_id == "m-mined"
    assert list(mirror.records) == ["x1"]
    assert mirror.edges == edges and mirror.dropped == []


@pytest.mark.parametrize("edge", [True, False], ids=["its edge landed", "before its edge"])
@pytest.mark.parametrize("form", ["under", "after"], ids=["the run's key form", "the other"])
async def test_a_mined_decision_with_the_keepers_texts_and_times_leaves_it_to_move_whole(
    calls: _Calls, mirror: _Mirror, form: str, edge: bool
) -> None:
    """Nothing stays, so the part holding every version would keep the decision's id; the
    mirror mined the item's copy at that part's key, in either form, stating its first
    version said when it was. Fails when the mined decision is taken for a copy an earlier
    run left (`_copied_before`): the part is copied onto it and the collection's decision
    purged, losing its id, history, links and every row its id names. The keeper is left
    to its move (`_move_keeper`, whose key `_keeper_key` reads), no copy asked."""
    read, part, under, after = _scoped_part()
    read = dataclasses.replace(read, plan=dataclasses.replace(read.plan, keeper=part.origin))
    mirror.held = dict(HELD)
    _mined_at(mirror, under if form == "under" else after, edge=edge)
    assert await dn._narrow_one(CHANGE, read) == ("moved", "")
    assert calls.steps == [f"move {part.origin}"]


@pytest.mark.parametrize("keeper", [False, True], ids=["a part copied", "the keeper"])
@pytest.mark.parametrize("form", ["under", "after"], ids=["the run's key form", "the other"])
async def test_a_decision_citing_the_mirror_is_never_copied_onto_a_mined_one_with_its_edge(
    monkeypatch: pytest.MonkeyPatch, mirror: _Mirror, form: str, keeper: bool
) -> None:
    """The collection's decision cites a document of the mirror, as one a widening moved
    into the collection does (its rows are the mirror's, as mined there), so a copy of a
    part cites it too; the mirror mined the item's copy at the part's key, in either form,
    its edge there landed, stating the part's first version said when it was. Fails when
    that citation makes the mined decision's edge at the mirror's document count for
    nothing and texts and times judge it a copy of the part: the part is written over it,
    or the keeper's move is dropped and the collection's decision purged onto it, losing
    its id, history, links and every row its id names. The part goes at a key of its own,
    and the keeper is left to move whole."""
    read, part, under, after = _scoped_part()
    read = dataclasses.replace(
        read, head=SimpleNamespace(**{**vars(HEAD), "source_resource_id": _MINED})
    )
    at = under if form == "under" else after
    _mined_at(mirror, at, edge=True)
    if keeper:
        moves: list[str] = []

        async def move_keeper(_change: Any, _read: Any, origin: str, *_a: Any) -> str:
            moves.append(origin)
            return ""

        async def no_edit(*_a: Any) -> tuple[bool, bool]:
            return False, False

        async def nothing(*_a: Any, **_k: Any) -> Any:
            return None

        monkeypatch.setattr(dn, "_move_keeper", move_keeper)
        monkeypatch.setattr(dn, "_moves_left", nothing)
        monkeypatch.setattr(dn, "_edits", no_edit)
        monkeypatch.setattr(dn, "_queueing", nothing)
        monkeypatch.setattr(dn.decision_review, "reviewed_state", _seen)
        mirror.held = dict(HELD)
        read = dataclasses.replace(read, plan=dataclasses.replace(read.plan, keeper=part.origin))
        assert await dn._narrow_one(CHANGE, read) == ("moved", "")
        assert moves == [part.origin]
        assert list(mirror.records) == ["x1"]
        return
    item = f"drive/a#{SOURCE_ID}"
    want = (
        disambiguated(under, item_scope(COLLECTION, MIRROR, item, item)) if at == under else under
    )
    assert await _fork_part(read, part) == ("", want)
    assert mirror.heads[at].memory_id == "m-mined"
    assert [r.memory_key for r in mirror.records.values()] == [at, want, want]


_REVISION = "We retry four times."


def _copy_cut_at_first(mirror: _Mirror, at: str) -> None:
    """The keeping part's copy an earlier run began at `at`, cut off after its first
    version and before its edges: that version's record, and its row, which cites what
    the collection's decision cites."""
    copy = HELD["r1"]._replace(memory_key=at, record_id="c1")
    mirror.records["c1"] = copy
    mirror.heads[at] = SimpleNamespace(
        memory_id="m-copy",
        value="served:c1",
        content_sha256=_states(copy),
        source_resource_id=HEAD.source_resource_id,
    )
    _versioned(mirror, at, _states(copy), "m-copy", HEAD.source_resource_id)


def _revised_by_mining(
    mirror: _Mirror, at: str, landed: str, memory_id: str, *, next_version: bool = False
) -> None:
    """A mining of the item's copy, which derives `at`, revising the decision there: its
    row, citing the mirror's document and stating a text of its own, or with
    `next_version` the part's next version said when it was, then, as far as `landed`
    names, its record and its edge at the mirror's document, which names that record
    alone."""
    revision = (
        _record("x2", at, 2, "We retry five times.")
        if next_version
        else _record("x2", at, 3, _REVISION)
    )
    mirror.heads[at] = SimpleNamespace(
        memory_id=memory_id,
        value="served:x2",
        content_sha256=_states(revision),
        source_resource_id=_MINED,
    )
    _versioned(mirror, at, _states(revision), memory_id, _MINED)
    if landed in ("record", "edge"):
        mirror.records["x2"] = revision
    if landed == "edge":
        item = f"drive/a#{SOURCE_ID}"
        mirror.edges = [e for e in mirror.edges if e.address != (MIRROR, item)]
        mirror.edges.append(
            dataclasses.replace(
                _edge(item, "x2"),
                key=extractor_key(MIRROR, at),
                doc_namespace=MIRROR,
                memory_id=memory_id,
            )
        )


_LANDED = ["row", "record", "edge"]
_LANDED_IDS = ["its row", "its record too", "its edge too"]
# How far a mining's revision of a copy landed, and whether it states the part's next
# version said when it was (`_revised_by_mining`).
_REVISIONS = [(landed, nxt) for nxt in (False, True) for landed in _LANDED]
_REVISION_IDS = [
    f"{what}, {text}"
    for text in ("a text of its own", "the part's next version")
    for what in _LANDED_IDS
]


@pytest.mark.parametrize("edit", [True, False], ids=["an edit", "no edit"])
@pytest.mark.parametrize(
    ("landed", "next_version"), [("", False), *_REVISIONS], ids=["no mining", *_REVISION_IDS]
)
async def test_a_keepers_copy_a_mining_revised_since_is_still_the_runs_own(
    calls: _Calls, mirror: _Mirror, landed: str, next_version: bool, edit: bool
) -> None:
    """A decision no widening moved; nothing stays, so the part holding every version
    would keep the decision's id. An earlier run's copy of that part was cut off after
    its first version, before its edges, and a mining of the item's copy, which derives
    the same key, revised it since: its row, citing the mirror's document, then its record
    and its edge there, stating a text of its own or the part's next version said when it
    was. Fails when the mining's rows make the copy read as a mined decision: the decision
    then moves whole beside it with its edit, unread, and the copy stays behind, while a
    run without those rows names the decision `edited`; or when the mining's record of
    the part's next version is taken for the copy's own, and the copy finished over the
    mining's rows. The copy is the run's own by its first record: with an edit the
    decision is left `edited` either way. Without one it waits on the mining's row, which
    no record states (`unrecorded`), and a record of the mining's, past the copy's, which
    no run removes, leaves it `refused`; nothing copied or moved."""
    read, _part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.held = dict(HELD)
    calls.head_edit = edit
    _copy_cut_at_first(mirror, under)
    if landed:
        _revised_by_mining(mirror, under, landed, "m-copy", next_version=next_version)
    records = dict(mirror.records)
    outcome = await dn._narrow_one(CHANGE, read)
    if edit:
        assert (outcome, calls.steps) == (("none", "edited"), [])
    elif landed:
        why = dn.UNRECORDED if landed == "row" else "refused"
        assert (outcome, calls.steps) == (("none", why), [])
    else:
        assert (outcome, calls.steps) == (("moved", ""), ["fork drive/a", "purge (3, 1)"])
    assert mirror.records == records
    # The key's versions are read only once a mining marked it.
    assert mirror.cited_reads == ([under] if landed else [])


@pytest.mark.parametrize(("landed", "next_version"), _REVISIONS, ids=_REVISION_IDS)
async def test_a_parts_copy_a_mining_revised_since_is_never_copied_again_beside_or_over(
    mirror: _Mirror, landed: str, next_version: bool
) -> None:
    """A decision no widening moved: a run's copy of a part was cut off after its first
    version, before its edges, and a mining of the item's copy revised it since, stating
    a text of its own or the part's next version said when it was. Fails when the copy
    reads as a mined decision and the part is copied a second time beside it, or when
    the mining's row or record of the part's next version is taken for the copy's own
    and the copy finished over it. The copy waits on the mining's row while no record
    states it (`unrecorded`), and the mining's record past the copy's refuses it
    (`refused`): nothing is written over it or beside it."""
    read, part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    _revised_by_mining(mirror, under, landed, "m-copy", next_version=next_version)
    records, edges = dict(mirror.records), list(mirror.edges)
    why = dn.UNRECORDED if landed == "row" else "refused"
    assert await _fork_part(read, part) == (why, "")
    assert (mirror.records, mirror.edges, list(mirror.heads)) == (records, edges, [under])


def _copy_holding_a_version_gone(mirror: _Mirror) -> dict[str, KindRecord]:
    """An earlier run's copy of the part at the key under its list origin, cut off before
    its edges, holding its first version and then one the part no longer holds, as a
    source's edit since leaves it; no mining wrote at the key. The mirror's records."""
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    gone = _record("c2", under, 1.5, "We retry six times.")
    mirror.records["c2"] = gone
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-copy", value="served:c2", content_sha256=_states(gone), source_resource_id=""
    )
    _versioned(mirror, under, _states(gone), "m-copy", "")
    return dict(mirror.records)


@pytest.mark.parametrize("edit", [True, False], ids=["an edit", "no edit"])
async def test_a_keepers_copy_holding_a_version_the_part_no_longer_holds_is_refused(
    calls: _Calls, mirror: _Mirror, edit: bool
) -> None:
    """Nothing stays, and the keeping part's copy an earlier run left holds a version the
    part no longer holds (`_copy_holding_a_version_gone`). Fails when that record leaves
    the decision waiting (`unrecorded`) for a record no run writes, so it is retried for
    good. Its edit is read first, which names it `edited`; without one it is `refused`,
    nothing copied or moved."""
    read, _part = _forked("r1", "r2")
    records = _copy_holding_a_version_gone(mirror)
    mirror.held = dict(HELD)
    calls.head_edit = edit
    want = ("none", "edited" if edit else "refused")
    assert (await dn._narrow_one(CHANGE, read), calls.steps) == (want, [])
    assert (mirror.records, mirror.cited_reads) == (records, [])


async def test_a_parts_copy_holding_a_version_the_part_no_longer_holds_is_refused(
    mirror: _Mirror,
) -> None:
    """A part's copy an earlier run left holds a version the part no longer holds
    (`_copy_holding_a_version_gone`). Fails when that record leaves the copy waiting
    (`unrecorded`) for a record no run writes. The copy is refused, nothing written."""
    read, part = _forked("r1", "r2")
    records = _copy_holding_a_version_gone(mirror)
    assert await _fork_part(read, part) == ("refused", "")
    assert (mirror.records, mirror.cited_reads) == (records, [])


async def test_a_mined_record_no_version_states_is_taken_for_a_minings(
    mirror: _Mirror,
) -> None:
    """At the part's key a mined decision, its row citing the mirror's document, whose
    record states the part's first version said when it was, and no memory version of
    the key states that record, so nothing tells who wrote it. Fails when it is taken for
    a copy of the part and the part's next version written over it. It is taken for a
    mining's, and the part is copied beside it."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    _mined_at(mirror, under, edge=False)
    mirror.heads[under].content_sha256 = _states(mirror.records["x1"])
    mirror.versions[under] = []
    assert await _fork_part(read, part) == ("", beside)
    assert mirror.heads[under].memory_id == "m-mined"
    assert [r.memory_key for r in mirror.records.values()] == [under, beside, beside]
    assert mirror.cited_reads == [under]


async def test_a_retired_mined_decision_with_no_row_is_judged_by_its_history(
    mirror: _Mirror,
) -> None:
    """At the part's key a decision the mirror mined and the cascade retired since: its
    record stays, stating the part's first version said when it was, but no row is served
    and no edge stands, and its history's first version cites the mirror's document.
    Fails when that history is never read, and the key is taken for a copy of the part
    whose rows are gone, which refuses the part for good. Its history marks it mined and
    the part is copied beside it."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    _mined_at(mirror, under, edge=False)
    del mirror.heads[under]
    assert await _fork_part(read, part) == ("", beside)
    assert [r.memory_key for r in mirror.records.values()] == [under, beside, beside]
    assert mirror.cited_reads == [under]


@pytest.mark.parametrize("edit", [True, False], ids=["an edit", "no edit"])
async def test_a_retired_mined_decision_with_no_row_leaves_the_keeper_to_move_whole(
    calls: _Calls, mirror: _Mirror, edit: bool
) -> None:
    """Nothing stays, and at the keeping part's key a decision the mirror mined and the
    cascade retired since, with no row or edge left, whose record states the part's first
    version said when it was. Fails when it is taken for a copy an earlier run left: the
    decision is named `edited` for that record, or the keeper's copy is refused at it,
    where a run without that record moves the decision whole. Its history marks it mined,
    and the keeper moves whole, its edit unread."""
    read, _part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.held = dict(HELD)
    calls.head_edit = edit
    _mined_at(mirror, under, edge=False)
    del mirror.heads[under]
    assert await dn._narrow_one(CHANGE, read) == ("moved", "")
    assert (calls.steps, calls.edit_reads, mirror.cited_reads) == (["move drive/a"], 0, [under])


@pytest.mark.parametrize("made", ["row", "cut", "whole"], ids=["its first row", "cut off", "whole"])
async def test_a_copy_an_older_build_made_at_the_runs_key_beside_a_partial_one_is_gone_on_from(
    mirror: _Mirror, made: str
) -> None:
    """A split begun at the other key form left a copy of the part there holding its
    first version and then one the part no longer holds; an older build, which passes
    such a copy over, copied the part again at the key the run derives and left the
    decision owed: cut off between its first version's row and its record, which under
    ClickHouse alone never lands, after that version, or whole. Fails when the run
    refuses at the other form's copy, which no run removes, so a split the older build
    would finish is left for a person. The run goes on from the copy at its own key, and
    nothing is written at the other form."""
    read, part, under, after = _scoped_part()
    if made == "row":
        mirror.heads[under] = SimpleNamespace(
            memory_id="m-copy",
            value="served:row",
            content_sha256=_states(HELD["r1"]),
            source_resource_id="",
        )
    else:
        mirror.fail_at = None if made == "whole" else 1
        with contextlib.nullcontext() if made == "whole" else pytest.raises(RuntimeError):
            await _fork_part(read, part)
        mirror.fail_at = None
    gone = _record("o2", after, 1.5, "We retry six times.")
    mirror.records.update(o1=HELD["r1"]._replace(memory_key=after, record_id="o1"), o2=gone)
    mirror.heads[after] = SimpleNamespace(
        memory_id="m-earlier",
        value="served:o2",
        content_sha256=_states(gone),
        source_resource_id="",
    )
    there = {r: rec for r, rec in mirror.records.items() if rec.memory_key == after}
    assert await _fork_part(read, part) == ("", under)
    at = [
        json.loads(r.record_json)["outcome"]
        for r in mirror.records.values()
        if r.memory_key == under
    ]
    assert at == ["We retry three times.", "We retry five times."]
    assert {r: rec for r, rec in mirror.records.items() if rec.memory_key == after} == there
    assert mirror.heads[after].memory_id == "m-earlier"
    assert any(e.key == extractor_key(MIRROR, under) for e in mirror.edges)


async def test_a_widened_decisions_partial_copy_at_the_other_form_goes_on_beside_a_minings_row(
    mirror: _Mirror,
) -> None:
    """A decision a widening moved into the collection, whose head cites the mirror. A
    split begun at the other key form left a copy of the part there holding its first
    version and nothing past it, and at the key the run derives a mining of the item's
    copy wrote its first row, citing the mirror as the copy would, before its record.
    Fails when the run reads past the other form's copy, which it can go on from
    (`_goes_on`), and takes that row for a copy whose record has not landed: the
    decision waits on the mining (`unrecorded`). The run goes on from its copy at the
    other form, the mining's row left as it is."""
    read, part, under, after = _scoped_part()
    read = dataclasses.replace(
        read, head=SimpleNamespace(**{**vars(HEAD), "source_resource_id": _MINED})
    )
    first = HELD["r1"]._replace(memory_key=after, record_id="o1")
    mirror.records["o1"] = first
    mirror.heads[after] = SimpleNamespace(
        memory_id="m-earlier",
        value="served:o1",
        content_sha256=_states(first),
        source_resource_id=_MINED,
    )
    mirror.heads[under] = SimpleNamespace(
        memory_id="m-mined",
        value="served:x1",
        content_sha256=_states(HELD["r1"]),
        source_resource_id=_MINED,
    )
    assert await _fork_part(read, part) == ("", after)
    at = [
        json.loads(r.record_json)["outcome"]
        for r in mirror.records.values()
        if r.memory_key == after
    ]
    assert at == ["We retry three times.", "We retry five times."]
    assert mirror.heads[under].memory_id == "m-mined"
    assert not any(r.memory_key == under for r in mirror.records.values())


@pytest.mark.parametrize("edit", [True, False], ids=["an edit", "no edit"])
@pytest.mark.parametrize("landed", [True, False], ids=["its records", "its rows alone"])
async def test_a_keepers_move_an_older_build_began_at_the_runs_key_beside_a_partial_copy(
    calls: _Calls, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, landed: bool, edit: bool
) -> None:
    """Nothing stays. A split begun at the other key form left a copy of the keeping
    part there holding its first version and then one the part no longer holds; an older
    build, which passes such a copy over, began the decision's move whole to the key the
    run derives and was cut off. Fails when the run refuses at the other form's copy
    while the move's records are at its key: the move then never finishes. Once those
    records are there the move goes on (`_move_left`), the decision moving whole with its
    edit unread; before they land, the key holds only rows under the decision's own
    memory id, so the run refuses at the other form's copy, its edit read first, and
    removes the move's rows (`_moves_left` with no keeper)."""
    read, part, under, after = _scoped_part()
    read = dataclasses.replace(read, plan=dataclasses.replace(read.plan, keeper=part.origin))
    mirror.held = dict(HELD)
    calls.head_edit = edit
    gone = _record("o2", after, 1.5, "We retry six times.")
    mirror.records.update(o1=HELD["r1"]._replace(memory_key=after, record_id="o1"), o2=gone)
    mirror.heads[after] = SimpleNamespace(
        memory_id="m-earlier",
        value="served:o2",
        content_sha256=_states(gone),
        source_resource_id="",
    )
    # The move keeps the decision's memory id and its records' ids.
    mirror.heads[under] = SimpleNamespace(
        memory_id=HEAD.memory_id,
        value="served:r2",
        content_sha256=_states(HELD["r2"]),
        source_resource_id="",
    )
    if landed:
        mirror.records.update({r: HELD[r]._replace(memory_key=under) for r in ("r1", "r2")})
    removed: list[str | None] = []

    async def moves_left(_change: Any, _read: Any, keeper: str | None, _own: Any) -> str:
        removed.append(keeper)
        return ""

    monkeypatch.setattr(dn, "_moves_left", moves_left)
    outcome = await dn._narrow_one(CHANGE, read)
    if landed:
        assert (outcome, calls.steps, calls.edit_reads) == (("moved", ""), ["move drive/a"], 0)
        assert removed == [part.origin]
    else:
        want = ("none", "edited" if edit else "refused")
        assert (outcome, calls.steps, calls.edit_reads) == (want, [], 1)
        assert removed == [None]


async def test_a_partial_copy_at_the_other_key_form_past_the_part_is_never_copied_again(
    mirror: _Mirror,
) -> None:
    """A split begun at the other key form left a copy of the part there, cut off before
    its edges, holding its first version and then one the part no longer holds. Fails
    when that copy is passed over and the part copied afresh at the key the run derives,
    leaving two copies of it in the mirror. The copy is refused, nothing written."""
    read, part, _under, after = _scoped_part()
    gone = _record("c2", after, 1.5, "We retry six times.")
    mirror.records.update(c1=HELD["r1"]._replace(memory_key=after, record_id="c1"), c2=gone)
    mirror.heads[after] = SimpleNamespace(
        memory_id="m-copy", value="served:c2", content_sha256=_states(gone), source_resource_id=""
    )
    records = dict(mirror.records)
    assert await _fork_part(read, part) == ("refused", "")
    assert (mirror.records, list(mirror.heads)) == (records, [after])


@pytest.mark.parametrize("landed", ["", *_LANDED], ids=["no mining", *_LANDED_IDS])
async def test_a_widened_decisions_edit_is_named_by_no_minings_record_at_its_keepers_key(
    calls: _Calls, mirror: _Mirror, landed: str
) -> None:
    """A decision a widening moved into the collection, whose head cites the mirror, so no
    citation tells a mined decision from a copy of its part; nothing stays, and its head
    holds a writer's own edit. At the keeping part's key a mining of the item's copy
    writes its row, stating the part's first version, then its record, said when that
    version was, then its edge at the mirror's document. Fails when the decision is named
    `edited` while the mining's record stands there before its edge: a run without that
    record moves the decision whole, its edit with it, and names nothing, so the name
    would turn on a row of the mirror. A copy that texts and times alone tell from a
    mining's leaves a lost edit `unrecorded`, unnamed; once the mining's edge marks the
    key mined, the decision moves whole."""
    read, _part = _forked("r1", "r2")
    widened = SimpleNamespace(**{**vars(HEAD), "source_resource_id": _MINED})
    read = dataclasses.replace(read, head=widened)
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.held = dict(HELD)
    calls.head_edit = True
    if landed:
        _mined_at(mirror, under, edge=landed == "edge")
        mirror.heads[under].content_sha256 = _states(mirror.records["x1"])
        if landed == "row":
            del mirror.records["x1"]
    outcome = await dn._narrow_one(CHANGE, read)
    assert outcome[1] not in dn.NAMED_REASONS
    moves = landed in ("", "edge")
    assert outcome == (("moved", "") if moves else ("none", dn.UNRECORDED))
    assert calls.steps == (["move drive/a"] if moves else [])


def _mined_and_revised(mirror: _Mirror) -> tuple[str, str]:
    """A decision the mirror mined from the item's copy at the part's key, its first record
    stating the part's first version said when it was, which a later mining revised, so
    its row and its edge name the revision alone. The key, and the key beside it."""
    item = f"drive/a#{SOURCE_ID}"
    under = under_origin(KEY, item)
    _mined_at(mirror, under, edge=True)
    _revised_by_mining(mirror, under, "edge", "m-mined")
    return under, disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))


async def test_a_mined_decision_revised_since_is_no_copy_of_the_part_whatever_its_first_record(
    mirror: _Mirror,
) -> None:
    """A decision no widening moved, and at its part's key a mined decision whose first
    record states the part's first version, revised since (`_mined_and_revised`). Fails
    when that first record makes it read as a copy of the part: the part waits on it for
    good, or is written over it. Its first version's row cites the mirror's document, so
    it is a mined decision, and the part is copied beside it."""
    read, part = _forked("r1", "r2")
    under, beside = _mined_and_revised(mirror)
    edges = list(mirror.edges)
    assert await _fork_part(read, part) == ("", beside)
    assert mirror.heads[under].memory_id == "m-mined"
    assert [r.memory_key for r in mirror.records.values()] == [under, under, beside, beside]
    assert mirror.edges[: len(edges)] == edges


async def test_a_mined_decision_revised_since_leaves_the_keeper_to_move_whole(
    calls: _Calls, mirror: _Mirror
) -> None:
    """The same mined decision at the keeping part's key, nothing staying: fails when it
    is taken for a copy an earlier run left, which leaves the decision waiting on it for
    good, or named `edited` by it. The keeper moves whole, its edit unread."""
    read, _part = _forked("r1", "r2")
    mirror.held = dict(HELD)
    calls.head_edit = True
    _mined_and_revised(mirror)
    records = dict(mirror.records)
    assert await dn._narrow_one(CHANGE, read) == ("moved", "")
    assert (calls.steps, calls.edit_reads, mirror.records) == (["move drive/a"], 0, records)


@pytest.mark.parametrize(
    "lacks",
    ["older", "stating", "later"],
    ids=[
        "a version older than the one stating its first record",
        "the version stating its first record",
        "a later version only",
    ],
)
async def test_a_copys_key_whose_versions_clickhouse_lacks_is_judged_once_they_cannot_change_it(
    calls: _Calls, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, lacks: str
) -> None:
    """Under Postgres, the keeping part's copy a mining revised since, and the authority's
    journal holds a version of that key ClickHouse lacks. One older than the first version
    ClickHouse holds stating the copy's first record, or any while none states it, may be
    the row that wrote that record: fails when the copy is judged without it, either way.
    The decision is left `busy`, nothing copied or moved, its edit unread. A later one,
    such as a further revision not delivered yet, changes no judgment: fails when it
    leaves the decision `busy` before its edit is read. The edit names it `edited`."""
    read, _part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    mirror.held = dict(HELD)
    calls.head_edit = True
    _copy_cut_at_first(mirror, under)
    _revised_by_mining(mirror, under, "edge", "m-copy")
    held = mirror.versions[under]
    if lacks == "older":
        mirror.versions[under] = [v._replace(version=v.version + 1) for v in held]
    elif lacks == "stating":
        mirror.versions[under] = held[1:]
    asked = _journal(monkeypatch, 1, 2, 3)
    if lacks == "later":
        assert await dn._narrow_one(CHANGE, read) == ("none", "edited")
        assert (calls.steps, calls.edit_reads) == ([], 1)
    else:
        assert await dn._narrow_one(CHANGE, read) == ("none", "busy")
        assert (calls.steps, calls.edit_reads) == ([], 0)
    assert asked == [(("acme", *extractor_key(MIRROR, under)), ["m-copy"])]


def _journal(monkeypatch: pytest.MonkeyPatch, *held: int) -> list[Any]:
    """Under Postgres, the authority's journal holding versions `held` of every key it is
    asked for; the keys and memory ids it was asked for."""
    asked: list[Any] = []

    async def key_versions(key: Any, ids: list[str]) -> list[Any]:
        asked.append((key, ids))
        return [SimpleNamespace(version=v) for v in held]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "key_versions", key_versions)
    return asked


async def test_a_parts_copy_whose_key_clickhouse_lacks_an_older_version_of_leaves_it_busy(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a part's copy a mining revised since, and the authority's journal
    holds a version of that key older than the first ClickHouse holds stating the copy's
    first record, which may be the row that wrote it. Fails when the fork's read of the
    key raises, which leaves the decision `failed` with a log line a run without that row
    does not write, or when the copy is judged without that version. The fork answers
    `busy`, nothing written."""
    read, part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    _revised_by_mining(mirror, under, "edge", "m-copy")
    mirror.versions[under] = [v._replace(version=v.version + 1) for v in mirror.versions[under]]
    asked = _journal(monkeypatch, 1, 2, 3)
    records, edges = dict(mirror.records), list(mirror.edges)
    assert await _fork_part(read, part) == ("busy", "")
    assert (mirror.records, mirror.edges) == (records, edges)
    assert asked == [(("acme", *extractor_key(MIRROR, under)), ["m-copy"])]


async def test_a_key_read_again_after_its_edges_were_purged_that_waits_on_a_version_is_busy(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, the key the lookup chose holds only another decision's edge, which
    the fork purges, and by its read again a copy of the part that a mining revised
    stands there, whose key the authority's journal holds an older version of than
    ClickHouse does. Fails when that read raises, which leaves the decision `failed`. The
    fork answers `busy`, nothing written."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    mirror.edges.append(
        dataclasses.replace(
            _edge("drive/a", "o1"), key=extractor_key(MIRROR, beside), memory_id="m-other"
        )
    )

    async def chose(_org: str, key: str, scope: Any) -> tuple[str, None]:
        return disambiguated(key, scope), None

    async def purge_left(_org: str, _namespace: str, key: str, _ids: Any, **_k: Any) -> str:
        mirror.edges = [e for e in mirror.edges if e.key != extractor_key(MIRROR, key)]
        _copy_cut_at_first(mirror, key)
        _revised_by_mining(mirror, key, "edge", "m-copy")
        mirror.versions[key] = [v._replace(version=v.version + 1) for v in mirror.versions[key]]
        return ""

    async def no_rows(*_a: Any) -> list[Any]:
        return []

    monkeypatch.setattr(dn, "recorded_key", chose)
    monkeypatch.setattr(dn.decision_moves, "purge_left", purge_left)
    monkeypatch.setattr(pg_memory, "identities_at_keys", no_rows)
    _journal(monkeypatch, 1, 2, 3)
    assert await _fork_part(read, part) == ("busy", "")
    assert set(mirror.records) == {"c1", "x2"}


async def test_a_copys_write_the_store_refuses_as_overloaded_is_raised_not_left_busy(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres, a part's copy cut off after its first version, whose next version's
    write the store refuses as overloaded. Fails when the fork answers `busy` for it, as
    for a read of the key that waits on a version: a write's error reaches the run, as it
    does on every other write path."""
    read, part = _forked("r1", "r2")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    _journal(monkeypatch, 1)

    async def overloaded(*_a: Any, **_k: Any) -> Any:
        raise OverloadedError("the store is overloaded")

    monkeypatch.setattr(dn, "copy_version", overloaded)
    with pytest.raises(OverloadedError):
        await _fork_part(read, part)
    assert list(mirror.records) == ["c1"]


@pytest.mark.parametrize("lacks", ["between", "after"], ids=["between theirs", "after both"])
async def test_a_copys_two_records_wait_on_any_version_older_than_the_later_ones_first(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch, lacks: str
) -> None:
    """Under Postgres, a part of three versions whose copy holds the first two, and a
    mining's row over it with no record. ClickHouse holds the versions that first stated
    the two records, and the authority's journal one more, between them or after both.
    Fails when only the first record's version bounds the check. Between them the fork
    answers `busy`, since that version may be the row that first stated the second
    record; after both, it changes no judgment, and the copy waits on the mining's row
    (`unrecorded`)."""
    held = {**HELD, "r3": _record("r3", KEY, 2.5, "We retry seven times.")}
    read, part = _forked("r1", "r2", "r3")
    under = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    _copy_cut_at_first(mirror, under)
    second = held["r2"]._replace(memory_key=under, record_id="c2")
    mirror.records["c2"] = second
    _versioned(mirror, under, _states(second), "m-copy", HEAD.source_resource_id)
    _revised_by_mining(mirror, under, "row", "m-copy")
    # ClickHouse holds versions 1 and 3, the two records' rows, and 4, the mining's.
    renumbered = zip(mirror.versions[under], (1, 3, 4), strict=True)
    mirror.versions[under] = [v._replace(version=n) for v, n in renumbered]
    _journal(monkeypatch, *((1, 2, 3, 4) if lacks == "between" else (1, 3, 4, 5)))
    want = ("busy", "") if lacks == "between" else (dn.UNRECORDED, "")
    assert await dn._fork(CHANGE, read, part, held, own=await dn._own(CHANGE, read)) == want
    assert set(mirror.records) == {"c1", "c2"}


async def _seen(*_a: Any) -> tuple[int, int]:
    return (3, 1)


@pytest.mark.parametrize(
    ("lookup", "both", "left"),
    [(False, False, ""), (False, True, ""), (True, False, ""), (True, False, "busy")],
    ids=[
        "its own key",
        "its own key and the key beside",
        "the key the lookup chose",
        "the key the lookup chose, its purge not confirmed",
    ],
)
async def test_no_part_is_copied_onto_another_decisions_edges_alone(
    monkeypatch: pytest.MonkeyPatch, mirror: _Mirror, lookup: bool, both: bool, left: str
) -> None:
    """The part's key holds no record and serves no row, but another decision's live edge
    at the part's document: what a removal whose rows went leaves until its edges are
    written `deleted`, which nothing else removes. Fails when the key is taken for an empty
    one and the part copied over that edge, whose sort key the copy's edge would share at
    the document both cite, so under FINAL one would hide the other; or when the fork stays
    `busy` there for good. The part goes beside such a key. A key it is copied to that
    holds such an edge (the key the lookup chose, or the key beside when that holds one
    too) is purged whole first, under the lease of the edge's memory id, and the part is
    copied there once the purge is confirmed; `busy`, with nothing written, until then."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    edged = [beside] if lookup else [under, beside] if both else [under]
    for at in edged:
        mirror.edges.append(
            dataclasses.replace(
                _edge("drive/a", "o1"), key=extractor_key(MIRROR, at), memory_id="m-other"
            )
        )
    asked: list[tuple[str, str, list[str]]] = []

    async def purge_left(_org: str, namespace: str, key: str, ids: Any, **_k: Any) -> str:
        asked.append((namespace, key, sorted(ids)))
        if not left:
            mirror.edges = [e for e in mirror.edges if e.key != extractor_key(MIRROR, key)]
        return left

    monkeypatch.setattr(dn.decision_moves, "purge_left", purge_left)
    if lookup:

        async def chose(_org: str, key: str, scope: Any) -> tuple[str, None]:
            return disambiguated(key, scope), None

        monkeypatch.setattr(dn, "recorded_key", chose)
    purged = [(MIRROR, beside, ["m-other"])] if lookup or both else []
    if left:
        assert await _fork_part(read, part) == (left, "")
        assert asked == purged and mirror.records == {}
        return
    assert await _fork_part(read, part) == ("", beside)
    assert asked == purged
    assert {r.memory_key for r in mirror.records.values()} == {beside}
    assert [e.memory_id for e in mirror.edges if e.key == extractor_key(MIRROR, beside)] != []
    assert "m-other" not in {
        e.memory_id for e in mirror.edges if e.key == extractor_key(MIRROR, beside)
    }


@pytest.mark.parametrize(
    "case",
    ["edges alone", "history", "a row of theirs", "edged again"],
)
async def test_a_key_of_leftover_edges_is_purged_under_every_id_it_holds(
    monkeypatch: pytest.MonkeyPatch, mirror: _Mirror, case: str
) -> None:
    """The key the lookup chose holds no record and serves no row but another decision's
    live edge at the part's document, and the fork purges it whole through the real
    `purge_left`. Fails when the purge leases, or takes by id, fewer memory ids than the
    key holds, an id its history alone carries among them; or when a row of theirs that
    stands there (a tombstone too) answers anything but `refused` with nothing written; or
    when a key that is still edged after its purge is confirmed is copied onto rather than
    `busy`."""
    read, part, under, _after = _scoped_part()
    item = f"drive/a#{SOURCE_ID}"
    beside = disambiguated(under, item_scope(COLLECTION, MIRROR, item, item))
    at = extractor_key(MIRROR, beside)
    leftover = dataclasses.replace(_edge("drive/a", "o1"), key=at, memory_id="m-other")
    mirror.edges.append(leftover)
    held = ["m-other"]
    if case == "history":
        mirror.history[beside] = {"m-gone"}
        held = ["m-gone", "m-other"]
    got: dict[str, Any] = {}

    async def chose(_org: str, key: str, scope: Any) -> tuple[str, None]:
        return disambiguated(key, scope), None

    @contextlib.asynccontextmanager
    async def leased(_org: str, ids: dict[str, str], **_k: Any) -> AsyncIterator[dict]:
        got["leased"] = sorted(ids.values())
        yield {}

    async def heads(_org: str, namespace: str, keys: list[str], **_k: Any) -> dict[str, Any]:
        assert namespace == MIRROR and keys == [beside]
        tombstone = SimpleNamespace(memory_id="m-other", version=4)
        return {beside: tombstone} if case == "a row of theirs" else {}

    async def purge(_org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        assert namespace == MIRROR and keys == [beside] and kw["held"] == {}
        got["with_ids"] = {k: sorted(ids) for k, ids in kw["with_ids"].items()}
        if case != "edged again":
            mirror.edges = [e for e in mirror.edges if e.key != at]
        return set(keys), set()

    monkeypatch.setattr(dn, "recorded_key", chose)
    monkeypatch.setattr(dn.decision_moves, "_leased", leased)
    monkeypatch.setattr(dn.decision_moves, "extractor_heads", heads)
    monkeypatch.setattr(dn.decision_moves, "_purge", purge)
    forked = await _fork_part(read, part)
    assert got["leased"] == held
    if case == "a row of theirs":
        assert forked == ("refused", "") and "with_ids" not in got
        assert mirror.records == {} and mirror.edges == [leftover]
        return
    assert got["with_ids"] == {beside: held}
    if case == "edged again":
        assert forked == ("busy", "") and mirror.records == {}
        return
    assert forked == ("", beside)
    assert {r.memory_key for r in mirror.records.values()} == {beside}
    assert "m-other" not in {e.memory_id for e in mirror.edges if e.key == at}


@pytest.mark.parametrize("keeper", ["b", None], ids=["the new part keeps the id", "none does"])
async def test_a_move_left_where_the_authority_alone_holds_its_head_is_removed(
    monkeypatch: pytest.MonkeyPatch, keeper: str | None
) -> None:
    """Under Postgres, a stopped move's versions under the key of a part that left the plan
    are in the authority's journal and not yet in ClickHouse. Fails when the run reads
    ClickHouse alone for the keys holding the decision's ids, and so leaves them: the
    collection's decision is then purged or moved with its memory id still in the mirror
    there. The authority's heads name the key and mark it the decision's, and it is
    removed."""
    removed: list[str] = []

    async def incarnations(_org: str, namespace: str, keys: list[str]) -> dict[str, set[str]]:
        return {KEY: {"m-1"}} if namespace == COLLECTION else {}

    async def none(*_a: Any) -> dict[str, set[str]]:
        return {}

    async def head_keys_by_ids(_org: str, namespace: str, ids: list[str]) -> dict[str, set[str]]:
        assert namespace == MIRROR
        return {"m-1": {_UNDER}} if "m-1" in ids else {}

    async def identities_at_keys(_org: str, namespace: str, keys: list[str]) -> list[Any]:
        assert namespace == MIRROR
        return [(*dn.purge_store.EXTRACTOR, k, None, "m-1", False) for k in keys if k == _UNDER]

    async def remove_moved(_org: str, _copies: Any, **kw: Any) -> str:
        removed.append(kw["to_key"])
        return ""

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(dn.purge_store, "incarnations", incarnations)
    monkeypatch.setattr(dn.purge_store, "record_ids", none)
    monkeypatch.setattr(dn.decision_sources, "edges_of_decisions", none)
    monkeypatch.setattr(pg_memory, "head_keys_by_ids", head_keys_by_ids)
    monkeypatch.setattr(pg_memory, "identities_at_keys", identities_at_keys)
    monkeypatch.setattr(dn.decision_moves, "remove_moved", remove_moved)
    plan = SplitPlan((_split("r1", "move", "b"),), (_part("b", "r1"),), keeper="b")
    assert await _moves_left(CHANGE, _read(plan), keeper) == ""
    assert removed == [_UNDER]


@pytest.mark.parametrize("ready", [True, False], ids=["after the mark", "before it"])
async def test_a_part_is_copied_under_the_key_form_every_live_server_writes(
    mirror: _Mirror, ready: bool
) -> None:
    """A part of a decision at a scope's key is copied under the base key with its list
    origin's digest once every live server writes that form, and until then after the
    whole key, as an older build copies it: that build would otherwise copy the part
    again at its own form when it goes on with the split."""
    mirror.keys_ready = ready
    read, part, under, after = _scoped_part()
    want = under if ready else after
    assert await _fork_part(read, part) == ("", want)
    assert {r.memory_key for r in mirror.records.values()} == {want}


async def test_a_widened_decision_narrowed_back_to_its_origin_keeps_its_key_and_copies_beside(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-item decision a widening moved into the collection carries its list origin's
    digest: narrowed back to that origin, the key the part derives is the decision's own,
    which the collection holds, so a copy of the part goes beside it, at that key
    disambiguated by the part's scope (`recorded_key`), while the decision moved whole
    keeps its key (`_keeper_key`)."""
    origin = f"drive/a#{SOURCE_ID}"
    widened = under_origin(KEY, origin)
    beside = disambiguated(widened, item_scope(COLLECTION, MIRROR, origin, origin))

    async def active_record(_org: str, namespace: str, _schema: str, key: str, **_: Any) -> Any:
        return object() if (namespace, key) == (COLLECTION, widened) else None

    async def ready() -> bool:
        return True

    async def none(_org: str, _namespace: str, keys: list[str], **_k: Any) -> dict[str, set[str]]:
        return {}

    monkeypatch.setattr(dn, "recorded_key", decision_scope_keys.recorded_key)
    monkeypatch.setattr(decision_scope_keys, "active_record", active_record)
    monkeypatch.setattr(decision_scope_keys.decision_gates, "scope_ready", ready)
    monkeypatch.setattr(dn.purge_store, "incarnations", none)
    monkeypatch.setattr(dn.purge_store, "record_ids", none)
    part = Part("drive/a", ("r1", "r2"), (_edge("drive/a", "r1", "r2"),))
    plan = SplitPlan(tuple(_split(r, "move", "drive/a") for r in ("r1", "r2")), (part,), None)
    read = dn._Read(widened, HEAD, [], list(part.edges), frozenset(), plan)  # type: ignore[arg-type]
    assert await _fork_part(read, part) == ("", beside)
    assert (await _keeper_key(CHANGE, read, "drive/a"))[:3] == (widened, [], "")


@pytest.mark.parametrize("purged", [False, True], ids=["before its purge", "after it"])
async def test_a_settle_cut_after_its_first_write_is_settled_again_over_its_copy(
    mirror: _Mirror, runs: _Runs, purged: bool
) -> None:
    """A settle stops after it stripped the version to be stated again, before or after
    it purged the version that left, and before it dropped the item's edge: the next run
    takes the copy as it is, whose first version still says what the stripped one said,
    and settles again, never refused for the key its own copy holds."""
    mirror.held = dict(HELD)
    runs.queueing = _queued(r1=(WIDE,))
    fork_key = under_origin(KEY, f"drive/a#{SOURCE_ID}")
    assert await dn._narrow_one(CHANGE, _shared("r1", "r2")) == ("split", "")
    copies, edges = dict(mirror.records), list(mirror.edges)
    stripped = _record("r1", KEY, 1, "", scenario="")
    mirror.held = {"r1": stripped} if purged else {"r1": stripped, "r2": HELD["r2"]}
    again = _shared("r1") if purged else _shared("r1", "r2")
    assert await dn._narrow_one(CHANGE, again) == ("split", "")
    assert runs.steps == ["settle", f"join {fork_key}"] * 2
    assert (mirror.records, mirror.edges, mirror.dropped) == (copies, edges, [])
