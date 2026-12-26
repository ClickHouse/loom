"""The Slack acceptance pass (scripts/gates/slack_acceptance.py) without a workspace:
what it refuses to start without, how it records an item, how it waits for a sync pass,
when it restarts the server in the first walk and what it then checks, which seeded
threads and marker thread it uses and when it renews them, how it calls the server and
Slack, what the server it starts is given, each item against a fake workspace and a fake
Loom, and that each stub test it names exists."""

from __future__ import annotations

import ast
import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.gates import slack_acceptance as sa
from server.clients import slack as slack_client
from server.knowledge.domain import slack as slack_domain

ROOT = Path(__file__).resolve().parents[2]
ENV = {
    "SLACK_ACCEPT_BOT_TOKEN": "xoxb-bot",
    "SLACK_ACCEPT_WRITER_TOKEN": "xoxp-writer",
    "SLACK_ACCEPT_CHANNEL": "C0123ABCD",
    "LOOM_CH_HOST": "127.0.0.1",
    "LOOM_CH_PORT": "8123",
}


def _functions(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_each_stub_test_an_item_names_exists() -> None:
    assert all(item.covered_by for item in sa.ITEMS)
    named = [(item.id, node) for item in sa.ITEMS for node in item.covered_by]
    for item_id, node in named:
        path, _, test = node.partition("::")
        assert (ROOT / path).is_file(), (item_id, path)
        assert test.split("[")[0] in _functions(ROOT / path), (item_id, node)


def test_an_item_either_runs_or_names_a_person_s_steps() -> None:
    ids = [item.id for item in sa.ITEMS]
    assert len(ids) == len(set(ids))
    for item in sa.ITEMS:
        assert (item.check is None) == bool(item.steps), item.id
    manual = {item.id for item in sa.ITEMS if item.check is None}
    assert manual == {"channel_made_private", "participant_confirms", "org_install"}


def test_the_pass_names_every_variable_it_lacks() -> None:
    with pytest.raises(SystemExit, match="SLACK_ACCEPT_WRITER_TOKEN, LOOM_CH_PORT"):
        sa.config(
            {k: v for k, v in ENV.items() if k not in {"SLACK_ACCEPT_WRITER_TOKEN", "LOOM_CH_PORT"}}
        )
    with pytest.raises(SystemExit, match="public channel's id"):
        sa.config(ENV | {"SLACK_ACCEPT_CHANNEL": "#design"})
    with pytest.raises(SystemExit, match="public channel's id"):
        sa.config(ENV | {"SLACK_ACCEPT_CHANNEL": "G0123ABCD"})  # a private channel
    with pytest.raises(SystemExit, match="from 1 to 30"):
        sa.config(ENV | {"SLACK_ACCEPT_BACKFILL_DAYS": "0"})
    cfg = sa.config(ENV)
    assert (cfg.channel, cfg.wide_token, cfg.backfill_days) == ("C0123ABCD", "", 3)
    assert sa.config(ENV | {"SLACK_ACCEPT_BACKFILL_DAYS": "7"}).backfill_days == 7


def _item(check: Any) -> sa.Result:
    return sa.Item("x", "an item", ("tests/unit/x.py::test_x",), check).run(None)  # type: ignore[arg-type]


def test_an_item_records_its_outcome_and_never_an_error_s_arguments() -> None:
    def fails(_: object) -> dict[str, Any]:
        raise sa.Failed("not held", seen=2)

    def skips(_: object) -> dict[str, Any]:
        raise sa.Skipped("no scope")

    def refused(_: object) -> dict[str, Any]:
        raise sa.SlackRefused("conversations.create", "restricted_action")

    def breaks(_: object) -> dict[str, Any]:
        detail = {"code": "INTERNAL", "message": "sent xoxb-1-2"}
        raise sa.LoomRefused("knowledge.get", 500, detail)

    passed = _item(lambda _: {"calls": 3})
    assert (passed.status, passed.detail, passed.covered_by) == (
        "pass",
        {"calls": 3},
        ["tests/unit/x.py::test_x"],
    )
    assert datetime.fromisoformat(passed.started_at).tzinfo is not None and passed.seconds >= 0
    assert (_item(fails).status, _item(fails).detail) == ("fail", {"error": "not held", "seen": 2})
    assert (_item(skips).status, _item(skips).detail) == ("skipped", {"reason": "no scope"})
    # Slack refusing the pass's own request is no finding about Loom.
    assert (_item(refused).status, _item(refused).detail) == (
        "skipped",
        {"reason": "conversations.create: restricted_action"},
    )
    broken = _item(breaks)
    assert (broken.status, broken.detail) == (
        "fail",
        {"error": "LoomRefused: knowledge.get: 500 INTERNAL"},
    )
    manual = sa.Item("m", "a person's item", (), steps=("do this",)).run(None)  # type: ignore[arg-type]
    assert (manual.status, manual.steps, manual.detail) == ("manual", ["do this"], {})
    assert json.loads(json.dumps(asdict(manual)))["status"] == "manual"


@dataclass
class _Loom:
    """The server's answers to inspect, one sync state a call, the last one repeated."""

    states: list[dict[str, str]]
    asked: list[dict[str, Any]] = field(default_factory=list)

    def call(self, op: str, **body: Any) -> dict[str, Any]:
        if op == "knowledge.source.sync_now":
            self.asked.append(body)
            return {}
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"sync": state}


def _run(loom: Any) -> sa.Run:
    cfg = sa.config(ENV)
    return sa.Run(cfg=cfg, bot=None, writer=None, loom=loom, server=None, tag="t")  # type: ignore[arg-type]


