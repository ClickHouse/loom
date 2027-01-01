"""A namespace's memories are re-extracted by replaying its raw
evidence through a running server's write path into another namespace."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.memory.app.reextract import (
    render_report,
    replay,
    request_body,
    sessions_from_rows,
)
from tests.unit.cli_notes import NOTED, run_notes_of
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.login_session import empty_home
from tests.unit.sdk_signin_header import NOT_HEADER_TEXT, no_part


def _row(
    sid: str,
    idx: int,
    content: str,
    at: datetime,
    role: str = "user",
    source_class: str = "extracted",
    user_id: str = "-",
    written: int = 0,
) -> dict[str, Any]:
    """A row as the evidence read returns it; `written` is the second of the evidence
    write that stored it, one per request."""
    return {
        "eid": f"{sid}/{user_id}/{written}/{idx}",
        "session_id": sid,
        "agent": "kcurve",
        "user_id": user_id,
        "role": role,
        "content": content,
        "observed_at": at,
        "created_at": datetime(2026, 1, 1, 0, 0, written),
        "source_class": source_class,
        "idx": idx,
    }


def test_rows_become_sessions_in_turn_order_with_the_session_day() -> None:
    day = datetime(2023, 5, 7)  # The session day, at midnight
    rows = [
        _row("s1", 1, "Melanie: hi", day),
        _row("s1", 0, "Caroline: hello", day),
        _row("s2", 0, "Caroline: later", datetime(2023, 5, 9, 8, 10)),
        _row("s1", 2, "   ", day),  # empty content is not a turn
    ]
    sessions = sessions_from_rows(rows)
    assert [s.session_id for s in sessions] == ["s1", "s2"]
    s1, s2 = sessions
    # The query orders by index; the builder keeps that order.
    assert [m["content"] for m in s1.messages] == ["Melanie: hi", "Caroline: hello"]
    assert s1.parts[0].observation_date == "2023-05-07" and s1.dated_by_ingest is False
    assert all("timestamp" not in m for m in s1.messages)
    # A turn stamped off midnight carries its own timestamp.
    assert s2.messages[0]["timestamp"] == "2023-05-09T08:10:00"
    assert s2.parts[0].observation_date == "2023-05-09"


def test_ingest_dated_rows_are_detected_and_replayed_without_a_date() -> None:
    # Legacy ingest-dated rows: every turn stamped inside one minute.
    t0 = datetime(2026, 9, 13, 7, 52, 42)
    rows = [_row("old", i, f"turn {i}", t0.replace(second=42 + i % 3)) for i in range(5)]
    (s,) = sessions_from_rows(rows)
    assert s.dated_by_ingest is True
    bodies = request_body(s, org="o", into="dst")
    assert len(bodies) == 1 and "observation_date" not in bodies[0]
    assert all("timestamp" not in m for m in bodies[0]["messages"])
    # `dates="none"` withholds the date from a well-dated session too.
    day = datetime(2023, 5, 7)
    (d,) = sessions_from_rows([_row("new", 0, "x", day)])
    assert "observation_date" in request_body(d, org="o", into="dst")[0]
    assert "observation_date" not in request_body(d, org="o", into="dst", dates="none")[0]


def test_request_body_targets_the_other_namespace_and_cuts_at_the_ceiling() -> None:
    day = datetime(2023, 5, 7)
    rows = [_row("big", i, f"turn {i}", day, user_id="u-1") for i in range(401)]
    (s,) = sessions_from_rows(rows)
    bodies = request_body(s, org="acme", into="dst", max_messages=400)
    assert (
        len(bodies) == 2 and len(bodies[0]["messages"]) == 400 and len(bodies[1]["messages"]) == 1
    )
    b = bodies[0]
    assert b["namespace"] == "dst" and b["org"] == "acme" and b["session_id"] == "big"
    assert (
        b["agent"] == "kcurve" and b["user_id"] == "u-1" and b["observation_date"] == "2023-05-07"
    )


# How the report names sessions `a` and `b` that agent `kcurve` wrote with no user.
_A = "a (agent kcurve, user -)"
_B = "b (agent kcurve, user -)"


class _Resp:
    """An answer; `body` None is a body that is not JSON."""

    def __init__(self, status: int, text: str = "", body: Any = None) -> None:
        self.status_code = status
        self.text = text
        self.body = body

    def json(self) -> Any:
        if self.body is None:
            raise ValueError("not JSON")
        return self.body


class _Client:
    def __init__(self, fail_session: str = "", answers: dict[str, _Resp] | None = None) -> None:
        self.posts: list[dict[str, Any]] = []
        self.fail_session = fail_session
        self.answers = answers or {}

    async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], **kw: Any):
        assert url.endswith("/v1/memory.set_from_messages")
        assert headers["Authorization"] == "Bearer tok"
        self.posts.append(json)
        if json["session_id"] == self.fail_session:
            return _Resp(500, "boom", body=NOTED)
        return self.answers.get(json["session_id"], _Resp(200))


def test_replay_posts_every_session_and_a_failure_fails_only_that_session() -> None:
    day = datetime(2023, 5, 7)
    sessions = sessions_from_rows(
        [_row("a", 0, "x", day), _row("b", 0, "y", day), _row("c", 0, "z", day)]
    )
    cl = _Client(fail_session="b")
    rep = asyncio.run(
        replay(
            sessions,
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            client=cl,
            log=lambda s: None,
        )
    )
    assert sorted(p["session_id"] for p in cl.posts) == ["a", "b", "c"]
    assert rep.sessions == 3 and rep.calls == 3 and rep.failed == 1 and rep.messages == 3
    assert rep.errors == [f"{_B}: HTTP 500 boom"]
    out = render_report(rep, source="src", into="dst", dry_run=False)
    assert out.startswith(
        "replayed 3 session(s), 3 message(s), 3 call(s) from src into dst; "
        "failed 1 call(s) in 1 session(s)"
    )


# What the line of a call answered with a redirect says after its status.
_NOT_FOLLOWED = (
    "the address answers a redirect, which is not followed: "
    "give --base-url the address it redirects to"
)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_replay_counts_a_redirect_answer_as_a_failed_call_named_by_its_status(
    status: int,
) -> None:
    """Fails when `replay` counts a call answered with a redirect as done, hands its
    body to the callback, or names the call by more than its status and what to give
    `--base-url`: the body of a redirect can name another address."""
    sessions = sessions_from_rows([_row("a", 0, "x", datetime(2023, 5, 7))])
    got: list[object] = []
    page = '<a href="https://elsewhere.example/v1/made-up-0003">moved-word</a>'
    moved = _Resp(status, text=page, body={"stored": True, "see": "https://elsewhere.example"})
    rep = asyncio.run(
        replay(
            sessions,
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            client=_Client(answers={"a": moved}),
            log=lambda s: None,
            answered=got.append,
        )
    )
    assert rep.failed == 1 and rep.errors == [f"{_A}: HTTP {status} {_NOT_FOLLOWED}"]
    assert got == []


def test_replay_reads_no_location_of_a_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the HTTP client `replay` builds hands the HTTP library the `Location`
    of a redirect: for one it builds no request from, the call is named by the
    library's error, which quotes part of the `Location`, and not by its status."""
    import server.memory.app.reextract as rx

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        location = "https://elsewhere.example:made-up-0005/v1/made-up-0003"
        return httpx.Response(302, headers={"Location": location})

    real = rx.new_client
    monkeypatch.setattr(
        rx, "new_client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    sessions = sessions_from_rows([_row("a", 0, "x", datetime(2023, 5, 7))])
    rep = asyncio.run(
        replay(sessions, base_url="http://x", token="tok", org="o", into="dst", log=lambda s: None)
    )
    assert rep.errors == [f"{_A}: HTTP 302 {_NOT_FOLLOWED}"] and len(sent) == 1


def test_replay_hands_each_2xx_answer_to_the_callback() -> None:
    """Fails when `replay` drops the body of an answered call, hands over the body of a
    failure, counts a session as failed because its answer is not JSON, or reads a body
    when no caller asked for it."""
    day = datetime(2023, 5, 7)
    sessions = sessions_from_rows([_row(sid, 0, "x", day) for sid in "abcd"])
    queued = {"deferred": True}
    answers = {"a": _Resp(200, body=NOTED), "c": _Resp(200, "<html>"), "d": _Resp(202, body=queued)}
    got: list[object] = []
    rep = asyncio.run(
        replay(
            sessions,
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            client=_Client(fail_session="b", answers=answers),
            log=lambda s: None,
            answered=got.append,
        )
    )
    assert rep.failed == 1 and rep.errors == [f"{_B}: HTTP 500 boom"]
    assert sorted(got, key=str) == sorted([NOTED, queued], key=str)

    class _Unread(_Resp):
        def json(self) -> Any:
            raise AssertionError("no caller asked for the body")

    unread = _Client(answers={sid: _Unread(200) for sid in "abcd"})
    rep = asyncio.run(
        replay(sessions, base_url="http://x", token="tok", org="o", into="dst", client=unread)
    )
    assert rep.failed == 0 and len(unread.posts) == 4


def test_dry_run_posts_nothing_and_names_undated_sessions() -> None:
    t0 = datetime(2026, 9, 13, 7, 52, 42)
    sessions = sessions_from_rows([_row("old", i, f"t{i}", t0) for i in range(3)])
    cl = _Client()
    lines: list[str] = []
    rep = asyncio.run(
        replay(
            sessions,
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            dry_run=True,
            client=cl,
            log=lines.append,
        )
    )
    assert cl.posts == [] and rep.calls == 1 and rep.undated == 1
    assert lines and "dry-run old (agent kcurve, user -): 3 messages, date -" in lines[0]
    assert "undated sessions carry ingest-time evidence" in render_report(
        rep, source="s", into="d", dry_run=True
    )


def test_cli_refuses_the_source_as_target(capsys) -> None:
    import argparse

    from server.cli.maintenance import _cmd_reextract

    args = argparse.Namespace(org="o", namespace="same", into="same")
    assert _cmd_reextract(args) == 2
    assert "must differ" in capsys.readouterr().err


def test_reextract_token_falls_back_to_the_saved_token(
    tmp_path, monkeypatch, stub_model_command
) -> None:
    """--token, else LOOM_API_KEY, else ~/.loom/token: the order every client command uses."""
    import argparse

    import server.cli.maintenance as m
    import server.memory.app.reextract as rx

    seen: list[str] = []

    async def _load(ch, *, org, namespace):
        return ["s1"]

    async def _replay(sessions, *, token, **kw):
        seen.append(token)
        return type("R", (), {"failed_sessions": 0, "sessions": 1})()

    class _CH:
        connected = False

        async def connect(self): ...
        async def disconnect(self): ...

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(rx, "load_sessions", _load)
    monkeypatch.setattr(rx, "replay", _replay)
    monkeypatch.setattr(rx, "render_report", lambda *a, **k: "")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    (tmp_path / ".loom").mkdir()
    (tmp_path / ".loom" / "token").write_text("saved\n")
    args = argparse.Namespace(
        org="o",
        namespace="a",
        into="b",
        base_url="http://x",
        token=None,
        dates="auto",
        concurrency=1,
        limit_sessions=0,
        dry_run=True,
    )
    assert m._cmd_reextract(args) == 0
    monkeypatch.setenv("LOOM_API_KEY", "env")
    assert m._cmd_reextract(args) == 0
    args.token = "flag"
    assert m._cmd_reextract(args) == 0
    assert seen == ["saved", "env", "flag"]


def test_a_dry_run_refuses_a_token_a_header_cannot_carry(tmp_path, monkeypatch, capsys) -> None:
    """Fails when `loom reextract --dry-run`, which resolves a token, goes on with a
    `LOOM_API_KEY` that holds a character outside printable ASCII: builds a ClickHouse
    client, ends other than with exit 1 and the one line that names the variable, or
    prints a part of the token."""
    import argparse

    import server.cli.maintenance as m

    def get_client() -> Any:
        raise AssertionError("a ClickHouse client was built")

    monkeypatch.setattr("server.core.ch.get_client", get_client)
    empty_home(monkeypatch, tmp_path)
    token = "sk-made\nup-key"
    monkeypatch.setenv("LOOM_API_KEY", token)
    args = argparse.Namespace(
        org="o",
        namespace="a",
        into="b",
        base_url="http://x",
        token=None,
        dates="auto",
        concurrency=1,
        limit_sessions=0,
        dry_run=True,
    )
    with pytest.raises(SystemExit) as refused:
        m._cmd_reextract(args)
    assert refused.value.code == 1
    out = capsys.readouterr()
    assert out.err == f"the token from LOOM_API_KEY {NOT_HEADER_TEXT}\n" and out.out == ""
    assert no_part(out.err)


class _Http:
    """What `replay` opens for a run: a call whose last message is in `failing` answers
    500, every other 200, each with `keys` as its body. `answered` holds the 200 answers."""

    def __init__(self, keys: dict[str, Any], failing: set[str]) -> None:
        self.keys, self.failing = keys, failing
        self.answered: list[dict[str, Any]] = []

    async def __aenter__(self) -> _Http:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], **kw: Any):
        if json["messages"][-1]["content"] in self.failing:
            return _Resp(500, "boom", body=self.keys)
        self.answered.append(self.keys)
        return _Resp(200, body=self.keys)


