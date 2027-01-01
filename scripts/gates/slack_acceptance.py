"""The acceptance pass of a `slack` source against a live test workspace: each behaviour
of docs/guides/slack-channels.md that a stub cannot show, run against this checkout's
server, with its result and the time it took written to a JSON file.

    python scripts/gates/slack_acceptance.py --work <new dir> --out <results.json>

The script starts this checkout's server (`uvicorn server.main:app`) on a free loopback
port, in the work directory, with sign-in off, the sync worker on, no language model and
the default fake embedder, on the ClickHouse `LOOM_CH_*` names: one used for nothing
else, as the sync worker reads every source it holds; an empty one is migrated as the
server starts. The server gets no other `LOOM_*` variable of the caller's but
`LOOM_PG_*` and `LOOM_STORAGE_AUTHORITY`, none of the pass's Slack tokens, and is
restarted once in the middle of the first backfill walk. Through the Slack Web API the
script posts, edits, deletes and reacts in a dedicated test channel as a test member,
creates one channel a run to rename and archive, and reads what Loom wrote over HTTP.
Before each call that adds a channel to the source, the member posts in it the notice
Loom answers, and the call then says so (`members_notified`). At the end it removes the
source, archives the channel it created if no item did, and deletes what it posted in the
test channel, but the threads it keeps for the next runs: the older thread whose reply
each run edits, and the seeded threads the first walk reads, each set renewed once it is
more than RENEW_AGE old.
Items that need a person (an install for a whole Enterprise org, a channel made private,
a participant confirming a mined decision) are recorded `manual`, with their steps; an
item whose own Slack request Slack refuses, or that waits for a kept thread to age, is
`skipped`. The environment:

    SLACK_ACCEPT_BOT_TOKEN     the Loom app's bot token (xoxb-): channels:history,
                               channels:read, users:read, users:read.email, reactions:read
    SLACK_ACCEPT_WRITER_TOKEN  a test member's user token (xoxp-): chat:write,
                               reactions:write, channels:write
    SLACK_ACCEPT_CHANNEL       the test channel's id (C...): public, the app and the member
                               in it, used for nothing else
    SLACK_ACCEPT_WIDE_TOKEN    optional: a bot token that also holds a scope Loom refuses,
                               such as chat:write
    SLACK_ACCEPT_BACKFILL_DAYS optional: the source's window, 3 by default

Each item is `pass`, `fail`, `skipped` (with the reason) or `manual` (with the steps); the
script exits 1 when any item failed. `covered_by` names the stub tests that pin the same
behaviour without a workspace.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from server.clients import slack as slack_client  # noqa: E402
from server.knowledge.domain import slack as slack_domain  # noqa: E402
from server.knowledge.domain import sources as source_domain  # noqa: E402

ORG = "slack-accept"
SOURCE = "accept"
REACTION = "no_entry_sign"
# The text each kept seeded thread starts with. Seeded threads are kept for the next runs
# and used once they are past the days leg 1 lists, so the first walk alone reads them.
SEED = "Loom acceptance: a thread the first backfill walk reads"
SEEDED_THREADS = 6
# Documents a turn writes before the restart, so the first walk spans turns.
CAPPED_DOCUMENTS = 3
DEFAULT_BACKFILL_DAYS = 3
# The text of the thread whose reply each run edits once it is older than OLD_AGE, so a
# run reaches the reply round of older threads (`slack_old_reply_edits_reflected_at`).
MARKER = "Loom acceptance: an older thread whose reply each run edits"
OLD_AGE = timedelta(days=8)
# A run whose kept marker or seeded threads are older than this posts a new set beside
# them, which later runs use once it is old enough: the source's window reaches the set in
# use, so it stays a few weeks long however long ago the first run was.
RENEW_AGE = timedelta(days=30)
# Slack's documented tier of each method the pacing item sends, in requests a minute
# (Tier 3: 50, Tier 4: 100). It sends a fifth more than that, a little over a minute of
# each at Loom's pace, and fails a rate more than PACE_MARGIN above the tier.
PACED_TIERS = {"conversations.info": 50, "users.info": 100}
PACE_MARGIN = 0.05
# The most requests the rate-limit item sends in one go to draw a 429 from Slack.
BURST_MAX = 300
START_WAIT_S = 600  # a server from source applies every migration to an empty database
STOP_WAIT_S = 30
# The most sends of one Loom call while the server answers 5xx and calls it retryable.
SENDS = 5
TURN_WAIT_S = 600
PACE_WAIT_S = 900
# A reply round re-reads about one recent thread a turn on a small channel, and the
# field moves when a round that started after the edit ends.
ROUND_WAIT_S = 3600
POLL_S = 5.0
# The server's settings for the pass: sign-in off, so the caller is the namespace's admin;
# the sync worker on, with a short interval and request gap, and a short idle interval too,
# since a pass that finds no source (before the add, and after a restart that comes before
# it) waits that long for its next; no language model and no adoption report.
SETTINGS = {
    "LOOM_AUTH_REQUIRED": "false",
    "LOOM_BACKGROUND_WORKERS": "on",
    "LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED": "true",
    "LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS": "60",
    "LOOM_KNOWLEDGE_SOURCE_SYNC_IDLE_INTERVAL_SECONDS": "60",
    "LOOM_KNOWLEDGE_SOURCE_SYNC_REQUEST_GAP_SECONDS": "15",
    "LOOM_LLM_PROVIDER": "none",
    "LOOM_ADOPTION_TELEMETRY_ENABLED": "false",
    "LOOM_SHUTDOWN_READY_DELAY_S": "0",
    "LOOM_INSTANCE_LABEL": "ci:slack-acceptance",
}
# The caller's variables the server gets: where its stores are.
STORE_PREFIXES = ("LOOM_CH_", "LOOM_PG_", "LOOM_STORAGE_AUTHORITY")
# The pass's own variables: its Slack tokens, which only the pacing process is given.
PASS_PREFIX = "SLACK_ACCEPT_"
REQUIRED_ENV = (
    "SLACK_ACCEPT_BOT_TOKEN",
    "SLACK_ACCEPT_WRITER_TOKEN",
    "SLACK_ACCEPT_CHANNEL",
    "LOOM_CH_HOST",
    "LOOM_CH_PORT",
)


# ---- configuration and results ------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    bot_token: str
    writer_token: str
    channel: str
    wide_token: str
    backfill_days: int


def config(env: dict[str, str]) -> Config:
    """The pass's settings from `env`; SystemExit naming every required variable unset."""
    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        raise SystemExit(f"set {', '.join(missing)}: see docs/guides/slack-channels.md")
    channel = env["SLACK_ACCEPT_CHANNEL"]
    if not source_domain.SLACK_CHANNEL_ID_RE.fullmatch(channel):
        raise SystemExit("SLACK_ACCEPT_CHANNEL is a public channel's id, such as C0123ABCD")
    days = env.get("SLACK_ACCEPT_BACKFILL_DAYS") or str(DEFAULT_BACKFILL_DAYS)
    if not days.isdigit() or not 1 <= int(days) <= 30:
        raise SystemExit("SLACK_ACCEPT_BACKFILL_DAYS is a number of days from 1 to 30")
    return Config(
        bot_token=env["SLACK_ACCEPT_BOT_TOKEN"],
        writer_token=env["SLACK_ACCEPT_WRITER_TOKEN"],
        channel=channel,
        wide_token=env.get("SLACK_ACCEPT_WIDE_TOKEN", ""),
        backfill_days=int(days),
    )


