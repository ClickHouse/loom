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
) -> dict[str, Any]:
    return {
        "session_id": sid,
        "agent": "kcurve",
        "user_id": "-",
        "role": role,
        "content": content,
        "observed_at": at,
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
    assert s1.observation_date == "2023-05-07" and s1.dated_by_ingest is False
    assert all("timestamp" not in m for m in s1.messages)
    # A turn stamped off midnight carries its own timestamp.
    assert s2.messages[0]["timestamp"] == "2023-05-09T08:10:00"
    assert s2.observation_date == "2023-05-09"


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
    rows = [_row("big", i, f"turn {i}", day) for i in range(401)]
    rows[0]["user_id"] = "u-1"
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
    assert rep.errors == ["b: HTTP 500 boom"]
    out = render_report(rep, source="src", into="dst", dry_run=False)
    assert out.startswith(
        "replayed 3 session(s), 3 message(s), 3 call(s) from src into dst; failed 1"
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
    assert rep.failed == 1 and rep.errors == [f"a: HTTP {status} {_NOT_FOLLOWED}"]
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
    assert rep.errors == [f"a: HTTP 302 {_NOT_FOLLOWED}"] and len(sent) == 1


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
    assert rep.failed == 1 and rep.errors == ["b: HTTP 500 boom"]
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
    assert lines and "dry-run old: 3 messages, date -" in lines[0]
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
        return type("R", (), {"failed": 0, "sessions": 1})()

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


def _replayed(rows: list[dict[str, Any]]) -> tuple[Any, list[dict[str, Any]]]:
    """The report and the posted bodies of a replay of `rows` that every call answers 200."""
    cl = _Client()
    rep = asyncio.run(
        replay(
            sessions_from_rows(rows),
            base_url="http://x",
            token="tok",
            org="o",
            into="dst",
            client=cl,
            log=lambda s: None,
        )
    )
    return rep, cl.posts


def test_each_session_replays_declaring_the_class_its_turns_were_stored_with() -> None:
    """Fails when a replay declares no class for turns stored `imported` or `external`,
    which the target would store as Loom's own `extracted` text, declares one for turns
    stored `extracted`, or replays turns stored with no class as anything but `imported`,
    the class every read names them."""
    day = datetime(2023, 5, 7)
    rows = [
        _row("imp", 0, "pasted from a wiki", day, source_class="imported"),
        _row("imp", 1, "more of the wiki", day, source_class="imported"),
        _row("ext", 0, "a tool's output", day, source_class="external"),
        _row("own", 0, "we chose ClickHouse", day),
        _row("old", 0, "an older build's turn", day, source_class=""),
    ]
    rep, posts = _replayed(rows)
    declared = {p["session_id"]: p.get("source_class") for p in posts}
    assert declared == {"imp": "imported", "ext": "external", "own": None, "old": "imported"}
    assert rep.declared == {"imported": 2, "external": 1} and rep.unclassed == 1
    assert rep.sessions == 4 and rep.failed == 0 and rep.skipped == []
    out = render_report(rep, source="src", into="dst", dry_run=False)
    assert "sessions declaring the class their turns were stored with: external 1, imported 2" in (
        out
    )
    assert "1 of them stored no class" in out


def test_a_session_of_two_classes_replays_each_class_as_its_own_request() -> None:
    """Fails when the turns of one session stored with different classes, which different
    requests sent, are replayed in one request: under one class, the other class's text
    would be stored with a class it was not stored with."""
    day = datetime(2023, 5, 7)
    rows = [
        _row("m", 0, "said by me", day),
        _row("m", 1, "pasted text", day, source_class="imported"),
        _row("m", 2, "said by me again", day),
    ]
    rep, posts = _replayed(rows)
    sent = sorted(
        ((p.get("source_class") or "", [m["content"] for m in p["messages"]]) for p in posts),
        key=str,
    )
    assert sent == [("", ["said by me", "said by me again"]), ("imported", ["pasted text"])]
    assert {p["session_id"] for p in posts} == {"m"}
    assert rep.sessions == 2 and rep.declared == {"imported": 1} and rep.unclassed == 0


def test_a_session_of_a_class_no_request_can_declare_is_skipped_and_named(
    tmp_path, monkeypatch, stub_model_command, capsys
) -> None:
    """Fails when turns stored with a class a request may not declare are posted, with it
    or with none, are not named in the report, or when a run that replays no session
    ends with 0."""
    import argparse

    import server.cli.maintenance as m
    import server.memory.app.reextract as rx

    day = datetime(2023, 5, 7)
    rows = [_row("a", 0, "x", day, source_class="asserted"), _row("b", 0, "y", day)]
    rep, posts = _replayed(rows)
    assert [p["session_id"] for p in posts] == ["b"] and "source_class" not in posts[0]
    assert rep.sessions == 1 and rep.skipped == ["a: stored asserted"]
    out = render_report(rep, source="src", into="dst", dry_run=False)
    assert out.splitlines()[0].endswith("; skipped 1")
    assert "  - a: stored asserted" in out.splitlines()

    class _CH:
        connected = False

        async def connect(self): ...
        async def disconnect(self): ...

    async def _load(ch, *, org, namespace):
        return sessions_from_rows(rows[:1])

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(rx, "load_sessions", _load)
    monkeypatch.setenv("HOME", str(tmp_path))
    args = argparse.Namespace(
        org="o",
        namespace="a",
        into="b",
        base_url="http://x",
        token="tok",
        dates="auto",
        concurrency=1,
        limit_sessions=0,
        dry_run=True,
    )
    assert m._cmd_reextract(args) == 1
    assert "would replay 0 session(s)" in capsys.readouterr().out


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
async def test_a_replayed_session_is_stored_with_the_class_of_its_source_turns(
    tmp_path, monkeypatch
) -> None:
    """Fails when a turn the target stores from a replay holds another class, role, text or
    session than the source turn: the source turns are written by the evidence write of
    `memory.set_from_messages` (and one with no class, as an older build wrote it), read by
    `load_sessions`'s own statement, and each replayed body goes through the op's input
    model and the same evidence write into the target."""
    import server.memory.app.evidence as evidence
    import server.memory.store.refusals as refusals
    from server.memory.api.models_bulk import MemorySetFromMessagesInput
    from server.memory.app.evidence import EvidenceInput, write_evidence_rows
    from server.memory.app.extract.evidence import _write_source_evidence
    from server.memory.app.extract.handler import _message_dict
    from server.memory.app.reextract import load_sessions

    ch = KeptCH(tmp_path, ddl("memory_evidence"))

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
            s.session_id: (s.agent, s.user_id, s.observation_date, s.messages) for s in sessions
        }

    assert turns(target) == turns(source)
    stored = {s.session_id: s.stored_class for s in target}
    assert stored == {"imp": "imported", "ext": "external", "own": "extracted", "old": "imported"}