def test_reextract_ends_with_the_notes_of_its_answers_after_the_report(
    tmp_path, monkeypatch, stub_model_command, capsys
) -> None:
    """Fails when `loom reextract` ends with its report alone while the answers of the
    calls it replayed name a field the server did not apply and a part it could not read,
    when a failed call is counted, or when the notes change the report or the exit code:
    0 when one session of three failed, 1 when the one session's second call did."""
    import argparse

    import server.cli.maintenance as m
    import server.memory.app.reextract as rx

    class _CH:
        connected = False

        async def connect(self): ...
        async def disconnect(self): ...

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setenv("HOME", str(tmp_path))
    args = argparse.Namespace(
        org="o",
        namespace="a",
        into="b",
        base_url="http://x",
        token="tok",
        dates="auto",
        concurrency=2,
        limit_sessions=0,
        dry_run=False,
    )
    day = datetime(2023, 5, 7)
    three = sessions_from_rows([_row(sid, 0, f"said {sid}", day) for sid in "abc"])
    long = sessions_from_rows([_row("long", i, f"turn {i}", day) for i in range(401)])

    def run(sessions: list[Any], failing: str, keys: dict[str, Any]) -> tuple[Any, ...]:
        http = _Http(keys, {failing})

        async def _load(ch, *, org, namespace):
            return sessions

        monkeypatch.setattr(rx, "load_sessions", _load)
        monkeypatch.setattr(rx, "new_client", lambda **kw: http)
        rc = m._cmd_reextract(args)
        printed = capsys.readouterr()
        return rc, printed.out, printed.err, http.answered

    for sessions, failing, rc, calls in ((three, "said b", 0, 2), (long, "turn 400", 1, 1)):
        plain = run(sessions, failing, {})
        assert plain[0] == rc and "failed 1" in plain[1] and plain[2] == ""
        noted = run(sessions, failing, NOTED)
        assert noted[:2] == plain[:2]
        assert len(noted[3]) == calls and noted[2] == run_notes_of(noted[3])