class Failed(Exception):
    """An item's check that did not hold, with what was seen."""

    def __init__(self, message: str, **seen: Any) -> None:
        super().__init__(message)
        self.seen = seen


class Skipped(Exception):
    """An item the pass could not run, and why."""


@dataclass
class Result:
    id: str
    title: str
    status: str  # pass, fail, skipped or manual
    started_at: str
    seconds: float
    detail: dict[str, Any] = field(default_factory=dict)
    steps: list[str] = field(default_factory=list)
    covered_by: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    covered_by: tuple[str, ...]
    check: Callable[[Run], dict[str, Any]] | None = None
    # A person's steps, for an item the pass cannot run.
    steps: tuple[str, ...] = ()

    def run(self, run: Run) -> Result:
        """The item's result: its check's detail, or why it failed or was skipped (as
        when Slack refused a request of the pass's own). An error's message is kept, never
        its arguments, which can hold a token."""
        started, clock = _now_iso(), time.monotonic()
        status, detail = "manual", {}
        if self.check is not None:
            try:
                status, detail = "pass", self.check(run)
            except Failed as e:
                status, detail = "fail", {"error": str(e), **e.seen}
            except (Skipped, SlackRefused) as e:  # Slack refused what the pass asked
                status, detail = "skipped", {"reason": str(e)}
            except Exception as e:  # noqa: BLE001 — one item's error must not stop the pass
                status, detail = "fail", {"error": f"{type(e).__name__}: {e}"}
        return Result(
            id=self.id,
            title=self.title,
            status=status,
            started_at=started,
            seconds=round(time.monotonic() - clock, 1),
            detail=detail,
            steps=list(self.steps),
            covered_by=list(self.covered_by),
        )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def walk_only_before(now: datetime) -> datetime:
    """The start of the oldest day leg 1 lists at `now`: today and the two UTC days before
    (`slack_domain.RELIST_S`). A thread started before it is read by the walk alone."""
    relist = timedelta(seconds=slack_domain.RELIST_S)
    return slack_domain.day_start(slack_domain.utc_day(now - relist))


def walk_only_from(started: datetime) -> datetime:
    """When a thread started at `started` is first read by the walk alone."""
    relist = timedelta(seconds=slack_domain.RELIST_S)
    return slack_domain.day_start(slack_domain.utc_day(started + relist) + timedelta(days=1))


def _at(value: str) -> datetime | None:
    """An ISO time; one with no offset, as a store time can be, is UTC."""
    try:
        at = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return at.replace(tzinfo=UTC) if at is not None and at.tzinfo is None else at


def _older_than(ts: str, age: timedelta) -> bool:
    """Whether the Slack message at `ts` was posted more than `age` ago."""
    at = slack_domain.parse_ts(ts)
    return at is not None and at < datetime.now(UTC) - age


def _seconds(header: str | None, default: int) -> int:
    """A Retry-After header's whole seconds; `default` when it holds none."""
    return int(header) if header and header.strip().isdigit() else default


def _until(check: Callable[[], bool]) -> Callable[[], bool | None]:
    """`check` as a probe of `wait_for`: True once it holds."""
    return lambda: True if check() else None


def wait_for[T](
    what: str,
    probe: Callable[[], T | None],
    timeout_s: float = TURN_WAIT_S,
    between: Callable[[], None] | None = None,
) -> T:
    """The first answer of `probe` that is not None, asked every POLL_S, with `between`
    run before each wait; Failed when none comes within `timeout_s`."""
    deadline = time.monotonic() + timeout_s
    while True:
        found = probe()
        if found is not None:
            return found
        if time.monotonic() >= deadline:
            raise Failed(f"{what}: not seen within {timeout_s:.0f} s")
        if between is not None:
            between()
        time.sleep(POLL_S)


# ---- Slack and Loom over HTTP ---------------------------------------------------------------


class SlackRefused(Exception):
    """A Slack answer with `ok: false`: the method and Slack's error word only."""

    def __init__(self, method: str, error: str, needed: str = "") -> None:
        super().__init__(f"{method}: {error}" + (f" (needs {needed})" if needed else ""))
        self.error = error


class SlackApi:
    """The test workspace's Web API as one token calls it, for what the pass itself reads
    and writes. A rate limit is waited out, up to a minute, three times."""

    def __init__(self, http: httpx.Client, token: str) -> None:
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}"}

    def send(self, method: str, **params: Any) -> httpx.Response:
        sent = {k: v for k, v in params.items() if v != ""}
        return self.http.post(f"{slack_client.SLACK_URL}/{method}", data=sent, headers=self.headers)

    def call(self, method: str, **params: Any) -> tuple[dict[str, Any], httpx.Headers]:
        """Slack's `ok` answer and its headers. SlackRefused for any other: `ok: false`, a
        rate limit still held at the third send, and an answer that is not a Slack answer
        (not 2xx, or not JSON, as a 502 page is), named by its HTTP status."""
        for _ in range(3):
            answer = self.send(method, **params)
            if answer.status_code == 429:
                time.sleep(min(_seconds(answer.headers.get("retry-after"), 1), 60))
                continue
            body = _json(answer) if answer.is_success else None
            if not isinstance(body, dict):
                raise SlackRefused(method, f"http_{answer.status_code}")
            if body.get("ok") is True:
                return body, answer.headers
            raise SlackRefused(method, str(body.get("error")), str(body.get("needed") or ""))
        raise SlackRefused(method, "ratelimited")


def _json(answer: httpx.Response) -> Any:
    """The answer's JSON body; None when it holds none."""
    try:
        return answer.json()
    except ValueError:
        return None


class LoomRefused(Exception):
    def __init__(self, op: str, status: int, detail: dict[str, Any]) -> None:
        said = " ".join(str(detail.get(k) or "") for k in ("code", "reason")).strip()
        super().__init__(f"{op}: {status} {said}".rstrip())
        self.status = status
        self.detail = detail

    def retry_after_s(self) -> float | None:
        """The wait before a 5xx the server calls retryable is sent again; None for any
        other refusal."""
        if self.status < 500 or self.detail.get("retryable") is not True:
            return None
        return float(self.detail.get("retry_after_s") or POLL_S)


class Loom:
    """The server's ops over HTTP, in the pass's org and namespace, on a client that
    reaches loopback directly whatever proxy the environment names."""

    def __init__(self, http: httpx.Client, url: str, namespace: str) -> None:
        self.http, self.url, self.namespace = http, url, namespace

    def call(self, op: str, **body: Any) -> dict[str, Any]:
        """The op's answer. A 5xx the server calls retryable is sent again after the wait
        it names, up to SENDS sends: a server that is starting can be too busy for one
        statement of its store, and it calls a handler's 5xx retryable only where the
        handler raised before any write."""
        sent = {"org": ORG, "namespace": self.namespace, **body}
        sends = 1
        while True:
            answer = self.http.post(f"{self.url}/v1/{op}", json=sent, timeout=120)
            out: dict[str, Any] = answer.json() if answer.content else {}
            if answer.status_code == 200:
                return out
            detail = out.get("detail")
            refused = LoomRefused(
                op, answer.status_code, detail if isinstance(detail, dict) else out
            )
            wait = refused.retry_after_s()
            if wait is None or sends >= SENDS:
                raise refused
            time.sleep(wait)
            sends += 1

    def refusal(self, op: str, **body: Any) -> dict[str, Any]:
        """The detail of a call the pass expects refused; Failed when it is answered."""
        try:
            self.call(op, **body)
        except LoomRefused as e:
            return e.detail
        raise Failed(f"{op} was answered where a refusal was expected")