ASKED = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("states", "status"),
    [
        # A turn that started before the request ends ok with the request still waiting;
        # the next one serves it.
        (
            [
                {
                    "last_synced_at": "2026-03-02T09:59:30+00:00",
                    "status": "ok",
                    "requested_at": "x",
                },
                {
                    "last_synced_at": "2026-03-02T10:00:20+00:00",
                    "status": "ok",
                    "requested_at": "x",
                },
                {"last_synced_at": "2026-03-02T10:01:00+00:00", "status": "ok", "requested_at": ""},
            ],
            "ok",
        ),
        # A rate-limited turn keeps the request waiting for the turn after the pause: the
        # wait ends at it all the same.
        (
            [
                {
                    "last_synced_at": "2026-03-02T09:59:30+00:00",
                    "status": "ok",
                    "requested_at": "x",
                },
                {
                    "last_synced_at": "2026-03-02T10:00:20+00:00",
                    "status": "rate_limited",
                    "requested_at": "x",
                },
            ],
            "rate_limited",
        ),
    ],
)
def test_a_wait_for_a_sync_pass_ends_at_the_turn_that_answered_the_request(
    monkeypatch: pytest.MonkeyPatch, states: list[dict[str, str]], status: str
) -> None:
    monkeypatch.setattr(sa, "POLL_S", 0)
    loom = _Loom(list(states))
    ticks: list[int] = []
    state = _run(loom).turn_after(ASKED, between=lambda: ticks.append(1))
    assert state["status"] == status and loom.states == states[-1:]
    assert len(ticks) == len(states) - 1


def test_a_sync_waits_for_a_turn_that_ended_ok_and_names_the_others_once_its_time_is_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check reads Loom after a turn that ended rate_limited or failed, which
    read nothing new and left the request to a later turn, or when the wait's failure
    does not name such a turn's status."""
    monkeypatch.setattr(sa, "POLL_S", 0)
    later = datetime.now(UTC) + timedelta(minutes=1)
    failed = {"last_synced_at": later.isoformat(), "status": "failed", "requested_at": "x"}
    ok = {"last_synced_at": (later + timedelta(minutes=2)).isoformat(), "status": "ok"}
    loom = _Loom([failed, failed, ok | {"requested_at": "x"}, ok | {"requested_at": ""}])
    assert _run(loom).sync(full=True)["requested_at"] == "" and loom.asked == [
        {"name": sa.SOURCE, "full": True}
    ]
    monkeypatch.setattr(sa, "wait_for", partial(sa.wait_for, timeout_s=0))
    with pytest.raises(sa.Failed, match="ended ok after the request: not seen") as e:
        _run(_Loom([failed])).sync()
    assert e.value.seen == {"turns_not_ok": {failed["last_synced_at"]: "failed"}}


def test_a_wait_names_what_it_waited_for_once_its_time_is_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sa, "POLL_S", 0)
    with pytest.raises(sa.Failed, match="slack_changes_reflected_at: not seen within 0 s"):
        _run(_Loom([{"slack_changes_reflected_at": "2026-03-02T09:00:00+00:00"}])).reflected(
            "slack_changes_reflected_at", ASKED, timeout_s=0
        )
    passed = _run(_Loom([{"slack_changes_reflected_at": "2026-03-02T10:00:00+00:00"}]))
    assert passed.reflected("slack_changes_reflected_at", ASKED) == "2026-03-02T10:00:00+00:00"


def test_the_server_gets_the_caller_s_stores_and_no_other_loom_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in list(os.environ):
        if name.startswith("LOOM_"):
            monkeypatch.delenv(name)
    caller = {
        "LOOM_CH_HOST": "127.0.0.1",
        "LOOM_PG_DSN": "postgresql://loom@127.0.0.1/loom",
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED": "false",
        "LOOM_SEALING_SECRET": "the caller's",
        "SLACK_ACCEPT_CHANNEL": "C0123ABCD",
    }
    for name, value in caller.items():
        monkeypatch.setenv(name, value)
    server = sa.Server(tmp_path, sa.server_settings())
    env = server.environment(LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN="3")
    loom = {k: v for k, v in env.items() if k.startswith("LOOM_")}
    stores = ("LOOM_CH_HOST", "LOOM_PG_DSN", "LOOM_STORAGE_AUTHORITY")
    assert {k: loom.pop(k) for k in stores} == {k: caller[k] for k in stores}
    sealing = loom.pop("LOOM_SEALING_SECRET")
    assert sealing != caller["LOOM_SEALING_SECRET"] and len(sealing) == 64
    assert loom == sa.SETTINGS | {"LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN": "3"}
    # A sync pass that finds no source, as before the add, waits this long for its next.
    assert loom["LOOM_KNOWLEDGE_SOURCE_SYNC_IDLE_INTERVAL_SECONDS"] == "60"
    assert not [k for k in env if k.startswith("SLACK_ACCEPT_")]
    assert server.url == f"http://127.0.0.1:{server.port}"


