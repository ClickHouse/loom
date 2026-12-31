"""Agent findings as links against a running server, over the linked corpus
(`tests/fixtures/linked_corpus.py`), where `eng` and `ops` register the relation
`suspected_cause` and the record schema `finding`, whose records each link the item in
their `item` field to the record, titled with its `summary`.

- A record an agent writes reads as a lead link from its item, attributed to the agent,
  its node the record titled with its summary; the record query finds it under the key
  its address names.
- A namespace admin's confirmation makes the link decided and strong with both asserters;
  erasing the record's user removes the link, and erasing the admin who confirmed removes
  the confirmation alone.
- A finding rewritten to name another item moves its link and drops the confirmation.
- A finding written on a read-only MCP connection is refused and stores nothing; the
  confirmation is not on MCP, and an agent's token is refused it.
- A finding in a namespace the reader cannot read is not shown, a token bounded to one
  user sees no finding, and an admin token bounded to one user cannot confirm.
- A finding whose record carries a removal that lapsed for an admin is hidden from them
  and answers their confirmation as a missing one, while the namespace's other findings
  are shown and confirmed; an admin who holds the removed namespace sees and confirms it.

Skips without LOOM_BASE_URL or LOOM_CH_HOST, on a server of another storage authority
than this process, and on a server that does not check bearers: a confirmation is a
person's."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core.principals import actor_for
from server.knowledge.domain.findings import finding_address, parse_finding_address
from server.knowledge.domain.item_links import agent_asserter, person_asserter
from server.transport.mcp_op import PERSON_DECISION
from tests.fixtures import linked_corpus as corpus
from tests.integration import _erasure_counts as erasure_counts
from tests.integration._consolidation import process_stores
from tests.integration._eventually import eventually
from tests.integration._resources import auth_on, past_rate_limit, unique_org
from tests.integration.test_label_lapse_reads import (
    _ADOPTED_S,
    _ENTRY,
    _removals,
    _skip_under_postgres,
)

RELATION, SCHEMA = "suspected_cause", "finding"
ISSUE_2, ISSUE_3 = corpus.ISSUES[1], corpus.ISSUES[2]
USER = "cy@example.com"
SUMMARY = "The retry loop drops a page."
LINK = {"relation": RELATION, "address_field": "item", "title_field": "summary"}
FIELDS = [
    {"name": "item", "type": "string", "required": True, "identity": True},
    {"name": "summary", "type": "string", "required": True},
]


@dataclass
class Space:
    """The seeded org and its callers: `agent` writes in `eng` and `ops`, `admin` is a
    person who administers `eng`, `org_admin` erases."""

    base: str
    org: str
    mint: Any
    agent_subject: str
    admin_subject: str

    def token(self, subject: str, roles: list[str], **kw: Any) -> str:
        namespaces = kw.pop("namespaces", [corpus.ENG])
        return str(
            self.mint(org=self.org, namespaces=namespaces, roles=roles, subject=subject, **kw)
        )

    @property
    def agent(self) -> str:
        return self.token(self.agent_subject, ["writer"], namespaces=[corpus.ENG, corpus.OPS])

    @property
    def admin(self) -> str:
        return self.token(self.admin_subject, ["admin"], is_service_account=False)

    @property
    def org_admin(self) -> str:
        return self.token("eraser", ["org_admin", "admin"], namespaces=["*"])

    async def call(
        self, token: str, op: str, namespace: str | None = corpus.ENG, **body: Any
    ) -> httpx.Response:
        """POST /v1/<op> in the org, and in `namespace` unless it is None."""
        scope = (
            {"org": self.org} if namespace is None else {"org": self.org, "namespace": namespace}
        )
        payload = {**scope, **body}
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(base_url=self.base, timeout=300) as c:
            return await past_rate_limit(lambda: c.post(f"/v1/{op}", json=payload, headers=headers))

    async def ok(self, token: str, op: str, namespace: str | None = corpus.ENG, **body: Any) -> Any:
        r = await self.call(token, op, namespace, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def write(
        self, item: str, *, key: str = "", namespace: str = corpus.ENG
    ) -> dict[str, Any]:
        """The agent's finding on `item`, declared as read from nothing: the write's answer."""
        body = {**record(item, key), "labels": []}
        out = await self.ok(self.agent, "memory.record.write", namespace, **body)
        return dict(out)

    async def graph(self, token: str, item: str = ISSUE_2) -> dict[str, Any]:
        """`knowledge.get` of `item` in `eng` with every link, as `token`."""
        got = await self.ok(token, "knowledge.get", source_uri=item, links={"authority": "all"})
        return dict(got["graph"])

    async def confirm(self, token: str, finding: dict[str, Any]) -> httpx.Response:
        return await self.call(
            token,
            "knowledge.links.confirm",
            finding=finding["to_address"],
            from_address=finding["from_address"],
        )

    async def erase(self, user: str) -> dict[str, Any]:
        out = await self.ok(
            self.org_admin,
            "erasure.request",
            None,
            scope_type="user_id",
            scope_value=user,
            requester="ops@example.com",
        )
        assert out["status"] == "completed", out
        erasure_counts.withheld(out)
        return dict(out)

    async def census(self, erased: dict[str, Any]) -> dict[str, int]:
        """The census of an erasure as its ledger row keeps it: its receipt withholds it."""
        return await asyncio.to_thread(erasure_counts.ledger_census, None, erased["erasure_id"])


def record(item: str, key: str = "") -> dict[str, Any]:
    """A `memory.record.write` body of a finding on `item`, filed under `USER`."""
    fields = {"item": {"value": item}, "summary": {"value": SUMMARY}}
    body: dict[str, Any] = {"schema_name": SCHEMA, "fields": fields, "agent": "triage"}
    return {**body, "memory_key": key, "user_id": USER, "session_id": "s1"}


def findings(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The `suspected_cause` edges of a graph."""
    return [e for e in graph["edges"] if e["relation"] == RELATION]


