"""Re-extract a namespace's memories from its raw evidence.

`loom reextract` reads the message rows `memory.set_from_messages` left in
`loom.memory_evidence` (one row per turn, session-grouped, ordered by write time and
turn index, dated by `observed_at`), rebuilds each session's requests, and replays
them through the live write path of a running server into a TARGET namespace. The
source namespace is never written. The target is a fresh store built by the current
extractor — a new writer model, a sweep revision, a prompt fix — that
`bench/k_curve.py --reuse` can compare with the source before an operator swaps them.
Raw histories are the only source such a rebuild can start from.

Each turn is replayed with the class it was stored with (`Turns.replay_class`), so
copied text is never replayed as Loom's own. Turns an older build stored with no class
are judged by the request that wrote them, which the rows name by no id: the evidence
write stamps one `created_at` on all of a request's turns, so the turns of a session,
agent and user that share it are one request's (`judge_classless`).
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
    SELECT toString(evidence_id) AS eid, session_id, agent, user_id, role, content,
           observed_at, created_at, source_class,
           toInt32OrNull(JSONExtractString(metadata, 'index')) AS idx
    FROM loom.memory_evidence
    WHERE org = {org:String} AND namespace = {ns:String}
      AND source_type = 'message' AND tombstoned_at IS NULL
      AND JSONExtractString(metadata, 'operation') = 'memory.set_from_messages'
    ORDER BY session_id, agent, user_id, created_at, idx
"""

# For each turn `_EVIDENCE_SQL` reads that was stored with no class, the identity of
# each fact linked to it (`loom.memory_belief_sources`) and every class that fact's
# versions held. Tombstoned links and versions count too: a class once held is a class
# the text had. The turns are a subquery, and `links` runs at each use: the statement
# reads the namespace's links twice, plus the versions of the linked facts, found by the
# `memory_id` bloom filter.
_FACT_CLASSES_SQL = """
    WITH links AS (
        SELECT evidence_id, memory_id
        FROM loom.memory_belief_sources
        WHERE org = {org:String} AND namespace = {ns:String}
          AND evidence_id IN (
              SELECT evidence_id FROM loom.memory_evidence
              WHERE org = {org:String} AND namespace = {ns:String} AND source_class = ''
                AND source_type = 'message' AND tombstoned_at IS NULL
                AND JSONExtractString(metadata, 'operation') = 'memory.set_from_messages'
          )
    )
    SELECT toString(l.evidence_id) AS eid, v.session_id AS fact_session,
           v.agent AS fact_agent, v.user_id AS fact_user,
           groupUniqArray(v.source_class) AS classes
    FROM links AS l
    INNER JOIN (
        SELECT memory_id, session_id, agent, user_id, source_class
        FROM loom.memory_versions
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id IN (SELECT memory_id FROM links)
    ) AS v ON v.memory_id = l.memory_id
    GROUP BY l.evidence_id, v.session_id, v.agent, v.user_id
"""


def fact_class(classes: list[str]) -> str:
    """The class turns stored with no class are replayed with: the strictest of the
    `classes` their linked facts held (`strictest_of`, a value outside `SOURCE_CLASSES`
    read as `imported`), and `imported` when no fact is linked."""
    return strictest_of(*classes) if classes else "imported"


def judge_classless(
    rows: list[dict[str, Any]], classes: dict[tuple[str, str, str, str], list[str]]
) -> list[dict[str, Any]]:
    """`rows`, each turn stored with no class given the `fact_class` it replays with and
    whether a fact was found linked to it (`linked`). `classes` holds the classes of the
    facts linked to a turn, by the turn's id and the facts' session, agent and user. The
    turns of a session, agent and user stamped with one `created_at` are one batch: the
    evidence write stamps one per request. A batch is judged whole, by the strictest class
    of the facts of its own identity linked to any of its turns, so a turn that yielded no
    fact takes its request's class; a fact another session's request adopted does not
    count. A batch that repeats a turn index, or holds a turn without one, may be two
    requests written in one second, and each of its turns is judged alone. Pure."""
    batches: dict[tuple[str, str, str, Any], list[dict[str, Any]]] = {}
    for r in rows:
        if not r["source_class"]:
            key = (r["session_id"], r["agent"], r["user_id"], r["created_at"])
            batches.setdefault(key, []).append(r)
    found: dict[str, list[str]] = {}
    for batch in batches.values():
        own = {
            r["eid"]: classes.get((r["eid"], r["session_id"], r["agent"], r["user_id"]), [])
            for r in batch
        }
        idx = [r["idx"] for r in batch]
        if None not in idx and len(set(idx)) == len(idx):
            linked = [c for cs in own.values() for c in cs]
            own = dict.fromkeys(own, linked)
        found |= own
    return [
        r
        if r["source_class"]
        else r | {"fact_class": fact_class(found[r["eid"]]), "linked": bool(found[r["eid"]])}
        for r in rows
    ]


