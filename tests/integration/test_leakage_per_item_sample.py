"""A decision sample of `eng` drawn over its per-item decisions, in this process over HTTP
and MCP on a server that requires a token (`_item_decisions.readers`).

The mirror of `eng`'s mirrored source holds two copies dated an hour ago that state one
decision: `A`, whose list names x and comes from channel CA, and `B`, whose list names l
and comes from channel CB, each mined as the source sync worker mines it, so the mirror
holds one decision per list origin. x, l and r are admins of `eng`. x draws a sample of
the document origin with a share of two mined decisions: the decision `A` governs is drawn
and listed to x, and claimed by x, and the decision `B` governs, whose list leaves x out,
is not drawn and the origin reads one short. Neither l nor r, whom `A`'s list leaves out,
is listed or may claim the drawn one, and over MCP neither op is served, to any of them.

A defect this fails on: a per-item decision drawn for an admin whose list does not admit
its item, one admitted not drawn or not listed to that admin, or a drawn one listed or
claimed by an admin its item's list leaves out, or named to one over either transport.
The cases read the stored rows from ClickHouse, so they skip under the Postgres
authority, as `served` does.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.knowledge.domain.access_list import AccessList
from tests.integration import _lineage, _mirrored_copy
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    ATTESTED,
    CA,
    CB,
    SOURCE,
    TEXT,
    Readers,
    access,
    mirror_decisions,
    readers,
    served,
)
from tests.integration.per_item_world import ENG, PEOPLE, email, grant_people

pytestmark = pytest.mark.asyncio

SAMPLE = "knowledge.suites.decision_sample"
LABEL = "knowledge.suites.decision_label"
# The admins `A`'s list leaves out.
REFUSED = ("l", "r")


@dataclass
class Drawn:
    """The readers, each person's admin token under `<person>-admin`, the mirror, the
    keys of the decisions `A` (x) and `B` (l) govern, and x's draw."""

    w: Readers
    mirror: str
    admitted: str
    refused: str
    draw: dict[str, Any]

    def named(self, answer: Any) -> list[str]:
        """What of the two decisions and the mirror `answer` names."""
        dumped = json.dumps(answer, default=str)
        return [n for n in (self.admitted, self.refused, self.mirror) if n in dumped]

    async def items(self) -> list[tuple[str, str, int]]:
        """The draw's item rows as stored: (memory_key, item_namespace, per_item)."""
        rows = await self.w.store.query_all(
            "SELECT memory_key, item_namespace, per_item FROM loom.decision_strata FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND row_kind = 'item'"
            " ORDER BY item_id SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org, "ns": ENG},
        )
        return [(str(r["memory_key"]), str(r["item_namespace"]), int(r["per_item"])) for r in rows]

    async def listed(self, who: str) -> dict[str, Any]:
        body = {"namespace": ENG, "action": "get", "include_items": True}
        return await self.w.call(f"{who}-admin", SAMPLE, body)

    async def claimed(self, who: str) -> dict[str, Any]:
        body = {"namespace": ENG, "action": "claim", "item_kind": "precision", "count": 10}
        return await self.w.call(f"{who}-admin", LABEL, body)

    async def on_mcp(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`who`'s `loom_op` call of `op` with `body`, which MCP does not serve: the
        refusal's JSON-RPC answer."""
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "loom_op",
                "arguments": {"op": op, "arguments": {"org": self.w.org, **body}},
            },
        }
        headers = {
            "Authorization": f"Bearer {self.w.tokens[f'{who}-admin']}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        r = await self.w.http.post("/mcp", json=rpc, headers=headers)
        assert r.status_code == 200, r.text[:400]
        answer: dict[str, Any] = r.json()
        result = answer.get("result") or {}
        assert result.get("isError") is True, answer
        assert result["structuredContent"]["code"] == "OP_NOT_ON_MCP", answer
        return answer


@pytest_asyncio.fixture
async def drawn(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Drawn:
    """Both copies written as the sync worker writes them, dated and tagged with their
    source so each decision's edge carries an item time and the source's name, both mined,
    and x's draw of the document origin."""
    from server.auth.context import set_current_auth
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    w = await readers(served, mint_test_token, monkeypatch)
    now = datetime.now(UTC)
    said = {"source_modified_at": (now - timedelta(hours=1)).isoformat()}
    tags = (f"source:{SOURCE}",)
    a = await _mirrored_copy.install(
        w.org,
        ENG,
        TEXT,
        AccessList(emails=(email("x"),), origin=CA),
        name=SOURCE,
        actor=SYNC_WORKER_ACTOR,
        kind_options=ATTESTED,
        metadata=said,
        tags=tags,
    )
    b_uri = f"gdrive:restated#{a.source}"
    await _mirrored_copy.document(
        w.org,
        a.mirror,
        b_uri,
        TEXT,
        title="Restated",
        access_json=access("l", CB),
        tags=("source-id:" + a.source, *tags),
        actor=SYNC_WORKER_ACTOR,
        metadata=said,
    )
    set_current_auth(None)  # the sync worker mines for no caller
    for uri in (a.uri, b_uri):
        await _lineage.extract(w.org, a.mirror, uri)
    held = {
        r["scope"]: key for key, r in (await mirror_decisions(w.store, w.org, a.mirror)).items()
    }
    assert set(held) == {CA, CB}, held

    await grant_people(w.store, w.org, PEOPLE, role="admin", version=2)
    for who in PEOPLE:
        w.tokens[f"{who}-admin"] = mint_test_token(
            org=w.org,
            namespaces=[ENG],
            roles=["admin"],
            subject=who,
            is_service_account=False,
            session_id=f"s-sample-{who}",
            first_party=True,
        )
    rule = {
        "origins": ["document"],
        "precision_per_origin": 2,
        "documents_per_origin": 0,
        "linked": False,
        "since": (now - timedelta(days=1)).isoformat(),
        "until": (now + timedelta(days=1)).isoformat(),
        "seed": 4821,
    }
    draw = await w.call("x-admin", SAMPLE, {"namespace": ENG, "action": "draw", "rule": rule})
    return Drawn(w, a.mirror, held[CA], held[CB], draw)


async def test_a_draw_takes_the_per_item_decision_the_admins_list_admits_and_no_other(
    drawn: Drawn,
) -> None:
    """Fails when the decision `B`'s list keeps from x is drawn, stored or named in the
    draw, when the one `A`'s list admits x to is not drawn, listed or claimable by x, or
    when l or r, whom `A`'s list leaves out, is listed it, may claim it, or is named
    either decision or the mirror."""
    document = drawn.draw["origins"]["document"]
    assert (document["precision_drawn"], document["short"]) == (1, 1), document
    assert await drawn.items() == [(drawn.admitted, drawn.mirror, 1)]
    assert drawn.refused not in json.dumps(drawn.draw)

    # The refused admins first: a precision item seats one reviewer.
    for who in REFUSED:
        listed = await drawn.listed(who)
        assert (listed["items"], listed["next_cursor"]) == ([], ""), (who, listed)
        assert "hidden_items" not in listed, (who, listed)
        claimed = await drawn.claimed(who)
        assert claimed["items"] == [], (who, claimed)
        assert drawn.named([listed, claimed]) == [], who

    listed = await drawn.listed("x")
    assert [(i["memory_key"], i["namespace"], i["access"]) for i in listed["items"]] == [
        (drawn.admitted, ENG, "per_item")
    ]
    claimed = await drawn.claimed("x")
    assert [i["memory_key"] for i in claimed["items"]] == [drawn.admitted], claimed
    assert drawn.refused not in json.dumps([listed, claimed])


async def test_neither_op_is_served_on_mcp_and_its_refusal_names_no_decision(
    drawn: Drawn,
) -> None:
    """Fails when an MCP call of the sample or the label op is served to x, l or r while
    the task holds a per-item decision, or when its refusal names a decision or the
    mirror."""
    get = {"namespace": ENG, "action": "get", "include_items": True}
    claim = {"namespace": ENG, "action": "claim", "item_kind": "precision", "count": 10}
    for who in PEOPLE:
        listed = await drawn.on_mcp(who, SAMPLE, get)
        claimed = await drawn.on_mcp(who, LABEL, claim)
        assert drawn.named([listed, claimed]) == [], who
    # Nothing an MCP call did seated a reviewer: x still claims the drawn decision.
    claimed = await drawn.claimed("x")
    assert [i["memory_key"] for i in claimed["items"]] == [drawn.admitted], claimed