def _replayed(
    rows: list[dict[str, Any]], client: _Client | None = None, concurrency: int = 2
) -> tuple[Any, list[dict[str, Any]]]:
    """The report and the posted bodies of a replay of `rows`."""
    cl = client or _Client()
    rep = asyncio.run(
        replay(
            sessions_from_rows(rows),
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            concurrency=concurrency,
            client=cl,
            log=lambda s: None,
        )
    )
    return rep, cl.posts


def test_each_session_replays_declaring_the_class_its_turns_were_stored_with() -> None:
    """Fails when a replay declares no class for turns stored `imported` or `external`,
    which the target would store as Loom's own `extracted` text, declares one for turns
    stored `extracted`, or replays turns stored with no class and no fact linked, or with
    a value that is no class, as anything but `imported`."""
    day = datetime(2023, 5, 7)
    rows = [
        _row("imp", 0, "pasted from a wiki", day, source_class="imported"),
        _row("imp", 1, "more of the wiki", day, source_class="imported"),
        _row("ext", 0, "a tool's output", day, source_class="external"),
        _row("own", 0, "we chose ClickHouse", day),
        _row("old", 0, "an older build's turn", day, source_class=""),
        _row("odd", 0, "a turn of no known class", day, source_class="made-up"),
    ]
    rep, posts = _replayed(rows)
    declared = {p["session_id"]: p.get("source_class") for p in posts}
    assert declared == {
        "imp": "imported",
        "ext": "external",
        "own": None,
        "old": "imported",
        "odd": "imported",
    }
    assert rep.declared == {"imported": 3, "external": 1}
    assert (rep.unclassed, rep.sessions, rep.failed) == (1, 5, 0)
    out = render_report(rep, source="src", into="dst", dry_run=False)
    assert "  sessions declaring a class: external 1, imported 3" in out.splitlines()
    assert "1 session(s) hold turns stored with no class" in out


