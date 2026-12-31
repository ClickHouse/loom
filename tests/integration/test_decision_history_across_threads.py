"""One decision's history across a meeting, a chat thread, a tracker issue and a private
channel, on the real schema, end to end over a scripted model.

A meeting transcript states the decision, and mining records its decision maker and owner
from the turns that say them. A chat thread in the same collection restates it: an edge,
no new row. A tracker issue reopened by a status change, with a comment that moves the
date, changes it: a new version supersedes the first, its quotes cite the comment and the
reopening History turn with who reopened it. A private channel's revision stays its own
decision in its own namespace, linked by `revises`. The assistant's answers on its chat
route, for an asker who reads both namespaces, name the owner from the latest version and
list the versions in the order they were said, the private revision among them, which an
answer to a reader of the team alone never shows. The meeting document lists
its decision, an agent finds the decision and reads its history over MCP, and the person
who reopened the issue, whose tracker account is keyed by their verified email, confirms
it as a participant. A reader of the team's namespace alone reads one decision with its
owner, decision maker and history; a reader of both reads one decision in each.

The model proposes what each source states (`_Script`), and the server checks each quote,
places each candidate and writes each version. Everything runs in this process: the
documents and mining against this process's ClickHouse client, the reads over HTTP and MCP
of the server itself (`_scripted_answer_asgi.served`), with the fleet gates and the link
writers open and the default answer sets standing in for the stored settings. Skips
without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.discussion import Participant
from server.llm.client import LLMResult
from server.llm.fake import FakeLLMClient
from server.memory.domain.decision_extract import DISCUSSION_SYSTEM
from server.memory.domain.lineage import EXTRACTOR_AGENT, quotes_from_json
from tests.integration import _decision_people as people
from tests.integration import _lineage as lineage
from tests.integration import _scripted_answer_asgi as scripted
from tests.integration import _speakers
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# Every source states the same scenario, so each candidate is placed against one key.
SCENARIO = "Phased rollout of the export"
REASON = "The pilot customers need a slow start"
BEN = Participant("Ben Ode", "ben@example.com", "member-ben", email_verified=True)
ANA = Participant("Ana Ruiz", "ana@example.com", "member-ana", email_verified=True)
DANA = "Dana Smith"
DANA_EMAIL = "dana@example.com"
DECIDED = "I decided we go with the phased rollout"
OWNS = "I will own the rollout"
APRIL = "Roll out the export in phases, the first on April 2"
MEETING = (
    (ANA.name, "Next on the agenda is the export rollout."),
    (BEN.name, f"{DECIDED}. {REASON}."),
    (ANA.name, f"{OWNS}, first phase on April 2."),
)
THREAD = ((BEN.name, f"Recap: {DECIDED}. {REASON}."), (ANA.name, "Agreed, first phase on April 2."))
MAY = "Roll out the export in phases, the first on May 4"
MOVED = "We move the first phase to May 4"
MOVED_WHY = "The pilot customers asked for more time"
APPROVED = "I approved the new date"
# The status change that reopened the issue, as its History turn shows it.
REOPENED = "Done → In Progress"
JUNE = "Roll out the export in phases, the first on June 1"
PRIVATE = "For the enterprise pilot we start the first phase on June 1"
PRIVATE_WHY = "Their security review ends in May"
OWNS_PILOT = "I will own the enterprise pilot"
# The thread is said a day after the meeting, the issue two days and the private channel
# three days after it.
ISSUE_AT = lineage.MEETING_START + timedelta(days=2)
DAY_MINUTES = 24 * 60
ASKER = "erin@example.com"
OWNER_QUESTION = "Who owns the phased rollout of the export?"


def _decision(
    outcome: str, evidence: Sequence[str], reason: str, reason_evidence: Sequence[str]
) -> dict[str, Any]:
    """What the model proposes a source states: the shared scenario, `outcome` with its
    quotes, and one reason with its quotes."""
    return {
        "scenario": SCENARIO,
        "outcome": outcome,
        "evidence": list(evidence),
        "reasons": [{"text": reason, "evidence": list(reason_evidence)}],
        "rejected": [],
        "mentions": [],
        "entities": [],
    }


class _Script:
    """The fake model, except that a conversation's read answers one decision, the fields
    of `proposed` over the fake's first: what a model proposes, which the server checks."""

    provider = "fake"
    usage_reporter = ""

    def __init__(self) -> None:
        self.fake = FakeLLMClient()
        self.model = self.fake.model
        self.proposed: dict[str, Any] = {}

    async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
        res = await self.fake.complete(system, user, **kw)
        if not system.startswith(DISCUSSION_SYSTEM[:60]):
            return res
        first = json.loads(res.text)["decisions"][0]
        return replace(res, text=json.dumps({"decisions": [{**first, **self.proposed}]}))


