"""`code.agent_sessions`: whose sessions a caller sees, the keyset pages and their cursor,
and a scope too big for the budget. The handler runs over stubbed reach, spellings and
statements, and over the real statement on clickhouse-local, where the visibility
predicate, the counts and the page edges are the SQL's."""

from __future__ import annotations

import asyncio
import base64
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_agent_use import (
    CodeAgentSessionsInput,
    CodeAgentSessionsOutput,
    CodeAgentUseInput,
    CodeAgentUseOutput,
)
from server.code.app import agent_use as app
from server.code.app import memory_sessions, session_walk
from server.code.app.call_identity import OwnPrincipals
from server.code.app.coding_session_reach import SessionReach
from server.code.app.reach import CodeReach
from server.code.domain import agent_use as au
from server.code.domain.agent_use_cursor import MAX_CURSOR_CHARS
from server.code.store.index import CodeRepo
from server.core import request_work
from server.core.ch import statement_timeout_var
from server.core.datetimes import utc_now
from server.core.errors import (
    BackendTimeoutError,
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorVersionUnknownError,
    ScopeTooLargeError,
)
from server.observability import degradations
from server.settings import settings
from server.tasks.app.coding_sessions import RecentSession
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_code_agent_use_handler import _Repo as _ReportRepo
from tests.unit.test_code_agent_use_sql import _Recorded, event, trace

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"


def _entry(namespace: str, repo: str, git_branch: str = "main") -> SimpleNamespace:
    remote = f"https://github.com/{repo}.git"
    return SimpleNamespace(
        org=ORG,
        namespace=namespace,
        git_dir=f"/m/{repo}",
        repo=repo,
        git_remote=remote,
        git_branch=git_branch,
    )


# ns-a and ns-a-rel are branches of acme/api; ns-b is acme/web.
CONFIGS = [
    _entry("ns-a", "acme/api"),
    _entry("ns-a-rel", "acme/api", "release"),
    _entry("ns-b", "acme/web"),
]
READABLE = frozenset({"ns-a", "ns-a-rel", "ns-b"})
# The handler's clock, taken from the wall clock: rows loaded at a fixed date would
# pass the tables' 180-day TTL and could be dropped before they are read.
NOW = utc_now().replace(second=30, microsecond=0)
T0 = NOW - timedelta(days=2)


def _row(sid: str, last: datetime, actor: str = "alice") -> au.SessionActivity:
    return au.SessionActivity(sid, "claude-code", actor, last, last, ["ns-a"], 1, 1, 0, 0, 0)


class _Repo:
    """The activity read and the session list, answering canned rows and keeping what each
    session list was asked."""

    def __init__(self, rows: list[au.SessionActivity] | None = None) -> None:
        self.rows = rows if rows is not None else [_row("s1", T0, "bob")]
        self.asked: list[dict[str, Any]] = []
        self.timeouts: list[float] = []
        self.fail: BaseException | None = None
        self.activity = {ns: (1, 0) for ns in READABLE}

    async def scope_activity(self, *a: Any, **kw: Any) -> dict[str, tuple[int, int]]:
        return self.activity

    async def session_list(self, *a: Any, **kw: Any) -> list[au.SessionActivity]:
        self.asked.append(kw)
        self.timeouts.append(statement_timeout_var.get())
        if self.fail is not None:
            raise self.fail
        return self.rows[: kw["limit"]]