@dataclass
class Turns:
    """A part of one session, replayed in requests cut at the op's ceiling: all of the
    session's turns stored with one class, or a run of consecutive turns stored with no
    class that share one `fact_class`."""

    stored_class: str = ""
    # For turns stored with no class: the `fact_class` each of them has, and how many of
    # them take `imported` because no fact was found linked to their batch.
    fact_class: str = "imported"
    unlinked: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    observed: list[datetime] = field(default_factory=list)

    @property
    def replay_class(self) -> str:
        """The class the replay stores the turns with: the one they were stored with, a
        value outside `SOURCE_CLASSES` read as `imported` (`fenced_class`), and
        `fact_class` for turns stored with none."""
        return fenced_class(self.stored_class) if self.stored_class else self.fact_class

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


@dataclass
class Session:
    """The turns `agent` and `user_id` wrote under `session_id`, in `Turns` parts
    ordered by each one's earliest turn."""

    session_id: str
    agent: str
    user_id: str
    parts: list[Turns] = field(default_factory=list)

    @property
    def messages(self) -> list[dict[str, Any]]:
        return [m for p in self.parts for m in p.messages]

    @property
    def named(self) -> str:
        """The session as the report's lines name it: by its id, agent and user, since
        one id (`-` above all) holds the sessions of several agents and users."""
        return f"{self.session_id} (agent {self.agent}, user {self.user_id})"

    @property
    def dated_by_ingest(self) -> bool:
        """Rows written before session dating carry the ingest minute, not the
        session day: every turn of the session stamped inside one minute, none at
        midnight. Such a session's date is unknown; the replay sends none."""
        observed = [t for p in self.parts for t in p.observed]
        if not observed:
            return True
        if any(t.hour == 0 and t.minute == 0 and t.second == 0 for t in observed):
            return False
        return (max(observed) - min(observed)).total_seconds() < 120


def _earliest(p: Turns) -> datetime:
    return min(p.observed, default=datetime.max)


def sessions_from_rows(rows: list[dict[str, Any]]) -> list[Session]:
    """Group evidence rows into sessions by session id, agent and user, and each
    session's turns into parts: one per stored class, and one per run of consecutive
    turns stored with no class that share the `fact_class` the row carries (`imported`
    when it carries none). Within a part, turns keep the query's order; parts are ordered
    by their earliest turn. A turn's own timestamp is carried when it is not the
    session-day midnight. Pure."""
    by_id: dict[tuple[str, str, str], Session] = {}
    last: dict[tuple[str, str, str], Turns] = {}
    for r in rows:
        content = str(r.get("content") or "")
        if not content.strip():
            continue
        key = (
            str(r.get("session_id") or "-"),
            str(r.get("agent") or "-"),
            str(r.get("user_id") or "-"),
        )
        s = by_id.setdefault(key, Session(*key))
        stored = str(r.get("source_class") or "")
        judged = str(r.get("fact_class") or "imported")
        prev = last.get(key)
        if stored:
            part = next((p for p in s.parts if p.stored_class == stored), None)
        elif prev is not None and not prev.stored_class and prev.fact_class == judged:
            part = prev
        else:
            part = None
        if part is None:
            part = Turns(stored, "imported" if stored else judged)
            s.parts.append(part)
        last[key] = part
        if not stored and not r.get("linked"):
            part.unlinked += 1
        msg: dict[str, Any] = {"role": str(r.get("role") or "user"), "content": content}
        at = r.get("observed_at")
        if isinstance(at, datetime):
            part.observed.append(at)
            if (at.hour, at.minute, at.second) != (0, 0, 0):
                msg["timestamp"] = at.isoformat()
        part.messages.append(msg)
    for s in by_id.values():
        s.parts.sort(key=_earliest)
    return list(by_id.values())


