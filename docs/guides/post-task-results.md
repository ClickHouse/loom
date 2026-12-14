---
title: Post task results to GitHub or Linear
description: Post a Loom task's result to its GitHub or Linear issue from a receiver your team runs, with your own credential and no write access for Loom.
---

# Post task results to GitHub or Linear

A task keeps the address of the issue it came from in its `origin`, and Loom announces
each task that finishes. A receiver your team runs reads the finished task and posts one
comment on that issue with your team's GitHub token or Linear API key. Loom holds no
credential that writes to GitHub or Linear. This guide puts the issue address on the
task, has Loom announce the inbox's events, and runs the example receiver,
`examples/task_result_receiver.py`.

## What you need

- A Loom token with the `viewer` role on the inbox's owner namespace. The receiver reads
  each task with `task.get` and, in poll mode, the inbox's events with `task.updates`.
  [Headless bots](headless-bots.md#1-give-the-bot-an-identity) says how a process gets
  its token.
- A GitHub token that may comment on the repository's issues and pull requests, or a
  Linear API key, or both.
- Python 3.11 or later with the Loom SDK (`pip install clickhouse-loom`), which brings
  `httpx`.
- For webhook delivery, two more:
  - An address for the receiver on a host that resolves only to public addresses: each
    delivery refuses loopback and private addresses, so a trial on one machine uses poll
    mode. The receiver serves plain HTTP; put it behind your HTTPS proxy.
  - A signing secret, set in the environment of every Loom server and worker process under
    a variable name of the org's own
    ([register an inbox](../features/tasks-and-decisions.md#register-an-inbox) gives the
    name rule), and on the receiver as `RECEIVER_WEBHOOK_SECRET`.

## Put the issue URL in origin

Post the task with the issue's address in `origin`:

```python
await agent.tasks.create(
    "ci-bot",
    kind="fix",
    title="Fix the flaky upload test",
    origin="https://github.com/acme/api/issues/812",
    disclosure="public_ok",
)
```

```console
$ loom call task.create --namespace my-team inbox=ci-bot kind=fix title="Fix the flaky upload test" origin=https://github.com/acme/api/issues/812 disclosure=public_ok
```

`origin` holds up to 512 characters and Loom never interprets it. The receiver posts for
an address of one of these forms, and keeps any other value without posting:

- `https://github.com/<owner>/<repo>/issues/<number>` or `.../pull/<number>`;
- `https://linear.app/<workspace>/issue/<ID>`, with or without the title slug after it.

The receiver posts only tasks whose `disclosure` is at most `--max-disclosure`,
`public_ok` by default, because a public repository's comments are public. A task posted
with the default `internal` disclosure needs `--max-disclosure internal`.

## Have Loom announce finished tasks

An admin of the owner namespace sets `webhook_url` and `webhook_secret_ref` with
`inbox.register`. Registering an existing inbox replaces every setting with the call's
arguments, defaults included, so read the inbox with `inbox.list` first and send its
settings back, with `if_match_version` to refuse an edit made since the read:

```python
KEEP = (
    "owner_agent",
    "description",
    "posters",
    "accept_disclosure",
    "default_lease_seconds",
    "max_attempts",
    "max_defers",
    "triage_escalate_after_seconds",
)

async with Agent(org="acme", namespace="my-team", agent="admin", api_key=ADMIN_TOKEN) as a:
    inboxes = (await a.tasks.list_inboxes())["inboxes"]
    current = next(i for i in inboxes if i["inbox"] == "ci-bot")
    await a.tasks.register_inbox(
        "ci-bot",
        **{name: current[name] for name in KEEP},
        webhook_url="https://hooks.example.com/loom",
        webhook_secret_ref="LOOM_WEBHOOK_SECRET_ACME__RESULTS",
        if_match_version=current["version"],
    )
```

A 409 `PRECONDITION_FAILED` means the inbox changed after the read: read it again.
`inbox.list` does not return `webhook_secret_ref`, so every later `inbox.register` of the
inbox sends it again, or the notices stop.

Each notice is one POST whose JSON body names the inbox, the seq range and, per event,
the task id, the event and the statuses. It holds no task text: the receiver reads the
task.

```json
{
  "count": 2,
  "events": [
    {
      "event": "claimed",
      "from_status": "todo",
      "seq": 1765530000000001,
      "task_id": "3f1c2a9e-6b1d-4c8e-9a52-0d7e5b1f4c21",
      "to_status": "in_progress"
    },
    {
      "event": "done",
      "from_status": "in_progress",
      "seq": 1765530060000002,
      "task_id": "3f1c2a9e-6b1d-4c8e-9a52-0d7e5b1f4c21",
      "to_status": "done"
    }
  ],
  "inbox": "ci-bot",
  "last_seq": 1765530060000002,
  "org": "acme",
  "pull": "task.pull",
  "since_seq": 1765529990000000,
  "type": "task.inbox.events"
}
```

| Header              | Value                                                                                                 |
| ------------------- | ----------------------------------------------------------------------------------------------------- |
| `webhook-id`        | The batch's `last_seq`.                                                                               |
| `webhook-timestamp` | Unix seconds when this delivery was signed.                                                           |
| `webhook-signature` | `v1,` and the base64 HMAC-SHA256 of `{webhook-id}.{webhook-timestamp}.{body}`, keyed with the secret. |

A 2xx answer within 10 seconds acknowledges the notice. Anything else is tried again on
the next pass, then after 5 seconds, 5 minutes, and every 30 minutes, and the events wait
in the inbox meanwhile.

## The receiver

```python
"""Post each finished Loom task's result to the GitHub or Linear issue its `origin` names.

Loom announces an inbox's task events, by a signed webhook notice (`--listen PORT`)
or to a `task.updates` long poll (`--poll`). This process reads each finished task
with a Loom token, and posts one comment with the team's own GitHub token
(`GITHUB_TOKEN`) or Linear API key (`LINEAR_API_KEY`). Loom holds neither.

Every finished event is queued under its (inbox, seq) key in a SQLite file before
anything is posted, and the posts are made from that queue. A notice Loom sends
again, or a batch that grew while Loom retried it, queues each event once. The file
must outlive the process. The guide: docs/guides/post-task-results.md.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal, NamedTuple

import httpx
from loom import Agent, BackendUnavailable, LoomError

log = logging.getLogger("task_result_receiver")

FINISHED = frozenset({"done", "failed", "wont_do"})
DISCLOSURES = ("public_ok", "internal", "confidential")  # least to most sensitive
WORDS = {"done": "done", "failed": "failed", "wont_do": "won't do"}
TOKENS = {"github": "GITHUB_TOKEN", "linear": "LINEAR_API_KEY"}
TEXT_LIMIT = 1_000  # characters of the outcome and of the reason a comment quotes
MAX_TRIES = 6  # a post that failed this often is logged and left as `failed`
RETRY_SECONDS = 60  # the wait after a failed post, doubled after each later one
DRAIN_SECONDS = 10  # webhook mode posts at least this often, and at once on a notice
MAX_NOTICE_BYTES = 1 << 20  # a notice of 200 events, the default batch, is about 30 KB
# A task's `updated_at` is in whole seconds on Loom's clock, so "finished before the
# receiver first started" allows this much for the rounding and for clock skew.
HISTORY_GRACE_SECONDS = 300

_GITHUB = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)(?:[/?#]|$)")
_LINEAR = re.compile(r"https://linear\.app/[^/\s]+/issue/([A-Z][A-Z0-9]*-\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class Target:
    host: Literal["github", "linear"]
    ref: str  # "owner/repo" or "ENG-123"
    number: int = 0  # GitHub issue or pull request number

    def __str__(self) -> str:
        return f"github {self.ref}#{self.number}" if self.host == "github" else f"linear {self.ref}"


class Pending(NamedTuple):
    inbox: str
    seq: int
    task_id: str
    status: str


class NotPosted(Exception):
    """The tracker answered without creating the comment."""


def _key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        return base64.b64decode("".join(secret[len("whsec_") :].split()), validate=True)
    return secret.encode()


def verify(
    secret: str, headers: Mapping[str, str], body: bytes, *, now: int, tolerance_s: int = 300
) -> bool:
    """Standard Webhooks: an HMAC-SHA256 over "{webhook-id}.{webhook-timestamp}." and the
    body, base64, matching any `v1,<sig>` of the space-separated `webhook-signature`
    (`headers` keyed by lower-case names). A `whsec_` secret is base64 (whitespace
    dropped), any other its UTF-8 text. A timestamp more than `tolerance_s` from `now`
    is refused, so a recorded notice cannot be replayed later."""
    msg_id = headers.get("webhook-id") or ""
    stamp = headers.get("webhook-timestamp") or ""
    signatures = headers.get("webhook-signature") or ""
    if not (msg_id and signatures and stamp.isascii() and stamp.isdigit()):
        return False
    if abs(now - int(stamp)) > tolerance_s:
        return False
    digest = hmac.new(_key(secret), f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256)
    expected = base64.b64encode(digest.digest()).decode()
    return any(
        version == "v1" and hmac.compare_digest(sig, expected)
        for version, _, sig in (s.partition(",") for s in signatures.split())
    )


def target(origin: str) -> Target | None:
    """The GitHub issue or pull request, or the Linear issue, that `origin` names; None
    for any other value, an `http://` address included."""
    if m := _GITHUB.match(origin):
        return Target("github", m[1], int(m[2]))
    if m := _LINEAR.match(origin):
        return Target("linear", m[1])
    return None


def comment(task: Mapping[str, Any], status: str, seq: int) -> str:
    """The comment for one finished event: the outcome's `summary` when it is text,
    else the outcome as JSON, and the reason a task failed or was declined. Never the
    brief. The last line names the task and the event."""
    lines = [f'Loom task "{task["title"]}" is {WORDS[status]}.']
    outcome = task.get("outcome") or {}
    summary = outcome.get("summary")
    if isinstance(summary, str) and summary.strip():
        lines.append(summary.strip()[:TEXT_LIMIT])
    elif outcome:
        lines.append(json.dumps(outcome, sort_keys=True, separators=(",", ":"))[:TEXT_LIMIT])
    if task.get("reason"):
        lines.append(f"Reason: {str(task['reason'])[:TEXT_LIMIT]}")
    lines.append(f"loom-task: {task['task_id']} event {seq}")
    return "\n\n".join(lines)


class Store:
    """The queue of finished events and the poll cursor, in one SQLite file. Its
    (inbox, seq) key is what keeps an event Loom announces twice from posting twice,
    so the file must survive restarts."""

    def __init__(self, path: Path | str) -> None:
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS pending (inbox TEXT, seq INTEGER, task_id TEXT,"
                " status TEXT, state TEXT DEFAULT 'queued', tries INTEGER DEFAULT 0,"
                " next_try REAL DEFAULT 0, PRIMARY KEY (inbox, seq))"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS cursor (inbox TEXT PRIMARY KEY, seq INTEGER)"
            )
            self.db.execute("CREATE TABLE IF NOT EXISTS started (at REAL)")
            self.db.execute(
                "INSERT INTO started SELECT ? WHERE NOT EXISTS (SELECT 1 FROM started)",
                (time.time(),),
            )
        # When the file was created: a task that finished well before it is not posted.
        self.started: float = self.db.execute("SELECT min(at) FROM started").fetchone()[0]

    def close(self) -> None:
        self.db.close()

    def queue(self, inbox: str, events: Iterable[Mapping[str, Any]]) -> int:
        """Queue the events that finished a task; returns how many were not queued yet."""
        rows = [
            (inbox, int(e["seq"]), str(e["task_id"]), str(e["to_status"]))
            for e in events
            if e.get("to_status") in FINISHED and e.get("from_status") != e.get("to_status")
        ]
        before = self.db.total_changes
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO pending (inbox, seq, task_id, status) VALUES (?, ?, ?, ?)",
                rows,
            )
        return self.db.total_changes - before

    def due(self, limit: int = 20, *, now: float | None = None) -> list[Pending]:
        rows = self.db.execute(
            "SELECT inbox, seq, task_id, status FROM pending"
            " WHERE state = 'queued' AND next_try <= ? ORDER BY seq LIMIT ?",
            (time.time() if now is None else now, limit),
        )
        return [Pending(*row) for row in rows]

    def mark(self, inbox: str, seq: int, state: Literal["posted", "skipped"]) -> None:
        with self.db:
            self.db.execute(
                "UPDATE pending SET state = ? WHERE inbox = ? AND seq = ?", (state, inbox, seq)
            )

    def failed(self, inbox: str, seq: int, *, now: float | None = None) -> None:
        """Count a failed post: the event is due again after a wait that doubles with
        each try, and is left as `failed` after MAX_TRIES."""
        with self.db:
            self.db.execute(
                "UPDATE pending SET tries = tries + 1, next_try = ? + ? * (1 << tries),"
                " state = CASE WHEN tries + 1 >= ? THEN 'failed' ELSE state END"
                " WHERE inbox = ? AND seq = ?",
                (time.time() if now is None else now, RETRY_SECONDS, MAX_TRIES, inbox, seq),
            )

    def cursor(self, inbox: str) -> int:
        row = self.db.execute("SELECT seq FROM cursor WHERE inbox = ?", (inbox,)).fetchone()
        return int(row[0]) if row else 0

    def advance(self, inbox: str, seq: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO cursor (inbox, seq) VALUES (?, ?)", (inbox, seq)
            )


async def post_github(http: httpx.AsyncClient, t: Target, body: str, token: str) -> None:
    response = await http.post(
        f"https://api.github.com/repos/{t.ref}/issues/{t.number}/comments",
        json={"body": body},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    response.raise_for_status()


async def _linear(
    http: httpx.AsyncClient, key: str, query: str, **variables: Any
) -> dict[str, Any]:
    response = await http.post(
        "https://api.linear.app/graphql",
        json={"query": query, "variables": variables},
        headers={"Authorization": key},
    )
    response.raise_for_status()
    out = response.json()
    if out.get("errors") or not out.get("data"):
        raise NotPosted(f"Linear answered {response.status_code} with errors")
    data: dict[str, Any] = out["data"]
    return data


async def post_linear(http: httpx.AsyncClient, t: Target, body: str, key: str) -> None:
    # The comment takes the issue's id, which the issue's identifier (ENG-123) looks up.
    found = await _linear(http, key, "query($id: String!) { issue(id: $id) { id } }", id=t.ref)
    if not (found.get("issue") or {}).get("id"):
        raise NotPosted("no such Linear issue")
    made = await _linear(
        http,
        key,
        "mutation($input: CommentCreateInput!) { commentCreate(input: $input) { success } }",
        input={"issueId": found["issue"]["id"], "body": body},
    )
    if not (made.get("commentCreate") or {}).get("success"):
        raise NotPosted("Linear did not create the comment")


POSTERS: dict[str, Callable[[httpx.AsyncClient, Target, str, str], Awaitable[None]]] = {
    "github": post_github,
    "linear": post_linear,
}


def _epoch(at: str) -> float:
    when = datetime.fromisoformat(at)
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


def _not_posted(
    task: Mapping[str, Any] | None,
    row: Pending,
    to: Target | None,
    token: str,
    *,
    max_disclosure: str,
    started: float,
) -> str:
    """Why the event is not posted, or "" to post it."""
    if task is None:
        return "the task is not readable with this token"
    if to is None:
        return "its origin is not a GitHub or Linear issue address"
    if task["status"] != row.status:
        return f"the task is {task['status']} now"
    if DISCLOSURES.index(task["disclosure"]) > DISCLOSURES.index(max_disclosure):
        return f"its disclosure {task['disclosure']} is above {max_disclosure}"
    if _epoch(task["updated_at"]) < started - HISTORY_GRACE_SECONDS:
        return "it finished before the receiver first started"
    if not token:
        return f"{TOKENS[to.host]} is not set"
    return ""


async def drain(
    agent: Agent,
    http: httpx.AsyncClient,
    store: Store,
    *,
    max_disclosure: str,
    env: Mapping[str, str],
) -> int:
    """Post every queued event that is due; returns how many comments were posted. A
    post that failed is due again later. A Loom call that fails raises, and the event
    stays queued."""
    posted = 0
    while rows := store.due():
        for row in rows:
            task = await agent.tasks.get(row.task_id)
            to = target(str(task.get("origin") or "")) if task else None
            token = env.get(TOKENS[to.host], "") if to else ""
            why = _not_posted(
                task, row, to, token, max_disclosure=max_disclosure, started=store.started
            )
            if task is None or to is None or why:
                store.mark(row.inbox, row.seq, "skipped")
                log.info("task %s event %d skipped: %s", row.task_id, row.seq, why)
                continue
            try:
                await POSTERS[to.host](http, to, comment(task, row.status, row.seq), token)
            except (httpx.HTTPError, NotPosted) as e:
                answer = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else e
                store.failed(row.inbox, row.seq)
                log.warning(
                    "task %s event %d not posted to %s: %s", row.task_id, row.seq, to, answer
                )
                continue
            store.mark(row.inbox, row.seq, "posted")
            posted += 1
            log.info("task %s event %d posted to %s", row.task_id, row.seq, to)
    return posted


def serve(
    port: int, secret: str, store_path: Path, wake: threading.Event | None = None
) -> ThreadingHTTPServer:
    """An HTTP server that queues each verified notice and answers 204, or 401 to a
    notice it cannot verify. It makes no network call, so it answers well inside the
    10 seconds Loom waits; `drain` posts."""

    class Notices(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            if length > MAX_NOTICE_BYTES:
                self.send_error(413)
                return
            body = self.rfile.read(length)
            headers = {name.lower(): value for name, value in self.headers.items()}
            if not verify(secret, headers, body, now=int(time.time())):
                self.send_error(401)
                return
            notice = json.loads(body)
            if notice.get("type") == "task.inbox.events":
                with closing(Store(store_path)) as store:
                    store.queue(str(notice["inbox"]), notice["events"])
            self.send_response(204)
            self.end_headers()
            if wake is not None:
                wake.set()

        def log_message(self, format: str, *args: Any) -> None:
            log.debug(format, *args)

    return ThreadingHTTPServer(("", port), Notices)


async def poll(agent: Agent, store: Store, inbox: str) -> None:
    """One long poll of the inbox's events. The cursor moves only after the events are
    queued, so a crash in between reads them again and queues each once."""
    out = await agent.tasks.updates(inbox=inbox, since_seq=store.cursor(inbox), wait_seconds=30)
    store.queue(inbox, out["events"])
    store.advance(inbox, int(out["next_seq"]))


async def _run(args: argparse.Namespace, secret: str, env: Mapping[str, str]) -> None:
    store = Store(args.db)
    wake = threading.Event()
    if args.listen is not None:
        server = serve(args.listen, secret, args.db, wake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("taking notices on port %d", args.listen)
    async with (
        Agent(args.org, args.namespace, "task-result-receiver") as agent,
        httpx.AsyncClient(timeout=30) as http,
    ):
        while True:
            try:
                if args.poll:
                    await poll(agent, store, args.inbox)
                await drain(agent, http, store, max_disclosure=args.max_disclosure, env=env)
            except BackendUnavailable as e:
                log.warning("Loom did not answer (%s); trying again in %d s", e, DRAIN_SECONDS)
                await asyncio.sleep(DRAIN_SECONDS)
            if args.listen is not None:
                await asyncio.to_thread(wake.wait, DRAIN_SECONDS)
                wake.clear()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--org", default=os.environ.get("LOOM_ORG", ""))
    ap.add_argument(
        "--namespace",
        default=os.environ.get("LOOM_NAMESPACE", ""),
        help="the inbox's owner namespace",
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen", type=int, metavar="PORT", help="take Loom's webhook notices")
    mode.add_argument("--poll", action="store_true", help="long-poll the inbox named by --inbox")
    ap.add_argument("--inbox", help="the inbox --poll reads")
    ap.add_argument("--db", type=Path, default=Path("receiver.sqlite"), help="the queue file")
    ap.add_argument(
        "--max-disclosure",
        choices=DISCLOSURES,
        default="public_ok",
        help="post tasks up to this disclosure (default public_ok: comments may be public)",
    )
    args = ap.parse_args(argv)
    secret = os.environ.get("RECEIVER_WEBHOOK_SECRET", "").strip()
    if args.poll and not args.inbox:
        ap.error("--poll needs --inbox")
    if args.listen is not None:
        try:
            if not _key(secret):
                ap.error("--listen needs RECEIVER_WEBHOOK_SECRET")
        except ValueError:  # binascii.Error
            ap.error("RECEIVER_WEBHOOK_SECRET starts with whsec_ and is not base64")
    if not any(os.environ.get(name) for name in TOKENS.values()):
        ap.error(f"set {' or '.join(TOKENS.values())}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(_run(args, secret, os.environ))
    except LoomError as e:  # a refused token or namespace: retrying changes nothing
        log.error("Loom refused the receiver: %s", e)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

How it works:

- **The handler only queues.** A verified notice's finished events (`done`, `failed`,
  `wont_do`) go into the SQLite file and the answer is 204 at once; `drain` posts from
  the file. Neither GitHub nor Linear takes an idempotency key for a comment, so a post
  made inside the handler and cut off by Loom's 10-second limit would be made again when
  Loom delivers the notice again.
- **It keys on the event, not the notice.** `webhook-id` is the batch's last seq, and a
  failed delivery is read again from the last acknowledged seq. A batch that grew while
  it failed comes back under a new id and repeats its earlier events. The file's
  `(inbox, seq)` key queues each event once, as long as the file is kept across
  restarts.
- **One comment per finished event**: the task's title and status, the outcome's
  `summary` when it is text, else the outcome as JSON, and the reason a task failed or
  was declined, each cut to 1,000 characters, then a last line
  `loom-task: <task id> event <seq>`. Never the brief.
- **What it skips**, with a log line that says why: a task the token cannot read, an
  `origin` that is not an issue address, a task no longer in the event's status (it was
  reopened), a `disclosure` above `--max-disclosure`, a task that finished more than five
  minutes before the receiver's file was created, and a host whose token is not set. A
  receiver pointed at an inbox with a history posts nothing for that history.
- **A failed post** (a refusal, or no answer) is tried again after 1 minute, then 2, 4,
  8 and 16 minutes, and is left as `failed` in the file after the sixth try. A post whose
  answer was lost may appear twice; its last line names the event.
- **The log** names the task id, the seq, the issue and the HTTP status, never a token,
  the secret or the comment.

## Run it

Poll mode needs no public address, so it is the mode to try first. On the
[quickstart](../getting-started/quickstart.md) stack, set `LOOM_BASE_URL=http://localhost:7777`
and `LOOM_ORG=dev`, pass `--namespace local`, and leave `LOOM_API_KEY` unset.

```console
$ export LOOM_BASE_URL=https://loom.example.com LOOM_API_KEY=<loom token> LOOM_ORG=acme
$ export GITHUB_TOKEN=<github token> LINEAR_API_KEY=<linear api key>
$ python examples/task_result_receiver.py --namespace my-team --poll --inbox ci-bot
```

Webhook mode takes the notices of every inbox registered with its address:

```console
$ export RECEIVER_WEBHOOK_SECRET=<the value of LOOM_WEBHOOK_SECRET_ACME__RESULTS>
$ python examples/task_result_receiver.py --namespace my-team --listen 8080
```

| Option             | Default           | Meaning                                                                 |
| ------------------ | ----------------- | ----------------------------------------------------------------------- |
| `--org`            | `LOOM_ORG`        | The org of the inbox.                                                   |
| `--namespace`      | `LOOM_NAMESPACE`  | The inbox's owner namespace.                                            |
| `--listen PORT`    | none              | Take Loom's notices on this port.                                       |
| `--poll`           | none              | Long-poll `task.updates` for the inbox `--inbox` names instead.         |
| `--db`             | `receiver.sqlite` | The queue file. Keep it across restarts, on a volume in a container.    |
| `--max-disclosure` | `public_ok`       | The most sensitive `disclosure` it posts: `internal` or `confidential`. |

Set only one of `GITHUB_TOKEN` and `LINEAR_API_KEY` when the team uses one tracker.

## Check that it works

Post a task with an `origin`, then claim and finish it as its owner would. A create that
answers `"status": "triage"` (a poster the inbox does not trust yet, or a stack without
auth) needs `loom call task.accept --namespace my-team task_id=<task id>` before the claim.

```console
$ loom call task.create --namespace my-team inbox=ci-bot kind=fix title="Fix the flaky upload test" origin=https://github.com/acme/api/issues/812 disclosure=public_ok
$ loom call task.claim --namespace my-team task_id=<task id>
$ loom call task.complete --namespace my-team task_id=<task id> fence=<fence from the claim> outcome:='{"summary": "Fixed in acme/api#815: the upload waits for the bucket."}'
```

Issue 812 gets one comment, and the receiver logs `posted to github acme/api#812`.

| Symptom                      | Cause                                                                                                                                                   | Fix                                                                                                                          |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| No notice arrives            | The delivery worker does not run.                                                                                                                       | Set `LOOM_TASK_WEBHOOK_DELIVER_ENABLED=true`. `/v1/admin/workers.status` lists `task_webhook_deliver` with its last pass.    |
| Notices are held             | No usable secret: the variable `webhook_secret_ref` names is unset, empty, or a `whsec_` value that is not base64. The server logs this once per inbox. | Set the variable on every Loom server and worker process.                                                                    |
| The receiver answers 401     | Its `RECEIVER_WEBHOOK_SECRET` differs from Loom's value, or the two clocks are more than 5 minutes apart.                                               | Set the same value, and sync the clocks.                                                                                     |
| Loom refuses the address     | Its host resolves to a loopback, private or link-local address. The server logs `webhook: <host> refused`.                                              | Give the receiver a public address, or run it with `--poll`.                                                                 |
| Nothing is posted for a task | Its `disclosure` is above `--max-disclosure`, or its `origin` is not an issue address. The receiver logs which.                                         | Post with `disclosure=public_ok` and a supported `origin`, or run with `--max-disclosure internal` for a private repository. |

## What Loom does not do

- Loom writes nothing to GitHub or Linear and holds no credential that could.
- Loom retries a notice until the receiver acknowledges it. It never retries a post to
  GitHub or Linear: the receiver makes the post and retries it.
- A notice carries no task text. Titles, outcomes and briefs are read with `task.get`, by
  a token that may read the task.

## Related

- [Task inbox](../features/tasks-and-decisions.md#task-inbox): inboxes, tasks, `origin`
  and webhooks.
- [Tracker overview](../features/tracker/overview.md): what Loom reads from GitHub and
  Linear.
- [Grade runs from CI](grade-runs-from-ci.md): write a check's verdict on the runs of a
  session a pipeline started.
