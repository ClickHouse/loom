"""Per-item decisions as the mining worker leaves them, for the cases of a collection's
reads and of its orphaned decisions: a collection whose mirrored source holds one copy
under an access list naming x, its sections (two by default) mined in this process with the
fake model into the collection's mirror, so each decision's record carries its list origin
(`scope`) and the copy as the item it governs from (`origin_item`), and the callers of the
real operations over HTTP and MCP in this process (`served`).

The callers, each a person with a verified email unless named otherwise: x, a writer of the
collection the list names; r, a viewer of the collection it does not name; a, an admin of
the collection it does not name; o, an admin of another collection; b, a service token that
reads the collection.

`orphan` hands every decision to no item, as the cascade's governing-item handoff does once
the copy leaves every read with no other item of its list left
(`decision_governing.reassign`), and `relist` hands it back to the copy, as that handoff
does once a presenter lists it again; `cascade_pass` is one decision cascade pass over the
mirror. Each runs with no caller, as the workers do: a mirror opens to no token, so only a
run with none mines there. The records and edges are read and rewritten in ClickHouse, so a
world skips under the Postgres authority.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration import _lineage as lineage
from tests.integration._access_set_mirror import email
from tests.integration._resources import grant_rows, register_rows, unique_org

# An id no namespace holds.
UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True)
class PerItemDecisions:
    """The org, the collection and its mirrored copy, and the per-item decisions mined from
    the copy: each key -> the memory id of its head in the mirror."""

    org: str
    collection: str
    copy: _mirrored_copy.MirroredCopy
    ids: Mapping[str, str]

    @property
    def mirror(self) -> str:
        return self.copy.mirror

    @property
    def keys(self) -> list[str]:
        return sorted(self.ids)


@dataclass(frozen=True)
class Callers:
    """The decisions, the in-process server's client and each caller's token."""

    world: PerItemDecisions
    http: httpx.AsyncClient
    tokens: Mapping[str, str]

    async def post(self, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
        """`who`'s call of `op` with `body` over HTTP, in the world's org."""
        sent = {"Authorization": f"Bearer {self.tokens[who]}"}
        return await self.http.post(f"/v1/{op}", json={"org": self.world.org, **body}, headers=sent)

    async def ok(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`who`'s call of `op` over HTTP, which must succeed: its answer."""
        r = await self.post(who, op, body)
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def rpc(self, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
        """`who`'s `loom_op` tool call of `op` with `body` over MCP, in the world's org."""
        call = {"op": op, "arguments": {"org": self.world.org, **body}}
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": call},
        }
        sent = {
            "Authorization": f"Bearer {self.tokens[who]}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        return await self.http.post("/mcp", json=rpc, headers=sent)

    async def tool(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`who`'s `loom_op` tool call of `op` with `body`, which must succeed: its
        structured answer."""
        r = await self.rpc(who, op, body)
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])


def mining(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake model chosen on purpose, and every live server past the decision marks and
    reading a decision in a mirror through its item's list."""
    from server.memory.app import decision_gates
    from server.settings import Settings, settings
    from tests.integration import _versions

    async def ready() -> bool:
        return True

    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    _versions.open_gates(monkeypatch)
    monkeypatch.setattr(decision_gates, "scope_ready", ready)


async def _people(org: str, grants: Mapping[str, tuple[str, str]]) -> None:
    """Each person of `grants` (name -> (namespace, role)) with a verified email (`email`)
    and that grant."""
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now

    now = naive_utc_now()
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    homes = [
        {**account, "namespace": f"home-{n}", "owner_email": n, "contact_email": email(n)}
        for n in grants
    ]
    await register_rows(get_client(), homes)
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        get_client(),
        [
            {"org": org, "namespace": ns, "subject": n, "role": role, "version": 1} | granted
            for n, (ns, role) in grants.items()
        ],
    )


def _person(mint: Callable[..., str], org: str, name: str, namespace: str, role: str) -> str:
    """A signed-in session of the person `name`, with `role` on `namespace`."""
    return mint(
        org=org,
        namespaces=[namespace],
        roles=[role],
        subject=name,
        is_service_account=False,
        first_party=True,
        session_id=uuid.uuid4().hex,
    )


async def mined(org: str, collection: str, content: str = lineage.DOC) -> PerItemDecisions:
    """The collection's mirrored copy of `content` under a list naming x by its email, and
    its decisions, one a section, mined into the mirror."""
    from server.auth.context import set_current_auth
    from server.knowledge.domain.access_list import AccessList
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.store import memory_rows_by_identity_keys

    set_current_auth(None)
    copy = await _mirrored_copy.install(org, collection, content, AccessList(emails=(email("x"),)))
    keys = await lineage.mine(org, copy.mirror, copy.uri)
    assert len(keys) == content.count("\n## "), keys
    idents = [(org, copy.mirror, EXTRACTOR_AGENT, "-", "-", k) for k in keys]
    heads = await memory_rows_by_identity_keys(idents, sequential=True)
    ids = {row.memory_key: str(row.memory_id) for row in heads.values()}
    assert sorted(ids) == sorted(keys), ids
    return PerItemDecisions(org, collection, copy, ids)


@contextlib.asynccontextmanager
async def served(
    monkeypatch: pytest.MonkeyPatch,
    mint: Callable[..., str],
    label: str,
    content: str = lineage.DOC,
) -> AsyncIterator[Callers]:
    """The callers of a fresh org (`unique_org(label)`) whose collection holds the per-item
    decisions of `content`, two for `lineage.DOC` (`mined`), on the real operations in this
    process."""
    from server.core import pg

    if pg.enabled():
        pytest.skip("the per-item records and edges are read and rewritten in ClickHouse")
    org, tag = unique_org(label), uuid.uuid4().hex[:6]
    collection, other = f"eng-{tag}", f"ops-{tag}"
    grants = {
        "x": (collection, "writer"),
        "r": (collection, "viewer"),
        "a": (collection, "admin"),
        "o": (other, "admin"),
    }
    mining(monkeypatch)
    async with _in_process.served(monkeypatch) as http:
        await _people(org, grants)
        world = await mined(org, collection, content)
        tokens = {name: _person(mint, org, name, ns, role) for name, (ns, role) in grants.items()}
        tokens["b"] = mint(org=org, namespaces=[collection], roles=["viewer"], subject="sa:b")
        yield Callers(world, http, tokens)


async def governing(world: PerItemDecisions) -> dict[str, str]:
    """Each decision's governing item: its active record's `origin_item`, read as written."""
    from server.core.ch import own_write_reads
    from server.memory.app.decisions import parse_record_json
    from server.memory.store import active_decision_records

    with own_write_reads():
        held = await active_decision_records(world.org, world.mirror, world.keys)
    return {
        r.memory_key: str(parse_record_json(r.record_json).get("origin_item") or "") for r in held
    }


async def _handed(world: PerItemDecisions, live: Callable[[tuple[str, str]], bool]) -> None:
    """Every decision handed to the item `decision_governing.reassign` finds governs it
    over its stored edges, the documents `live` answers for live, with no caller."""
    from server.auth.context import set_current_auth
    from server.memory.app import decision_governing
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.store import decision_sources

    set_current_auth(None)
    keys = [(world.mirror, EXTRACTOR_AGENT, "-", "-", k) for k in world.keys]
    held = await decision_sources.edges_of_decisions(world.org, keys)
    edges = {key[4]: of_key for key, of_key in held.items()}
    await decision_governing.reassign(world.org, world.mirror, world.keys, edges, {}, live)


async def orphan(world: PerItemDecisions) -> None:
    """Every decision governed by no item, as once its copy left every read with no other
    item of its list left."""
    await _handed(world, lambda address: False)
    assert set((await governing(world)).values()) == {""}


async def relist(world: PerItemDecisions) -> None:
    """Every decision governed by the copy again, as once a presenter lists it."""
    await _handed(world, lambda address: address == (world.mirror, world.copy.uri))
    assert set((await governing(world)).values()) == {world.copy.uri}


async def cascade_pass(world: PerItemDecisions) -> Counter[str]:
    """One decision cascade pass over the mirror, with no caller; its counts."""
    from server.auth.context import set_current_auth
    from server.memory.app import decision_cascade

    set_current_auth(None)
    counts: Counter[str] = Counter()
    await decision_cascade.cascade_namespace(world.org, world.mirror, [world.mirror], counts)
    return counts


def masked(response: httpx.Response, *names: str) -> tuple[int, str]:
    """The status and body of an answer, its request's id and each of `names` masked, for
    comparing the answer for one address with another's. An MCP answer that found nothing
    names its call's id in its body alone (`request_id`), which is masked too, and so is a
    list's `next_mirror_cursor`, sealed anew on every call."""
    text = response.text
    named = re.findall(r'"request_id":\s*"([^"]+)"', text)
    for rid in filter(None, {response.headers.get("X-Request-ID", ""), *named}):
        text = text.replace(rid, "<id>")
    for cursor in set(re.findall(r'"next_mirror_cursor":\s*"([^"]+)"', text)):
        text = text.replace(cursor, "<cursor>")
    for name in names:
        text = text.replace(name, "<name>")
    return response.status_code, text


def store_parts(response: httpx.Response) -> list[str]:
    """The store parts of an answer's `Server-Timing`, each its name and description, its
    time left out (`ch:3 statements, 12 kB`, `pg:1 statement`): the statements the request
    counted and the bytes they read. None on the answer of a request marked as one that
    read a mirror, which leaves them out."""
    timing = response.headers.get("Server-Timing", "")
    parts = re.findall(r'(?:^|,)\s*(ch|pg);dur=[0-9.]+;desc="([^"]*)"', timing)
    return sorted(f"{name}:{desc}" for name, desc in parts)


__all__ = [
    "UNKNOWN_ID",
    "Callers",
    "PerItemDecisions",
    "cascade_pass",
    "governing",
    "masked",
    "mined",
    "mining",
    "orphan",
    "relist",
    "served",
    "store_parts",
]
