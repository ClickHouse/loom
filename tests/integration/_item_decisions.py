"""Decisions mined from a namespace's per-item copies, in this process over HTTP and MCP on a
server that requires a token (`test_write_label_rules.served`), with the fake model and
every fleet gate open.

The org's namespace `eng` holds a mirrored source whose mirror holds two copies that state
one decision in the same words: `A`, whose list names x and comes from channel CA, and
`B`, whose list names l and comes from channel CB. `items` mines each as the source sync
worker mines it (`_lineage.extract`), so the mirror holds one decision per list origin;
`unmined` leaves that to the case (`ItemDecisions.mine`), and `installed` builds it with
the source's kind options and the copies' writer a case asks for; `readers` builds the org
and its tokens alone, for a case that writes its own copies. x, l and r are people with a
verified email who read `eng`, b is a bot that reads it, `writer` a bot that writes it,
and `admin` an admin of every namespace. `ItemDecisions.writer` gives x a writer grant on
`eng` and a token of one sign-in session (`xw`), whose writer identity key holds the items
x's reads with it record, which attribute x's writes with it. The cases read the stored
rows from ClickHouse, so they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core.datetimes import naive_utc_now
from server.knowledge.domain.access_list import AccessList, to_json
from tests.integration import _lineage, _mirrored_copy
from tests.integration import _versions as v
from tests.integration._resources import unique_org
from tests.integration.per_item_world import ENG, add_people, email, grant_people
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    served,
)

# The list origins of the two copies: the channels whose lists they carry.
CA, CB = "C0ITEMAAAA", "C0ITEMBBBB"
# The mirrored source's name.
SOURCE = "mirrored"
# A terms attestation: a Drive source that holds one keeps its copies as any source, so it
# is not rolling and may mine.
ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}
# What every read asks: the outcome both copies state, then its reason, the two sentences
# the fake model reads one decision from.
QUERY = v.THREE
TEXT = f"{v.THREE} {v.REASON}\n"


# Each read over HTTP and as an MCP tool call.
TRANSPORTS = [pytest.param(False, id="http"), pytest.param(True, id="mcp")]
# The sign-in session of x's writer token (`ItemDecisions.writer`).
SESSION = "s-item-decisions-writer"
# The agent x's writes go under.
NOTES = "notes"


def access(person: str, origin: str) -> str:
    """A copy's stored list: `person` alone, carried from the channel `origin`."""
    return to_json(AccessList(emails=(email(person),), origin=origin))


def settled(answer: Any) -> Any:
    """`answer` without what differs between two reads of the same rows: the timings and
    the request id."""
    if isinstance(answer, dict):
        return {
            k: settled(v)
            for k, v in answer.items()
            if k not in ("ms", "request_id") and not k.endswith("_ms")
        }
    if isinstance(answer, list):
        return [settled(v) for v in answer]
    return answer


async def mirror_decisions(store: Any, org: str, mirror: str) -> dict[str, dict[str, Any]]:
    """The live decisions of `mirror` by key: each row's user and label columns and its
    active record."""
    rows = await store.query_all(
        "SELECT m.memory_key AS key, m.user_id AS user_id, m.label_set_id AS label_set_id,"
        " m.input_namespaces AS input_namespaces, r.record_json AS record"
        " FROM loom.memory AS m FINAL INNER JOIN loom.memory_records AS r FINAL"
        " ON r.org = m.org AND r.namespace = m.namespace AND r.memory_key = m.memory_key"
        " WHERE m.org = {org:String} AND m.namespace = {mirror:String}"
        " AND m.memory_type = 'decision' AND m.tombstoned_at IS NULL"
        " AND r.status = 'active'"
        " SETTINGS select_sequential_consistency = 1",
        {"org": org, "mirror": mirror},
    )
    return {
        str(r["key"]): {
            "user_id": r["user_id"],
            "label_set_id": int(r["label_set_id"]),
            "input_namespaces": list(r["input_namespaces"]),
            **json.loads(r["record"]),
        }
        for r in rows
    }


