"""Re-extract a namespace's memories from its raw evidence.

`loom reextract` reads the message rows `memory.set_from_messages` left in
`loom.memory_evidence` (one row per turn, session-grouped, ordered by the
turn index, dated by `observed_at`), rebuilds each session's
request, and replays it through the live write path of a running server into
a TARGET namespace. The source namespace is never written. The target is a
fresh store built by the current extractor — a new writer model, a sweep
revision, a prompt fix — that `bench/k_curve.py --reuse` can compare with the
source before an operator swaps them. Raw histories are the only source such a
rebuild can start from. Each turn is replayed with the class it was stored with
(`Turns.replay_class`), so copied text is never replayed as Loom's own.
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.clients._http import new_client
from server.core.http_redirects import REDIRECTS, drop_location
from server.memory.domain.provenance import fenced_class, is_declarable, strictest_of

# What the report says of a call answered with a redirect, after its status.
_REDIRECT_NOT_FOLLOWED = (
    "the address answers a redirect, which is not followed: "
    "give --base-url the address it redirects to"
)

_EVIDENCE_SQL = """
    SELECT session_id, agent, user_id, role, content, observed_at, source_class,
           toInt32OrNull(JSONExtractString(metadata, 'index')) AS idx
    FROM loom.memory_evidence
    WHERE org = {org:String} AND namespace = {ns:String}
      AND source_type = 'message' AND tombstoned_at IS NULL
      AND JSONExtractString(metadata, 'operation') = 'memory.set_from_messages'
    ORDER BY session_id, idx, observed_at
"""

# For each session's turns stored with no class, every class the versions of the facts
# linked to them (`loom.memory_belief_sources`) held: only facts of the turns' own session,
# agent and user, which leaves out the facts a request adopted from another session.
# Tombstoned links and versions count too: a class once held is a class the text had.
_FACT_CLASSES_SQL = """
    SELECT t.session_id AS session_id, t.agent AS agent, t.user_id AS user_id,
           groupUniqArray(v.source_class) AS classes
    FROM (
        SELECT evidence_id, session_id, agent, user_id
        FROM loom.memory_evidence
        WHERE org = {org:String} AND namespace = {ns:String}
          AND source_type = 'message' AND tombstoned_at IS NULL AND source_class = ''
          AND JSONExtractString(metadata, 'operation') = 'memory.set_from_messages'
    ) AS t
    INNER JOIN (
        SELECT evidence_id, memory_id
        FROM loom.memory_belief_sources
        WHERE org = {org:String} AND namespace = {ns:String}
    ) AS b ON b.evidence_id = t.evidence_id
    INNER JOIN (
        SELECT memory_id, session_id, agent, user_id, source_class
        FROM loom.memory_versions
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id IN (
              SELECT memory_id FROM loom.memory_belief_sources
              WHERE org = {org:String} AND namespace = {ns:String}
          )
    ) AS v ON v.memory_id = b.memory_id AND v.session_id = t.session_id
          AND v.agent = t.agent AND v.user_id = t.user_id
    GROUP BY t.session_id, t.agent, t.user_id
"""


@dataclass
class Turns:
    """A session's turns stored with one class, in turn order. A request stores all its
    turns with one class, so turns of two classes came from two requests."""

    stored_class: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    observed: list[datetime] = field(default_factory=list)
    # For turns stored with no class: the classes of the facts extracted from them in
    # their own session (`load_sessions`); empty when none is linked.
    fact_classes: list[str] = field(default_factory=list)

    @property
    def replay_class(self) -> str:
        """The class the replay stores the turns with: the one they were stored with, a
        value outside `SOURCE_CLASSES` read as `imported` (`fenced_class`). Turns an
        older build stored with none take the strictest class of the facts extracted from
        them (`strictest_of`), and `imported` when no fact is linked."""
        if self.stored_class:
            return fenced_class(self.stored_class)
        return strictest_of(*self.fact_classes) if self.fact_classes else "imported"

    @property
    def declared_class(self) -> str | None:
        """The `source_class` the replay's requests declare: `replay_class` when a request
        may declare it (`is_declarable`), else none, and a request that declares none
        stores `extracted`, which is Loom's own class as `observed` and `asserted` are."""
        c = self.replay_class
        return c if is_declarable(c) else None

    @property
    def observation_date(self) -> str:
        """The turns' day: the earliest turn's `observed_at` (the session
        date, or the turn's own timestamp)."""
        return min(self.observed).date().isoformat() if self.observed else ""

    @property
    def dated_by_ingest(self) -> bool:
        """Rows written before session dating carry the ingest minute, not the
        session day: every turn stamped inside one minute, none at midnight.
        Such turns' date is unknown; the replay sends none."""
        if not self.observed:
            return True
        if any(t.hour == 0 and t.minute == 0 and t.second == 0 for t in self.observed):
            return False
        return (max(self.observed) - min(self.observed)).total_seconds() < 120


