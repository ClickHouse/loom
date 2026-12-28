"""The caller's private notes beside the first page of a team's list (`memory.list`) and
under a key the team holds no row of (`memory.get`)."""

from __future__ import annotations

import asyncio
import gc
import warnings
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.ch import NoRoom
from server.memory import store as memory_repo
from server.memory.api.models_crud import (
    HeldWriteVersion,
    MemoryGetInput,
    MemoryGetOutput,
    MemoryListInput,
    MemoryListOutput,
    _MemoryListEntry,
)
from server.memory.app import handlers, private_notes, query, restore_marks
from server.memory.app.read_coverage import present_read_coverage
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_memory_list_restore_refused import DELETED, _row
from tests.unit.test_memory_refusals import _Policy

TEAM, HOME = "payments", "personal-ada"


def _entry(key: str, *tags: str) -> _MemoryListEntry:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return _MemoryListEntry(
        memory_key=key,
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=at,
        tags=list(tags),
    )


NOTE, RULE = _entry("note", f"private-to:{TEAM}"), _entry("rule")
ASKED = MemoryGetInput(org="acme", namespace=TEAM, agent="helper", memory_key="note")


def _reach(org: str = "acme", team: str = TEAM) -> private_notes.PrivateReach:
    return private_notes.PrivateReach(HOME, team, "ada@example.com", org)


class _Lists:
    """What each namespace's list answers, and the lists asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[MemoryListInput] = []
        self.home: MemoryListOutput | None = None
        self.person, self.holds = True, True
        monkeypatch.setattr(query, "_listed", self._listed)
        monkeypatch.setattr(private_notes, "reach", self._reach)
        monkeypatch.setattr(private_notes, "holds", self._holds)
        degradations.begin()
        note_budget_shape("")

    async def _reach(self, org: str, team: str, **_: Any) -> private_notes.PrivateReach | None:
        return _reach(org, team) if self.person else None

    async def _holds(self, to: private_notes.PrivateReach) -> bool:
        return self.holds

    async def _listed(self, input: MemoryListInput) -> MemoryListOutput:
        self.asked.append(input)
        if input.namespace == TEAM:
            return MemoryListOutput(entries=[RULE], total=7, truncated=True)
        return self.home or await asyncio.Event().wait()  # type: ignore[func-returns-value]

    async def read(self, **more: Any) -> MemoryListOutput:
        asked = MemoryListInput(org="acme", namespace=TEAM, agent="helper", limit=1, **more)
        return await asyncio.wait_for(query.handle_memory_list_op(asked), 10)


async def test_a_stalled_home_gives_the_page_inside_its_budget_with_its_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _Lists(monkeypatch).read()
    team = MemoryListOutput(
        entries=[RULE], total=7, truncated=True, coverage=present_read_coverage(1)
    )
    assert out.model_dump() == team.model_dump()
    assert degradations.current() == ["memory.list: private_notes_unread (TimeoutError)"]
    assert current_budget_shape() == "private"
    budget_ms = OP_SHAPE_BUDGETS_P99_MS["memory.list"]["private"]
    assert private_notes.READ_S * 1000 < budget_ms


async def test_the_notes_of_every_agent_stand_apart_from_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)
    lists.home = MemoryListOutput(entries=[NOTE], total=61, truncated=True)
    out = await lists.read(known_version="5", tags=["topic"])
    assert (out.entries, out.total, out.truncated) == ([RULE], 7, True)
    assert (out.private_entries, out.private_total) == ([NOTE], 61)
    assert out.private_namespace == HOME
    team = private_notes.team_part(out)
    # Each part's coverage counts the entries it holds.
    assert (out.coverage, team.coverage) == (present_read_coverage(2), present_read_coverage(1))
    assert not {"private_entries", "private_total", "private_namespace"} & team.model_dump().keys()
    (asked,) = [i for i in lists.asked if i.namespace == HOME]
    assert (asked.private_to, asked.agent, asked.limit) == (TEAM, "*", query.PRIVATE_ENTRIES)
    assert (asked.known_version, asked.tags) == (None, ["topic"])
    assert not asked._count_today  # the answer has no field for that count


@pytest.mark.parametrize(("person", "shape"), [(True, "private"), (False, "")])
async def test_the_budget_says_who_was_asked_for_and_never_whether_a_note_is_held(
    monkeypatch: pytest.MonkeyPatch, person: bool, shape: str
) -> None:
    lists = _Lists(monkeypatch)
    lists.person, lists.holds = person, False
    out = await lists.read()
    assert current_budget_shape() == shape
    assert len(lists.asked) == 1 and "private_total" not in out.model_dump()


async def test_a_page_priced_for_its_restore_marks_keeps_that_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of deleted rows that read the refusal policy for its marks is priced above
    the private read, which runs beside it. Fails when the private read's shape, noted
    after the page's, holds the request to the smaller budget."""
    lists = _Lists(monkeypatch)
    lists.holds = False
    listed = lists._listed

    async def marked(input: MemoryListInput) -> MemoryListOutput:
        note_budget_shape(restore_marks.SHAPE)
        return await listed(input)

    monkeypatch.setattr(query, "_listed", marked)
    await lists.read(deleted_only=True)
    assert current_budget_shape() == restore_marks.SHAPE
    priced = OP_SHAPE_BUDGETS_P99_MS["memory.list"]
    assert priced[restore_marks.SHAPE] > priced["private"]