@dataclass
class Readers:
    """The org and its tokens by name."""

    store: Any
    http: httpx.AsyncClient
    org: str
    tokens: dict[str, str]

    async def call(
        self,
        who: str,
        op: str,
        body: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        mcp: bool = False,
    ) -> dict[str, Any]:
        """`who`'s call of `op` with `body` over HTTP, or with `mcp` as a `loom_op` tool
        call, which must succeed: its answer, or the tool's structured one."""
        if mcp:
            routed = {"op": op, "arguments": {"org": self.org, **body}}
            return await self.tool(who, "loom_op", routed, headers)
        sent = {"Authorization": f"Bearer {self.tokens[who]}", **(headers or {})}
        r = await self.http.post(f"/v1/{op}", json={"org": self.org, **body}, headers=sent)
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def tool(
        self,
        who: str,
        name: str,
        arguments: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        toolset: str = "",
    ) -> dict[str, Any]:
        """`who`'s MCP call of the tool `name` with `arguments`, on `toolset` when named,
        which must succeed: the tool's structured answer."""
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {self.tokens[who]}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        query = f"?toolset={toolset}" if toolset else ""
        r = await self.http.post(f"/mcp{query}", json=rpc, headers=headers)
        assert r.status_code == 200, r.text[:400]
        result = dict(r.json()["result"])
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])

    async def memory(self, who: str, *, mcp: bool = False, **body: Any) -> dict[str, Any]:
        """The memory section of `who`'s `search.query` of `eng` for QUERY."""
        sent = {"namespace": ENG, "query": QUERY, "sections": ["memory"], **body}
        return dict((await self.call(who, "search.query", sent, mcp=mcp))["memory"])

    async def precedents(self, who: str, *, mcp: bool = False, **body: Any) -> dict[str, Any]:
        """`who`'s `decision.precedents` of `eng` for QUERY, of every writer: over MCP the op
        otherwise reads the connection's own agent's decisions alone."""
        sent = {"namespace": ENG, "query": QUERY, "top_k": 5, "agent": "*", **body}
        return await self.call(who, "decision.precedents", sent, mcp=mcp)


@dataclass
class ItemDecisions(Readers):
    """The readers, the mirror and the copies `a` and `b` (its row)."""

    a: _mirrored_copy.MirroredCopy
    b: dict[str, Any]

    @property
    def mirror(self) -> str:
        return self.a.mirror

    async def writer(self, mint_test_token: Any) -> None:
        """Give x a writer grant on `eng` and a token of it from the sign-in session
        `SESSION` (`xw`), whose writer identity key holds what x's reads with it record."""
        await grant_people(self.store, self.org, ["x"], role="writer", version=2)
        self.tokens["xw"] = mint_test_token(
            org=self.org,
            namespaces=[ENG],
            roles=["writer"],
            subject="x",
            is_service_account=False,
            session_id=SESSION,
            first_party=True,
        )

    async def beside(self, uri: str, *people: str) -> None:
        """Write a copy of the source at `uri` in the mirror that states no decision, under
        a list naming `people`, unmined."""
        await _mirrored_copy.document(
            self.org,
            self.mirror,
            f"{uri}#{self.a.source}",
            "# Hiring\n\nThe hiring plan for the next quarter.\n",
            title="Hiring",
            access_json=to_json(AccessList(emails=tuple(email(p) for p in people))),
            tags=("source-id:" + self.a.source,),
            actor=str(self.b["actor"]),
        )

    async def got(self, who: str, key: str) -> bool:
        """Whether `who`'s `memory.get` of `key` in `eng`, under the agent `NOTES`, serves
        it, asked for every row `who`'s access admits."""
        body = {"namespace": ENG, "agent": NOTES, "memory_key": key, "include_per_item": True}
        return bool((await self.call(who, "memory.get", body))["found"])

    async def decisions(self) -> dict[str, dict[str, Any]]:
        """The mirror's live decisions by key (`mirror_decisions`)."""
        return await mirror_decisions(self.store, self.org, self.mirror)

    async def scope_links(self) -> list[dict[str, Any]]:
        """The org's live links between decisions of two scopes (`restates`, `revises`)."""
        rows = await self.store.query_all(
            "SELECT relation, from_address, to_address FROM loom.item_links FINAL"
            " WHERE org = {org:String} AND relation IN ('restates', 'revises') AND removed = 0"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.org},
        )
        return [dict(r) for r in rows]

    async def item_reads(self) -> list[str]:
        """The items the org's recorded reads name: the entry a read of a per-item copy
        records for a later write to be attributed to."""
        rows = await self.store.query_all(
            "SELECT item FROM loom.run_reads WHERE org = {org:String} AND item != ''"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.org},
        )
        return [str(r["item"]) for r in rows]

    async def mine(self) -> None:
        """Mine both copies into the mirror, as the source sync worker does."""
        for uri in (self.a.uri, str(self.b["source_uri"])):
            await _lineage.extract(self.org, self.mirror, uri)

    async def relist(self, person: str) -> None:
        """Write `A` again with a list naming `person` alone, as its next sync does."""
        row = self.a.row
        self.a.row = {**row, "version": row["version"] + 1, "access_json": access(person, CA)}
        self.a.row["ingested_at"] = naive_utc_now().replace(microsecond=0)
        await self.store.insert("loom.documents", [self.a.row])

    async def restated(self, uri: str, person: str, origin: str) -> dict[str, Any]:
        """Write a copy of the source at `uri` in the mirror stating the decision again,
        under a list naming `person` alone carried from the channel `origin`, and mine it
        as the sync worker does, for no caller; its row."""
        from server.auth.context import set_current_auth

        row = await _mirrored_copy.document(
            self.org,
            self.mirror,
            uri,
            TEXT,
            title="Restated later",
            access_json=access(person, origin),
            tags=("source-id:" + self.a.source,),
            actor=str(self.b["actor"]),
        )
        set_current_auth(None)  # a request's caller reads no mirror
        await _lineage.extract(self.org, self.mirror, uri)
        return row

    async def delete_upstream(self, row: dict[str, Any]) -> None:
        """Write the copy `row` again, superseded, as a sync that found its item gone."""
        gone = {**row, "version": row["version"] + 1, "superseded_at": naive_utc_now()}
        await self.store.insert("loom.documents", [gone])

    async def cascade(self) -> None:
        """One sweep of the mirror by the decision cascade, as the lineage worker runs it,
        for no caller."""
        from server.auth.context import set_current_auth
        from server.memory.app import decision_cascade

        set_current_auth(None)
        await decision_cascade.cascade_namespace(self.org, self.mirror, [self.mirror], Counter())

    async def record(self, key: str) -> dict[str, Any]:
        """The active record of the mirror's decision at `key`, its row tombstoned or not:
        its id and its fields."""
        (row,) = await self.store.query_all(
            "SELECT toString(record_id) AS record_id, record_json FROM loom.memory_records FINAL"
            " WHERE org = {org:String} AND namespace = {mirror:String}"
            " AND memory_key = {key:String} AND status = 'active'"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.org, "mirror": self.mirror, "key": key},
        )
        return {"record_id": row["record_id"], **json.loads(row["record_json"])}