@dataclass
class Session:
    """The turns `agent` and `user_id` wrote under `session_id`, one `Turns` per stored
    class, ordered by each one's earliest turn."""

    session_id: str
    agent: str
    user_id: str
    parts: list[Turns] = field(default_factory=list)

    @property
    def messages(self) -> list[dict[str, Any]]:
        return [m for p in self.parts for m in p.messages]


def _earliest(p: Turns) -> datetime:
    return min(p.observed, default=datetime.max)


def sessions_from_rows(rows: list[dict[str, Any]]) -> list[Session]:
    """Group evidence rows into sessions by session id, agent and user, and each
    session's turns by stored class in turn order. A row without an index keeps its
    query order. A turn's own timestamp is carried when it is not the session-day
    midnight. Pure."""
    by_id: dict[tuple[str, str, str], Session] = {}
    for r in rows:
        key = (
            str(r.get("session_id") or "-"),
            str(r.get("agent") or "-"),
            str(r.get("user_id") or "-"),
        )
        s = by_id.setdefault(key, Session(*key))
        stored = str(r.get("source_class") or "")
        part = next((p for p in s.parts if p.stored_class == stored), None)
        if part is None:
            part = Turns(stored)
            s.parts.append(part)
        content = str(r.get("content") or "")
        if not content.strip():
            continue
        msg: dict[str, Any] = {"role": str(r.get("role") or "user"), "content": content}
        at = r.get("observed_at")
        if isinstance(at, datetime):
            part.observed.append(at)
            if (at.hour, at.minute, at.second) != (0, 0, 0):
                msg["timestamp"] = at.isoformat()
        part.messages.append(msg)
    for s in by_id.values():
        s.parts = sorted((p for p in s.parts if p.messages), key=_earliest)
    return [s for s in by_id.values() if s.parts]


def request_body(
    s: Session, *, org: str, into: str, dates: str = "auto", max_messages: int = 400
) -> list[dict[str, Any]]:
    """The `memory.set_from_messages` requests for one session, in the order of its
    parts: each part's turns cut into 400-message calls (the op's ceiling), each
    declaring the part's `declared_class` when it has one. `dates="auto"` sends the
    part's day unless its rows are ingest-dated; `"none"` never sends one."""
    out: list[dict[str, Any]] = []
    for part in s.parts:
        date = "" if dates == "none" or part.dated_by_ingest else part.observation_date
        # An ingest-minute stamp is not the turn's moment: undated turns are sent as
        # bare messages (sessions_from_rows keeps a timestamp only off midnight).
        msgs = (
            [{k: v for k, v in m.items() if k != "timestamp"} for m in part.messages]
            if not date
            else part.messages
        )
        for i in range(0, len(msgs), max_messages):
            body: dict[str, Any] = {
                "org": org,
                "namespace": into,
                "agent": s.agent,
                "session_id": s.session_id,
                "messages": msgs[i : i + max_messages],
            }
            if s.user_id and s.user_id != "-":
                body["user_id"] = s.user_id
            if date:
                body["observation_date"] = date
            if part.declared_class:
                body["source_class"] = part.declared_class
            out.append(body)
    return out


@dataclass
class Report:
    sessions: int = 0
    messages: int = 0
    calls: int = 0
    # Calls that failed, and the sessions they belong to.
    failed: int = 0
    failed_sessions: int = 0
    undated: int = 0
    # Sessions per class their requests declare.
    declared: Counter[str] = field(default_factory=Counter)
    # Sessions holding turns stored with no class, and those of them with no fact linked
    # to such turns, which declare `imported`.
    unclassed: int = 0
    unlinked: int = 0
    errors: list[str] = field(default_factory=list)


async def load_sessions(ch: Any, *, org: str, namespace: str) -> list[Session]:
    """The namespace's sessions, each part stored with no class given the classes of the
    facts extracted from it (`_FACT_CLASSES_SQL`). A read of those classes that fails
    gives none, so those parts replay as `imported`."""
    params = {"org": org, "ns": namespace}
    sessions = sessions_from_rows(list(await ch.query_all(_EVIDENCE_SQL, params=params) or []))
    unclassed = [(s, p) for s in sessions for p in s.parts if not p.stored_class]
    if not unclassed:
        return sessions
    try:
        rows = await ch.query_all(_FACT_CLASSES_SQL, params=params)
    except Exception:  # noqa: BLE001 — the parts replay as `imported`, the strictest class
        print(
            "  the classes of the facts extracted from turns stored with no class could not "
            "be read: those turns replay as imported",
            file=sys.stderr,
        )
        return sessions
    classes = {
        (str(r["session_id"]), str(r["agent"]), str(r["user_id"])): [str(c) for c in r["classes"]]
        for r in rows or []
    }
    for s, part in unclassed:
        part.fact_classes = classes.get((s.session_id, s.agent, s.user_id), [])
    return sessions


