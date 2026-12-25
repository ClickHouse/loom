"""Who decided a mined decision, who carries it out and by when, on the real schema: a
meeting decision whose quotes say who decided and who committed to a date is stored with
that decision maker, owner and due date, each `stated`; a decision whose outcome its
speaker only announced stores no decision maker and reads `""`, never `self`, the speaker
kept as its quote's and the sync worker as the row's actor; an issue thread whose head
names one assignee gives that person as owner with basis `field`, a lead a person has yet
to confirm; and a namespace that stores its own decision categories has its
conversations' decisions take one of them.

The model proposes: each test's model is the fake model with the people the test gives
added to every decision it reads from a conversation (`_Proposing`), and the server checks
each quote, so a proposal its quote does not state is dropped. A mined person's person
keys and people tags, which the quoted turn's participant gives, are not covered here.

A defect these fail on: a quoted person dropped or stored with another basis, a due date
read on another day, an announcement stored as a decision, the mining agent stored or read
as the decision maker, an assignee lead stored as stated, a namespace's categories read
from anywhere but its registry row.

Documents and mining run in-process; the categories are set over HTTP. Runs under both
authorities (the `integration-postgres` job names the file). Skips without LOOM_BASE_URL
and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any

import httpx
import pytest

from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.llm.client import LLMResult
from server.llm.fake import FakeLLMClient
from server.memory.api.models_decision import DecisionRow
from server.memory.domain.decision_extract import DISCUSSION_SYSTEM
from server.memory.domain.lineage import EXTRACTOR_AGENT, quotes_from_json
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# Said on a Tuesday: "Friday" is that week's.
FRIDAY = date(2026, 11, 6)
OWNER_QUOTE = "I will write the release notes by Friday"
DECIDED = (
    ("Ben", "I decided we ship the export on Friday."),
    ("Ana Ruiz", f"{OWNER_QUOTE}."),
)
# Dana says what ships and names no one who decided it.
ANNOUNCED = (
    ("Dana", "We ship the export on Friday."),
    ("Ana Ruiz", "The customer demo is on Monday."),
)
# An issue thread as a tracker's document holds it: its head lines, its body, a comment.
ISSUE = (
    "42 Export retries\n"
    "Repository: acme/export\n"
    "State: open\n"
    "Author: Ben\n"
    "Opened: 2026-11-03\n"
    "Assignee: Dana Smith\n\n"
    "We retry the export three times with backoff. A fourth failure pages the on-call.\n"
)
ISSUE_OUTCOME = "We retry the export three times with backoff."


class _Proposing:
    """The fake model, with `fields` set on each decision it reads from a conversation:
    what a model proposes, which the server checks."""

    provider = "fake"
    usage_reporter = ""

    def __init__(self, fields: dict[str, Any]) -> None:
        self.fake, self.fields = FakeLLMClient(), fields
        self.model = self.fake.model

    async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
        res = await self.fake.complete(system, user, **kw)
        if not system.startswith(DISCUSSION_SYSTEM[:60]):
            return res
        reply = json.loads(res.text)
        for decision in reply["decisions"]:
            decision.update(self.fields)
        return replace(res, text=json.dumps(reply))


@pytest.fixture
async def org(ch_client: Any, control_plane_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to). A running server is needed: its
    heartbeat says every live process keeps a decision's people
    (`decision_gates.people_ready`)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("decision-people")


def _propose(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    from server.llm import client

    model = _Proposing(fields)
    monkeypatch.setattr(client, "get_llm_client", lambda: model)


async def _decision(org: str, ns: str, key: str) -> DecisionRow:
    """The decision at `key` as a read serves it, its people fields as stored."""
    from server.memory.app.decision import decisions_at_keys

    await lineage.projected(org, ns)
    return (await decisions_at_keys(org, ns, [key]))[key].row


async def _actor(org: str, ns: str, key: str) -> str:
    """The actor of the extractor's row at `key`, as ClickHouse holds it."""
    from server.core.ch import get_client

    await lineage.projected(org, ns)
    row = await get_client().query_one(
        """SELECT actor FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND user_id = '-' AND session_id = '-' AND memory_key = {key:String}
        LIMIT 1""",
        {"org": org, "ns": ns, "agent": EXTRACTOR_AGENT, "key": key},
    )
    return str(row["actor"]) if row else ""


