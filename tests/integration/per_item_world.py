"""A derived shadow's rows whose label carries items, in this process over HTTP on a server
that requires a token (`test_write_label_rules.served`).

The org's namespace `eng` holds a mirrored source whose mirror holds two copies: `P`,
whose list names x and l, and `Q`, whose list names x. Bot w's run read `r1`, so each of
its two `memory.set` calls into `eng` is stored in `eng~derived` under one label set
naming `r1`. The fixture stores the label of that set's entries carrying the item set of
`P` under its own id (`labels.record_item_set`, `label_scope.label_identity`, then
`label_sets.insert_set(..., item_set_id=, item_count=)`), as a write that read `P` would
store it, and the two rows again under that label, a version up. x, l and r are people
with a verified email who read `eng` and `r1`, b is a bot that reads both, and `admin` an
admin of every namespace. The cases read the stored rows from ClickHouse, so they skip
under the Postgres authority, as `served` does.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import namespace_labels
from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef, label_identity
from server.knowledge.domain.access_list import AccessList, to_json
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import label_sets
from server.settings import settings
from tests.integration import _mirrored_copy
from tests.integration._resources import grant_rows, register_rows, unique_org
from tests.integration.label_world import labelled_reads  # noqa: F401 — fixture reuse
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    _read,
    served,
)

ENG, R1, AGENT = "eng", "r1", "a"
SHADOW = f"{ENG}~derived"
WRITER = principal_of(Claims("sa:w", token_id="jti-w", is_service_account=True))
PEOPLE = ("x", "l", "r")
# The two rows bot w stores, by key, each with its text.
ROWS = {
    "pricing": "List prices rise four percent next quarter.",
    "roadmap": "The export screen ships before the audit log.",
}


def email(person: str) -> str:
    return f"{person}@example.com"


def set_limits(monkeypatch: pytest.MonkeyPatch, *, recall: str, bulk: str) -> None:
    """The deployment's recall and bulk limits. They bind `eng`, which `P`'s mirror
    mirrors and which sets no limit of its own: the bulk one on a bulk read, the recall
    one on a pack and on a read marked automatic."""
    monkeypatch.setattr(settings, "knowledge_recall_per_item_default", recall)
    monkeypatch.setattr(settings, "knowledge_bulk_per_item_default", bulk)


@dataclass
class PerItemWorld:
    """The org, its tokens by name (x, l and r, the people; b, the bot; `admin`; w, the
    writer), the label set both rows carry and its entries, and the copies `p` and
    `q`."""

    store: Any
    http: httpx.AsyncClient
    org: str
    tokens: dict[str, str]
    label: int
    entries: tuple[str, ...]
    p: _mirrored_copy.MirroredCopy
    q: dict[str, Any]

    @property
    def item_p(self) -> ItemRef:
        return ItemRef(self.p.mirror, self.p.uri)

    @property
    def item_q(self) -> ItemRef:
        return ItemRef(self.p.mirror, str(self.q["source_uri"]))

    async def ok(self, who: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        sent = {"Authorization": f"Bearer {self.tokens[who]}", **headers}
        r = await self.http.post(f"/v1/{op}", json={"org": self.org, **body}, headers=sent)
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def tool(
        self,
        who: str,
        name: str,
        arguments: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        toolset: str = "",
    ) -> dict[str, Any]:
        """The result of `who`'s MCP call of the tool `name` with `arguments`, sent with
        `headers` on a connection of `toolset`, the deployment's default when ''."""
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        sent = {
            "Authorization": f"Bearer {self.tokens[who]}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        url = f"/mcp?toolset={toolset}" if toolset else "/mcp"
        r = await self.http.post(url, json=rpc, headers=sent)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["result"])

    async def call(
        self,
        who: str,
        op: str,
        body: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        mcp: bool = False,
    ) -> dict[str, Any]:
        """`who`'s call of `op` with `body` and `headers` over HTTP, or with `mcp` as a
        `loom_op` tool call, which must succeed: its answer, or the tool's structured one."""
        if not mcp:
            return dict(await self.ok(who, op, body, **(headers or {})))
        call = {"op": op, "arguments": {"org": self.org, **body}}
        result = await self.tool(who, "loom_op", call, headers)
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])

    async def carry(self, items: Sequence[ItemRef]) -> int:
        """Store the label of the rows' entries carrying the item set of `items`, under its
        own id, and the rows again under it, a version up, as a write that read `items`
        would store them; answer the item set's id."""
        item_set = await labels.record_item_set(self.org, items)
        label = label_identity(self.entries, item_set)
        await label_sets.insert_set(
            self.org,
            SHADOW,
            label,
            self.entries,
            actor=WRITER.subject,
            held=None,
            item_set_id=item_set,
            item_count=len(set(items)),
        )
        # The filter sits in a subquery: beside the REPLACE, `label_set_id` names its alias.
        # Search checks the label on the embedding, which a real write updates with the row.
        for table in ("loom.memory", "loom.memory_embeddings"):
            await self.store.execute(
                f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
                " {label:UInt64} AS label_set_id) FROM (SELECT * FROM "
                f"{table} FINAL WHERE org = {{org:String}} AND namespace = {{shadow:String}}"
                " AND label_set_id = {held:UInt64})",
                {"org": self.org, "shadow": SHADOW, "label": label, "held": self.label},
            )
        self.label = label
        namespace_labels.drop_shadow_sets(self.org, SHADOW)
        return item_set

    async def plain(self, *ids: int) -> None:
        """Store the label sets `ids` in the shadow, with the rows' entries and no items:
        sets no row carries, which every reader of the entries reads."""
        for label_set_id in ids:
            await label_sets.insert_set(
                self.org, SHADOW, label_set_id, self.entries, actor=WRITER.subject, held=None
            )
        namespace_labels.drop_shadow_sets(self.org, SHADOW)

    async def supersede_p(self) -> None:
        """Write `P`'s row again, superseded, as a sync that found its document gone."""
        before = self.p.row
        self.p.row = {**before, "version": before["version"] + 1, "superseded_at": naive_utc_now()}
        await self.store.insert("loom.documents", [self.p.row])