# ---- the server -----------------------------------------------------------------------------


class Server:
    """This checkout's server on a free loopback port, in the work directory, started with
    the pass's settings and the caller's store variables, its log beside it."""

    def __init__(self, work: Path, settings: dict[str, str]) -> None:
        self.work, self.settings = work, settings
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen[bytes] | None = None
        self.starts = 0

    def environment(self, **extra: str) -> dict[str, str]:
        """The caller's environment without its `LOOM_*` variables but the stores' and
        without the pass's own, then the settings: a `.env` of the caller's is not read,
        as the server starts in the work directory."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", PASS_PREFIX))}
        stores = {k: v for k, v in os.environ.items() if k.startswith(STORE_PREFIXES)}
        return {**env, **stores, **self.settings, **extra}

    def start(self, **extra: str) -> None:
        self.starts += 1
        command = [sys.executable, "-m", "uvicorn", "server.main:app", "--app-dir", str(ROOT)]
        # One process, the started one: Health names it.
        command += ["--workers", "1", "--host", "127.0.0.1", "--port", str(self.port)]
        with (self.work / f"server-{self.starts}.log").open("wb") as log:
            self.process = subprocess.Popen(
                command,
                cwd=self.work,
                env=self.environment(**extra),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # the leader of a group, which the stop kills
            )
        wait_for("the server's health", self._serving, START_WAIT_S)

    def _serving(self) -> bool | None:
        """True once Health answers from the started process (`instance` is host:pid)."""
        assert self.process is not None
        if self.process.poll() is not None:
            raise Failed(f"the server exited with {self.process.returncode}: see {self.work}")
        with contextlib.suppress(httpx.HTTPError, ValueError):
            said = httpx.get(f"{self.url}/v1/health", timeout=5, trust_env=False).json()
            if str(said.get("instance", "")).rpartition(":")[2] == str(self.process.pid):
                return True
        return None

    def stop(self) -> None:
        """Asked to stop, then its group killed once the wait ends."""
        if self.process is None:
            return
        self.process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(STOP_WAIT_S)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(STOP_WAIT_S)
        self.process = None

    def restart(self) -> datetime:
        """Stopped, then started without the first start's extra settings: the time in
        between, after which every write is the new process's."""
        self.stop()
        between = datetime.now(UTC)
        self.start()
        return between

    @contextlib.contextmanager
    def running(self, **extra: str) -> Iterator[Server]:
        try:
            self.start(**extra)
            yield self
        finally:
            self.stop()


# ---- the run --------------------------------------------------------------------------------