def node(graph: dict[str, Any], address: str) -> dict[str, Any]:
    [n] = [n for n in graph["nodes"] if n["address"] == address]
    return dict(n)


def person_rows(ch_client: Any, org: str) -> int:
    """The `item_links` rows of `org` a person asserts."""
    return int(
        ch_client.query(
            "SELECT count() FROM loom.item_links WHERE org = {org:String}"
            " AND startsWith(asserter, 'person:')",
            parameters={"org": org},
        ).result_rows[0][0]
    )


async def seed(base: str, mint: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Space:
    """The linked corpus in a new org, and the relation and schema in `eng` and `ops`."""
    if not await auth_on(base):
        pytest.skip("needs a server that checks bearers (LOOM_AUTH_REQUIRED=true)")
    corpus.open_writers(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    space = Space(base, unique_org("findings"), mint, f"bot-{tag}", f"dana-{tag}@example.com")
    async with process_stores(base):
        await corpus.seed(space.org, ch_client, version=time.time_ns())
    for ns in (corpus.ENG, corpus.OPS):
        owner = space.token(f"owner-{tag}", ["admin"], namespaces=[ns])
        await space.ok(
            owner,
            "namespace.register_ontology",
            ns,
            kind="relation_verb",
            name=RELATION,
            description="A finding names the item it suspects.",
            from_types=["item"],
            to_types=["item:record"],
        )
        await space.ok(owner, "memory_schema.register", ns, name=SCHEMA, fields=FIELDS, link=LINK)
    return space


@pytest.fixture
async def space(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Space:
    return await seed(control_plane_url, mint_test_token, ch_client, monkeypatch)


def reader(space: Space) -> str:
    return space.token("reader@example.com", ["viewer"])


async def test_a_finding_reads_as_a_lead_link_from_the_item_attributed_to_its_agent(
    space: Space,
) -> None:
    out = await space.write(ISSUE_2)
    finding = out["finding"]
    assert (finding["relation"], finding["from_address"]) == (RELATION, ISSUE_2)
    ref = parse_finding_address(finding["to_address"])
    assert ref is not None and ref.namespace == corpus.ENG and ref.schema == SCHEMA
    # The key carries a `:` the address percent-encodes.
    assert ref.memory_key == out["memory_key"] and "%3A" in finding["to_address"]

    graph = await space.graph(reader(space))
    [edge] = findings(graph)
    assert (edge["from"], edge["to"], edge["direction"]) == (ISSUE_2, finding["to_address"], "out")
    assert (edge["basis"], edge["authority"]) == ("inferred", "lead")
    agent = agent_asserter(actor_for(space.agent_subject, is_service_account=True))
    assert edge["asserters"] == [agent]
    shown = node(graph, finding["to_address"])
    assert (shown["kind"], shown["title"], shown["namespace"]) == ("record", SUMMARY, corpus.ENG)

    rows = (
        await space.ok(
            reader(space), "memory.record.query", schema_name=SCHEMA, filters={"item": ISSUE_2}
        )
    )["rows"]
    assert [r["memory_key"] for r in rows] == [ref.memory_key]


async def test_confirm_makes_the_finding_decided_with_both_asserters(space: Space) -> None:
    finding = (await space.write(ISSUE_2))["finding"]
    r = await space.confirm(space.admin, finding)
    assert r.status_code == 200, r.text[:400]
    agent = agent_asserter(actor_for(space.agent_subject, is_service_account=True))
    person = person_asserter(actor_for(space.admin_subject, is_service_account=False))
    assert r.json()["asserters"] == sorted([agent, person]) and r.json()["written"] is True
    again = await space.confirm(space.admin, finding)
    assert again.status_code == 200 and again.json()["written"] is False, again.text[:400]

    [edge] = findings(await space.graph(reader(space)))
    assert (edge["basis"], edge["authority"]) == ("decided", "strong")
    assert sorted(edge["asserters"]) == sorted([agent, person])


async def test_erasing_the_records_user_removes_the_finding_link(space: Space) -> None:
    finding = (await space.write(ISSUE_2))["finding"]
    assert (await space.confirm(space.admin, finding)).status_code == 200
    census = await space.census(await space.erase(USER))
    assert census["loom.item_links"] == census["loom.item_link_ends"] == 0, census
    assert findings(await space.graph(reader(space))) == []


async def test_erasing_the_confirming_admin_removes_the_confirmation(
    space: Space, ch_client: Any
) -> None:
    finding = (await space.write(ISSUE_2))["finding"]
    assert (await space.confirm(space.admin, finding)).status_code == 200
    census = await space.census(await space.erase(space.admin_subject))
    assert census["loom.item_links"] == census["loom.item_link_ends"] == 0, census

    [edge] = findings(await space.graph(reader(space)))
    agent = agent_asserter(actor_for(space.agent_subject, is_service_account=True))
    assert (edge["basis"], edge["authority"], edge["asserters"]) == ("inferred", "lead", [agent])
    assert person_rows(ch_client, space.org) == 0


async def test_a_revised_finding_moves_its_link_and_drops_the_stale_confirmation(
    space: Space,
) -> None:
    first = (await space.write(ISSUE_2, key="retry-loop"))["finding"]
    assert (await space.confirm(space.admin, first)).status_code == 200
    moved = (await space.write(ISSUE_3, key="retry-loop"))["finding"]
    assert moved["to_address"] == first["to_address"] and moved["from_address"] == ISSUE_3

    assert findings(await space.graph(reader(space))) == []
    [edge] = findings(await space.graph(reader(space), ISSUE_3))
    agent = agent_asserter(actor_for(space.agent_subject, is_service_account=True))
    assert (edge["basis"], edge["asserters"]) == ("inferred", [agent])
    # A confirmation of the link as it was answers that the finding changed.
    stale = await space.confirm(space.admin, first)
    assert stale.status_code == 409, stale.text[:400]
    assert stale.json()["detail"]["reason"] == "finding_changed"


async def _mcp(space: Space, token: str, toolset: str, name: str, arguments: Any) -> Any:
    """A `tools/call` of `name` on `?toolset=<toolset>`: its result."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    async with httpx.AsyncClient(base_url=space.base, timeout=60) as c:
        r = await past_rate_limit(
            lambda: c.post(f"/mcp?toolset={toolset}", json=call, headers=headers)
        )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r.json()["result"]


async def test_a_finding_written_on_a_read_only_connection_is_refused_and_stores_nothing(
    space: Space,
) -> None:
    # Each write declares what it read, as `Space.write` does: nothing.
    sent = {"namespace": corpus.ENG, "labels": []}
    write = {"op": "memory.record.write", "arguments": {**sent, **record(ISSUE_2)}}
    stored = await _mcp(space, space.agent, "core", "loom_op", write)
    assert stored["isError"] is False, stored
    at = {"namespace": corpus.ENG, "source_uri": ISSUE_2, "links": {"authority": "all"}}
    fetched = await _mcp(space, space.agent, "readonly", "loom_fetch", at)
    assert fetched["isError"] is False, fetched
    [edge] = findings(fetched["structuredContent"]["graph"])
    assert edge["authority"] == "lead"

    again = {"op": "memory.record.write", "arguments": {**sent, **record(ISSUE_3)}}
    refused = await _mcp(space, space.agent, "readonly", "loom_op", again)
    assert refused["isError"] is True
    assert refused["structuredContent"]["code"] == "UNKNOWN_OP", refused
    rows = (await space.ok(space.agent, "memory.record.query", schema_name=SCHEMA))["rows"]
    assert len(rows) == 1, rows


async def test_confirm_over_mcp_or_by_an_agent_is_refused(space: Space, ch_client: Any) -> None:
    finding = (await space.write(ISSUE_2))["finding"]
    confirm = {"finding": finding["to_address"], "from_address": ISSUE_2}
    op = {"op": "knowledge.links.confirm", "arguments": {"namespace": corpus.ENG, **confirm}}
    hidden = await _mcp(space, space.admin, "all", "loom_op", op)
    assert hidden["isError"] is True
    assert hidden["structuredContent"]["code"] == "OP_NOT_ON_MCP", hidden
    assert hidden["structuredContent"]["instead"].startswith(f"{PERSON_DECISION}: ")

    bot = space.token("admin-bot", ["admin"])
    refused = await space.confirm(bot, finding)
    assert refused.status_code == 403, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "person_only"
    assert person_rows(ch_client, space.org) == 0


async def test_a_finding_in_an_unreadable_namespace_is_not_shown(space: Space) -> None:
    before = await space.graph(reader(space))
    finding = (await space.write(ISSUE_2, namespace=corpus.OPS))["finding"]
    assert finding["to_address"].startswith(f"record:{corpus.OPS}/")

    wide = space.token("ops-reader@example.com", ["viewer"], namespaces=[corpus.ENG, corpus.OPS])
    [edge] = findings(await space.graph(wide))
    assert edge["to"] == finding["to_address"]
    narrowed = await space.graph(reader(space))
    assert narrowed == before
    assert "record:" not in str(narrowed)


async def test_a_narrowed_token_sees_no_finding(space: Space) -> None:
    await space.write(ISSUE_2)
    bounded = space.token("cy-reader", ["viewer"], read_scope="own_user", read_user_id=USER)
    graph = await space.graph(bounded)
    assert not [n for n in graph["nodes"] if n["address"].startswith("record:")], graph
    assert findings(graph) == []


async def test_a_narrowed_admin_token_cannot_confirm(space: Space, ch_client: Any) -> None:
    finding = (await space.write(ISSUE_2))["finding"]
    bounded = space.token(
        space.admin_subject,
        ["admin"],
        is_service_account=False,
        read_scope="own_user",
        read_user_id="someone@example.com",
    )
    refused = await space.confirm(bounded, finding)
    assert refused.status_code == 403, refused.text[:400]
    assert "read scope" in refused.text
    assert person_rows(ch_client, space.org) == 0


def carry_removal(ch_client: Any, org: str, finding: dict[str, Any], entry: str) -> None:
    """A newer version of `finding`'s active record carrying the removal `entry`."""
    ref = parse_finding_address(finding["to_address"])
    assert ref is not None
    ch_client.command(
        "INSERT INTO loom.memory_records SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND schema_name = {schema:String} AND memory_key = {key:String}"
        " AND status = 'active' AND tombstoned_at IS NULL",
        parameters={
            "org": org,
            "ns": ref.namespace,
            "schema": ref.schema,
            "key": ref.memory_key,
            "entry": entry,
        },
    )


@pytest.mark.slow
async def test_a_lapsed_removal_hides_only_the_finding_whose_record_carries_it(
    space: Space, ch_client: Any
) -> None:
    """`eng` holds two findings, one whose record carries a removal that lapsed. An admin of
    `eng` who does not hold the removed namespace is shown no link and no record node of
    that finding, and its confirmation answers as for a finding that does not exist; the
    other finding, whose record carries no entry, is shown to that admin and confirmed. An
    admin who holds the removed namespace sees the hidden finding and confirms it (the
    positive control)."""
    _skip_under_postgres(space.base)
    shown = (await space.write(ISSUE_2, key="shown"))["finding"]
    hidden = (await space.write(ISSUE_3, key="hidden"))["finding"]
    removed = f"r-{uuid.uuid4().hex[:6]}"
    carry_removal(ch_client, space.org, hidden, _ENTRY.format(removed=removed))
    _removals(ch_client, space.org, corpus.ENG, removed)

    async def hidden_from_admin() -> bool:
        return not findings(await space.graph(space.admin, ISSUE_3))

    await eventually(
        hidden_from_admin,
        max_wait=_ADOPTED_S,
        interval=1.0,
        description="the lapsed record hidden",
    )
    assert hidden["to_address"] not in str(await space.graph(space.admin, ISSUE_3))
    unknown = {**hidden, "to_address": finding_address(corpus.ENG, SCHEMA, "none")}
    refused = await space.confirm(space.admin, hidden)
    absent = await space.confirm(space.admin, unknown)
    assert refused.status_code == absent.status_code == 404, refused.text[:400]
    assert refused.json()["detail"] == absent.json()["detail"]

    graph = await space.graph(space.admin)
    [edge] = findings(graph)
    assert edge["to"] == shown["to_address"]
    assert node(graph, shown["to_address"])["title"] == SUMMARY
    confirmed = await space.confirm(space.admin, shown)
    assert confirmed.status_code == 200, confirmed.text[:400]
    assert confirmed.json()["written"] is True

    holder = space.token(
        f"lee-{removed}@example.com",
        ["admin"],
        namespaces=[corpus.ENG, removed],
        is_service_account=False,
    )
    [edge] = findings(await space.graph(holder, ISSUE_3))
    assert edge["to"] == hidden["to_address"]
    held = await space.confirm(holder, hidden)
    assert held.status_code == 200, held.text[:400]
    assert held.json()["written"] is True
