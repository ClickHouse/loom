"""The scope `derived`, a namespace's derived shadow, on a real ClickHouse through the
operations served in this process: `knowledge.vector_search_set` and
`knowledge.vector_search_status` (`server/knowledge/app/vector_search_option.py`), the
status's existence read of the namespace and its shadow (`methods.classes_present`), and
a document search that reads a shadow by its own method (`search._shadow_parts`).

A defect these fail on: a set of a graph or clusters on the scope, of a class no shadow
holds rows of, or of memory's scope, that answers anything but its refusal or writes a
row; a scan's row written anywhere but under the target; a status that leaves out the
scope of a class the shadow holds rows of, lists it for one it holds none of, counts no
rows of a shadow that holds them, shows a viewer its rows or refusals, or names the
shadow; and a document search that serves none of a shadow's chunks to a reader of every
namespace they came from once the shadow's method differs from its target's, or serves
them to a reader of the target alone.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth import namespace_labels
from server.core import ch, instances, label_scope
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."
QUERY = "incident review follow-ups"
DOC = "notes/review.md"


@dataclass
class Served:
    """The operations over HTTP in this process, for one org with a restricted namespace
    `r1` and a target `c`, each name tagged so runs never share them."""

    http: httpx.AsyncClient
    org: str
    r1: str
    c: str
    mint: Any

    def token(self, *namespaces: str, role: str) -> str:
        """A person's token with `role` on `namespaces`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=[role],
                subject=f"{role}-{uuid.uuid4().hex[:6]}@example.com",
                is_service_account=False,
            )
        )

    def bot(self, *namespaces: str) -> str:
        """A writer bot's token on `namespaces`."""
        subject = f"sa:derived-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), subject=subject))

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        r = await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert SHADOW not in r.text, f"{op} named a shadow: {r.text[:400]}"
        return r

    async def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def set(
        self, token: str, cls: str, method: str, *, scope: str = "derived", dry_run: bool = False
    ) -> httpx.Response:
        body = {
            "namespace": self.c,
            "vector_class": cls,
            "scope": scope,
            "method": method,
            "dry_run": dry_run,
        }
        return await self.post(token, "knowledge.vector_search_set", body)

    async def scopes(self, token: str, cls: str | None = None) -> dict[str, dict[str, Any]]:
        """Each listed class's scopes by id, as `<class>/<scope>`."""
        body: dict[str, Any] = {"namespace": self.c}
        if cls:
            body["vector_class"] = cls
        status = await self.ok(token, "knowledge.vector_search_status", body)
        return {
            f"{block['vector_class']}/{s['scope']}": s
            for block in status["classes"]
            for s in block["scopes"]
        }


@pytest.fixture
async def served(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Served]:
    """The real operations, gates, handlers and label scope over HTTP in this process, on
    a server that requires a token, every replica current. It records no read: each
    labelled write here declares its label."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.memory.app import run_reads
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def fleet_state(_ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    async def fleet_at_cached(migration: int) -> bool:
        return True

    async def gate() -> str:
        return "closed"

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(run_reads, "gate", gate)
    # The loader boot installs, with the memory plane's writer rules; put back after.
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)
    tag = uuid.uuid4().hex[:6]
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=_in_process.BASE_URL, timeout=60.0
        ) as http:
            yield Served(
                http, unique_org("derived-scope"), f"r1-{tag}", f"c-{tag}", mint_test_token
            )
    set_current_auth(None)


def _refused(r: httpx.Response, reason: str) -> None:
    assert r.status_code == 422, r.text[:400]
    assert r.json()["detail"]["reason"] == reason, r.text[:400]


async def _conversation_slots(org: str) -> list[tuple[str, str, str]]:
    rows = await ch.get_client().query_all(
        "SELECT namespace, slot, value FROM loom.conversations_vector_state FINAL"
        " WHERE org = {org:String} ORDER BY namespace, slot",
        {"org": org},
    )
    return [(str(r["namespace"]), str(r["slot"]), str(r["value"])) for r in rows]


async def test_the_scope_refuses_what_a_shadow_cannot_serve_and_writes_a_scan_under_the_target(
    served: Served,
) -> None:
    s = served
    admin = s.token(s.c, role="admin")
    # Eight sets, under the op's limit per namespace; the unit cases cover each refusal
    # as a dry run too.
    for cls in ("documents", "memory", "conversations"):
        _refused(await s.set(admin, cls, "hnsw"), "label_predicate")
    _refused(await s.set(admin, "documents", "ivf"), "method_unavailable")
    _refused(await s.set(admin, "memory", "exact"), "scope_not_settable")
    _refused(await s.set(admin, "code", "exact"), "no_derived_scope")
    dry = await s.set(admin, "conversations", "exact", dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    # The shadow holds no rows and no refusal or dry run wrote one: no scope is listed.
    assert "conversations/derived" not in await s.scopes(admin, "conversations")
    assert await _conversation_slots(s.org) == []

    wrote = await s.set(admin, "conversations", "exact")
    assert wrote.status_code == 200, wrote.text[:400]
    assert await _conversation_slots(s.org) == [(s.c, "method/conversations/derived", "exact")]
    derived = (await s.scopes(admin, "conversations"))["conversations/derived"]
    assert (derived["configured"], derived["serving"], derived["source"]) == (
        "exact",
        "exact",
        "override",
    )
    assert set(derived["refused"]) == {"hnsw", "ivf"}
    seen = (await s.scopes(s.token(s.c, role="viewer"), "conversations"))["conversations/derived"]
    assert (seen["configured"], seen["rows"], seen["refused"]) == ("exact", None, {})


async def test_a_shadows_rows_list_its_scopes_and_a_search_reads_it_by_its_own_method(
    served: Served,
) -> None:
    s = served
    bot = s.bot(s.r1, s.c)
    # A bot's write declares where its content came from: `[]` for outside Loom.
    incident = {"namespace": s.r1, "agent": "x", "memory_key": "incident", "value": VALUE}
    await s.ok(bot, "memory.set", {**incident, "labels": []})
    summary = {**incident, "namespace": s.c, "memory_key": "summary", "labels": [s.r1]}
    out = await s.ok(bot, "memory.set", summary)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [s.r1]), out
    page = {"namespace": s.c, "source_uri": DOC, "title": "Review", "content": VALUE}
    out = await s.ok(bot, "knowledge.upsert", {**page, "labels": [s.r1]})
    assert out["input_namespaces"] == [s.r1], out

    # An admin of the target alone reads the shadow's rows of each class it holds.
    admin = s.token(s.c, role="admin")
    listed = await s.scopes(admin)
    for cls in ("documents", "memory"):
        assert (listed[f"{cls}/derived"]["rows"] or 0) > 0, listed[f"{cls}/derived"]
    assert listed["memory/derived"]["reason"] == "memory_scan"
    assert "conversations/derived" not in listed

    # The target reads codes first and its shadow at full precision: a reader of both
    # namespaces is served the shadow's chunk, a reader of the target alone is not.
    for scope, method in (("", "codes_first"), ("derived", "exact")):
        r = await s.set(admin, "documents", method, scope=scope)
        assert r.status_code == 200, r.text[:400]
    both, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")
    asked = {"namespace": s.c, "query": QUERY, "top_k": 10}

    async def served_to(token: str) -> bool:
        out = await s.ok(token, "knowledge.search", asked)
        return any(h.get("source_uri") == DOC for h in out.get("results", []))

    await eventually(lambda: served_to(both), max_wait=30.0, description="the shadow's chunk")
    assert not await served_to(alone)