class Memory:
    """The runs of `sessions` and the memories they were `served`, at `served_at` when it
    names one, for a caller who reads every namespace the runs lie in, `names`, but those
    `hidden`, administers those of `admin` and ran a session in those of `own`; every read
    of the runs, and of their namespaces, is kept."""

    REPO_NAMESPACES = 512

    def __init__(self) -> None:
        self.sessions: list[RecentSession] = []
        self.served: dict[str, int] = {}
        self.served_at: dict[str, datetime] = {}
        self.names = ["team"]
        self.hidden: set[str] = set()
        self.admin: set[str] = set()
        self.own: set[str] = set()
        self.asked: list[dict[str, Any]] = []
        self.pages: list[tuple[int, str] | None] = []
        self.page_s = 0.0  # how long a page past the first takes

    async def repo_run_namespaces(
        self, *a: Any, after: tuple[int, str] | None, among: Any
    ) -> list[tuple[int, str]]:
        """The keys in the order the store lists them: the caller's own first, then by name."""
        self.pages.append(after)
        if after is not None:
            await asyncio.sleep(self.page_s)
        keys = sorted(((int(ns in self.own), ns) for ns in self.names), key=lambda k: (-k[0], k[1]))
        if after is not None:
            keys = [k for k in keys if (-k[0], k[1]) > (-after[0], after[1])]
        return keys[: self.REPO_NAMESPACES + 1]

    async def session_reach(self, org: str, names: Any) -> SessionReach:
        readable = tuple(sorted(set(names) - self.hidden))
        return SessionReach(
            readable=readable,
            admin=tuple(sorted(self.admin.intersection(readable))),
            viewer_unverified=False,
            admin_unverified=False,
        )

    async def recent_sessions(self, org: str, ns: Any, **kw: Any) -> list[RecentSession]:
        self.asked.append({**kw, "namespaces": ns})
        after, before = kw["after"], kw["before"]
        rows = sorted(self.sessions, key=lambda s: (s.last_ts, s.session_id), reverse=True)
        return [
            s
            for s in rows
            if (before is None or (s.last_ts, s.session_id) < before)
            and (after is None or (s.last_ts, s.session_id) > after)
        ][: kw["limit"]]

    async def memories_served(
        self, org: str, sids: list[str], *a: Any, since: datetime
    ) -> Counter[str]:
        seen = [sid for sid in sids if self.served_at.get(sid, since) >= since]
        return Counter({sid: self.served[sid] for sid in seen if sid in self.served})


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> Memory:
    held = Memory()
    monkeypatch.setattr(memory_sessions, "coding_sessions", held)
    monkeypatch.setattr(memory_sessions, "session_reach", held.session_reach)
    monkeypatch.setattr(session_walk, "session_reach", held.session_reach)
    monkeypatch.setattr(memory_sessions, "memories_served", held.memories_served)
    return held


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, memory: Memory) -> Any:
    """Wires the handler to `repo`, the configs, `admin` reach, `own` spellings, the clock
    `NOW` and a `memory` with no session, and returns the setter."""
    monkeypatch.setattr(app, "configured_repos", lambda: CONFIGS)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: CONFIGS)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "code_trace_log_enabled", True)
    monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)

    def wire(repo: Any, *, admin: set[str], own: list[str] | Exception) -> Any:
        monkeypatch.setattr(app, "CodeRepo", lambda: repo)
        monkeypatch.setattr(memory_sessions, "CodeRepo", lambda: repo)

        async def code_reach(org: str) -> CodeReach:
            return CodeReach(readable=READABLE, admin=frozenset(admin))

        async def principals(org: str) -> OwnPrincipals:
            if isinstance(own, Exception):
                raise own
            return OwnPrincipals(subjects=[], actors=own)

        monkeypatch.setattr(app, "code_reach", code_reach)
        monkeypatch.setattr(app, "own_principals", principals)
        return repo

    return wire


def call(**kw: Any) -> CodeAgentSessionsOutput:
    """One request: its own degradations and its own latency budget."""

    async def run() -> CodeAgentSessionsOutput:
        degradations.begin()
        request_work.begin()
        return await app.handle_code_agent_sessions(CodeAgentSessionsInput(org=ORG, **kw))

    return asyncio.run(run())


def test_the_visibility_predicate_is_bound_with_admin_namespaces_and_own_spellings(
    wired: Any,
) -> None:
    repo = wired(
        _Repo([_row("s2", T0, "alice"), _row("s1", T0, "bob")]), admin={"ns-b"}, own=["bob"]
    )
    out = call()
    (asked,) = repo.asked
    assert (asked["admin_ns"], asked["own"]) == (["ns-b"], ["bob"])
    assert sorted(asked["namespaces"]) == sorted(READABLE)
    assert asked["after"] is None and asked["limit"] == 51
    assert out.visible == "own" and out.empty_reason == "" and out.next_cursor == ""
    assert [(s.session_id, s.own) for s in out.sessions] == [("s2", False), ("s1", True)]


def test_a_maintainer_of_every_namespace_sees_all(wired: Any) -> None:
    repo = wired(_Repo(), admin=set(READABLE), own=[])
    out = call()
    assert out.visible == "all" and repo.asked[0]["admin_ns"] == sorted(READABLE)