@pytest.mark.parametrize(
    ("stored", "facts", "declared"),
    [
        ("", [], "imported"),
        ("", ["extracted", "imported"], "imported"),
        ("", ["extracted", "derived"], "derived"),
        ("", ["extracted"], None),
        ("", ["asserted", "observed"], None),
        ("", ["extracted", ""], "imported"),
        ("asserted", [], None),
        ("made-up", [], "imported"),
    ],
)
def test_the_declared_class_of_turns(stored: str, facts: list[str], declared: str | None) -> None:
    """Fails when a turn stored with no class declares other than the strictest class of
    the facts linked to it (a fact of no class read as `imported`), `imported` with no
    fact linked, or when a class of Loom's own (`extracted`, `observed`, `asserted`) is
    declared, which a request may not, rather than sent as an undeclared request."""
    from server.memory.app.reextract import Turns, fact_class

    assert Turns(stored, fact_class(facts)).declared_class == declared


def test_a_mixed_session_posts_its_parts_one_after_another_in_turn_order() -> None:
    """Fails when the parts of one session, stored with two classes, are in flight at
    once, or are posted other than in the order of each part's earliest turn: the server
    reads and rewrites a session's state per call. Other sessions still go side by side,
    and the session is one unit, so `--limit-sessions` takes it whole."""

    class _Overlap(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.in_flight: dict[str, int] = {}
            self.overlapped: set[str] = set()
            self.peak = 0
            self.order: list[tuple[str, Any, list[str]]] = []

        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], **kw: Any):
            sid = json["session_id"]
            texts = [m["content"] for m in json["messages"]]
            self.order.append((sid, json.get("source_class"), texts))
            self.in_flight[sid] = self.in_flight.get(sid, 0) + 1
            if self.in_flight[sid] > 1:
                self.overlapped.add(sid)
            self.peak = max(self.peak, sum(self.in_flight.values()))
            try:
                await asyncio.sleep(0.01)
                return await super().post(url, json, headers, **kw)
            finally:
                self.in_flight[sid] -= 1

    rows = [
        # Query order puts the extracted part first; its earliest turn is the later one.
        _row("m", 0, "said by me", datetime(2023, 5, 7, 10, 0)),
        _row("m", 1, "said by me again", datetime(2023, 5, 7, 10, 5)),
        _row("m", 0, "pasted text", datetime(2023, 5, 7, 9, 0), source_class="imported"),
        *(_row(sid, 0, f"said {sid}", datetime(2023, 5, 7, 11, 0)) for sid in "abc"),
    ]
    assert [s.session_id for s in sessions_from_rows(rows)] == ["m", "a", "b", "c"]
    cl = _Overlap()
    rep, _ = _replayed(rows, client=cl, concurrency=4)
    assert [(c, texts) for sid, c, texts in cl.order if sid == "m"] == [
        ("imported", ["pasted text"]),
        (None, ["said by me", "said by me again"]),
    ]
    assert cl.overlapped == set() and cl.peak > 1
    assert rep.sessions == 4 and rep.calls == 5 and rep.declared == {"imported": 1}