@pytest.mark.parametrize("answers", [True, False], ids=["read", "policy never answers"])
async def test_a_team_viewer_reads_which_of_their_own_deleted_notes_a_restore_would_refuse(
    monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    """The caller's own notes are listed from their own namespace under the page's
    filters, `deleted_only` among them, and there the caller holds the role a restore
    needs. Fails when a viewer's first page of the team's deleted rows marks a row of
    the team, or leaves the mark off their own deleted note that the policy holds. With
    a policy that never answers, behind a page of notes that took half the private
    read's time, the marks stop short of the time that read is cut at: fails when the
    marks keep their whole bound and the caller's notes are dropped for them, or when
    the answer does not say the marks are missing."""
    held = {
        TEAM: _row("rule", DELETED, namespace=TEAM),
        HOME: _row("note", DELETED, namespace=HOME, tags=[f"private-to:{TEAM}"]),
    }

    async def version(org: str, ns: str) -> int:
        return 0

    async def count(identity: Any, **k: Any) -> int:
        return 1

    async def listed(identity: Any, **k: Any) -> list[Any]:
        if identity.namespace == HOME and not answers:
            # The marks' own bound, started after this wait, would end past the private read's cut.
            await asyncio.sleep(private_notes.READ_S / 2)
        return [held[identity.namespace]]

    async def same(found: list[Any], **k: Any) -> list[Any]:
        return found

    async def no_refs(input: Any, sha256_by_id: dict[str, str]) -> dict[str, Any]:
        return {}

    async def reach(org: str, team: str, **_: Any) -> private_notes.PrivateReach:
        return _reach(org, team)

    async def holds(to: private_notes.PrivateReach) -> bool:
        return True

    monkeypatch.setattr(memory_repo, "namespace_version", version)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count)
    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", same)
    monkeypatch.setattr(memory_repo, "recovered_rows", same)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    monkeypatch.setattr(private_notes, "reach", reach)
    monkeypatch.setattr(private_notes, "holds", holds)
    ledger = _Policy().holding("identity", "u", DELETED)

    async def hangs(*a: Any, **k: Any) -> list[dict[str, Any]]:
        await asyncio.Event().wait()
        return []

    if not answers:
        monkeypatch.setattr(ledger, "query_all", hangs)
    monkeypatch.setattr(restore_marks, "get_client", lambda: ledger)
    query.reset_list_counts_cache()
    degradations.begin()
    caller = AuthInfo(
        subject="ada@example.com",
        org="acme",
        namespaces=(TEAM, HOME),
        roles=(Role.VIEWER,),
        session_id="",
        is_service_account=False,
        ns_roles=((TEAM, "viewer"), (HOME, "writer")),
    )
    set_current_auth(caller)
    loop = asyncio.get_running_loop()
    try:
        asked = MemoryListInput(org="acme", namespace=TEAM, agent="helper", deleted_only=True)
        # On a clock that moves only while every task waits: the two times are 50 ms apart.
        with idle_time(loop, ManualClock(t=1000.0)):
            out = (await asyncio.wait_for(query.handle_memory_list_op(asked), 10)).model_dump()
    finally:
        set_current_auth(None)
    (rule,), (note,) = out["entries"], out["private_entries"]
    assert (rule["memory_key"], note["memory_key"]) == ("rule", "note")
    assert "restore_refused" not in rule
    if answers:
        assert note["restore_refused"] is True
        assert degradations.current() == []
    else:
        assert "restore_refused" not in note
        assert degradations.current() == ["memory.list: restore_refusals_unread (time bound)"]