async def add_people(store: Any, org: str) -> None:
    """x, l and r: each with a verified email and a viewer grant on `eng` and `r1`."""
    now = naive_utc_now()
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(
        store,
        [
            {**account, "namespace": f"home-{p}", "owner_email": p, "contact_email": email(p)}
            for p in PEOPLE
        ],
    )
    await grant_people(store, org, PEOPLE, role="viewer", version=1)


async def grant_people(
    store: Any, org: str, people: Sequence[str], *, role: str, version: int
) -> None:
    """Give the named people the same grant in both namespaces the label checks."""
    granted = {
        "status": "active",
        "granted_at": naive_utc_now(),
        "granted_by": "ops",
        "revoked_at": None,
    }
    await grant_rows(
        store,
        [
            {"org": org, "namespace": ns, "subject": p, "role": role, "version": version, **granted}
            for p in people
            for ns in (ENG, R1)
        ],
    )


@pytest_asyncio.fixture
async def per_item(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
) -> PerItemWorld:
    store, http = served
    org = unique_org("per-item")
    await add_people(store, org)
    p = await _mirrored_copy.install(
        org, ENG, "# Pricing\n\nThe price list.\n", AccessList(emails=(email("x"), email("l")))
    )
    q = await _mirrored_copy.document(
        org,
        p.mirror,
        f"gdrive:roadmap#{p.source}",
        "# Roadmap\n\nThe plan.\n",
        title="Roadmap",
        access_json=to_json(AccessList(emails=(email("x"),))),
        tags=("source-id:" + p.source,),
    )
    person = {"roles": ["viewer"], "is_service_account": False, "first_party": True}
    tokens = {
        who: mint_test_token(
            org=org,
            namespaces=[ENG, R1],
            subject=who,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            **person,
        )
        for who in PEOPLE
    }
    tokens["b"] = mint_test_token(org=org, namespaces=[ENG, R1], roles=["viewer"], subject="sa:b")
    tokens["admin"] = mint_test_token(org=org, namespaces=["*"], roles=["admin"], subject="sa:ops")
    tokens["w"] = mint_test_token(org=org, namespaces=[ENG], roles=["writer"], subject="sa:w")
    world = PerItemWorld(store, http, org, tokens, 0, (), p, q)
    await run_reads.begin(org, "w0", WRITER)
    await _read(org, "run:w0", WRITER, R1)
    for key, text in ROWS.items():
        body = {
            "namespace": ENG,
            "agent": AGENT,
            "memory_key": key,
            "value": text,
            "wait_for_verdict": True,
        }
        wrote = await world.ok("w", "memory.set", body, **{"X-Loom-Run-Id": "w0"})
        assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [R1]), wrote
    stored = await store.query_all(
        "SELECT DISTINCT m.label_set_id AS id, s.input_namespaces AS entries"
        " FROM loom.memory AS m FINAL INNER JOIN loom.label_sets AS s FINAL"
        " ON s.org = m.org AND s.namespace = m.namespace AND s.label_set_id = m.label_set_id"
        " WHERE m.org = {org:String} AND m.namespace = {shadow:String}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": org, "shadow": SHADOW},
    )
    assert len(stored) == 1, stored
    world.label, world.entries = int(stored[0]["id"]), tuple(stored[0]["entries"])
    await world.carry([world.item_p])
    return world