def _failure(r: Any) -> str:
    """What the report says after `HTTP <status>` of an answer outside 2xx: the first
    160 characters of its body, and for a redirect one fixed sentence, because the body
    of a redirect can name another address."""
    return _REDIRECT_NOT_FOLLOWED if r.status_code in REDIRECTS else r.text[:160]


def _hand_over(r: Any, answered: Callable[[object], None]) -> None:
    """Give `answered` the JSON body of one answer; a body that is not JSON is skipped."""
    try:
        body = r.json()
    except ValueError:
        return
    answered(body)


async def replay(
    sessions: list[Session],
    *,
    base_url: str,
    token: str,
    org: str,
    into: str,
    dates: str = "auto",
    concurrency: int = 2,
    dry_run: bool = False,
    client: Any | None = None,
    log: Any = None,
    answered: Callable[[object], None] | None = None,
) -> Report:
    """POST every session's requests to `base_url`: one session's one after another, in
    the order of its parts, and different sessions side by side, `concurrency` calls at
    most. One failure fails that session only (counted, named); the rest continue. A
    call answered with a status outside 2xx failed: a redirect is not followed, nothing
    was written at the address given, and its line holds nothing of the redirect but its
    status (`_failure`). `answered` is called with the JSON body of each 2xx answer, for
    a caller that reports what the answers carry; an answer's body is read only for it,
    and never fails the session."""
    log = log or (lambda s: print(s, file=sys.stderr, flush=True))
    rep = Report()
    sem = asyncio.Semaphore(max(1, concurrency))
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def one(cl: Any, s: Session) -> None:
        bodies = request_body(s, org=org, into=into, dates=dates)
        rep.sessions += 1
        rep.messages += len(s.messages)
        if any("observation_date" not in body for body in bodies):
            rep.undated += 1
        rep.declared.update({c for p in s.parts if (c := p.declared_class)})
        unclassed = [p for p in s.parts if not p.stored_class]
        rep.unclassed += bool(unclassed)
        rep.unlinked += any(not p.fact_classes for p in unclassed)
        failed = False
        for body in bodies:
            rep.calls += 1
            if dry_run:
                log(
                    f"  dry-run {s.session_id}: {len(body['messages'])} messages, "
                    f"date {body.get('observation_date') or '-'}, "
                    f"class {body.get('source_class') or 'extracted'}"
                )
                continue
            try:
                async with sem:
                    r = await cl.post(
                        base_url + "/v1/memory.set_from_messages",
                        json=body,
                        headers=headers,
                        # not a setting: the CLI waits on the server's synchronous replay
                        timeout=600,
                    )
                done = 200 <= r.status_code < 300
                if not done:
                    failed = True
                    rep.failed += 1
                    rep.errors.append(f"{s.session_id}: HTTP {r.status_code} {_failure(r)}")
            except Exception as e:  # noqa: BLE001 — one session, not the replay
                failed = True
                rep.failed += 1
                rep.errors.append(f"{s.session_id}: {type(e).__name__}: {e}")
            else:
                if answered is not None and done:
                    _hand_over(r, answered)
        rep.failed_sessions += failed

    if client is not None:
        await asyncio.gather(*(one(client, s) for s in sessions))
    else:
        async with new_client(event_hooks={"response": [drop_location]}) as cl:
            await asyncio.gather(*(one(cl, s) for s in sessions))
    return rep


def render_report(rep: Report, *, source: str, into: str, dry_run: bool) -> str:
    head = "would replay" if dry_run else "replayed"
    lines = [
        f"{head} {rep.sessions} session(s), {rep.messages} message(s), {rep.calls} call(s) "
        f"from {source} into {into}; failed {rep.failed}; undated {rep.undated}"
    ]
    if rep.undated:
        lines.append(
            "  undated sessions carry ingest-time evidence (rows written before session dating): "
            "their facts are extracted without a session date"
        )
    if rep.declared:
        counts = ", ".join(f"{c} {n}" for c, n in sorted(rep.declared.items()))
        lines.append(f"  sessions declaring a class: {counts}")
    if rep.unclassed:
        lines.append(
            f"  {rep.unclassed} session(s) hold turns stored with no class (an older build "
            "wrote them), which declare the strictest class of the facts extracted from "
            f"them; {rep.unlinked} with no fact linked declare imported"
        )
    lines += [f"  ✗ {e}" for e in rep.errors[:20]]
    return "\n".join(lines)