def test_sessionless_turns_of_two_users_replay_as_their_own_sessions() -> None:
    """Fails when turns of no session (`-`) that different users or agents wrote are
    replayed as one stream, posted under the first row's agent and user."""
    day = datetime(2023, 5, 7)
    rows = [
        _row("-", 0, "ann's turn", day, user_id="ann"),
        _row("-", 0, "bob's turn", day, user_id="bob"),
        {**_row("-", 0, "a bot's turn", day), "agent": "bot"},
    ]
    rep, posts = _replayed(rows)
    sent = sorted(
        (p["agent"], p.get("user_id") or "-", [m["content"] for m in p["messages"]]) for p in posts
    )
    assert sent == [
        ("bot", "-", ["a bot's turn"]),
        ("kcurve", "ann", ["ann's turn"]),
        ("kcurve", "bob", ["bob's turn"]),
    ]
    assert rep.sessions == 3


def test_the_report_names_each_session_by_its_agent_and_user() -> None:
    """Fails when a dry-run line or the line of a failed call names a session by its id
    alone: the sessionless turns (`-`) of two users and of another agent would print
    three identical `-:` lines."""
    day = datetime(2023, 5, 7)
    rows = [
        _row("-", 0, "ann's turn", day, user_id="ann"),
        _row("-", 0, "bob's turn", day, user_id="bob"),
        {**_row("-", 0, "a bot's turn", day), "agent": "bot"},
    ]
    ann, bob, bot = (
        "- (agent kcurve, user ann)",
        "- (agent kcurve, user bob)",
        "- (agent bot, user -)",
    )
    lines: list[str] = []
    asyncio.run(
        replay(
            sessions_from_rows(rows),
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            dry_run=True,
            client=_Client(),
            log=lines.append,
        )
    )
    assert sorted(lines) == sorted(
        f"  dry-run {n}: 1 messages, date 2023-05-07, class extracted" for n in (ann, bob, bot)
    )

    class _Failing(_Client):
        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], **kw: Any):
            self.posts.append(json)
            if json.get("user_id") == "ann":
                return _Resp(500, "boom")
            raise httpx.ConnectError("refused")

    rep, _ = _replayed(rows, client=_Failing())
    assert sorted(rep.errors) == sorted(
        [f"{ann}: HTTP 500 boom", f"{bob}: ConnectError: refused", f"{bot}: ConnectError: refused"]
    )
    out = render_report(rep, source="src", into="dst", dry_run=False).splitlines()
    assert sorted(out[1:]) == sorted(f"  ✗ {e}" for e in rep.errors)


def test_a_session_whose_calls_all_fail_beside_one_replayed_exits_0(
    tmp_path, monkeypatch, stub_model_command, capsys
) -> None:
    """Fails when the exit code weighs failed calls against sessions: a session of two
    calls that both fail, beside one that replays, is one failed session of two."""
    import argparse

    import server.cli.maintenance as m
    import server.memory.app.reextract as rx

    class _CH:
        connected = False

        async def connect(self): ...
        async def disconnect(self): ...

    day = datetime(2023, 5, 7)
    rows = [_row("long", i, f"turn {i}", day) for i in range(401)] + [_row("a", 0, "said", day)]

    async def _load(ch, *, org, namespace):
        return sessions_from_rows(rows)

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(rx, "load_sessions", _load)
    monkeypatch.setattr(rx, "new_client", lambda **kw: _Http({}, {"turn 399", "turn 400"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    args = argparse.Namespace(
        org="o",
        namespace="a",
        into="b",
        base_url="http://x",
        token="tok",
        dates="auto",
        concurrency=2,
        limit_sessions=0,
        dry_run=False,
    )
    assert m._cmd_reextract(args) == 0
    assert (
        "replayed 2 session(s), 402 message(s), 3 call(s) from a into b; "
        "failed 2 call(s) in 1 session(s)"
    ) in capsys.readouterr().out


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _turn(
    evidence_id: str,
    session: str,
    stored: str = "",
    index: int | None = 0,
    written: int = 0,
    content: str = "",
) -> str:
    """A turn of `session` the evidence write stored at second `written` (one second per
    request), with no `index` in its metadata when `index` is None."""
    meta = '"operation": "memory.set_from_messages"' + (
        "" if index is None else f', "index": {index}'
    )
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, session_id,"
        " role, content, content_sha256, observed_at, created_at, metadata, source_class)"
        f" VALUES ('{evidence_id}', 'o', 'src', 'a', '{session}', 'user',"
        f" '{content or f'said in {session}'}', '', '2023-05-07 00:00:00',"
        f" '2026-01-01 00:00:{written:02d}', '{{{meta}}}', '{stored}')"
    )


def _fact(memory_id: str, session: str, stored: str, ns: str = "src") -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, memory_type, value, version, source_class) VALUES"
        f" ('o', '{ns}', 'a', '-', '{session}', 'k-{memory_id[-2:]}', '{memory_id}', 'semantic',"
        f" 'v', 1, '{stored}')"
    )