def test_the_clean_up_removes_the_source_then_deletes_what_the_run_posted_newest_first() -> None:
    deleted: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        ts = dict(httpx.QueryParams(request.content.decode()))["ts"]
        deleted.append(ts)
        assert request.headers["authorization"] == "Bearer xoxp-writer"
        if ts == "2.0":  # an item deleted it
            return httpx.Response(200, json={"ok": False, "error": "message_not_found"})
        if ts == "3.0":
            return httpx.Response(200, json={"ok": False, "error": "cant_delete_message"})
        if ts == "5.0":
            raise httpx.ConnectError("unreachable", request=request)
        if ts == "6.0":  # an answer that is not JSON
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(200, json={"ok": True})

    loom = _Loom([{}])
    removed: list[dict[str, Any]] = []
    loom.call = lambda op, **body: removed.append({"op": op, **body}) or {}  # type: ignore[method-assign,func-returns-value]
    run = _run(loom)
    run.writer = sa.SlackApi(httpx.Client(transport=httpx.MockTransport(answer)), "xoxp-writer")
    run.added, run.posted = True, ["1.0", "2.0", "3.0", "4.0", "5.0", "6.0"]
    out = sa.clean_up(run)
    assert removed == [{"op": "knowledge.source.remove", "name": "accept", "confirm": "accept"}]
    assert deleted == ["6.0", "5.0", "4.0", "3.0", "2.0", "1.0"]
    assert out == {
        "source_removed": True,
        "channel_archived": None,
        "deleted": 2,
        "not_deleted": ["6.0", "5.0", "3.0"],
    }


def test_a_clean_up_whose_source_removal_finds_no_server_still_deletes_the_posts() -> None:
    def unreachable(op: str, **body: Any) -> dict[str, Any]:
        raise ValueError("Internal Server Error")  # a 500 that is not JSON

    loom = _Loom([{}])
    loom.call = unreachable  # type: ignore[method-assign]
    run = _run(loom)
    answer = httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))
    run.writer = sa.SlackApi(httpx.Client(transport=answer), "xoxp-writer")
    run.added, run.posted = True, ["1.0"]
    assert sa.clean_up(run) == {
        "source_removed": False,
        "channel_archived": None,
        "deleted": 1,
        "not_deleted": [],
    }


def test_a_pass_without_its_work_directory_says_so_before_it_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    for name in sa.REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit):
        sa.main(["--out", str(tmp_path / "out.json")])
    assert "--work is required" in capsys.readouterr().err


def test_a_rate_limit_s_wait_is_read_from_its_header_or_defaulted() -> None:
    assert [sa._seconds(h, 60) for h in ("17", " 5 ", None, "", "soon", "-1")] == [
        17,
        5,
        60,
        60,
        60,
        60,
    ]


def _answers(*responses: httpx.Response) -> tuple[httpx.Client, list[dict[str, Any]]]:
    """A client whose requests are answered with `responses` in turn, and the bodies sent."""
    sent: list[dict[str, Any]] = []
    left = list(responses)

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return left.pop(0)

    return httpx.Client(transport=httpx.MockTransport(answer)), sent


def _refused(status: int, retryable: bool) -> httpx.Response:
    detail = {"code": "STORE_BUSY", "retryable": retryable, "retry_after_s": 2}
    return httpx.Response(status, json={"detail": detail})


@pytest.mark.parametrize(
    ("responses", "sends", "refused"),
    [
        ([_refused(503, True), httpx.Response(200, json={"ok": 1})], 2, None),
        ([_refused(500, False)], 1, 500),
        ([_refused(409, True)], 1, 409),
        ([_refused(503, True)] * sa.SENDS, sa.SENDS, 503),
    ],
    ids=["retryable", "not_retryable", "client_error", "out_of_sends"],
)
def test_a_call_the_server_calls_retryable_is_sent_again_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[httpx.Response],
    sends: int,
    refused: int | None,
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    http, sent = _answers(*responses)
    loom = sa.Loom(http, "http://127.0.0.1:1", "run-t")
    if refused is None:
        assert loom.call("knowledge.get", source_uri="u") == {"ok": 1}
    else:
        with pytest.raises(sa.LoomRefused) as e:
            loom.call("knowledge.get", source_uri="u")
        assert e.value.status == refused
    assert sent == [{"org": sa.ORG, "namespace": "run-t", "source_uri": "u"}] * sends
    assert waits == [2.0] * (sends - 1)


# ---- a fake workspace and a fake Loom ------------------------------------------------------

WRITER = "U0WRITER"
EMAIL = "member@example.com"
TEAM = "T0123ABCD"
WORKSPACE = "https://accept.slack.com/"
WIDE = "xoxb-wide"
NOTICE = "Loom reads the threads of this channel."
REFLECTED = (
    "slack_reply_edits_reflected_at",
    "slack_old_reply_edits_reflected_at",
    "slack_changes_reflected_at",
)


