"""The sessions of `code.agent_sessions` that used only memory: merged with those that have
code rows into one order a cursor pages through, with bounded reads, and left out when they
cannot be read. The handler runs over stubbed reads; every session here has a run."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.api.models_agent_use import CodeAgentSessionsInput, CodeAgentSessionsOutput
from server.code.app import agent_use as app
from server.code.app import memory_sessions, session_walk
from server.code.app.run_links import repo_id_of_entry
from server.code.domain import agent_use as au
from server.core import request_work
from server.observability import degradations
from server.tasks.app.coding_sessions import RecentSession
from tests.unit.test_code_agent_sessions import CONFIGS, ORG, READABLE, T0, Memory, _Repo, _row
from tests.unit.test_code_agent_sessions import memory as memory  # a fixture
from tests.unit.test_code_agent_sessions import wired as wired  # a fixture


class _Code(_Repo):
    """The session list with its cursor, and which sessions it holds."""

    async def session_list(self, *a: Any, **kw: Any) -> list[au.SessionActivity]:
        after = kw["after"]
        rows = sorted(self.rows, key=au.position, reverse=True)
        self.rows, held = [r for r in rows if after is None or au.position(r) < after], self.rows
        try:
            return await super().session_list(*a, **kw)
        finally:
            self.rows = held

    async def sessions_with_code(self, org: str, window: Any, sids: list[str], **kw: Any) -> Any:
        asked = set(kw["namespaces"])
        return {r.session_id for r in self.rows if asked.intersection(r.namespaces)} & set(sids)


def _run(sid: str, last: datetime, first: datetime | None = None) -> RecentSession:
    return RecentSession(sid, "codex", "bob", "acme/api", "main", first or last, last)


def _asked(**kw: Any) -> tuple[CodeAgentSessionsOutput, list[str]]:
    """One request's answer and its notes."""

    async def run() -> tuple[CodeAgentSessionsOutput, list[str]]:
        degradations.begin()
        request_work.begin()
        out = await app.handle_code_agent_sessions(CodeAgentSessionsInput(org=ORG, **kw))
        return out, degradations.current()

    return asyncio.run(run())