async def test_a_quoted_decision_maker_owner_and_due_date_are_stated(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Ben's "I decided" or Ana's "I will ... by Friday" is not stored as
    `stated`, or the due date is not the Friday after the day Ana said it."""
    _propose(
        monkeypatch,
        decision_maker={"name": "Ben", "evidence": "I decided we ship the export on Friday"},
        owner={"name": "Ana Ruiz", "evidence": OWNER_QUOTE},
        due={"text": "Friday", "evidence": OWNER_QUOTE},
    )
    ns = "decided"
    uri = await lineage.add_meeting(org, ns, said=DECIDED)
    (key,) = await lineage.mine(org, ns, uri)
    row = await _decision(org, ns, key)
    people = (row.decision_maker, row.decision_maker_basis, row.owner, row.owner_basis)
    assert people == ("Ben", "stated", "Ana Ruiz", "stated"), row
    assert (row.due, row.due_basis) == (FRIDAY, "stated"), row
    # No list stored: the decision takes the first of the defaults the fake model reads.
    assert row.category == "product", row


async def test_an_announced_decision_names_no_maker_and_never_the_miner(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Dana, who only announced the outcome, is stored as its decision maker,
    or the decision reads the mining agent or `self` as its maker; Dana stays the
    speaker of its quote, and the sync worker its row's actor."""
    _propose(
        monkeypatch,
        decision_maker={"name": "Dana", "evidence": "We ship the export on Friday"},
    )
    ns = "announced"
    uri = await lineage.add_meeting(org, ns, said=ANNOUNCED)
    (key,) = await lineage.mine(org, ns, uri)
    row = await _decision(org, ns, key)
    assert (row.decision_maker, row.decision_maker_basis) == ("", None), row
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert quotes_from_json(edge["quotes"])[0].speaker == "Dana", edge["quotes"]
    assert await _actor(org, ns, key) == SYNC_WORKER_ACTOR


async def test_an_issue_assignee_is_an_owner_lead(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one assignee an issue thread's head names is not its decision's
    owner, or is stored as anything but a `field` lead."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    _propose(
        monkeypatch,
        outcome="retry the export three times with backoff",
        evidence=[ISSUE_OUTCOME],
        reasons=[],
    )
    ns, uri = "issues", "https://tracker.example.com/acme/export/issues/42"
    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=ns,
            source_uri=uri,
            content=ISSUE,
            metadata={"source_item_type": "issue_thread"},
        )
    )
    assert out.written, out
    (key,) = await lineage.mine(org, ns, uri)
    row = await _decision(org, ns, key)
    assert (row.owner, row.owner_basis) == ("Dana Smith", "field"), row
    assert (row.decision_maker, row.due) == ("", None), row


async def test_a_namespace_s_categories_are_the_ones_its_decisions_take(
    org: str,
    monkeypatch: pytest.MonkeyPatch,
    control_plane_url: str,
    mint_test_token: Callable[..., str],
) -> None:
    """Fails when a decision mined from a conversation of a namespace that stores its own
    categories takes one of the defaults, or one not on its list."""
    _propose(monkeypatch)
    ns = "billing-team"
    admin = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["admin"],
        subject="lead@example.com",
        is_service_account=False,
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {admin}"}, timeout=90
    ) as client:
        r = await client.post(
            "/v1/namespace.register",
            json={
                "org": org,
                "namespace": ns,
                "owner_email": "ada@example.com",
                "decision_categories": ["billing", "hiring"],
            },
        )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    assert (await _decision(org, ns, key)).category == "billing"