@pytest_asyncio.fixture
async def unmined(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> ItemDecisions:
    return await installed(served, mint_test_token, monkeypatch)


async def readers(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Readers:
    """A new org whose people and bots read `eng`, each with a token, on a server that
    mines with the fake model, chosen on purpose, with every fleet gate open."""
    from server.core import instances
    from server.settings import Settings, settings

    async def every_live_build(migration: int) -> bool:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(instances, "fleet_at_cached", every_live_build)
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    # The fake embedder's similarities are trigram overlaps: no read rests on a floor.
    monkeypatch.setattr(settings, "memory_search_min_similarity", 0.0)
    v.open_gates(monkeypatch)
    store, http = served
    org = unique_org("item-decisions")
    await add_people(store, org)
    person = {"roles": ["viewer"], "is_service_account": False, "first_party": True}
    tokens = {
        who: mint_test_token(
            org=org,
            namespaces=[ENG],
            subject=who,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            **person,
        )
        for who in ("x", "l", "r")
    }
    tokens["b"] = mint_test_token(org=org, namespaces=[ENG], roles=["viewer"], subject="sa:b")
    tokens["writer"] = mint_test_token(org=org, namespaces=[ENG], roles=["writer"], subject="sa:w")
    tokens["admin"] = mint_test_token(org=org, namespaces=["*"], roles=["admin"], subject="sa:ops")
    return Readers(store, http, org, tokens)


async def installed(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind_options: Mapping[str, Any] | None = None,
    actor: str = "",
) -> ItemDecisions:
    """The world, unmined: its source registered with `kind_options`, and both copies
    written as `actor`."""
    w = await readers(served, mint_test_token, monkeypatch)
    a = await _mirrored_copy.install(
        w.org,
        ENG,
        TEXT,
        AccessList(emails=(email("x"),), origin=CA),
        name=SOURCE,
        actor=actor,
        kind_options=dict(kind_options or {}),
    )
    b = await _mirrored_copy.document(
        w.org,
        a.mirror,
        f"gdrive:restated#{a.source}",
        TEXT,
        title="Restated",
        access_json=access("l", CB),
        tags=("source-id:" + a.source,),
        actor=actor,
    )
    return ItemDecisions(w.store, w.http, w.org, w.tokens, a, b)


@pytest_asyncio.fixture
async def items(unmined: ItemDecisions) -> ItemDecisions:
    await unmined.mine()
    return unmined