def _link(memory_id: str, evidence_id: str, ns: str = "src") -> str:
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        f" evidence_id, support_type) VALUES ('o', '{ns}', 'k-{memory_id[-2:]}',"
        f" '{memory_id}', '{evidence_id}', 'extracted_from')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
async def test_each_request_stored_with_no_class_declares_the_class_of_its_own_facts() -> None:
    """Fails when the turns one request stored with no class do not declare the strictest
    class of the facts linked to any of them (`imported` over `extracted`), declare one
    when those facts are `extracted`, or declare other than `imported` when no fact is
    linked to any of them, even beside a request of the same session whose facts are
    `extracted`. Fails when a turn that yielded no fact does not take its request's
    class, and when the turns of one second that repeats a turn index, or holds a turn
    with none, are not judged one by one. Fails too when the read counts a fact adopted
    from another session, a link of another namespace to a fact of the source, or a link
    of the source to a fact of another namespace, or counts a turn as unlinked whose
    request has a fact linked."""
    from server.memory.app.reextract import load_sessions
    from tests.unit.clickhouse_local import LocalCH

    t_imp, t_own, t_none, t_classed = _id(1), _id(2), _id(3), _id(4)
    t_said, t_copied, t_link_elsewhere, t_fact_elsewhere = _id(5), _id(6), _id(7), _id(8)
    t_asked, t_mine, t_no_index = _id(10), _id(20), _id(30)
    f_imp, f_ext, f_own, f_adopted, f_said, f_shared, f_elsewhere = (_id(n) for n in range(11, 18))
    f_asked, f_mine, f_no_index = _id(18), _id(21), _id(31)
    ch = LocalCH(
        ddl("memory_evidence"),
        ddl("memory_belief_sources"),
        ddl("memory_versions"),
        _turn(t_imp, "imp"),
        _fact(f_imp, "imp", "imported"),
        _fact(f_ext, "imp", "extracted"),
        _link(f_imp, t_imp),
        _link(f_ext, t_imp),
        _turn(t_own, "own"),
        _fact(f_own, "own", "extracted"),
        _link(f_own, t_own),
        # A fact of another session the request adopted, linked to the same turn.
        _fact(f_adopted, "other", "imported"),
        _link(f_adopted, t_own),
        _turn(t_none, "none"),
        _turn(t_classed, "classed", stored="external"),
        # One session, two requests of an older build: an undeclared one whose turn has
        # an `extracted` fact, and one that declared `external`, whose turn has none.
        _turn(t_said, "mix", written=1, content="said"),
        _fact(f_said, "mix", "extracted"),
        _link(f_said, t_said),
        _turn(t_copied, "mix", written=2, content="copied"),
        # One request: only its first turn yielded a fact.
        _turn(t_asked, "batch", written=3, content="asked"),
        _turn(_id(41), "batch", index=1, written=3, content="ok"),
        _turn(_id(42), "batch", index=2, written=3, content="thanks"),
        _fact(f_asked, "batch", "extracted"),
        _link(f_asked, t_asked),
        # Two requests in one second, each numbering its turns from 0.
        _turn(t_mine, "second", written=4, content="mine"),
        _fact(f_mine, "second", "extracted"),
        _link(f_mine, t_mine),
        _turn(_id(43), "second", written=4, content="theirs"),
        _turn(_id(44), "second", index=1, written=4, content="theirs again"),
        # One second whose turn with a fact has no index.
        _turn(t_no_index, "noindex", index=None, written=5, content="unnumbered"),
        _fact(f_no_index, "noindex", "extracted"),
        _link(f_no_index, t_no_index),
        _turn(_id(45), "noindex", index=1, written=5, content="numbered"),
        # A fact of the source linked to a turn of `ns2` by a link of `ns2` (and, so the
        # fact's id passes the versions' own filter, to another request's turn by a link
        # of `src`).
        _turn(t_link_elsewhere, "ns2", written=6, content="linked elsewhere"),
        _turn(_id(9), "ns2", written=7, content="linked here"),
        _fact(f_shared, "ns2", "extracted"),
        _link(f_shared, t_link_elsewhere, ns="elsewhere"),
        _link(f_shared, _id(9)),
        # A link of the source to a fact whose only version is in another namespace.
        _turn(t_fact_elsewhere, "ns3"),
        _fact(f_elsewhere, "ns3", "extracted", ns="elsewhere"),
        _link(f_elsewhere, t_fact_elsewhere),
    )
    sessions = await load_sessions(ch, org="o", namespace="src")
    declared = {
        s.session_id: (
            sorted(
                ((m["content"], p.declared_class) for p in s.parts for m in p.messages),
                key=lambda t: t[0],
            ),
            sum(p.unlinked for p in s.parts),
        )
        for s in sessions
    }
    assert declared == {
        "imp": ([("said in imp", "imported")], 0),
        "own": ([("said in own", None)], 0),
        "none": ([("said in none", "imported")], 1),
        "classed": ([("said in classed", "external")], 0),
        "mix": ([("copied", "imported"), ("said", None)], 1),
        "batch": ([("asked", None), ("ok", None), ("thanks", None)], 0),
        "second": ([("mine", None), ("theirs", "imported"), ("theirs again", "imported")], 2),
        "noindex": ([("numbered", "imported"), ("unnumbered", None)], 1),
        "ns2": ([("linked elsewhere", "imported"), ("linked here", None)], 1),
        "ns3": ([("said in ns3", "imported")], 1),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
async def test_a_session_replays_its_requests_in_write_order() -> None:
    """Fails when the turns of a session's requests are read interleaved by turn index
    (each request numbers its own from 0) rather than request by request, in the order
    they were written."""
    from server.memory.app.reextract import load_sessions
    from tests.unit.clickhouse_local import LocalCH

    ch = LocalCH(
        ddl("memory_evidence"),
        _turn(_id(1), "s", "extracted", index=0, written=2, content="later a"),
        _turn(_id(2), "s", "extracted", index=1, written=2, content="later b"),
        _turn(_id(3), "s", "extracted", index=0, written=1, content="earlier a"),
        _turn(_id(4), "s", "extracted", index=1, written=1, content="earlier b"),
    )
    (s,) = await load_sessions(ch, org="o", namespace="src")
    assert [m["content"] for m in s.messages] == ["earlier a", "earlier b", "later a", "later b"]


async def test_unread_fact_classes_replay_turns_stored_with_no_class_as_imported(capsys) -> None:
    """Fails when a failed read of the facts' classes fails the command, leaves turns
    stored with no class to replay undeclared, as Loom's own text, or prints the error's
    text rather than its type."""
    from server.memory.app.reextract import load_sessions

    day = datetime(2023, 5, 7)

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            if "memory_belief_sources" in sql:
                raise RuntimeError("made-up failure text")
            return [_row("old", 0, "x", day, source_class=""), _row("new", 0, "y", day)]

    sessions = await load_sessions(_CH(), org="o", namespace="src")
    declared = {s.session_id: [p.declared_class for p in s.parts] for s in sessions}
    assert declared == {"old": ["imported"], "new": [None]}
    err = capsys.readouterr().err
    assert "could not be read (RuntimeError): those turns replay as imported" in err
    assert "made-up failure text" not in err


def test_turns_stored_with_no_class_take_the_class_of_their_request() -> None:
    """Fails when a turn stored with no class that yielded no fact (an acknowledgement)
    does not take the class of the facts its request's other turns yielded, when the
    turns of one second that repeats a turn index are not judged one by one, when a fact
    of another session counts, or when consecutive requests of one class are not sent as
    one part. Fails too when the report does not count, apart from turns stored or judged
    `imported`, the turns that declare it because no fact was linked to them."""
    from server.memory.app.reextract import judge_classless

    day = datetime(2023, 5, 7)
    turns = [
        (1, 0, "said"),
        (1, 1, "ok"),
        (1, 2, "noted"),
        (2, 0, "pasted"),
        (2, 1, "pasted more"),
        (3, 0, "copied, an adopted fact"),
        (4, 0, "said later"),
        # Two requests in one second, each numbering its turns from 0.
        (5, 0, "mine"),
        (5, 0, "theirs"),
        (5, 1, "theirs again"),
    ]
    rows = [
        _row("s", i, text, day, source_class="", written=w) | {"eid": text} for w, i, text in turns
    ] + [_row("t", 0, "stored as copied", day, source_class="imported")]
    own = ("s", "kcurve", "-")
    classes = {
        ("said", *own): ["extracted"],
        ("pasted more", *own): ["imported", "extracted"],
        ("copied, an adopted fact", "other", "kcurve", "-"): ["extracted"],
        ("said later", *own): ["extracted"],
        ("mine", *own): ["extracted"],
    }
    rep, posts = _replayed(judge_classless(rows, classes))
    parts = [
        (p["session_id"], p.get("source_class"), [m["content"] for m in p["messages"]])
        for p in posts
    ]
    assert [part for part in parts if part[0] == "s"] == [
        ("s", None, ["said", "ok", "noted"]),
        ("s", "imported", ["pasted", "pasted more", "copied, an adopted fact"]),
        ("s", None, ["said later", "mine"]),
        ("s", "imported", ["theirs", "theirs again"]),
    ]
    assert [part for part in parts if part[0] == "t"] == [("t", "imported", ["stored as copied"])]
    assert rep.unlinked == 3 and rep.unclassed == 1
    assert (
        "  3 turn(s) stored with no class declare imported because no fact was found linked "
        "to their request (or to the turn, where one second holds two requests)"
    ) in render_report(rep, source="s", into="d", dry_run=False).splitlines()


def test_each_part_is_dated_by_its_own_turns_once_the_session_is_dated() -> None:
    """Fails when a part is judged ingest-dated alone: a single pasted turn would go out
    with no date and its timestamp stripped, though its session's turns span hours. Fails
    too when a part takes another part's day, or when an ingest-dated session sends any
    part a date or a timestamp, or counts as more than one undated session."""
    rows = [
        _row("m", 0, "said at ten", datetime(2023, 5, 7, 10, 0)),
        _row("m", 1, "said at half past", datetime(2023, 5, 7, 10, 30)),
        _row("m", 0, "pasted", datetime(2023, 5, 8, 9, 15), source_class="imported"),
    ]
    (s,) = sessions_from_rows(rows)
    sent = [
        (b.get("observation_date"), [m.get("timestamp") for m in b["messages"]])
        for b in request_body(s, org="o", into="dst")
    ]
    assert sent == [
        ("2023-05-07", ["2023-05-07T10:00:00", "2023-05-07T10:30:00"]),
        ("2023-05-08", ["2023-05-08T09:15:00"]),
    ]
    t0 = datetime(2026, 9, 13, 7, 52, 42)
    ingest = [
        _row("old", 0, "said", t0),
        _row("old", 1, "said again", t0.replace(second=50)),
        _row("old", 0, "pasted", t0.replace(second=44), source_class="imported"),
    ]
    rep, posts = _replayed(ingest)
    assert [(p.get("observation_date"), p["messages"]) for p in posts] == [
        (None, [{"role": "user", "content": "said"}, {"role": "user", "content": "said again"}]),
        (None, [{"role": "user", "content": "pasted"}]),
    ]
    assert rep.undated == 1 and rep.sessions == 1
    assert "undated sessions carry ingest-time evidence" in render_report(
        rep, source="s", into="d", dry_run=False
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
async def test_a_replayed_session_is_stored_with_the_class_of_its_source_turns(
    tmp_path, monkeypatch
) -> None:
    """Fails when a turn the target stores from a replay holds another class, role, text,
    date or session than the source turn: the source turns are written by the evidence
    write of `memory.set_from_messages` (and one with no class and no fact linked, as an
    older build wrote it), read by `load_sessions`'s own statements, and each replayed
    body goes through the op's input model and the same evidence write into the target."""
    import server.memory.app.evidence as evidence
    import server.memory.store.refusals as refusals
    from server.memory.api.models_bulk import MemorySetFromMessagesInput
    from server.memory.app.evidence import EvidenceInput, write_evidence_rows
    from server.memory.app.extract.evidence import _write_source_evidence
    from server.memory.app.extract.handler import _message_dict
    from server.memory.app.reextract import load_sessions

    ch = KeptCH(
        tmp_path, ddl("memory_evidence"), ddl("memory_belief_sources"), ddl("memory_versions")
    )

    async def insert(ch: Any, table: str, rows: Any) -> None:
        # The refusal fence is not what this test reads.
        await ch.insert(table, [dict(r) for r in rows])

    monkeypatch.setattr(evidence, "get_client", lambda: ch)
    monkeypatch.setattr(refusals, "insert_content_rows", insert)

    async def store(body: dict[str, Any]) -> None:
        req = MemorySetFromMessagesInput.model_validate(body)
        msgs = [_message_dict(m) for m in req.messages]
        await _write_source_evidence(req, msgs, observation_date=req.observation_date or None)

    scope = {"org": "o", "agent": "a", "observation_date": "2023-05-07"}
    for sid, declared in (("imp", "imported"), ("ext", "external"), ("own", None)):
        await store(
            scope
            | {"namespace": "src", "session_id": sid, "source_class": declared}
            | {"messages": [{"role": "user", "content": f"{sid} said"}, {"content": "ok"}]}
        )
    await write_evidence_rows(
        [
            EvidenceInput(
                org="o",
                namespace="src",
                agent="a",
                session_id="old",
                role="user",
                content="an older build's turn",
                observed_at=datetime(2023, 5, 7),
                metadata={"operation": "memory.set_from_messages", "index": 0},
            )
        ]
    )

    class _Server:
        async def post(self, url: str, json: dict[str, Any], **kw: Any) -> _Resp:
            await store(json)
            return _Resp(200)

    source = await load_sessions(ch, org="o", namespace="src")
    rep = await replay(
        source, base_url="http://x", token="tok", org="o", into="dst", client=_Server()
    )
    assert rep.sessions == 4 and rep.failed == 0
    target = await load_sessions(ch, org="o", namespace="dst")

    def turns(sessions: list[Any]) -> dict[str, tuple[Any, ...]]:
        return {
            s.session_id: (
                s.agent,
                s.user_id,
                [(p.observation_date, p.messages) for p in s.parts],
            )
            for s in sessions
        }

    assert turns(target) == turns(source)
    stored = {s.session_id: [p.stored_class for p in s.parts] for s in target}
    assert stored == {
        "imp": ["imported"],
        "ext": ["external"],
        "own": ["extracted"],
        "old": ["imported"],
    }