def request_body(
    s: Session, *, org: str, into: str, dates: str = "auto", max_messages: int = 400
) -> list[dict[str, Any]]:
    """The `memory.set_from_messages` requests for one session, in the order of its
    parts: each part's turns cut into 400-message calls (the op's ceiling), each
    declaring the part's `declared_class` when it has one. `dates="auto"` sends each
    part's day unless the session's rows are ingest-dated; `"none"` never sends one."""
    undated = dates == "none" or s.dated_by_ingest
    out: list[dict[str, Any]] = []
    for part in s.parts:
        date = "" if undated else part.observation_date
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
    # Sessions holding turns stored with no class, and of those turns the ones that take
    # `imported` because no fact was found linked to their batch.
    unclassed: int = 0
    unlinked: int = 0
    errors: list[str] = field(default_factory=list)


async def _fact_classes(
    ch: Any, *, org: str, namespace: str
) -> dict[tuple[str, str, str, str], list[str]]:
    """The classes of the facts linked to each turn stored with no class, by the turn's
    id and the facts' session, agent and user (`judge_classless`)."""
    out: dict[tuple[str, str, str, str], list[str]] = {}
    for f in await ch.query_all(_FACT_CLASSES_SQL, params={"org": org, "ns": namespace}) or []:
        key = (str(f["eid"]), str(f["fact_session"]), str(f["fact_agent"]), str(f["fact_user"]))
        out.setdefault(key, []).extend(str(c) for c in f["classes"])
    return out


async def load_sessions(ch: Any, *, org: str, namespace: str) -> list[Session]:
    """The namespace's sessions. Each turn stored with no class carries the `fact_class`
    of its batch (`judge_classless`); a read of the facts' classes that fails gives none,
    so such turns replay as `imported`."""
    rows = list(await ch.query_all(_EVIDENCE_SQL, params={"org": org, "ns": namespace}) or [])
    if any(not r["source_class"] for r in rows):
        try:
            classes = await _fact_classes(ch, org=org, namespace=namespace)
        except Exception as e:  # noqa: BLE001 — the turns replay as `imported`, the strictest class
            print(
                "  the classes of the facts linked to turns stored with no class could not "
                f"be read ({type(e).__name__}): those turns replay as imported",
                file=sys.stderr,
            )
            classes = {}
        rows = judge_classless(rows, classes)
    return sessions_from_rows(rows)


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
        if dates == "none" or s.dated_by_ingest:
            rep.undated += 1
        rep.declared.update({c for p in s.parts if (c := p.declared_class)})
        rep.unclassed += any(not p.stored_class for p in s.parts)
        rep.unlinked += sum(p.unlinked for p in s.parts)
        failed = False
        for body in bodies:
            rep.calls += 1
            if dry_run:
                log(
                    f"  dry-run {s.named}: {len(body['messages'])} messages, "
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
                    rep.errors.append(f"{s.named}: HTTP {r.status_code} {_failure(r)}")
            except Exception as e:  # noqa: BLE001 — one session, not the replay
                failed = True
                rep.failed += 1
                rep.errors.append(f"{s.named}: {type(e).__name__}: {e}")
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
        f"from {source} into {into}; failed {rep.failed} call(s) in "
        f"{rep.failed_sessions} session(s); undated {rep.undated}"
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
            "wrote them): the turns of each request declare the strictest class of the "
            "facts linked to any of them, and imported when none is"
        )
    if rep.unlinked:
        lines.append(
            f"  {rep.unlinked} turn(s) stored with no class declare imported because no "
            "fact was found linked to their request (or to the turn, where one second "
            "holds two requests)"
        )
    lines += [f"  ✗ {e}" for e in rep.errors[:20]]
    return "\n".join(lines)