class _Slack:
    """The test workspace behind Slack's Web API: each channel's name and the messages the
    member posts, edits, deletes and reacts to, and conversations.history limited (429,
    Retry-After `retry_after`) after `limit_after` sends."""

    def __init__(self) -> None:
        self.names = {ENV["SLACK_ACCEPT_CHANNEL"]: "accept"}
        self.archived: set[str] = set()
        self.messages: dict[str, list[dict[str, Any]]] = {cid: [] for cid in self.names}
        self.sent = 0
        self.limit_after, self.history_sent, self.limited = 3, 0, False
        self.retry_after = 30

    def api(self, token: str) -> sa.SlackApi:
        return sa.SlackApi(httpx.Client(transport=httpx.MockTransport(self._answer)), token)

    def texts(self, channel: str) -> list[str]:
        return [m["text"] for m in self.messages[channel]]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.sent += 1
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "conversations.history":
            return self._history()
        handlers: dict[str, Callable[[dict[str, str]], dict[str, Any]]] = {
            "chat.postMessage": self._post,
            "chat.update": self._update,
            "chat.delete": self._delete,
            "reactions.add": partial(self._react, on=True),
            "reactions.remove": partial(self._react, on=False),
            "conversations.create": self._create,
            "conversations.invite": lambda _: {},
            "conversations.rename": self._rename,
            "conversations.archive": self._archive,
            "users.info": lambda _: {"user": {"profile": {"email": EMAIL}}},
        }
        body = handlers[method](dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"ok": "error" not in body, **body})

    def _post(self, form: dict[str, str]) -> dict[str, Any]:
        ts = f"{int(time.time())}.{self.sent:06d}"  # unique, in the order posted, today
        message: dict[str, Any] = {"ts": ts, "text": form["text"], "reactions": set()}
        if form.get("thread_ts"):
            message["thread_ts"] = form["thread_ts"]
        self.messages[form["channel"]].append(message)
        return {"ts": ts}

    def _message(self, form: dict[str, str]) -> dict[str, Any]:
        ts = form.get("ts") or form["timestamp"]
        return next(m for m in self.messages[form["channel"]] if m["ts"] == ts)

    def _update(self, form: dict[str, str]) -> dict[str, Any]:
        self._message(form)["text"] = form["text"]
        return {}

    def _delete(self, form: dict[str, str]) -> dict[str, Any]:
        """A first message with replies stays, as Slack's tombstone; any other goes."""
        channel, message = self.messages[form["channel"]], self._message(form)
        if any(m.get("thread_ts") == message["ts"] for m in channel):
            message["text"] = "This message was deleted."
        else:
            channel.remove(message)
        return {}

    def _react(self, form: dict[str, str], *, on: bool) -> dict[str, Any]:
        reactions = self._message(form)["reactions"]
        if on:
            reactions.add(form["name"])
        else:
            reactions.discard(form["name"])
        return {}

    def _create(self, form: dict[str, str]) -> dict[str, Any]:
        cid = f"C0NEW{len(self.names):04d}"
        self.names[cid], self.messages[cid] = form["name"], []
        return {"channel": {"id": cid}}

    def _rename(self, form: dict[str, str]) -> dict[str, Any]:
        self.names[form["channel"]] = form["name"]
        return {}

    def _archive(self, form: dict[str, str]) -> dict[str, Any]:
        if form["channel"] in self.archived:
            return {"error": "already_archived"}
        self.archived.add(form["channel"])
        return {}

    def _history(self) -> httpx.Response:
        self.history_sent += 1
        if self.history_sent <= self.limit_after:
            return httpx.Response(200, json={"ok": True, "messages": []})
        self.limited = True
        return httpx.Response(429, headers={"Retry-After": str(self.retry_after)})


def _notified(op: str, body: dict[str, Any]) -> None:
    """Loom's refusal of a call that adds a channel without `members_notified`."""
    if body.get("members_notified") is not True:
        detail = {"code": "BAD_CONFIG", "reason": "members_not_notified", "notice": NOTICE}
        raise sa.LoomRefused(op, 400, detail)


def _day(ts: str) -> date:
    at = slack_domain.parse_ts(ts)
    assert at is not None
    return at.date()