def test_no_admin_namespace_and_no_spelling_lists_nothing_and_reads_nothing(wired: Any) -> None:
    repo = wired(_Repo(), admin=set(), own=[])
    out = call(namespace="ns-a")
    assert (out.sessions, out.empty_reason, out.visible) == ([], "no_own_sessions", "own")
    assert repo.asked == []


def test_an_empty_page_names_why(wired: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = wired(_Repo([]), admin={"ns-a"}, own=["bob"])
    assert call(namespace="ns-a").empty_reason == "no_hook_events"
    wired(repo, admin=set(), own=["bob"])
    assert call(namespace="ns-a").empty_reason == "no_own_sessions"
    # A namespace the caller cannot read answers as missing, never 403, and reads nothing.
    asked = len(repo.asked)
    assert call(namespace="elsewhere").empty_reason == "no_readable_repositories"
    assert len(repo.asked) == asked
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    assert call(namespace="ns-a").empty_reason == "trace_log_off"


def test_a_maintainer_of_a_quiet_repository_reads_no_hook_events_not_no_own(wired: Any) -> None:
    repo = wired(_Repo([]), admin={"ns-a", "ns-a-rel"}, own=[])
    repo.activity = {}
    out = call(namespace="ns-a")
    assert (out.empty_reason, out.visible) == ("no_hook_events", "all")
    assert repo.asked == []


def test_the_branch_narrows_to_one_sibling_and_binds_the_cursor(wired: Any) -> None:
    rows = [_row(f"s{i}", T0 - timedelta(minutes=i)) for i in range(3)]
    repo = wired(_Repo(rows), admin={"ns-a", "ns-a-rel"}, own=[])
    first = call(namespace="ns-a", branch="ns-a-rel", limit=1)
    assert repo.asked[0]["namespaces"] == ["ns-a-rel"]
    assert [s.session_id for s in first.sessions] == ["s0"] and first.next_cursor
    with pytest.raises(CursorFiltersChangedError):
        call(namespace="ns-a", limit=1, cursor=first.next_cursor)
    # A branch outside the repository's siblings is no readable repository.
    assert call(namespace="ns-a", branch="ns-b").empty_reason == "no_readable_repositories"


_V2 = base64.urlsafe_b64encode(
    json.dumps({"v": 2, "at": 0, "sid": "", "until": 0, "f": ""}).encode()
).decode()


@pytest.mark.parametrize(
    ("cursor", "error"),
    [
        ("@@@", CursorInvalidError),
        ("e" * (MAX_CURSOR_CHARS + 1), CursorInvalidError),
        (_V2, CursorVersionUnknownError),
    ],
    ids=["undecodable", "too_long", "version_2"],
)
def test_a_bad_cursor_is_refused_before_any_read(wired: Any, cursor: str, error: type) -> None:
    repo = wired(_Repo(), admin=set(READABLE), own=[])
    with pytest.raises(error):
        call(cursor=cursor)
    assert repo.asked == []


@pytest.mark.parametrize(
    "error",
    [
        Exception("Code: 159. DB::Exception: Timeout exceeded: elapsed 1.9 seconds"),
        BackendTimeoutError("read ran past its bound", statement_class="read", timeout_s=2),
    ],
)
def test_a_scope_too_big_for_the_budget_is_a_422_naming_how_to_narrow_it(
    wired: Any, error: Exception
) -> None:
    repo = wired(_Repo(), admin=set(READABLE), own=[])
    repo.fail = error
    with pytest.raises(ScopeTooLargeError) as raised:
        call()
    assert (raised.value.status_code, raised.value.code) == (422, "SCOPE_TOO_LARGE")
    assert str(raised.value).startswith("code.agent_sessions: too many events")
    assert "since_days" in str(raised.value)


def test_the_session_list_gets_what_is_left_of_the_ops_2_s_budget(wired: Any) -> None:
    repo = wired(_Repo(), admin=set(READABLE), own=[])
    call()
    # Its own budget, not the report's 3 s.
    assert 2.0 >= repo.timeouts[0] >= app._MIN_STATEMENT_S


def test_an_unread_spelling_is_a_fault_not_an_empty_list(wired: Any) -> None:
    wired(_Repo(), admin=set(), own=RuntimeError("directory down"))
    with pytest.raises(RuntimeError, match="directory down"):
        call()


def test_every_active_repository_is_listed_past_the_reports_50(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    many = [_entry(f"n{i:02d}", f"acme/r{i:02d}") for i in range(au.MAX_REPOSITORIES + 5)]
    monkeypatch.setattr(app, "configured_repos", lambda: many)
    repo = wired(_Repo(), admin=set(), own=["bob"])

    async def code_reach(org: str) -> CodeReach:
        return CodeReach(readable=frozenset(c.namespace for c in many), admin=frozenset())

    monkeypatch.setattr(app, "code_reach", code_reach)
    repo.activity = {c.namespace: (1, 0) for c in many}
    call()
    assert len(repo.asked[0]["namespaces"]) == au.MAX_REPOSITORIES + 5


def test_past_the_reports_50_both_ops_say_own_unless_every_listed_one_is_maintained(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Admin on the 50 busiest repositories, the ones the report keeps, not on the 51st.
    many = [_entry(f"n{i:02d}", f"acme/r{i:02d}") for i in range(au.MAX_REPOSITORIES + 1)]
    monkeypatch.setattr(app, "configured_repos", lambda: many)
    readable = frozenset(c.namespace for c in many)
    quietest = many[-1].namespace

    class _Both(_ReportRepo):
        """The report's statements, and the session list of `listing`."""

        def __init__(self) -> None:
            super().__init__()
            self.listing = _Repo()

        async def scope_activity(self, *a: Any, **kw: Any) -> dict[str, tuple[int, int]]:
            return {c.namespace: (len(many) - i, 0) for i, c in enumerate(many)}

        async def session_list(self, *a: Any, **kw: Any) -> list[au.SessionActivity]:
            return await self.listing.session_list(*a, **kw)

    repo = wired(_Both(), admin=set(), own=["bob"])

    async def code_reach(org: str) -> CodeReach:
        return CodeReach(readable=readable, admin=readable - {quietest})

    monkeypatch.setattr(app, "code_reach", code_reach)
    app._REPORT_CACHE.clear()

    async def report() -> CodeAgentUseOutput:
        degradations.begin()
        request_work.begin()
        return await app.handle_code_agent_use(CodeAgentUseInput(org=ORG))

    out = asyncio.run(report())
    assert out.sessions_visible == "own"
    # The caller maintains every repository the report shows: no own-rows read, no note.
    assert repo.own_asked == []
    assert "no_own_sessions" not in {n.code for n in out.notes}
    assert call().visible == "own"
    assert quietest in repo.listing.asked[0]["namespaces"]


@pytest.mark.parametrize(
    ("cap", "value", "kw", "listed"),
    [
        # acme/web's rows would take the scan past the ceiling.
        ("AGENT_USE_MAX_SCAN_ROWS", 10, {}, ["ns-a", "ns-a-rel"]),
        # acme/web's namespace would take the scope past the namespace cap.
        ("MAX_SCOPE_NAMESPACES", 2, {}, ["ns-a", "ns-a-rel"]),
        # The one repository keeps its busiest namespace only.
        ("MAX_SCOPE_NAMESPACES", 1, {"namespace": "ns-a"}, ["ns-a"]),
    ],
    ids=["scan_rows", "scope_namespaces", "repository_namespaces"],
)
def test_a_list_a_ceiling_cuts_reads_the_busiest_and_is_noted(
    wired: Any,
    monkeypatch: pytest.MonkeyPatch,
    cap: str,
    value: int,
    kw: dict[str, str],
    listed: list[str],
) -> None:
    repo = wired(_Repo(), admin=set(READABLE), own=[])
    repo.activity = {"ns-a": (6, 0), "ns-a-rel": (4, 0), "ns-b": (3, 0)}
    monkeypatch.setattr(au, cap, value)

    async def run() -> list[str]:
        degradations.begin()
        request_work.begin()
        await app.handle_code_agent_sessions(CodeAgentSessionsInput(org=ORG, **kw))
        return degradations.current()

    assert "code_index: agent_use_rows_capped" in asyncio.run(run())
    assert sorted(repo.asked[0]["namespaces"]) == listed


# ---- the statement on clickhouse-local -----------------------------------------------------


@pytest.fixture
def ch(tmp_path: Path) -> _Recorded:
    return _Recorded(tmp_path)


def _on(wired: Any, ch: _Recorded, *, admin: set[str], own: list[str]) -> None:
    store = CodeRepo(ch)  # type: ignore[arg-type]

    class _Live(_Repo):
        async def scope_activity(self, *a: Any, **kw: Any) -> dict[str, tuple[int, int]]:
            return await store.scope_activity(*a, **kw)

        async def session_list(self, *a: Any, **kw: Any) -> list[au.SessionActivity]:
            self.asked.append(kw)
            return await store.session_list(*a, **kw)

    wired(_Live(), admin=admin, own=own)


def _session(sid: str, at: datetime, **kw: Any) -> dict[str, Any]:
    return event(at, session_id=sid, **kw)


@needs_clickhouse
def test_pages_follow_one_another_with_no_overlap_and_no_gap(wired: Any, ch: _Recorded) -> None:
    # s3 and s4 share their last second: the session id breaks the tie.
    rows = [
        _session("s1", T0),
        _session("s2", T0 + timedelta(seconds=10)),
        _session("s3", T0 + timedelta(seconds=20)),
        _session("s4", T0 + timedelta(seconds=20)),
        _session("s5", T0 + timedelta(seconds=30, milliseconds=5)),
    ]
    ch.load("code_hook_events", rows)
    ch.load("code_search_trace", [trace(T0 + timedelta(seconds=30), session_id="s5")])
    _on(wired, ch, admin={"ns-a", "ns-a-rel"}, own=[])
    seen: list[str] = []
    page = call(namespace="ns-a", limit=2)
    sizes = []
    while True:
        seen += [s.session_id for s in page.sessions]
        sizes.append(len(page.sessions))
        if not page.next_cursor:
            break
        # `limit` may change from page to page.
        page = call(namespace="ns-a", limit=1 if len(sizes) == 1 else 2, cursor=page.next_cursor)
    assert seen == ["s5", "s4", "s3", "s2", "s1"]
    assert sizes == [2, 1, 2]
    assert page.empty_reason == ""
    s5 = call(namespace="ns-a", limit=1).sessions[0]
    assert (s5.mcp_calls, s5.checked, s5.last_ts) == (
        1,
        1,
        T0 + timedelta(seconds=30, milliseconds=5),
    )


@needs_clickhouse
def test_later_pages_read_the_window_of_page_1(
    wired: Any, ch: _Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch.load("code_hook_events", [_session("old1", T0), _session("old2", T0 - timedelta(hours=1))])
    _on(wired, ch, admin={"ns-a", "ns-a-rel"}, own=[])
    first = call(namespace="ns-a", limit=1)
    assert [s.session_id for s in first.sessions] == ["old1"]
    # A session that starts after page 1 lands after its window: page 2 leaves it out.
    later = NOW + timedelta(minutes=5)
    ch.load("code_hook_events", [_session("new", NOW + timedelta(minutes=1))])
    monkeypatch.setattr(app, "utc_now", lambda: later)
    second = call(namespace="ns-a", limit=1, cursor=first.next_cursor)
    assert [s.session_id for s in second.sessions] == ["old2"] and not second.next_cursor
    assert [s.session_id for s in call(namespace="ns-a", limit=1).sessions] == ["new"]


@needs_clickhouse
def test_another_persons_session_shows_only_on_a_namespace_the_caller_maintains(
    wired: Any, ch: _Recorded
) -> None:
    ch.load(
        "code_hook_events",
        [
            _session("alice-a", T0, actor="alice"),
            _session("alice-b", T0, actor="alice", namespace="ns-b"),
            _session("bob-b", T0, actor="bob", namespace="ns-b"),
        ],
    )
    ch.load(
        "code_search_trace",
        [trace(T0, session_id="alice-trace-b", actor="alice", namespace="ns-b")],
    )
    _on(wired, ch, admin={"ns-a", "ns-a-rel"}, own=["bob"])
    out = call()
    assert out.visible == "own"
    assert sorted((s.session_id, s.own) for s in out.sessions) == [
        ("alice-a", False),
        ("bob-b", True),
    ]


@needs_clickhouse
def test_a_tool_follow_is_no_checked_read_and_follow_ups_are_counted(
    wired: Any, ch: _Recorded
) -> None:
    answer = "a" * 20
    base = [_session("s1", T0, event_id=answer, answer_tool="code.read")]
    ch.load("code_hook_events", base)
    _on(wired, ch, admin={"ns-a", "ns-a-rel"}, own=[])
    before = call(namespace="ns-a").sessions[0]
    ch.load(
        "code_hook_events",
        [
            _session(
                "s1",
                T0 + timedelta(seconds=5),
                decision="observed",
                reason="tool_follow",
                follows_event=answer,
                follow="followed",
            ),
        ],
    )
    after = call(namespace="ns-a").sessions[0]
    assert (before.checked, after.checked, after.answered) == (1, 1, 1)
    ch.load(
        "code_hook_events",
        [
            _session(
                "s1",
                T0 + timedelta(seconds=9),
                decision="ran_locally",
                reason="repeat_allowed",
                follows_event=answer,
                follow="re_ran",
            ),
            _session(
                "s1",
                T0 + timedelta(seconds=12),
                decision="ran_locally",
                reason="targeted_span",
                follows_event=answer,
                follow="worked_around",
            ),
        ],
    )
    # A re-posted batch is one copy under FINAL.
    ch.load("code_hook_events", base)
    row = call(namespace="ns-a").sessions[0]
    assert (row.checked, row.answered, row.re_ran, row.worked_around) == (3, 1, 1, 1)


@needs_clickhouse
def test_the_statement_leaves_out_hooks_workers_benches_refused_calls_and_no_session(
    wired: Any, ch: _Recorded
) -> None:
    ch.load(
        "code_search_trace",
        [
            trace(T0, session_id="tool"),
            trace(T0, session_id="hook", origin="hook"),
            trace(T0, session_id="worker", origin="worker"),
            trace(T0, session_id="bench", consumer="loom-bench"),
            trace(T0, session_id="refused", route="validation_failed"),
            trace(T0, session_id="-"),
            trace(T0, session_id="dash", client="dashboard"),
            trace(NOW, session_id="late"),
        ],
    )
    # A hook event of no session is no session either, and one past the window is not read.
    ch.load("code_hook_events", [_session("-", T0), _session("late", NOW)])
    _on(wired, ch, admin={"ns-a", "ns-a-rel"}, own=[])
    assert [s.session_id for s in call(namespace="ns-a").sessions] == ["tool"]
    sql, used = ch.reads[-1]
    assert used["max_threads"] == 4
    assert used["use_skip_indexes_if_final_exact_mode"] == 0
    assert used["optimize_move_to_prewhere_if_final"] == 1
    assert used["do_not_merge_across_partitions_select_final"] == 1
    assert "FINAL" in sql and "{admin_ns:Array(String)}" in sql
    # A session counts as one with code by the rows the list reads, and by no other.
    window = au.report_window(NOW, 28)
    sids = ["tool", "hook", "worker", "bench", "refused", "dash", "late"]
    seen = {"namespaces": ["ns-a"], "admin_ns": ["ns-a"], "own": []}
    store = CodeRepo(ch)  # type: ignore[arg-type]
    with_code = asyncio.run(store.sessions_with_code(ORG, window, sids, **seen))
    assert with_code == {"tool", "dash"}
    hidden = {**seen, "admin_ns": [], "own": ["bob"]}
    assert asyncio.run(store.sessions_with_code(ORG, window, sids, **hidden)) == set()


def test_the_check_for_code_rows_takes_more_namespaces_than_one_statement_carries() -> None:
    names = [f"code/{'n' * 60}/{i:04d}" for i in range(2_000)]
    reads: list[dict[str, Any]] = []

    class _Slices:
        async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
            reads.append(params)
            return [{"sid": f"s{len(reads)}"}]

    found = asyncio.run(
        CodeRepo(_Slices()).sessions_with_code(  # type: ignore[arg-type]
            ORG,
            au.report_window(NOW, 28),
            ["s1", "s2", "s3"],
            namespaces=names,
            admin_ns=names[::2],
            own=["bob"],
        )
    )
    assert len(reads) > 1 and found == {f"s{i + 1}" for i in range(len(reads))}
    assert [ns for read in reads for ns in read["ns"]] == names
    # Each statement names the caller's admin namespaces among its own alone.
    assert [ns for read in reads for ns in read["admin_ns"]] == names[::2]
    assert all(set(read["admin_ns"]) <= set(read["ns"]) for read in reads)