def test_the_merge_pages_without_a_gap_or_a_repeat(wired: Any, memory: Memory) -> None:
    # Two sessions share each second, so the id breaks ties across the two lists too.
    at = {f"s{i:03d}": T0 - timedelta(seconds=i // 2) for i in range(120)}
    code = [_row(sid, last) for i, (sid, last) in enumerate(at.items()) if i % 3]
    wired(_Code(code), admin=set(READABLE), own=["bob"])
    memory.sessions = [_run(sid, last) for sid, last in at.items()]
    memory.served = dict.fromkeys(at, 2)
    listed, cursor = [], ""
    while True:
        out, notes = _asked(limit=7, cursor=cursor)
        assert notes == [] and out.empty_reason == ""
        listed += out.sessions
        if not (cursor := out.next_cursor):
            break
        assert len(out.sessions) == 7
    assert [s.session_id for s in listed] == sorted(at, key=lambda s: (at[s], s), reverse=True)
    assert {s.memories_served for s in listed} == {2}
    only = next(s for s in listed if s.session_id == "s000")
    assert (only.client, only.own, only.namespaces, only.checked) == ("codex", True, [], 0)


def test_rounds_stop_and_the_cursor_moves_on(wired: Any, memory: Memory) -> None:
    # The 31st run alone was served a memory; a page reads four times 2 * (2 + 1) runs.
    memory.sessions = [_run(f"s{i:02d}", T0 - timedelta(minutes=i)) for i in range(31)]
    memory.served = {"s30": 1}
    wired(_Code([_row("code", T0 - timedelta(minutes=29))]), admin=set(READABLE), own=["bob"])
    out, notes = _asked(limit=2)
    assert (out.sessions, out.empty_reason) == ([], "") and out.next_cursor
    assert notes == ["code_index: memory_sessions_capped"]
    assert len(memory.asked) == 4
    # The session with code rows, older than what was read, waited for its place.
    out, notes = _asked(limit=2, cursor=out.next_cursor)
    assert [s.session_id for s in out.sessions] == ["code", "s30"]
    assert (out.next_cursor, notes) == ("", [])


def test_sessions_that_all_have_code_cost_one_read(wired: Any, memory: Memory) -> None:
    at = {f"s{i:03d}": T0 - timedelta(seconds=i) for i in range(300)}
    wired(_Code([_row(sid, last) for sid, last in at.items()]), admin=set(READABLE), own=[])
    memory.sessions = [_run(sid, last) for sid, last in at.items()]
    out, notes = _asked()
    assert len(out.sessions) == 50 and notes == []
    assert len(memory.asked) == 1


def test_the_runs_read_are_of_the_scopes_repository_branch_and_client(
    wired: Any, memory: Memory
) -> None:
    wired(_Code(), admin=set(READABLE), own=["bob"])
    _asked(namespace="ns-a", branch="ns-a-rel", client="codex")
    _asked()
    named, every = memory.asked
    assert named["repo_ids"] == [repo_id_of_entry(CONFIGS[0])]
    assert (named["branch"], named["clients"], named["own_actors"]) == (
        "release",
        ["codex"],
        ["bob"],
    )
    assert len(every["repo_ids"]) == 2 and (every["branch"], every["clients"]) == ("", ())


def test_a_session_with_code_rows_the_list_leaves_out_did_not_use_only_memory(
    wired: Any, memory: Memory
) -> None:
    repo = wired(_Code([_row("s1", T0)]), admin={"ns-a"}, own=["bob"])
    # Its rows are another client's, so no namespace is active for the one asked for.
    repo.activity = {}
    memory.sessions, memory.served = [_run("s1", T0), _run("m1", T0)], {"s1": 1, "m1": 1}
    assert [s.session_id for s in _asked(client="codex")[0].sessions] == ["m1"]


def test_a_session_id_no_timeline_takes_is_not_listed(wired: Any, memory: Memory) -> None:
    wired(_Code([]), admin=set(READABLE), own=["bob"])
    memory.sessions = [_run("my session", T0), _run("s1", T0)]
    memory.served = {"my session": 1, "s1": 1}
    assert [s.session_id for s in _asked()[0].sessions] == ["s1"]


def test_a_run_that_began_before_the_window_counts_what_it_was_served_then(
    wired: Any, memory: Memory
) -> None:
    wired(_Code([]), admin=set(READABLE), own=["bob"])
    began = T0 - timedelta(days=8)
    memory.sessions, memory.served = [_run("m1", T0, began)], {"m1": 1}
    # The first recall comes before the client begins the run.
    memory.served_at = {"m1": began - timedelta(minutes=5)}
    out, _ = _asked(since_days=7)
    assert [(s.session_id, s.memories_served) for s in out.sessions] == [("m1", 1)]


def test_a_session_with_code_counts_a_recall_long_before_its_first_code_row(
    wired: Any, memory: Memory
) -> None:
    wired(_Code([_row("s1", T0)]), admin=set(READABLE), own=["bob"])
    memory.served, memory.served_at = {"s1": 1}, {"s1": T0 - timedelta(hours=3)}
    assert [s.memories_served for s in _asked()[0].sessions] == [1]


@pytest.mark.parametrize(
    ("own", "admin", "capped"),
    [
        (set(), set(), False),
        (set(), {"n512"}, True),
        ({f"n{i:03d}" for i in range(513)}, set(), True),
    ],
    ids=["viewer", "administered", "own_runs"],
)
def test_a_scope_in_too_many_namespaces_says_so_where_one_past_them_lists_a_session(
    wired: Any, memory: Memory, own: set[str], admin: set[str], capped: bool
) -> None:
    """Fails when a scope whose runs lie in more namespaces the caller reads than one page
    keeps notes `memory_sessions_capped` by how many there are: one past the bound notes
    it only where the listing would show a session there, one the caller ran a session in
    or one it administers, never one where it only views another person's runs."""
    wired(_Code([_row("s1", T0)]), admin=set(READABLE), own=["bob"])
    memory.sessions, memory.served = [_run("m1", T0)], {"m1": 1}
    memory.names = [f"n{i:03d}" for i in range(513)]
    memory.own, memory.admin = own, admin
    out, notes = _asked()
    assert [s.session_id for s in out.sessions] == ["s1", "m1"]
    assert notes == (["code_index: memory_sessions_capped"] if capped else [])
    (read,) = memory.asked
    assert read["namespaces"] == tuple(memory.names[:512])


def test_namespaces_the_caller_does_not_read_fill_no_bound(wired: Any, memory: Memory) -> None:
    """Fails when namespaces the caller does not read fill the bound of those the scope's
    runs lie in and note `memory_sessions_capped`, or push out one it reads: the walk reads
    past them and keeps every one it reads, with no note."""
    wired(_Code([_row("s1", T0)]), admin=set(READABLE), own=["bob"])
    memory.sessions, memory.served = [_run("m1", T0)], {"m1": 1}
    memory.names = [f"h{i:03d}" for i in range(600)] + ["team", "zz"]
    memory.hidden = {ns for ns in memory.names if ns.startswith("h")}
    out, notes = _asked()
    assert [s.session_id for s in out.sessions] == ["s1", "m1"] and notes == []
    (read,) = memory.asked
    assert read["namespaces"] == ("team", "zz")
    assert memory.pages == [None, (0, "h512")]


def test_a_walk_out_of_time_leaves_the_memory_half_its_reads(
    wired: Any, memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a walk of the scope's namespaces that runs out of time takes the memory
    half's whole budget, so the half answers nothing and notes `memory_sessions_unread`:
    the walk takes half of what is left, ends with the namespaces it kept, notes
    `memory_sessions_capped`, and the sessions of those namespaces are still listed."""
    for module in (app, session_walk):
        monkeypatch.setattr(module, "request_time_left_s", lambda op: 0.6)
    wired(_Code([_row("s1", T0)]), admin=set(READABLE), own=["bob"])
    memory.sessions, memory.served = [_run("m1", T0)], {"m1": 1}
    memory.names = ["a-team", *(f"h{i:03d}" for i in range(600))]
    memory.hidden = set(memory.names[1:])
    memory.page_s = 1.0
    out, notes = _asked()
    assert [s.session_id for s in out.sessions] == ["s1", "m1"]
    assert len(notes) == 1 and notes[0].startswith("code_index: memory_sessions_capped")
    (read,) = memory.asked
    assert read["namespaces"] == ("a-team",)


@pytest.mark.parametrize("fails", ["session_reach", "memories_served"])
def test_a_failed_memory_half_leaves_the_list(
    wired: Any, memory: Memory, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    wired(_Code([_row("s1", T0), _row("s2", T0)]), admin=set(READABLE), own=["bob"])
    memory.sessions, memory.served = [_run("m1", T0)], {"m1": 1, "s1": 3}

    async def down(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("receipts down")

    # The grants of the namespaces the scope's runs lie in are checked as the walk reads them.
    monkeypatch.setattr(session_walk if fails == "session_reach" else memory_sessions, fails, down)
    out, notes = _asked(limit=1)
    assert [(s.session_id, s.memories_served) for s in out.sessions] == [("s2", 0)]
    assert out.next_cursor and any("memory_sessions_unread" in note for note in notes)


def test_a_memory_half_past_the_budget_leaves_the_list(
    wired: Any, memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired(_Code([_row("s1", T0)]), admin=set(READABLE), own=["bob"])
    memory.sessions, memory.served = [_run("m1", T0)], {"m1": 1, "s1": 3}
    monkeypatch.setattr(app, "request_time_left_s", lambda op: 0.0)
    monkeypatch.setattr(app, "_MIN_STATEMENT_S", 0.05)

    # Each read ends inside its own bound; together they do not.
    async def slow(*a: Any, **kw: Any) -> Any:
        await asyncio.sleep(0.04)
        return await Memory.memories_served(memory, *a, **kw)

    monkeypatch.setattr(memory_sessions, "memories_served", slow)
    out, notes = _asked()
    assert [(s.session_id, s.memories_served) for s in out.sessions] == [("s1", 0)]
    assert any("memory_sessions_unread" in note for note in notes)