@pytest.fixture
async def scopes(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    """A fresh org, a team's namespace and a private channel's, each in the other's
    default answer set, with this process's client connected, the scripted model, every
    live server past the decision marks and running the link writers."""
    from server.core.ch import get_client
    from server.identity.app import answer_defaults
    from server.knowledge.app import item_links_write
    from server.llm import client
    from server.memory.app import decision_history
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    people.marks(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    team, private = f"plans-{tag}", f"leads-{tag}"

    async def opened(*_: Any) -> bool:
        return True

    async def stored(org: str, namespace: str) -> list[str]:
        return [team, private] if namespace in (team, private) else []

    async def stored_sets(org: str, namespaces: list[str]) -> dict[str, list[str]]:
        return {ns: await stored(org, ns) for ns in namespaces}

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(decision_history, "fleet_at_cached", opened)
    monkeypatch.setattr(answer_defaults, "stored", stored)
    monkeypatch.setattr(answer_defaults, "stored_sets", stored_sets)
    model = _Script()
    monkeypatch.setattr(client, "get_llm_client", lambda: model)
    return unique_org("dhistory"), team, private


def _model() -> _Script:
    """The scripted model the `scopes` fixture put in place."""
    from server.llm import client

    model = client.get_llm_client()
    assert isinstance(model, _Script)
    return model


async def _mine(org: str, namespace: str, uri: str, proposed: dict[str, Any]) -> Any:
    """Mine `uri` with the model proposing `proposed`; the run's report."""
    _model().proposed = proposed
    report = await lineage.extract(org, namespace, uri)
    await v.edges_settled(org)
    return report


async def _chat(org: str, namespace: str, lines: Sequence[tuple[str, str]], days: int) -> str:
    """A chat thread of `lines` in `namespace`, said `days` after the meeting's day."""
    src = _speakers.source(org, namespace, "chat", "slack")
    numbers = [days * DAY_MINUTES + n for n in range(1, len(lines) + 1)]
    return await _speakers.thread(src, "#export rollout", lines, (BEN, ANA), numbers=numbers)


async def _reopened_issue(org: str, namespace: str) -> str:
    """A tracker issue Ana opened and closed and Dana reopened, with Dana's comment that
    moves the date, Ben's approval and Ana's commitment, composed as the tracker's sync
    composes one, each participant's tracker account keyed by their verified email; its
    address."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
    from server.knowledge.domain.kinds.issues import (
        IgnoreLists,
        IssueComment,
        IssueEvent,
        IssueRecord,
        compose_issue,
    )
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.domain.provenance import pipeline_actor

    number = uuid.uuid4().int % 10**6
    uri = f"https://tracker.example.com/acme/export/issues/{number}"

    def event(to: str, frm: str, who: str, who_id: str, hours: int) -> IssueEvent:
        return IssueEvent(
            field="status",
            from_value=frm,
            to_value=to,
            actor=who,
            actor_id=who_id,
            actor_non_human=False,
            at=ISSUE_AT + timedelta(hours=hours),
            url=f"{uri}#history-{hours}",
            event_id=f"h{hours}",
        )

    record = IssueRecord(
        number=f"EXP-{number}",
        title="Export rollout",
        url=uri,
        container_label="Team",
        container="Export",
        state="In Progress",
        labels=(),
        author=ANA.name,
        author_id="user-ana",
        author_non_human=False,
        opened_at=ISSUE_AT,
        body="Tracks the phased rollout of the export.",
        comments=tuple(
            IssueComment(
                author=who,
                author_id=f"user-{who.split()[0].lower()}",
                non_human=False,
                created_at=ISSUE_AT + timedelta(hours=n + 2),
                url=f"{uri}#comment-{n}",
                body=words,
                hidden=False,
            )
            for n, (who, words) in enumerate(
                (
                    (DANA, f"{MOVED}. {MOVED_WHY}."),
                    (BEN.name, f"{APPROVED}."),
                    (ANA.name, f"{OWNS}."),
                ),
                1,
            )
        ),
        events=(
            event("Done", "In Progress", ANA.name, "user-ana", 1),
            event("In Progress", "Done", DANA, "user-dana", 2),
        ),
    )
    composed = compose_issue(record, IgnoreLists(), store_kind="linear")
    assert composed is not None
    emails = {ANA.name: ANA.email, BEN.name: BEN.email, DANA: DANA_EMAIL}
    turn_map = composed.turn_map(topic=record.title, item_time=ISSUE_AT + timedelta(hours=5))
    listed = tuple(
        replace(p, email=emails[p.name], email_verified=True) for p in turn_map.participants
    )
    turn_map = replace(turn_map, participants=listed)
    title = f"{record.number} {record.title}"
    f = {"id": f"issue-{number}", "name": title, "modifiedTime": ISSUE_AT.isoformat()}
    meta = ItemMeta(f["id"], uri, "issue_thread", ISSUE_AT, title)
    item = DiscussionItem(
        meta, title, composed.text, turn_map, {"source_item_type": "issue_thread"}
    )
    src = _speakers.source(org, namespace, "tracker", "linear")
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="markdown")
    return uri


class _Calls:
    """Calls to the server in this process, each under the token it is given."""

    def __init__(self, client: httpx.AsyncClient, org: str, mint: Any) -> None:
        self.client, self.org, self.mint = client, org, mint

    async def person(self, subject: str, namespaces: Sequence[str]) -> str:
        """A token of the signed-in person `subject`, granted read access to `namespaces`:
        an answer reads each namespace on its asker's grant there."""
        admin = self.mint(org=self.org, namespaces=["*"], roles=["org_admin"], subject="ops")
        for ns in namespaces:
            body = {"namespace": ns, "subject": subject, "role": "viewer"}
            await self.http(str(admin), "grants.create", body)
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=["viewer"],
                subject=subject,
                is_service_account=False,
                session_id=uuid.uuid4().hex,
                ttl_seconds=1800,
            )
        )

    async def http(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def mcp(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """The structured result of a `tools/call` of `loom_op` for `op`."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": self.org, **body}}}
        r = await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:500]
        result: dict[str, Any] = r.json()["result"]
        assert result.get("isError") is not True, result
        out: dict[str, Any] = result["structuredContent"]
        return out


def _said(at: Any) -> datetime:
    """`at`, a said time as a read serves it, as an aware UTC time."""
    parsed = at if isinstance(at, datetime) else datetime.fromisoformat(str(at))
    return parsed.replace(tzinfo=parsed.tzinfo or UTC)


async def _a_meeting_states_the_decision(org: str, team: str) -> tuple[str, str]:
    """The meeting's address and the key of the decision mining recorded from it, with
    Ben as its decision maker and Ana as its owner, each from the turn that says it."""
    meeting = await lineage.add_meeting(org, team, (BEN, ANA), said=MEETING)
    proposed = _decision(APRIL, [DECIDED, "first phase on April 2"], REASON, [REASON])
    report = await _mine(
        org,
        team,
        meeting,
        {
            **proposed,
            "decision_maker": {"name": BEN.name, "evidence": DECIDED},
            "owner": {"name": ANA.name, "evidence": OWNS},
        },
    )
    (rec,) = report.records
    assert rec.action == "written", report.records
    recs = await v.records_of(org, team, rec.memory_key)
    first = recs[v.active(recs)]["record"]
    assert (first["decision_maker"], first["decision_maker_basis"]) == (BEN.name, "stated")
    assert (first["owner"], first["owner_basis"]) == (ANA.name, "stated")
    return meeting, rec.memory_key


async def _a_thread_restates_it(org: str, team: str, key: str) -> None:
    """A chat thread of the same collection, a day later, restates the decision: an edge
    naming the version it restates, no new row and no new record."""
    thread = await _chat(org, team, THREAD, 1)
    proposed = _decision(APRIL, [DECIDED, "first phase on April 2"], REASON, [REASON])
    report = await _mine(org, team, thread, proposed)
    assert [(r.memory_key, r.action) for r in report.records] == [(key, "restated")]
    assert list(await lineage.rows(org, team)) == [key]
    recs = await v.records_of(org, team, key)
    edge = (await v.edges_of(org, team, key))[thread]
    assert (edge["stance"], list(edge["record_ids"])) == ("restates", [v.active(recs)])
    assert len(recs) == 1


async def _a_reopened_issue_changes_it(org: str, team: str, key: str) -> str:
    """A tracker issue reopened by Dana, whose comment moves the date, changes the
    decision: a new version, said at the comment, supersedes the first, with Ben as its
    decision maker and Ana as its owner; its quotes cite the reopening History turn with
    Dana as who said it, its time and its link. The issue's address."""
    issue = await _reopened_issue(org, team)
    proposed = _decision(MAY, [MOVED], MOVED_WHY, [MOVED_WHY, REOPENED])
    report = await _mine(
        org,
        team,
        issue,
        {
            **proposed,
            "decision_maker": {"name": BEN.name, "evidence": APPROVED},
            "owner": {"name": ANA.name, "evidence": OWNS},
        },
    )
    assert [(r.memory_key, r.action) for r in report.records] == [(key, "version")]
    recs = await v.records_of(org, team, key)
    current = recs[v.active(recs)]
    assert [r["state"] for r in recs.values()].count("superseded") == 1, recs
    assert current["record"]["outcome"] == MAY
    assert (current["record"]["decision_maker"], current["record"]["owner"]) == (
        BEN.name,
        ANA.name,
    )
    assert _said(current["valid_at"]) == ISSUE_AT + timedelta(hours=3)
    edge = (await v.edges_of(org, team, key))[issue]
    assert edge["stance"] == "changes"
    (event,) = [q for q in quotes_from_json(edge["quotes"]) if q.text == REOPENED]
    assert (event.speaker, event.said_at, event.permalink) == (
        DANA,
        ISSUE_AT + timedelta(hours=2),
        f"{issue}#history-2",
    )
    return issue


async def _a_private_channel_revises_it(org: str, team: str, private: str, key: str) -> None:
    """A chat thread of the private channel's namespace, said last, revises the decision:
    a decision of its own there, under the same key, that owns a `revises` link to the
    team's; the team's decision is unchanged."""
    before = await v.records_of(org, team, key)
    lines = ((BEN.name, f"{PRIVATE}. {PRIVATE_WHY}."), (ANA.name, f"{OWNS_PILOT}."))
    chat = await _chat(org, private, lines, 3)
    proposed = _decision(JUNE, [PRIVATE], PRIVATE_WHY, [PRIVATE_WHY])
    report = await _mine(
        org, private, chat, {**proposed, "owner": {"name": ANA.name, "evidence": OWNS_PILOT}}
    )
    assert [(r.memory_key, r.action) for r in report.records] == [(key, "written")]
    assert await v.records_of(org, team, key) == before
    revised = (await v.links_of(org, private, key))["revises"]
    team_decision = decision_address(team, key)
    assert [to for _, to in revised] == [team_decision], revised


async def _versions(calls: _Calls, token: str, namespace: str, key: str) -> list[dict[str, Any]]:
    """The decision versions `memory.history` serves of the extractor's row at `key` in
    `namespace`, oldest first."""
    body = {"namespace": namespace, "agent": EXTRACTOR_AGENT, "memory_key": key}
    out = await calls.http(token, "memory.history", body)
    return sorted(out["decision_versions"], key=lambda d: _said(d["said_at"]))


def _cite(key: str, version: dict[str, Any]) -> str:
    """The citation of a decision version, by the newest memory version holding it."""
    return f"[memory:{key}@v{version['memory_versions'][-1]}]"


async def _the_assistant_names_the_owner(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    calls: _Calls,
    asker: str,
    scope: tuple[str, str],
    key: str,
) -> None:
    """Asked who owns the rollout, the answer follows the decision's links, reads the
    linked decision, and cites the latest version the asker reads, said in the private
    channel, with its origin, source title, speaker and said time, naming Ana as owner."""
    team, private = scope
    latest = (await _versions(calls, asker, private, key))[-1]
    history = {"memory_key": key, "agent": EXTRACTOR_AGENT}
    read = await scripted.run_case(
        client,
        monkeypatch,
        asker,
        team,
        [
            scripted.Turn(calls=[("loom_memory_chain", {"memory_key": key, "direction": "both"})]),
            scripted.Turn(
                calls=[
                    ("loom_memory_get", {"memory_key": key}),
                    ("loom_memory_get", {"memory_key": key, "namespace": private}),
                ]
            ),
            scripted.Turn(calls=[("loom_memory_history", {**history, "namespace": private})]),
            f"Ana Ruiz owns the rollout {_cite(key, latest)}.",
        ],
        question=OWNER_QUESTION,
        namespaces=[private],
    )
    (cited,) = read.checked["citations"]
    assert (cited["verified"], cited["namespace"], cited["ref"]) == (True, private, key), cited
    said = cited["decision"]
    assert (said["origin"], said["speaker"], said["source_title"]) == (
        "chat",
        BEN.name,
        "#export rollout",
    ), said
    assert _said(said["said_at"]) == _said(latest["said_at"]), said
    assert (said["owner"], said["state"]) == (ANA.name, "current"), said


async def _the_assistant_lists_the_changes(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    calls: _Calls,
    asker: str,
    scope: Sequence[str],
    key: str,
) -> str:
    """Asked how the rollout changed, the answer reads the history of the decision and of
    each linked decision the asker reads, and cites each version: its decision history
    lists them in the order they were said, the superseded one labelled, the issue's
    version said by Dana. Everything the answer showed anyone (`ScriptedAnswer.wire`)."""
    team, *others = scope
    versions = {ns: await _versions(calls, asker, ns, key) for ns in scope}
    histories = [
        ("loom_memory_history", {"memory_key": key, "agent": EXTRACTOR_AGENT, "namespace": ns})
        for ns in scope
    ]
    told = [f"The first phase was April 2 {_cite(key, versions[team][0])}"]
    told.append(f"the reopened issue moved it to May 4 {_cite(key, versions[team][1])}")
    told += [f"the enterprise pilot starts June 1 {_cite(key, versions[ns][0])}" for ns in others]
    read = await scripted.run_case(
        client,
        monkeypatch,
        asker,
        team,
        [
            scripted.Turn(calls=[("loom_memory_chain", {"memory_key": key, "direction": "both"})]),
            scripted.Turn(calls=histories),
            "; ".join(told) + ".",
        ],
        question="How did the export rollout change?",
        namespaces=others,
    )
    assert all(c["verified"] for c in read.checked["citations"]), read.checked["citations"]
    (history,) = read.checked["decision_history"]
    listed = [(h["namespace"], h["state"]) for h in history["versions"]]
    expected = [(team, "superseded"), (team, "current"), *((ns, "current") for ns in others)]
    assert listed == expected, history
    said = [_said(h["said_at"]) for h in history["versions"]]
    assert said == sorted(said), history
    lines = [h["line"] for h in history["versions"]]
    # The meeting stated the first version; the thread only said it again.
    assert lines[0].startswith("Version 1, superseded: Decision, meeting: "), lines
    assert f'said by "{BEN.name}"' in lines[0], lines
    assert lines[1].startswith("Version 2, current: Decision, issue: "), lines
    assert f'said by "{DANA}"' in lines[1], lines
    return read.wire


async def _the_issue_shows_who_reopened_it(
    calls: _Calls, reader: str, team: str, issue: str
) -> None:
    """`knowledge.get` of the issue shows its History after its comments: the reopening as
    an event turn with Dana as who made it, its time and its link."""
    body = {"namespace": team, "source_uri": issue, "include_turns": True}
    got = await calls.http(reader, "knowledge.get", body)
    turns = got["discussion"]["turns"]
    assert [t["turn_kind"] for t in turns] == ["message"] * 4 + ["event"] * 2, turns
    reopened = turns[-1]
    assert (reopened["speaker"], _said(reopened["said_at"]), reopened["permalink"]) == (
        DANA,
        ISSUE_AT + timedelta(hours=2),
        f"{issue}#history-2",
    ), reopened
    said = got["content"][reopened["char_start"] : reopened["char_end"]]
    assert said.startswith(f"{DANA} changed status at ") and said.endswith(REOPENED), said


async def _the_meeting_lists_its_decision(
    calls: _Calls, reader: str, team: str, meeting: str, key: str
) -> None:
    """`knowledge.get` of the meeting with links lists the decision decided in it, a live
    decision node titled with its current outcome."""
    body = {"namespace": team, "source_uri": meeting, "links": {"authority": "all"}}
    graph = (await calls.http(reader, "knowledge.get", body))["graph"]
    seed, decision = graph["nodes"][0]["address"], decision_address(team, key)
    assert (seed, decision, "decided_in") in {
        (e["from"], e["to"], e["relation"]) for e in graph["edges"]
    }, graph
    (node,) = [n for n in graph["nodes"] if n["address"] == decision]
    assert (node["kind"], node["state"], node["title"]) == ("decision", "live", MAY), node


async def _an_agent_reads_it_over_mcp(calls: _Calls, team: str, key: str) -> None:
    """An agent's `loom_op` calls: `decision.precedents` finds the decision with its owner
    and decision maker, and `memory.history` reads its two versions, each with the
    sources that said it."""
    agent = str(calls.mint(org=calls.org, namespaces=[team], roles=["viewer"], subject="planner"))
    # `loom_op` fills `agent` from the caller's identity when the call names none.
    asked = {"namespace": team, "agent": "*", "query": SCENARIO}
    found = await calls.mcp(agent, "decision.precedents", asked)
    (precedent,) = [p for p in found["precedents"] if p["memory_key"] == key]
    assert (precedent["owner"], precedent["decision_maker"]) == (ANA.name, BEN.name), precedent
    body = {"namespace": team, "agent": EXTRACTOR_AGENT, "memory_key": key}
    history = await calls.mcp(agent, "memory.history", body)
    versions = sorted(history["decision_versions"], key=lambda d: _said(d["said_at"]))
    assert [(d["superseded"], d["current"]) for d in versions] == [(True, False), (False, True)]
    origins = [sorted(s["origin"] for s in d["lineage"]) for d in versions]
    assert origins == [["chat", "meeting"], ["issue"]], versions


async def _a_tracker_participant_confirms(calls: _Calls, team: str, key: str) -> None:
    """Dana, who reopened the issue and whose tracker account is keyed by her verified
    email, is offered confirm with read access and confirms as a participant."""
    memory_id = (await lineage.rows(calls.org, team))[key]["memory_id"]
    dana = await calls.person(DANA_EMAIL, [team])
    seen = await calls.http(dana, "memory.get_by_id", {"namespace": team, "memory_id": memory_id})
    assert (seen["review_actions"], seen["caller_participant"]) == (["confirm"], True), seen
    body = {
        "namespace": team,
        "memory_id": memory_id,
        "action": "confirm",
        "if_match_sha256": seen["content_sha256"],
    }
    out = await calls.http(dana, "decision.review", body)
    assert (out["changed"], out["participant"], out["actor"]) == (True, True, f"human:{DANA_EMAIL}")
    assert out["confirmation"]["state"] == "confirmed"


async def _one_record_per_reader_scope(
    calls: _Calls, readers: dict[str, list[str]], key: str
) -> None:
    """Each reader lists one decision in each namespace it reads, the team's with Ana as
    owner, Ben as decision maker and its two versions, and the decision's links reach the
    private channel's decision for a reader of both alone, counting nothing for the
    other."""
    for reader, namespaces in readers.items():
        team, *others = namespaces
        for ns in namespaces:
            body = {"namespace": ns, "agent": "*", "memory_type": "decision"}
            listed = (await calls.http(reader, "memory.list", body))["entries"]
            assert [e["memory_key"] for e in listed] == [key], listed
            if ns == team:
                (row,) = listed
                assert (row["owner"], row["decision_maker"]) == (ANA.name, BEN.name), row
        assert [d["current"] for d in await _versions(calls, reader, team, key)] == [False, True]
        body = {"namespace": team, "memory_key": key, "direction": "both"}
        chain = await calls.http(reader, "memory.chain", body)
        assert sorted({n["namespace"] for n in chain["nodes"] if n.get("namespace")}) == others
        assert chain["not_shown"] == 0, chain


async def test_a_decision_s_history_across_a_meeting_a_thread_an_issue_and_a_private_channel(
    scopes: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when a step's surface shows other than what its source states: a decision
    maker or owner not recorded from the turn that says it, a restatement written as a
    row, a change that does not supersede or does not cite the History turn of who
    reopened the issue, a private revision placed onto the team's decision or not linked
    to it, an answer that names the owner from an older version or lists the versions
    out of said order, a private revision shown to a reader of the team alone, a meeting
    that does not list its decision, an agent that cannot find or read it over MCP, or a
    tracker participant keyed by a verified email who may not confirm it."""
    org, team, private = scopes
    async with scripted.served(monkeypatch) as client:
        calls = _Calls(client, org, mint_test_token)
        await v.readers_also_read(client, mint_test_token, org, private, team, granted={})
        meeting, key = await _a_meeting_states_the_decision(org, team)
        await _a_thread_restates_it(org, team, key)
        issue = await _a_reopened_issue_changes_it(org, team, key)
        await _a_private_channel_revises_it(org, team, private, key)

        both = await calls.person(ASKER, [team, private])
        await _the_assistant_names_the_owner(client, monkeypatch, calls, both, (team, private), key)
        await _the_assistant_lists_the_changes(
            client, monkeypatch, calls, both, (team, private), key
        )
        team_only = await calls.person("vic@example.com", [team])
        alone = await _the_assistant_lists_the_changes(
            client, monkeypatch, calls, team_only, (team,), key
        )
        for trace in (private, "June 1"):
            assert trace not in alone, trace

        await _the_issue_shows_who_reopened_it(calls, team_only, team, issue)
        await _the_meeting_lists_its_decision(calls, team_only, team, meeting, key)
        await _an_agent_reads_it_over_mcp(calls, team, key)
        await _a_tracker_participant_confirms(calls, team, key)

        await _one_record_per_reader_scope(calls, {team_only: [team], both: [team, private]}, key)