@dataclass
class Run:
    """What the items share: the clients, the source and what the run posted."""

    cfg: Config
    bot: SlackApi
    writer: SlackApi
    loom: Loom
    server: Server
    tag: str
    team: str = ""
    workspace_url: str = ""
    bot_user: str = ""
    bot_scopes: frozenset[str] = frozenset()
    writer_user: str = ""
    # The older thread whose reply the run edits: its ts and its reply's.
    old_thread: tuple[str, str] | None = None
    old_note: str = ""
    added: bool = False
    # The ts of the kept seeded threads the source reads, and when they are usable for the
    # backfill item ('' when they are: past the days leg 1 lists).
    seeded: list[str] = field(default_factory=list)
    seed_note: str = ""
    # The ts of what the run posted in the test channel, in order: deleted at the end.
    posted: list[str] = field(default_factory=list)
    # The channel the run created: archived at the end unless an item archived it.
    created: str = ""

    def prepare(self) -> None:
        """Who the two tokens are, the older thread and the seeded threads, before the
        source is added."""
        body, headers = self.bot.call("auth.test")
        self.team, self.workspace_url = str(body["team_id"]), str(body["url"])
        self.bot_user = str(body["user_id"])
        raw = headers.get("x-oauth-scopes") or ""
        self.bot_scopes = frozenset(s.strip() for s in raw.split(",") if s.strip())
        self.writer_user = str(self.writer.call("auth.test")[0]["user_id"])
        self.old_thread, self.old_note = self._older_thread()
        self.seeded, self.seed_note = self._seeded_threads()

    def _older_thread(self) -> tuple[tuple[str, str] | None, str]:
        """The newest marker thread older than OLD_AGE with the member's reply, and a new
        one posted when it is older than RENEW_AGE and the channel holds no younger one;
        else posts one when the channel holds none and says when a run can use it."""
        cut = slack_domain.ts_of(datetime.now(UTC) - OLD_AGE)
        younger = self._kept(MARKER, oldest=cut)
        for ts in self._kept(MARKER, latest=cut):
            replies, _ = self.bot.call("conversations.replies", channel=self.cfg.channel, ts=ts)
            mine = [m for m in replies["messages"][1:] if m.get("user") == self.writer_user]
            if mine:
                if not younger and _older_than(ts, RENEW_AGE):
                    self._post_marker()
                return (ts, str(mine[0]["ts"])), ""
        younger = younger or [self._post_marker()]
        ready = (slack_domain.parse_ts(younger[-1]) or datetime.now(UTC)) + OLD_AGE
        return None, f"the older thread is usable from {ready.isoformat(timespec='minutes')}"

    def _seeded_threads(self) -> tuple[list[str], str]:
        """The newest SEEDED_THREADS kept seeded threads past the days leg 1 lists, when
        there are more of them than a capped turn writes, and a new set posted when they
        are older than RENEW_AGE and the channel holds no younger one; else the younger
        ones, SEEDED_THREADS posted when there are none, and when a run can use them."""
        cut = slack_domain.ts_of(walk_only_before(datetime.now(UTC)))
        older = self._kept(SEED, latest=cut)[:SEEDED_THREADS]
        younger = self._kept(SEED, oldest=cut)
        if len(older) > CAPPED_DOCUMENTS:
            if not younger and _older_than(older[-1], RENEW_AGE):
                self._post_seeds()
            return older, ""
        younger = younger or self._post_seeds()
        newest = slack_domain.parse_ts(max(younger, key=slack_domain.ts_key)) or datetime.now(UTC)
        ready = walk_only_from(newest).isoformat(timespec="minutes")
        return younger, f"the seeded threads are past the days leg 1 lists from {ready}"

    def _post_marker(self) -> str:
        return self.thread(MARKER, f"{MARKER}: the reply", keep=True)[0]

    def _post_seeds(self) -> list[str]:
        return [
            self.thread(f"{SEED} {i}", f"{SEED} {i}: the reply", keep=True)[0]
            for i in range(SEEDED_THREADS)
        ]

    def _kept(self, text: str, **bounds: str) -> list[str]:
        """The ts of each thread the channel's history holds within `bounds` whose first
        message starts with `text`, newest first, from its first ten pages."""
        found: list[str] = []
        cursor = ""
        for _ in range(10):
            page, _ = self.bot.call(
                "conversations.history",
                channel=self.cfg.channel,
                limit=200,
                cursor=cursor,
                **bounds,
            )
            found += [str(m["ts"]) for m in page["messages"] if str(m.get("text")).startswith(text)]
            cursor = str((page.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                break
        return found

    def backfill_days(self) -> int:
        """The window: the configured one, widened to reach the kept threads in use, which
        RENEW_AGE keeps a few weeks old."""
        kept = [*self.seeded, *(self.old_thread[:1] if self.old_thread else ())]
        oldest = min((at for ts in kept if (at := slack_domain.parse_ts(ts))), default=None)
        if oldest is None:
            return self.cfg.backfill_days
        return max(self.cfg.backfill_days, (datetime.now(UTC) - oldest).days + 1)

    def seeded_uris(self) -> list[str]:
        return [self.address(ts) for ts in self.seeded]

    # Slack, as the test member

    def post(self, text: str, *, thread_ts: str = "", channel: str = "", keep: bool = False) -> str:
        """A message the member posts: its ts. One in the test channel is deleted at the
        end of the run unless `keep`."""
        params = {"channel": channel or self.cfg.channel, "text": text, "thread_ts": thread_ts}
        ts = str(self.writer.call("chat.postMessage", **params)[0]["ts"])
        if not channel and not keep:
            self.posted.append(ts)
        return ts

    def thread(
        self, text: str, *replies: str, channel: str = "", keep: bool = False
    ) -> tuple[str, list[str]]:
        """A thread the member starts, with each of `replies`: its ts and theirs."""
        ts = self.post(text, channel=channel, keep=keep)
        return ts, [self.post(r, thread_ts=ts, channel=channel, keep=keep) for r in replies]

    def edit(self, ts: str, text: str) -> None:
        self.writer.call("chat.update", channel=self.cfg.channel, ts=ts, text=text)

    def delete(self, ts: str) -> None:
        self.writer.call("chat.delete", channel=self.cfg.channel, ts=ts)

    def text(self, words: str) -> str:
        """`words` marked with this run, so a check finds this run's text alone."""
        return f"{words} [{self.tag}]"

    # Loom

    def address(self, ts: str, channel: str = "") -> str:
        return slack_domain.thread_address(self.team, channel or self.cfg.channel, ts)

    def day_address(self, ts: str) -> str:
        at = slack_domain.parse_ts(ts) or datetime.now(UTC)
        return slack_domain.day_address(self.team, self.cfg.channel, at.date())

    def document(self, uri: str) -> dict[str, Any] | None:
        """The live document at `uri`, None when there is none."""
        try:
            found = self.loom.call("knowledge.get", source_uri=uri)
        except LoomRefused as e:
            if e.status == 404:
                return None
            raise
        return found if found.get("found") else None

    def holds(self, uri: str, *texts: str, without: tuple[str, ...] = ()) -> bool:
        doc = self.document(uri)
        content = str((doc or {}).get("content") or "")
        present = all(t in content for t in texts)
        return doc is not None and present and not any(t in content for t in without)

    def inspect(self) -> dict[str, Any]:
        return self.loom.call("knowledge.source.inspect", name=SOURCE)

    def sync_state(self) -> dict[str, Any]:
        return dict(self.inspect().get("sync") or {})

    def ask(self, *, full: bool = False) -> datetime:
        """A sync pass asked for: when, to the second the sync state records."""
        asked = datetime.now(UTC).replace(microsecond=0)
        self.loom.call("knowledge.source.sync_now", name=SOURCE, full=full)
        return asked

    def _ended_after(self, asked: datetime) -> dict[str, Any] | None:
        """The sync state once a turn ended after `asked`, else None."""
        state = self.sync_state()
        synced = _at(str(state.get("last_synced_at") or ""))
        return state if synced is not None and synced >= asked else None

    def turn_after(
        self, asked: datetime, between: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        """The sync state once a turn that ended after `asked` served the request, or ended
        other than ok, which keeps the request waiting."""

        def ended() -> dict[str, Any] | None:
            state = self._ended_after(asked)
            if state is None:
                return None
            return None if state.get("requested_at") and state.get("status") == "ok" else state

        return wait_for("a sync pass after the request", ended, between=between)

    def sync(self, *, full: bool = False) -> dict[str, Any]:
        """Ask for a sync pass and wait for a turn that ended ok and served it: the sync
        state after it. A turn that ended otherwise (rate_limited, failed) read nothing new
        and leaves the request to a later turn; Failed, naming each such turn's status, when
        none ends ok within TURN_WAIT_S."""
        asked = self.ask(full=full)
        not_ok: dict[str, str] = {}  # each turn that ended other than ok: its end, its status

        def served() -> dict[str, Any] | None:
            state = self._ended_after(asked)
            if state is None:
                return None
            if state.get("status") != "ok":
                not_ok[str(state["last_synced_at"])] = str(state.get("status"))
                return None
            return None if state.get("requested_at") else state

        try:
            return wait_for("a sync pass that ended ok after the request", served)
        except Failed as e:
            raise Failed(str(e), turns_not_ok=not_ok) from None

    def reflected(self, field_name: str, since: datetime, timeout_s: float = TURN_WAIT_S) -> str:
        """The sync state's `field_name` once it is at or after `since`."""

        def passed() -> str | None:
            value = str(self.sync_state().get(field_name) or "")
            at = _at(value)
            return value if at is not None and at >= since else None

        return wait_for(field_name, passed, timeout_s)

    def needs_source(self) -> None:
        if not self.added:
            raise Skipped("the backfill item did not add the source")


# ---- automated items ------------------------------------------------------------------------


def check_scopes(run: Run) -> dict[str, Any]:
    """The bot token's `x-oauth-scopes` within the allowed list; a dry run of the add
    answers the test channel; a token with a scope outside the list is refused, naming it."""
    if not run.bot_scopes:
        raise Failed("auth.test answered no x-oauth-scopes header")
    outside = sorted(run.bot_scopes - slack_client.ALLOWED_SCOPES)
    lacking = sorted(slack_client.REQUIRED_SCOPES - run.bot_scopes)
    if outside or lacking:
        raise Failed(
            "the bot token's scopes are not what Loom takes", outside=outside, lacking=lacking
        )
    dry = run.loom.call("knowledge.source.add", **_add_body(run, dry_run=True))
    statuses = {c["id"]: c["status"] for c in dry.get("channels") or []}
    if statuses != {run.cfg.channel: "ok"}:
        raise Failed("the dry run did not answer the test channel ok", channels=statuses)
    out: dict[str, Any] = {"scopes": sorted(run.bot_scopes)}
    if not run.cfg.wide_token:
        out["refused_scope"] = "skipped: SLACK_ACCEPT_WIDE_TOKEN is unset"
        return out
    wide = _add_body(run, dry_run=True, credential=run.cfg.wide_token)
    detail = run.loom.refusal("knowledge.source.add", **wide)
    if (detail.get("code"), detail.get("reason")) != ("CREDENTIAL_REFUSED", "scope_refused"):
        raise Failed("the wider token was not refused for its scope", detail=detail)
    if detail.get("scope") in slack_client.ALLOWED_SCOPES:
        raise Failed("the refusal named an allowed scope", detail=detail)
    out["refused_scope"] = detail.get("scope")
    return out


def _add_body(run: Run, **extra: Any) -> dict[str, Any]:
    body = {
        "name": SOURCE,
        "kind": "slack",
        "links": [f"{run.workspace_url}archives/{run.cfg.channel}"],
        "credential": run.cfg.bot_token,
        "backfill_days": run.backfill_days(),
        "mine_decisions": False,
    }
    return body | extra


def _attested(run: Run, op: str, *, channel: str = "", **body: Any) -> dict[str, Any]:
    """`op`, which adds a channel, sent as the person adding it sends it: first without
    `members_notified`, which Loom refuses with the notice to post; then the notice posted
    by the member in `channel` (the test channel when ''), and `op` sent again saying so."""
    detail = run.loom.refusal(op, **body)
    notice = str(detail.get("notice") or "")
    if detail.get("reason") != "members_not_notified" or not notice:
        raise Failed(
            f"{op} without members_notified was not refused with the notice", detail=detail
        )
    run.post(notice, channel=channel)
    return run.loom.call(op, **body, members_notified=True)


def check_pacing(run: Run) -> dict[str, Any]:
    """Loom's Slack client, drawing on the upstream budget in the server's stores, sends
    each method of PACED_TIERS for over a minute no faster than its documented tier, and
    Slack answers none of them with a rate limit. It runs in a process with the server's
    settings and the pass's own variables."""
    out = run.server.work / "pacing.json"
    command = [sys.executable, str(Path(__file__).resolve()), "--pace", run.writer_user]
    own = {k: v for k, v in os.environ.items() if k.startswith(PASS_PREFIX)}
    done = subprocess.run(
        [*command, "--tag", run.tag, "--out", str(out)],
        cwd=run.server.work,
        env={**run.server.environment(), **own},
        capture_output=True,
        text=True,
        timeout=PACE_WAIT_S,
        check=False,
    )
    said = json.loads(out.read_text()) if done.returncode == 0 and out.exists() else None
    if not isinstance(said, dict):
        raise Failed(f"the pacing process exited {done.returncode}", log=done.stderr[-2000:])
    if "failed" in said:
        raise Failed(str(said["failed"]), **said.get("seen", {}))
    return said


def pace(cfg: Config, user: str, tag: str) -> dict[str, Any]:
    """What `check_pacing` reports, from the process it starts."""
    try:
        return asyncio.run(_paced(cfg, user, tag))
    except Failed as e:
        return {"failed": str(e), "seen": e.seen}


async def _paced(cfg: Config, user: str, tag: str) -> dict[str, Any]:
    from server.clients import upstream_draw
    from server.core import ch, pg

    client = ch.get_client()
    await client.connect()
    if pg.enabled():
        await pg.open_pool()
    calls: dict[str, Callable[[], Any]] = {
        "conversations.info": lambda: slack_client.channel_info(cfg.bot_token, cfg.channel),
        "users.info": lambda: slack_client.user_info(cfg.bot_token, user),
    }
    out: dict[str, Any] = {}
    try:
        with upstream_draw.scope(
            ORG, "sync", credential_id=f"acceptance:{tag}", upstream="slack", principal="acceptance"
        ):
            for method, call in calls.items():
                out[method] = await _paced_method(method, call)
    finally:
        if pg.enabled():
            await pg.close_pool()
        await client.disconnect()
    return out


async def _paced_method(method: str, call: Callable[[], Any]) -> dict[str, Any]:
    calls = PACED_TIERS[method] * 6 // 5
    started = time.monotonic()
    for sent in range(calls):
        try:
            await call()
        except slack_client.Throttled as e:
            raise Failed(
                f"Slack limited {method} at Loom's pace", calls=sent, retry_after_s=e.retry_after_s
            ) from None
    return within_tier(method, calls, time.monotonic() - started)


def within_tier(method: str, calls: int, seconds: float) -> dict[str, Any]:
    """The rate `calls` of `method` sent in `seconds` came to; Failed when it is more than
    PACE_MARGIN above the method's tier. The first call goes at once (Slack's tiers allow
    a burst of one), so the calls span one wait fewer than their number."""
    tier = PACED_TIERS[method]
    per_minute = round((calls - 1) * 60 / seconds, 1)
    seen = {"calls": calls, "seconds": round(seconds, 1), "per_minute": per_minute, "tier": tier}
    if per_minute > tier * (1 + PACE_MARGIN):
        raise Failed(f"Loom sent {method} faster than its tier", **seen)
    return seen


def check_backfill_restart(run: Run) -> dict[str, Any]:
    """The source added over the kept seeded threads past the days leg 1 lists, so its
    first walk alone reads them, CAPPED_DOCUMENTS documents a turn. Once a recorded turn
    left the walk open with some of them written, the server restarts without the cap:
    the walk goes on from its recorded place and ends dated by its start before the
    restart, every thread written once. While the seeded threads are younger, the server
    restarts at once and the item is skipped."""
    if run.seed_note:
        run.server.restart()  # the items after this one run without the cap
        _add_source(run)
        raise Skipped(run.seed_note)
    _add_source(run)
    uris = run.seeded_uris()
    try:
        before = wait_for("a turn recorded with the walk open", partial(_walk_cut, run, uris))
    finally:
        stopped = run.server.restart()
    walked, docs = wait_for("the walk ended", partial(_walk_ended, run, uris))
    after = [d for d in docs if (at := _ingested(d)) is not None and at >= stopped]
    seen = {
        "seeded_threads": len(uris),
        "backfill_days": run.backfill_days(),
        "written_before_restart": len(before),
        "written_after_restart": len(after),
        "restarted_at": stopped.isoformat(timespec="seconds"),
        "slack_changes_reflected_at": walked,
    }
    twice = {str(d["source_uri"]): d.get("revision") for d in docs if d.get("revision") != 1}
    if twice:
        raise Failed("a seeded thread was written more than once", revisions=twice, **seen)
    if not after:
        raise Skipped("the server wrote the rest of the seeded threads before it stopped")
    started = _at(walked)  # a walk's start dates the field once it ends
    if started is None or started >= stopped:
        raise Failed("the walk began again after the restart instead of going on", **seen)
    return seen


def _add_source(run: Run) -> None:
    _attested(run, "knowledge.source.add", **_add_body(run))
    run.added = True


def _ingested(doc: dict[str, Any]) -> datetime | None:
    return _at(str(doc.get("ingested_at") or ""))


def _walk_cut(run: Run, uris: list[str]) -> dict[str, dict[str, Any]] | None:
    """The seeded threads written, once some but not all are, each by a turn whose record
    left the walk open (`slack_changes_reflected_at` empty): a restart then stops a walk
    the stored state holds open. Skipped once every one is written first."""
    state = run.sync_state()
    written = {u: d for u in uris if (d := run.document(u)) is not None}
    if state.get("slack_changes_reflected_at") or len(written) == len(uris):
        raise Skipped("the walk wrote every seeded thread before a poll found it open")
    synced = _at(str(state.get("last_synced_at") or ""))
    # The sync state's times are whole seconds.
    recorded = synced is not None and all(
        (at := _ingested(d)) is not None and at.replace(microsecond=0) <= synced
        for d in written.values()
    )
    return written if written and recorded else None


def _walk_ended(run: Run, uris: list[str]) -> tuple[str, list[dict[str, Any]]] | None:
    """`slack_changes_reflected_at` and the document at each of `uris`, once the walk
    ended with every one written."""
    walked = str(run.sync_state().get("slack_changes_reflected_at") or "")
    docs = _documents(run, uris) if walked else None
    return (walked, docs) if docs is not None else None


def _documents(run: Run, uris: list[str]) -> list[dict[str, Any]] | None:
    """The live document at each of `uris`; None while one has none."""
    docs = []
    for uri in uris:
        if (doc := run.document(uri)) is None:
            return None
        docs.append(doc)
    return docs


def check_participant_email(run: Run) -> dict[str, Any]:
    """A thread the member starts and replies to lists them with the email `users.info`
    answers the bot token: the email a decision review matches a signed-in participant on.
    The run posts the thread, so the member wrote it whoever holds the writer token."""
    run.needs_source()
    if "users:read.email" not in run.bot_scopes:
        raise Skipped("the bot token lacks users:read.email")
    member = run.bot.call("users.info", user=run.writer_user)[0]["user"]
    email = str((member.get("profile") or {}).get("email") or "").lower()
    ts, _ = run.thread(run.text("a thread naming its writer"), run.text("the writer's reply"))
    run.sync()
    doc = wait_for("the thread written", lambda: run.document(run.address(ts)))
    people = (doc.get("discussion") or {}).get("participants") or []
    if not email or email not in {str(p.get("email") or "").lower() for p in people}:
        raise Failed("the thread does not name the member by their email", participants=len(people))
    return {"email_confirmed": member.get("is_email_confirmed") is True}


def check_edits_deletions(run: Run) -> dict[str, Any]:
    """Each change of the last two days reaches Loom at the next sync; a reply edit by the
    time `slack_reply_edits_reflected_at` passes it; and a full pass dates
    `slack_changes_reflected_at` after them."""
    run.needs_source()
    t = {k: run.text(k) for k in ("starter", "reply", "gone", "kept", "doomed", "early", "late")}
    edited, (reply,) = run.thread(t["starter"], t["reply"])
    deleted, _ = run.thread(t["gone"], t["kept"])
    trimmed, (_, doomed) = run.thread(run.text("trimmed"), run.text("stays"), t["doomed"])
    early, late = run.post(t["early"]), run.post(t["late"])
    day = run.day_address(late)
    run.sync()
    wait_for(
        "the threads written",
        partial(_documents, run, [run.address(ts) for ts in (edited, deleted, trimmed)]),
    )
    wait_for("the channel-day written", _until(partial(run.holds, day, t["early"], t["late"])))
    run.edit(edited, run.text("starter, edited"))
    run.edit(reply, run.text("reply, edited"))
    run.delete(deleted)
    run.delete(doomed)
    run.delete(early)
    run.edit(late, run.text("late, edited"))
    changed = datetime.now(UTC)  # Slack holds every change: a reply round started later reads it
    run.sync()
    seen = {
        "starter_edited": run.holds(run.address(edited), run.text("starter, edited")),
        "starter_deleted": run.holds(run.address(deleted), t["kept"], without=(t["gone"],)),
        "reply_deleted": run.holds(run.address(trimmed), without=(t["doomed"],)),
        "day_message_edited": run.holds(day, run.text("late, edited")),
        "day_message_deleted": run.holds(day, without=(t["early"],)),
    }
    if not all(seen.values()):
        raise Failed("a change of the last two days did not reach Loom at the next sync", **seen)
    replies_at = run.reflected("slack_reply_edits_reflected_at", changed, ROUND_WAIT_S)
    if not run.holds(run.address(edited), run.text("reply, edited")):
        raise Failed("slack_reply_edits_reflected_at passed the edit before the copy held it")
    run.turn_after(run.ask(full=True))
    walked_at = run.reflected("slack_changes_reflected_at", changed)
    return {
        "changed_at": changed.isoformat(timespec="seconds"),
        "slack_reply_edits_reflected_at": replies_at,
        "slack_changes_reflected_at": walked_at,
    }


def check_old_reply_edits(run: Run) -> dict[str, Any]:
    """The reply of the marker thread, older than OLD_AGE, edited: Loom holds the edit by
    the time `slack_old_reply_edits_reflected_at` passes it."""
    run.needs_source()
    if run.old_thread is None:
        raise Skipped(run.old_note)
    ts, reply = run.old_thread
    wait_for("the older thread written", lambda: run.document(run.address(ts)))
    text = run.text(f"{MARKER}: the reply, edited")
    run.edit(reply, text)
    changed = datetime.now(UTC)  # Slack holds the edit: a reply round started later reads it
    reflected = run.reflected("slack_old_reply_edits_reflected_at", changed, ROUND_WAIT_S)
    if not run.holds(run.address(ts), text):
        raise Failed("slack_old_reply_edits_reflected_at passed the edit before the copy held it")
    return {"changed_at": changed.isoformat(timespec="seconds"), "reflected_at": reflected}


def check_optout_reaction(run: Run) -> dict[str, Any]:
    """The reaction on a thread's first message keeps it out, or takes it out once read,
    and taking it off brings it back; clearing the source's reaction reads a thread it
    kept out. The guide says by the channel's next read: the seconds each took are kept."""
    run.needs_source()
    if "reactions:read" not in run.bot_scopes:
        raise Skipped("the bot token lacks reactions:read")
    run.loom.call("knowledge.source.update", name=SOURCE, optout_reaction=REACTION, confirm=SOURCE)
    taken = run.thread(run.text("opt-out thread"), run.text("opt-out reply"))[0]
    react = {"channel": run.cfg.channel, "name": REACTION}
    # The reaction goes on before the reply makes the message a thread, so no turn lists
    # the thread without it.
    kept = run.post(run.text("kept-out thread"))
    run.writer.call("reactions.add", timestamp=kept, **react)
    run.post(run.text("kept-out reply"), thread_ts=kept)
    uri = run.address(taken)
    seen = {"written_s": _after_sync(run, "the thread without the reaction written", uri)}
    if run.document(run.address(kept)) is not None:
        raise Failed("the thread that carried the reaction was written", **seen)
    run.writer.call("reactions.add", timestamp=taken, **react)
    seen["removed_s"] = _after_sync(run, "the thread removed", uri, present=False)
    run.writer.call("reactions.remove", timestamp=taken, **react)
    seen["back_s"] = _after_sync(run, "the thread back once the reaction was taken off", uri)
    run.loom.call("knowledge.source.update", name=SOURCE, optout_reaction="")
    seen["read_after_clearing_s"] = _after_sync(
        run, "the kept-out thread read once the setting was cleared", run.address(kept)
    )
    return seen


def _after_sync(run: Run, what: str, uri: str, *, present: bool = True) -> float:
    """Seconds from a sync request until a document is at `uri` (or none with `present`
    false), asked every POLL_S."""
    started = time.monotonic()
    run.sync()
    wait_for(what, lambda: True if (run.document(uri) is not None) == present else None)
    return round(time.monotonic() - started, 1)


def check_channel_changes(run: Run) -> dict[str, Any]:
    """A channel the run creates, added and read, then renamed (the source names it anew
    and reads on) and archived (its copies kept)."""
    run.needs_source()
    name = f"loom-accept-{run.tag}"
    channel = str(run.writer.call("conversations.create", name=name)[0]["channel"]["id"])
    run.created = channel
    run.writer.call("conversations.invite", channel=channel, users=run.bot_user)
    first, _ = run.thread(run.text("before the rename"), run.text("a reply"), channel=channel)
    link = f"{run.workspace_url}archives/{channel}"
    _attested(run, "knowledge.source.update", channel=channel, name=SOURCE, add_links=[link])
    run.sync()
    wait_for("the new channel's thread written", lambda: run.document(run.address(first, channel)))
    renamed = f"{name}-renamed"
    run.writer.call("conversations.rename", channel=channel, name=renamed)
    later, _ = run.thread(run.text("after the rename"), run.text("a reply"), channel=channel)
    run.sync()
    entry = _channel(run, channel)
    doc = wait_for("the later thread written", lambda: run.document(run.address(later, channel)))
    title = str(doc.get("title") or "")
    if entry.get("name") != renamed or not title.startswith(f"#{renamed}"):
        raise Failed("the rename did not reach the source", entry=entry, title=title)
    run.writer.call("conversations.archive", channel=channel)
    run.sync()
    entry = _channel(run, channel)
    kept = all(run.document(run.address(ts, channel)) is not None for ts in (first, later))
    if entry.get("status") != "archived" or not kept:
        raise Failed("the archived channel is not as the guide says", entry=entry, kept=kept)
    return {"channel": channel, "renamed": renamed, "status": entry.get("status")}


def _channel(run: Run, channel: str) -> dict[str, Any]:
    found = [c for c in run.inspect().get("channels") or [] if c.get("id") == channel]
    return dict(found[0]) if found else {}


def _limited(run: Run) -> tuple[int, int] | None:
    """conversations.history sent as the bot, as fast as Slack answers, until it answers
    429, at most BURST_MAX times: the requests sent and the Retry-After (60 when none)."""
    for sent in range(1, BURST_MAX + 1):
        answer = run.bot.send("conversations.history", channel=run.cfg.channel, limit=1)
        if answer.status_code == 429:
            return sent, _seconds(answer.headers.get("retry-after"), 60)
    return None


def check_retry_after(run: Run) -> dict[str, Any]:
    """Slack's limit on conversations.history drawn and held while a sync pass runs: the
    turn ends rate_limited, paused until about the Retry-After, and the turn after the
    pause ends ok."""
    run.needs_source()
    started = time.monotonic()
    first = _limited(run)
    if first is None:
        raise Skipped(f"Slack answered {BURST_MAX} requests in {time.monotonic() - started:.0f} s")
    waits = [first[1]]

    def hold() -> None:
        if (again := _limited(run)) is not None:
            waits.append(again[1])

    asked = run.ask()
    state = run.turn_after(asked, between=hold)
    seen = {"requests_to_429": first[0], "retry_after_s": max(waits), "status": state.get("status")}
    if state.get("status") != "rate_limited":
        raise Failed("the turn under Slack's limit did not end rate_limited", **seen)
    paused = _at(str(state.get("paused_until") or ""))
    ended = _at(str(state.get("last_synced_at") or "")) or datetime.now(UTC)
    latest = ended + timedelta(seconds=max(waits) + 60)
    if paused is None or not asked <= paused <= latest:
        raise Failed(
            "paused_until is not the Retry-After's", paused_until=state.get("paused_until"), **seen
        )
    time.sleep(max(0.0, (paused - datetime.now(UTC)).total_seconds()) + POLL_S)
    after = run.turn_after(run.ask())  # its first turn, whatever its status
    if after.get("status") != "ok":
        raise Failed("the turn after the pause did not end ok", after=after.get("status"), **seen)
    return {**seen, "paused_until": state.get("paused_until")}


def clean_up(run: Run) -> dict[str, Any]:
    """The source removed, the channel the run created archived (None when it created
    none), then what the run posted in the test channel deleted, newest first, so a
    thread's replies go before its first message. A request that fails is noted and the
    rest still sent: the report is written after the clean-up."""
    out: dict[str, Any] = {
        "source_removed": False,
        "channel_archived": None,
        "deleted": 0,
        "not_deleted": [],
    }
    if run.added:
        # No answer, or one that is not JSON, as a server's unhandled 500 is.
        with contextlib.suppress(LoomRefused, httpx.HTTPError, ValueError):
            run.loom.call("knowledge.source.remove", name=SOURCE, confirm=SOURCE)
            out["source_removed"] = True
    if run.created:
        out["channel_archived"] = _archived(run, run.created)
    for ts in reversed(run.posted):
        try:
            run.delete(ts)
            out["deleted"] += 1
        except SlackRefused as e:
            if e.error != "message_not_found":  # an item deleted it
                out["not_deleted"].append(ts)
        except httpx.HTTPError:  # no answer
            out["not_deleted"].append(ts)
    return out


def _archived(run: Run, channel: str) -> bool:
    """Whether `channel` is archived after the request; Slack answers `already_archived`
    for one an item archived."""
    try:
        run.writer.call("conversations.archive", channel=channel)
    except SlackRefused as e:
        return e.error == "already_archived"
    except httpx.HTTPError:
        return False
    return True


# ---- the items, in the order they run ------------------------------------------------------

STUBS = "tests/unit/"
ACCEPT = f"{STUBS}test_knowledge_source_slack_acceptance.py::"
ITEMS = (
    Item(
        "scopes",
        "x-oauth-scopes, and a token with a scope outside the allowed list refused",
        (
            f"{STUBS}test_slack_client.py::test_auth_test_answers_the_scopes_on_the_fixed_host",
            f"{STUBS}test_slack_client.py::test_the_scopes_header_is_read_whatever_its_spacing",
            f"{STUBS}test_slack_client.py::test_a_scope_outside_the_allowed_ones_refuses_the_token",
            f"{ACCEPT}test_an_add_names_why_its_token_s_scopes_refuse_it_and_reads_no_channel",
            f"{ACCEPT}test_a_token_changed_after_the_add_ends_the_turn_at_its_check",
        ),
        check_scopes,
    ),
    Item(
        "pacing",
        "Tier 3 and Tier 4 pacing under Slack's real limits",
        (
            f"{STUBS}test_slack_client.py::test_a_method_waits_its_tier_and_another_method_does_not",
            f"{STUBS}test_slack_client.py::test_a_tier_4_method_waits_its_own_tier",
        ),
        check_pacing,
    ),
    Item(
        "backfill_restart",
        "a backfill that resumes after a server restart",
        (
            f"{STUBS}test_knowledge_source_sync_slack.py::test_a_walk_resumes_at_day_boundaries_and_writes_each_day_once",
            f"{ACCEPT}test_a_walk_cut_by_a_restart_goes_on_from_its_last_recorded_turn_writing_each_day_once",
        ),
        check_backfill_restart,
    ),
    Item(
        "participant_email",
        "users:read.email resolution of a thread's participants",
        (
            f"{STUBS}test_knowledge_source_sync_slack.py::test_names_are_read_once_and_an_email_only_with_its_scope",
            f"{ACCEPT}test_a_thread_names_who_wrote_in_it_with_the_emails_a_review_matches",
        ),
        check_participant_email,
    ),
    Item(
        "edits_deletions",
        "edits and deletions of thread starters, replies and messages reaching Loom",
        (
            f"{STUBS}test_knowledge_source_sync_slack.py::test_a_deleted_reply_rewrites_the_thread_and_purges_its_older_versions_an_hour_later",
            f"{STUBS}test_knowledge_source_sync_slack.py::test_a_deleted_parent_with_replies_is_rewritten_without_it_under_the_same_title",
            f"{ACCEPT}test_edits_and_deletions_of_the_last_two_days_reach_loom_at_the_next_turn",
            f"{ACCEPT}test_edits_and_deletions_older_than_two_days_reach_loom_by_the_channel_s_daily_read",
            f"{ACCEPT}test_a_reply_edit_is_held_by_the_time_its_reflected_field_passes_it",
        ),
        check_edits_deletions,
    ),
    Item(
        "old_reply_edits",
        "a reply edited in a thread older than seven days",
        (
            f"{STUBS}test_knowledge_source_sync_slack.py::test_the_reply_round_rereads_an_older_thread_and_rewrites_an_edited_reply",
            f"{ACCEPT}test_a_reply_edit_is_held_by_the_time_its_reflected_field_passes_it",
        ),
        check_old_reply_edits,
    ),
    Item(
        "optout_reaction",
        "the opt-out reaction keeping a thread out, and its removal",
        (
            f"{STUBS}test_knowledge_source_slack_gate.py::test_a_thread_with_the_reaction_is_never_read_and_its_copy_is_removed",
            f"{ACCEPT}test_a_thread_whose_reaction_is_taken_off_comes_back_at_its_channel_s_next_read",
            f"{ACCEPT}test_clearing_the_reaction_reads_its_threads_at_their_channel_s_next_read",
        ),
        check_optout_reaction,
    ),
    Item(
        "channel_renamed_archived",
        "a channel renamed and archived after it was added",
        (
            f"{STUBS}test_knowledge_source_slack.py::test_each_channel_state_is_recorded",
            f"{ACCEPT}test_a_channel_renamed_after_it_was_read_is_named_anew_and_read_on",
            f"{ACCEPT}test_a_channel_archived_after_it_was_read_keeps_its_copies_and_reads_nothing_until_restored",
        ),
        check_channel_changes,
    ),
    Item(
        "retry_after",
        "a 429 with Retry-After pausing a sync turn",
        (
            f"{STUBS}test_slack_client.py::test_a_rate_limit_pauses_its_method_for_the_wait_slack_names_or_a_minute",
            f"{STUBS}test_knowledge_source_slack.py::test_a_retry_after_ends_the_turn_and_pauses_the_method_until_it_passes",
            f"{ACCEPT}test_an_add_that_slack_rate_limits_answers_when_to_retry_and_writes_nothing",
        ),
        check_retry_after,
    ),
    Item(
        "channel_made_private",
        "a channel made private after it was added",
        (
            f"{STUBS}test_knowledge_source_sync_slack.py::test_a_private_channel_s_documents_are_removed_then_its_removal_settles",
        ),
        steps=(
            "Slack's Web API makes a public channel private only through its admin methods, on "
            "an Enterprise org.",
            "Add a scratch channel to the source and wait for its first thread in Loom.",
            "In Slack, open the channel's settings and choose Change to a private channel.",
            "After the next sync, knowledge.source.inspect answers the channel with status "
            "channel_private, and knowledge.get finds none of its threads.",
        ),
    ),
    Item(
        "participant_confirms",
        "a thread's participant confirming a decision mined from it",
        (
            "tests/integration/test_decision_review_participant.py::test_a_slack_threads_participant_confirms_and_others_read_the_chat_words",
        ),
        steps=(
            "Run a server with sign-in on and a language model, and add the test channel with "
            "mine_decisions on.",
            "Post a thread that records a decision, with a reply by the test member, and wait "
            "six quiet hours or run `loom decisions extract` on its address.",
            "Sign in as the test member, open the decision: Confirm is offered, and "
            "decision.review with action confirm answers participant true.",
            "Signed in as someone who did not post in the thread, confirm is refused with "
            "not_participant.",
        ),
    ),
    Item(
        "org_install",
        "an app installed for a whole Enterprise org refused",
        (
            f"{STUBS}test_slack_client.py::test_an_org_wide_install_is_refused_though_its_answer_names_no_workspace",
            f"{STUBS}test_slack_client.py::test_an_app_installed_in_one_workspace_of_an_enterprise_org_is_accepted",
            f"{STUBS}test_knowledge_source_slack.py::test_an_archived_channel_an_org_install_and_a_rotating_token_are_refused",
        ),
        steps=(
            "On an Enterprise test org, install the app from the guide's manifest for the whole "
            "org (org_deploy_enabled: true).",
            "Run `loom knowledge source add --kind slack --dry-run` with its bot token: it is "
            "refused CREDENTIAL_REFUSED with reason org_install.",
            "Install the same app in one workspace of the org instead: the dry run answers "
            "each channel.",
        ),
    ),
)


def server_settings() -> dict[str, str]:
    """SETTINGS, with a sealing root for the run: the server seals the stored credential
    under it, and the restart opens it with the same one."""
    return {**SETTINGS, "LOOM_SEALING_SECRET": secrets.token_hex(32)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, help="a new directory for the server's logs")
    parser.add_argument("--out", type=Path, required=True, help="the results file to write")
    parser.add_argument("--pace", metavar="USER", help=argparse.SUPPRESS)
    parser.add_argument("--tag", default="", help=argparse.SUPPRESS)
    return parser


def report(results: list[Result], cleanup: dict[str, Any], started: str) -> dict[str, Any]:
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    ).stdout.strip()
    return {
        "started_at": started,
        "ended_at": _now_iso(),
        "commit": commit,
        "items": [asdict(r) for r in results],
        "cleanup": cleanup,
    }


def _run_items(cfg: Config, server: Server, tag: str) -> tuple[list[Result], dict[str, Any]]:
    """Each item's result, run on the server, and what the clean-up did."""
    capped = {"LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN": str(CAPPED_DOCUMENTS)}
    with (
        httpx.Client(timeout=30) as http,
        httpx.Client(timeout=30, trust_env=False) as local,
        server.running(**capped),
    ):
        loom = Loom(local, server.url, f"run-{tag}")
        bot, writer = SlackApi(http, cfg.bot_token), SlackApi(http, cfg.writer_token)
        run = Run(cfg=cfg, bot=bot, writer=writer, loom=loom, server=server, tag=tag)
        try:
            run.prepare()
        except SlackRefused as e:
            raise SystemExit(f"a token of the pass was refused: {e}") from None
        results: list[Result] = []
        try:
            results = [item.run(run) for item in ITEMS]
        finally:
            cleanup = clean_up(run)
    return results, cleanup


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.work is None and not args.pace:
        parser.error("--work is required")
    cfg = config(dict(os.environ))
    if args.pace:
        args.out.write_text(json.dumps(pace(cfg, args.pace, args.tag)) + "\n")
        return 0
    args.work.mkdir(parents=True, exist_ok=False)
    # Each run's namespace and channel name: Slack keeps an archived channel's name taken.
    tag = f"{datetime.now(UTC):%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
    started = _now_iso()
    server = Server(args.work, server_settings())
    try:
        results, cleanup = _run_items(cfg, server, tag)
    except Failed as e:  # the server did not start
        raise SystemExit(f"the pass stopped: {e}") from None
    args.out.write_text(json.dumps(report(results, cleanup, started), indent=2) + "\n")
    for r in results:
        why = r.detail.get("error") or r.detail.get("reason") or ""
        print(f"{r.status:8} {r.seconds:7.1f} s  {r.id}  {why}".rstrip())
    return 1 if any(r.status == "fail" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