@dataclass
class _Sync:
    """Loom over `_Slack`, as the items read it. Each read of the source's state or of a
    document follows a sync turn, which copies each channel the source holds as the guide
    says (a thread a document and each day's other messages one; a thread whose first
    message carries the opt-out reaction removed; an archived channel's copies kept and
    nothing read), moves every reflected field and serves a waiting request. Under Slack's
    limit the turn ends rate_limited, paused for the Retry-After, its request kept.
    `fault` is what this Loom gets wrong: `stale` writes each copy once, `no_gate` ignores
    the reaction, `no_email` names no participant's email, `old_name` keeps a channel's
    first name, `no_pause` reads on under the limit, `long_pause` pauses for an hour, and
    `any_scope` takes a token whatever its scopes."""

    slack: _Slack
    fault: str = ""
    names: dict[str, str] = field(default_factory=dict)  # each channel held: its name
    docs: dict[str, dict[str, Any]] = field(default_factory=dict)
    state: dict[str, str] = field(default_factory=dict)
    optout: str = ""

    def call(self, op: str, **body: Any) -> dict[str, Any]:
        if op == "knowledge.source.add":
            return self._add(body)
        if op == "knowledge.source.update":
            return self._update(body)
        if op == "knowledge.source.sync_now":
            self.state["requested_at"] = datetime.now(UTC).isoformat()
            return {}
        if op == "knowledge.source.remove":
            return {}
        self._turn()
        if op == "knowledge.source.inspect":
            return {"sync": dict(self.state), "channels": [self._entry(c) for c in self.names]}
        assert op == "knowledge.get", op
        return self.docs.get(body["source_uri"], {"found": False})

    def _add(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["credential"] == WIDE and self.fault != "any_scope":
            detail = {
                "code": "CREDENTIAL_REFUSED",
                "reason": "scope_refused",
                "scope": "chat:write",
            }
            raise sa.LoomRefused("knowledge.source.add", 400, detail)
        cid = body["links"][0].rsplit("/", 1)[-1]
        if body.get("dry_run"):
            return {"channels": [{"id": cid, "status": "ok"}], "notice": NOTICE}
        self._hold("knowledge.source.add", body, cid)
        return {}

    def _update(self, body: dict[str, Any]) -> dict[str, Any]:
        if "optout_reaction" in body:
            self.optout = body["optout_reaction"]
        for link in body.get("add_links") or []:
            self._hold("knowledge.source.update", body, link.rsplit("/", 1)[-1])
        return {}

    def _hold(self, op: str, body: dict[str, Any], cid: str) -> None:
        """The channel `cid` held, once `op` says the members were notified, which holds
        only when the notice is posted there."""
        _notified(op, body)
        assert NOTICE in self.slack.texts(cid), f"{op}: members_notified, the notice unposted"
        self.names[cid] = self.slack.names[cid]

    def _turn(self) -> None:
        now = datetime.now(UTC)
        self.state["last_synced_at"] = now.isoformat()
        if self.slack.limited and self.fault != "no_pause":
            self.slack.limited = False
            pause = timedelta(
                seconds=3600 if self.fault == "long_pause" else self.slack.retry_after
            )
            self.state |= {"status": "rate_limited", "paused_until": (now + pause).isoformat()}
            return
        for cid in self.names:
            if cid not in self.slack.archived:
                self._read(cid)
        reflected = dict.fromkeys(REFLECTED, now.isoformat())
        self.state |= {"status": "ok", "paused_until": "", "requested_at": "", **reflected}

    def _read(self, cid: str) -> None:
        if self.fault != "old_name":
            self.names[cid] = self.slack.names[cid]
        messages = self.slack.messages[cid]
        days: dict[date, list[dict[str, Any]]] = {}
        for first in [m for m in messages if "thread_ts" not in m]:
            replies = [m for m in messages if m.get("thread_ts") == first["ts"]]
            uri = slack_domain.thread_address(TEAM, cid, first["ts"])
            if not replies:
                days.setdefault(_day(first["ts"]), []).append(first)
            elif self.optout in first["reactions"] and self.fault != "no_gate":
                self.docs.pop(uri, None)
            else:
                self._write(uri, cid, [first, *replies])
        for day, said in days.items():
            self._write(slack_domain.day_address(TEAM, cid, day), cid, said)

    def _write(self, uri: str, cid: str, messages: list[dict[str, Any]]) -> None:
        if self.fault == "stale" and uri in self.docs:
            return
        email = None if self.fault == "no_email" else EMAIL
        self.docs[uri] = {
            "found": True,
            "source_uri": uri,
            "title": f"#{self.names[cid]}, a thread",
            "content": "\n".join(m["text"] for m in messages),
            "discussion": {"participants": [{"name": "Member", "email": email}]},
        }

    def _entry(self, cid: str) -> dict[str, str]:
        status = "archived" if cid in self.slack.archived else "ok"
        return {"id": cid, "name": self.names[cid], "status": status}


def _loom(fake: Callable[..., dict[str, Any]]) -> sa.Loom:
    """`fake(op, **body)` behind the server's HTTP surface, for the pass's own client: a
    LoomRefused it raises is answered with its status and detail."""

    def answer(request: httpx.Request) -> httpx.Response:
        op, body = request.url.path.removeprefix("/v1/"), json.loads(request.content)
        try:
            return httpx.Response(200, json=fake(op, **body))
        except sa.LoomRefused as e:
            return httpx.Response(e.status, json={"detail": e.detail})

    return sa.Loom(httpx.Client(transport=httpx.MockTransport(answer)), "http://loom", "run-t")


def _workspace(fault: str = "") -> tuple[sa.Run, _Slack, _Sync]:
    """A run whose source holds the test channel, with its marker thread posted, on a fake
    workspace and a Loom that gets `fault` wrong."""
    slack = _Slack()
    sync = _Sync(slack, fault)
    run = sa.Run(
        cfg=sa.config(ENV | {"SLACK_ACCEPT_WIDE_TOKEN": WIDE}),
        bot=slack.api("xoxb-bot"),
        writer=slack.api("xoxp-writer"),
        loom=_loom(sync.call),
        server=None,  # type: ignore[arg-type]
        tag="t",
        team=TEAM,
        workspace_url=WORKSPACE,
        bot_user="U0BOT",
        bot_scopes=slack_client.ALLOWED_SCOPES,
        writer_user=WRITER,
        added=True,
    )
    sync.names[run.cfg.channel] = slack.names[run.cfg.channel]
    ts, (reply,) = run.thread(sa.MARKER, f"{sa.MARKER}: the reply", keep=True)
    run.old_thread = (ts, reply)
    return run, slack, sync


def _quick(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Waits that end at once: no poll interval, no sleep (each one asked for noted), and
    a second at most for each wait_for, so a Loom that never shows what an item waits for
    fails it at once."""
    slept: list[float] = []
    monkeypatch.setattr(sa, "POLL_S", 0)
    monkeypatch.setattr(time, "sleep", slept.append)
    wait = sa.wait_for

    def wait_for(what: str, probe: Any, timeout_s: float = 0, between: Any = None) -> Any:
        return wait(what, probe, min(timeout_s, 1), between)

    monkeypatch.setattr(sa, "wait_for", wait_for)
    return slept


# ---- the first walk and the restart --------------------------------------------------------


@dataclass
class _Store:
    """The server's sync state and documents, as the pass reads them."""

    state: dict[str, str]
    docs: dict[str, dict[str, Any]] = field(default_factory=dict)
    added: int = 0

    def call(self, op: str, **body: Any) -> dict[str, Any]:
        if op == "knowledge.source.add":
            _notified(op, body)
            self.added += 1
            return {}
        if op == "knowledge.source.inspect":
            return {"sync": self.state}
        doc = self.docs.get(body["source_uri"])
        return {"found": True, "source_uri": body["source_uri"], **doc} if doc else {}


def _doc(ingested_at: str, revision: int = 1) -> dict[str, Any]:
    return {"ingested_at": ingested_at, "revision": revision}


def test_the_restart_waits_for_a_recorded_turn_that_left_the_walk_open() -> None:
    """Fails when the server is restarted before a recorded turn holds the walk open with
    some seeded threads written: a restart that cuts the first turn before its record makes
    the next process begin the walk, rightly, after the restart."""
    uris = ["a", "b", "c"]
    store = _Store({}, {"a": _doc("2026-03-02T10:00:20.400000")})  # a store time, no offset
    assert sa._walk_cut(_run(store), uris) is None  # no turn recorded yet
    store.state = {"last_synced_at": "2026-03-02T10:00:20+00:00"}
    assert list(sa._walk_cut(_run(store), uris) or {}) == ["a"]
    store.docs["b"] = _doc("2026-03-02T10:01:30+00:00")
    assert sa._walk_cut(_run(store), uris) is None  # a turn not recorded yet wrote it
    store.docs["c"] = _doc("2026-03-02T10:01:31+00:00")
    with pytest.raises(sa.Skipped, match="before a poll found it open"):
        sa._walk_cut(_run(store), uris)
    del store.docs["c"]
    store.state |= {"slack_changes_reflected_at": "2026-03-02T10:00:00+00:00"}
    with pytest.raises(sa.Skipped, match="before a poll found it open"):
        sa._walk_cut(_run(store), uris)


STOPPED = datetime(2026, 3, 2, 10, 5, tzinfo=UTC)
SEEDED = ["1700000001.000100", "1700000002.000100", "1700000003.000100", "1700000004.000100"]
BEFORE = _doc("2026-03-02T10:00:40+00:00")
AFTER = _doc("2026-03-02T10:06:00+00:00")


@dataclass
class _Server:
    """A server whose restart hands the store what the next process wrote."""

    store: _Store
    after: tuple[dict[str, str], dict[str, dict[str, Any]]]
    restarts: int = 0

    def restart(self) -> datetime:
        self.restarts += 1
        self.store.state, self.store.docs = self.after
        return STOPPED


def _first_walk(walked: str, after: list[dict[str, Any]]) -> tuple[sa.Run, _Store, _Server]:
    """A run over SEEDED whose first recorded turn wrote two of them and left the walk
    open; after its restart each seeded thread holds its document of `after`, and the walk
    ended dated `walked`."""
    store = _Store({"last_synced_at": "2026-03-02T10:01:00+00:00"})
    run = _run(_loom(store.call))
    run.writer = _Slack().api("xoxp-writer")
    run.team, run.seeded = TEAM, list(SEEDED)
    uris = run.seeded_uris()
    store.docs = dict.fromkeys(uris[:2], BEFORE)
    ended = {"last_synced_at": "2026-03-02T10:07:00+00:00", "slack_changes_reflected_at": walked}
    server = _Server(store, (ended, dict(zip(uris, after, strict=True))))
    run.server = server  # type: ignore[assignment]
    return run, store, server


@pytest.mark.parametrize(
    ("walked", "after", "status", "said"),
    [
        ("2026-03-02T10:00:30+00:00", [BEFORE, BEFORE, AFTER, AFTER], "pass", ""),
        ("2026-03-02T10:06:00+00:00", [BEFORE, BEFORE, AFTER, AFTER], "fail", "began again"),
        (
            "2026-03-02T10:00:30+00:00",
            [_doc(AFTER["ingested_at"], 2), BEFORE, AFTER, AFTER],
            "fail",
            "more than once",
        ),
        ("2026-03-02T10:00:30+00:00", [BEFORE] * 4, "skipped", "before it stopped"),
    ],
    ids=["resumed", "walked_again", "written_twice", "ended_before_the_stop"],
)
def test_the_first_walk_goes_on_after_the_restart_writing_each_seeded_thread_once(
    monkeypatch: pytest.MonkeyPatch,
    walked: str,
    after: list[dict[str, Any]],
    status: str,
    said: str,
) -> None:
    """Fails when the item passes a walk that began again after the restart, a seeded
    thread written twice, or a walk the stopping server finished, which no restart cut."""
    monkeypatch.setattr(sa, "POLL_S", 0)
    run, store, server = _first_walk(walked, after)
    result = sa.Item("backfill_restart", "", (), sa.check_backfill_restart).run(run)
    assert (result.status, store.added, server.restarts) == (status, 1, 1)
    assert said in (result.detail.get("error") or result.detail.get("reason") or "")
    if status == "pass":
        assert result.detail["written_before_restart"] == 2
        assert result.detail["written_after_restart"] == 2


def test_young_seeded_threads_skip_the_item_after_an_uncapped_restart_and_the_add() -> None:
    store, slack = _Store({}), _Slack()
    run = _run(_loom(store.call))
    run.writer = slack.api("xoxp-writer")
    run.seed_note = "the seeded threads are past the days leg 1 lists from 2026-03-05T00:00"
    server = _Server(store, ({}, {}))
    run.server = server  # type: ignore[assignment]
    result = sa.Item("backfill_restart", "", (), sa.check_backfill_restart).run(run)
    assert (result.status, result.detail["reason"]) == ("skipped", run.seed_note)
    assert (store.added, server.restarts, run.added) == (1, 1, True)
    # The add came once the member posted Loom's notice, which the run deletes at its end.
    assert slack.texts(run.cfg.channel) == [NOTICE] and len(run.posted) == 1


def test_a_thread_is_read_by_the_walk_alone_from_the_third_utc_day_after_its_own() -> None:
    started = datetime(2026, 3, 2, 23, 59, tzinfo=UTC)
    assert sa.walk_only_from(started) == datetime(2026, 3, 5, tzinfo=UTC)
    assert sa.walk_only_before(datetime(2026, 3, 5, 0, 0, 1, tzinfo=UTC)) > started
    assert sa.walk_only_before(datetime(2026, 3, 4, 23, 59, tzinfo=UTC)) <= started


POSTED = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def _channel(
    history: list[datetime], posts: list[dict[str, str]], text: str = f"{sa.SEED} 0"
) -> sa.SlackApi:
    """Slack answering conversations.history with the threads starting with `text` started
    at each of `history` within the bounds sent, conversations.replies with a reply by
    WRITER, and chat.postMessage by noting the post, at POSTED."""
    key = slack_domain.ts_key

    def answer(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        if request.url.path.endswith("chat.postMessage"):
            posts.append(form)
            ts = slack_domain.ts_of(POSTED + timedelta(seconds=len(posts)))
            return httpx.Response(200, json={"ok": True, "ts": ts})
        if request.url.path.endswith("conversations.replies"):
            thread = [{"ts": form["ts"]}, {"ts": f"{form['ts']}1", "user": WRITER}]
            return httpx.Response(200, json={"ok": True, "messages": thread})
        lo, hi = key(form.get("oldest", "")), key(form.get("latest", "9999999999.000000"))
        shown = sorted((slack_domain.ts_of(at) for at in history), key=key, reverse=True)
        messages = [{"ts": ts, "text": text} for ts in shown if lo <= key(ts) < hi]
        return httpx.Response(200, json={"ok": True, "messages": messages})

    return sa.SlackApi(httpx.Client(transport=httpx.MockTransport(answer)), "xoxb-bot")


@pytest.mark.parametrize("age_days", [0, 1, 5], ids=["none", "younger", "older"])
def test_the_seeded_threads_are_kept_and_used_once_the_walk_alone_reads_them(
    age_days: int,
) -> None:
    """Fails when a run posts seeded threads while the channel holds some, posts them for
    deletion at its end, or uses them before they are past the days leg 1 lists."""
    now = datetime.now(UTC)
    history = [now - timedelta(days=age_days, seconds=s) for s in range(6)] if age_days else []
    posts: list[dict[str, str]] = []
    run = _run(_Store({}))
    run.bot = run.writer = _channel(history, posts)
    run.seeded, run.seed_note = seeded, note = run._seeded_threads()
    assert run.posted == []
    if age_days == 5:
        assert (len(seeded), note, posts) == (6, "", [])
        assert run.backfill_days() == 6
        return
    first = POSTED + timedelta(seconds=1) if not history else history[0]
    assert note.endswith(sa.walk_only_from(first).isoformat(timespec="minutes"))
    if history:
        assert (len(seeded), posts) == (6, [])
    else:
        starters = [p for p in posts if not p.get("thread_ts")]
        assert len(starters) == len(seeded) == sa.SEEDED_THREADS
        assert len(posts) == 2 * sa.SEEDED_THREADS


def _starters(posts: list[dict[str, str]]) -> int:
    return len([p for p in posts if not p.get("thread_ts")])


@pytest.mark.parametrize(
    ("ages", "used", "renewed"),
    [([40], 40, True), ([40, 1], 40, False), ([40, 5], 5, False), ([20], 20, False)],
    ids=["stale", "new_set_waiting", "new_set_in_use", "fresh"],
)
def test_seeded_threads_older_than_the_renewal_age_get_a_new_set_the_next_runs_use(
    ages: list[int], used: int, renewed: bool
) -> None:
    """Fails when the source's window grows with the age of the first run's seeded threads:
    a run whose set is older than RENEW_AGE posts a new one beside it, once, and the runs
    after it use the new set once the walk alone reads it."""
    now = datetime.now(UTC)
    history = [now - timedelta(days=d, seconds=s) for d in ages for s in range(6)]
    posts: list[dict[str, str]] = []
    run = _run(_Store({}))
    run.bot = run.writer = _channel(history, posts)
    run.seeded, note = run._seeded_threads()
    assert (len(run.seeded), note, run.posted) == (sa.SEEDED_THREADS, "", [])
    assert run.backfill_days() == used + 1
    assert _starters(posts) == (sa.SEEDED_THREADS if renewed else 0)


@pytest.mark.parametrize(
    ("ages", "used", "posted"),
    [([], None, 1), ([3], None, 0), ([20], 20, 0), ([40], 40, 1), ([40, 3], 40, 0)],
    ids=["none", "younger", "in_use", "stale", "new_one_waiting"],
)
def test_the_marker_thread_is_kept_used_once_old_enough_and_renewed_once_stale(
    ages: list[int], used: int | None, posted: int
) -> None:
    """Fails when a run edits a marker reply younger than OLD_AGE, posts a marker thread
    beside a younger one, posts one for deletion at its end, or keeps using one older than
    RENEW_AGE without posting the one the next runs use."""
    now = datetime.now(UTC)
    history = [now - timedelta(days=d) for d in ages]
    posts: list[dict[str, str]] = []
    run = _run(_Store({}))
    run.bot = run.writer = _channel(history, posts, text=sa.MARKER)
    run.writer_user = WRITER
    run.old_thread, note = run._older_thread()
    assert (_starters(posts), run.posted) == (posted, [])
    if used is None:
        assert run.old_thread is None and note.startswith("the older thread is usable from")
        return
    assert note == "" and run.old_thread is not None
    assert run.backfill_days() == used + 1


# ---- each item against a fake workspace and a fake Loom -----------------------------------


@pytest.mark.parametrize(
    ("item_id", "fault", "status", "said"),
    [
        ("scopes", "", "pass", ""),
        ("scopes", "any_scope", "fail", "answered where a refusal was expected"),
        ("participant_email", "", "pass", ""),
        ("participant_email", "no_email", "fail", "by their email"),
        ("edits_deletions", "", "pass", ""),
        ("edits_deletions", "stale", "fail", "did not reach Loom at the next sync"),
        ("old_reply_edits", "", "pass", ""),
        ("old_reply_edits", "stale", "fail", "passed the edit before the copy held it"),
        ("optout_reaction", "", "pass", ""),
        ("optout_reaction", "no_gate", "fail", "carried the reaction was written"),
        ("channel_renamed_archived", "", "pass", ""),
        ("channel_renamed_archived", "old_name", "fail", "rename did not reach the source"),
        ("retry_after", "", "pass", ""),
        ("retry_after", "no_pause", "fail", "did not end rate_limited"),
        ("retry_after", "long_pause", "fail", "not the Retry-After's"),
    ],
)
def test_an_item_passes_a_loom_that_does_what_the_guide_says_and_fails_one_that_does_not(
    monkeypatch: pytest.MonkeyPatch, item_id: str, fault: str, status: str, said: str
) -> None:
    """Fails when an item passes a Loom that gets wrong the behaviour it exists to check,
    or fails one that gets it right, with the calls it makes and the fields it reads."""
    _quick(monkeypatch)
    run, _, _ = _workspace(fault)
    result = next(i for i in sa.ITEMS if i.id == item_id).run(run)
    assert result.status == status, result.detail
    assert said in str(result.detail.get("error", "")), result.detail


def test_the_source_is_added_once_the_member_posted_loom_s_notice_in_the_channel() -> None:
    """Fails when the pass tells Loom the members were notified (`members_notified`)
    without posting the notice Loom answers in the channel it adds (the fake Loom refuses
    that, as `channel_renamed_archived` shows for the channel the run creates), or leaves
    the notice in the test channel after the run."""
    run, slack, sync = _workspace()
    sync.names, run.added = {}, False
    sa._add_source(run)
    assert run.added and sync.names == {run.cfg.channel: "accept"}
    assert slack.texts(run.cfg.channel)[-1] == NOTICE
    assert run.posted == [slack.messages[run.cfg.channel][-1]["ts"]]


@pytest.mark.parametrize(("fault", "status"), [("", "pass"), ("old_name", "fail")])
def test_the_clean_up_archives_the_channel_the_run_created_whether_or_not_its_item_did(
    monkeypatch: pytest.MonkeyPatch, fault: str, status: str
) -> None:
    """Fails when an item that stopped before `conversations.archive` leaves the run's
    channel open, with the app in it and its threads posted."""
    _quick(monkeypatch)
    run, slack, _ = _workspace(fault)
    assert sa.Item("x", "", (), sa.check_channel_changes).run(run).status == status
    assert sa.clean_up(run)["channel_archived"] is True and run.created in slack.archived


def test_the_retry_after_item_waits_out_the_pause_loom_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the item asks for the turn after the pause before the pause Loom names,
    the Retry-After's, has passed."""
    slept = _quick(monkeypatch)
    run, slack, _ = _workspace()
    result = sa.Item("retry_after", "", (), sa.check_retry_after).run(run)
    assert result.status == "pass" and result.detail["requests_to_429"] == slack.limit_after + 1
    assert result.detail["retry_after_s"] == slack.retry_after
    assert slack.retry_after - 1 < max(slept) <= slack.retry_after


def test_the_retry_after_item_is_skipped_when_slack_never_limits_its_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _quick(monkeypatch)
    run, slack, _ = _workspace()
    slack.limit_after = sa.BURST_MAX
    result = sa.Item("retry_after", "", (), sa.check_retry_after).run(run)
    assert result.status == "skipped" and slack.history_sent == sa.BURST_MAX


def test_the_pacing_item_fails_a_rate_above_the_method_s_tier() -> None:
    """Fails when Loom's client sending a method faster than Slack's documented tier
    passes because Slack tolerated the burst, or when the pass's tiers are not the ones
    Loom's client paces at."""
    loom_tiers = {m: round(slack_client._DOCUMENTED[m].rps * 60) for m in sa.PACED_TIERS}
    assert loom_tiers == sa.PACED_TIERS
    # 60 calls at 50 a minute: the first at once, then one every 1.2 s.
    assert sa.within_tier("conversations.info", 60, 59 * 1.2)["per_minute"] == 50.0
    with pytest.raises(sa.Failed, match="faster than its tier") as e:
        sa.within_tier("users.info", 120, 60.0)
    assert (e.value.seen["per_minute"], e.value.seen["tier"]) == (119.0, 100)


def _slack_answers(*responses: httpx.Response) -> sa.SlackApi:
    left = list(responses)
    return sa.SlackApi(httpx.Client(transport=httpx.MockTransport(lambda _: left.pop(0))), "t")


@pytest.mark.parametrize(
    ("responses", "refused", "waits"),
    [
        (
            [
                httpx.Response(429, headers={"Retry-After": "2"}),
                httpx.Response(200, json={"ok": True}),
            ],
            "",
            [2],
        ),
        ([httpx.Response(429)] * 3, "auth.test: ratelimited", [1, 1, 1]),
        (
            [httpx.Response(429, headers={"Retry-After": "900"})] * 3,
            "auth.test: ratelimited",
            [60] * 3,
        ),
        ([httpx.Response(502, text="<html>Bad Gateway</html>")], "auth.test: http_502", []),
        ([httpx.Response(200, text="<html>maintenance</html>")], "auth.test: http_200", []),
        (
            [httpx.Response(200, json={"ok": False, "error": "invalid_auth"})],
            "auth.test: invalid_auth",
            [],
        ),
    ],
    ids=["resent", "still_limited", "wait_capped", "bad_gateway", "not_json", "refused"],
)
def test_a_slack_call_waits_out_a_rate_limit_and_refuses_any_answer_but_ok(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[httpx.Response],
    refused: str,
    waits: list[int],
) -> None:
    """Fails when an answer that is not Slack's, such as a 502 page, escapes as an error
    the item records as a Loom failure instead of SlackRefused, which skips it."""
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    slack = _slack_answers(*responses)
    if refused:
        with pytest.raises(sa.SlackRefused, match=refused):
            slack.call("auth.test")
    else:
        assert slack.call("auth.test")[0] == {"ok": True}
    assert slept == waits