async def test_a_full_pool_gets_no_statement_of_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A statement that waits for a slot would stand ahead of the team's own."""
    holds = private_notes.holds
    lists = _Lists(monkeypatch)
    monkeypatch.setattr(private_notes, "holds", holds)
    monkeypatch.setattr(private_notes, "store", None)  # any statement fails
    monkeypatch.setattr(private_notes, "pool_has_room", lambda _slots: False)
    assert (await lists.read()).entries == [RULE] and len(lists.asked) == 1
    assert degradations.current() == ["memory.list: private_notes_unread (NoRoom)"]
    with pytest.raises(NoRoom):
        await private_notes.home_of("acme", "ada@example.com", if_room=True)
    # Nor is one owed for a person known to hold none.
    private_notes._HELD.put(("acme", "ada@example.com", TEAM), False)
    degradations.begin()
    await lists.read()
    assert degradations.current() == []


async def test_a_refused_list_leaves_no_read_unawaited(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(_input: MemoryListInput) -> MemoryListOutput:
        raise ValueError("no such field")

    lists = _Lists(monkeypatch)
    monkeypatch.setattr(query, "_listed", refuse)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(ValueError, match="no such field"):
            await lists.read()
        gc.collect()
    assert [str(w.message) for w in caught] == []


async def test_a_note_got_by_its_key_has_the_budget_of_both_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a decision notes a shape of its own, whose budget has no room for the
    team's miss."""

    async def heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"agent": "helper"}]

    async def get(input: MemoryGetInput, **_: Any) -> MemoryGetOutput:
        if input.namespace == HOME:
            note_budget_shape("decision")
        return MemoryGetOutput(found=input.namespace == HOME, memory_type="decision")

    _Lists(monkeypatch)
    monkeypatch.setattr(private_notes, "heads", heads)
    monkeypatch.setattr(handlers, "handle_memory_get", get)
    out = await handlers.handle_memory_get_op(ASKED)
    assert (out.found, out.private, out.namespace) == (True, True, HOME)
    assert current_budget_shape() == "private"


async def test_a_note_got_by_its_key_carries_no_write_held_to_the_teams_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write held to the team's key belongs to the team's answer, which the note replaces:
    the note is a row of the person's own namespace."""
    held = HeldWriteVersion(held_id="h", held_at=datetime(2026, 1, 1, tzinfo=UTC))

    async def heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"agent": "helper"}]

    async def get(
        input: MemoryGetInput, *, with_held_version: bool = False, **_: Any
    ) -> MemoryGetOutput:
        if input.namespace == HOME:
            return MemoryGetOutput(found=True, held_version=held if with_held_version else None)
        return MemoryGetOutput(found=False, held_version=held if with_held_version else None)

    _Lists(monkeypatch)
    monkeypatch.setattr(private_notes, "heads", heads)
    monkeypatch.setattr(handlers, "handle_memory_get", get)
    out = await handlers.handle_memory_get_op(ASKED)
    assert (out.found, out.private, out.held_version) == (True, True, None)


@pytest.mark.parametrize(
    ("person", "holds", "shape"),
    [(True, True, "private"), (True, False, "private"), (False, False, "")],
)
async def test_the_budget_of_a_missed_get_never_says_whether_a_note_is_held(
    monkeypatch: pytest.MonkeyPatch, person: bool, holds: bool, shape: str
) -> None:
    async def heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
        assert holds, "a person who holds no note is sent no read of one"
        return []

    async def get(_input: MemoryGetInput, **_: Any) -> MemoryGetOutput:
        return missed

    missed = MemoryGetOutput(found=False)
    lists = _Lists(monkeypatch)
    lists.person, lists.holds = person, holds
    monkeypatch.setattr(private_notes, "heads", heads)
    monkeypatch.setattr(handlers, "handle_memory_get", get)
    assert await handlers.handle_memory_get_op(ASKED) is missed
    assert current_budget_shape() == shape and degradations.current() == []


@pytest.mark.parametrize(
    "more",
    [{"offset": 50}, {"private_to": TEAM}, {"as_of": "2026-01-01"}, {"reply_offset": 3}],
)
async def test_only_the_first_page_of_todays_list_reads_them(
    monkeypatch: pytest.MonkeyPatch, more: dict[str, Any]
) -> None:
    lists = _Lists(monkeypatch)
    out = await lists.read(**more)
    assert len(lists.asked) == 1 and "private_total" not in out.model_dump()
