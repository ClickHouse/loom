"""A labelled write's label state in a real ClickHouse: `labels.record_write` stores the
set under the shadow and each removal entry once, with sequential reads seeing them, the
loader reads the set back, and a shadow's condition past the id bound runs as a subquery
of `loom.label_sets`.

The fleet gate over HTTP, with the operations served in this process and the fleet's
answer set by the test: while a live replica lacks the label migration, `ops.capabilities`
reads `pending` and a labelled `memory.set` answers 503 `rollout_incomplete` and stores
nothing; while one lacks the label columns, so does a write whose only change is a removal
(an org-readable code namespace, which every member reaches). Once every replica runs
them, the capability reads `enforced`, the labelled write is served only to a reader of
both namespaces, and the removal is stored on an unlabelled row of the target."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth import namespace_labels
from server.core import ch, label_scope
from server.core.label_scope import AdmitContext, LabelScope
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.memory.store import label_sets
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

VALUE = "The r1 incident review names three follow-ups for the platform team."


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield connected
    labels._known_sets.clear()
    labels._known_removals.clear()
    await connected.disconnect()


async def _count(client: Any, table: str, org: str) -> int:
    rows = await client.query_all(
        f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}}", {"org": org}
    )
    return int(rows[0]["n"])


async def _memory_row(client: Any, org: str, label_set_id: int) -> None:
    """One row of `c~derived` under `label_set_id`."""
    row = {
        "org": org,
        "namespace": "c~derived",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "summary",
        "memory_type": "semantic",
        "value": "a summary of r1",
        "version": 1,
        "memory_id": str(uuid.uuid4()),
        "label_set_id": label_set_id,
        "input_namespaces": ["r1#0"],
    }
    await client.insert("loom.memory", [row])


async def test_a_labelled_write_stores_its_set_and_removal_once(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0", "r2#0"), ("e1#0:everyone",), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    assert await _count(client, "loom.label_sets", org) == 1
    assert await _count(client, "loom.label_removals", org) == 1
    held = await label_sets.removal_entries(org, "c", [("e1", 0, "everyone")])
    entry = held[("e1", 0, "everyone")]
    assert (entry.est_rows, entry.cleared, entry.actor) == (0, False, "sa:x")
    version = "SELECT version FROM loom.label_sets FINAL WHERE org = {org:String}"
    stored = await client.query_all(version, {"org": org})
    labels._known_sets.clear()
    labels._known_removals.clear()
    await labels.record_write(org, "c", label, actor="sa:x")  # both are held live
    assert await _count(client, "loom.label_removals", org) == 1
    assert await client.query_all(version, {"org": org}) == stored  # no second set row
    sets = await namespace_labels.shadow_sets(org, ["c~derived"])
    assert sets["c~derived"].sets == ((label.label_set_id, ("r1#0", "r2#0")),)


async def test_a_shadow_past_the_id_bound_reads_its_sets_in_a_subquery(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0",), (), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    ids = (label.label_set_id, *range(1, label_scope.SHADOW_IDS_BOUND_MAX + 1))
    scope = LabelScope(
        targets=("c",),
        shadows={"c~derived": ids},
        org=org,
        admit=AdmitContext(frozenset({"r1#0"})),
    )
    params: dict[str, Any] = {"org": org}
    condition = label_scope.namespaces_sql(scope, params)
    assert "loom.label_sets" in condition
    sql = f"SELECT count() AS n FROM loom.memory FINAL WHERE org = {{org:String}} AND {condition}"
    rows = await client.query_all(sql, params)
    assert int(rows[0]["n"]) == 0
    # Past the bound the subquery admits the stored set the bound ids hold too.
    await _memory_row(client, org, label.label_set_id)
    rows = await client.query_all(sql, params)
    assert int(rows[0]["n"]) == 1


@dataclass
class Served:
    """The operations over HTTP in this process, for one org; `behind` holds the migrations
    some live replica does not run yet."""

    http: httpx.AsyncClient
    org: str
    behind: set[int]
    mint: Any

    def bot(self, *namespaces: str) -> str:
        """A writer bot's token on `namespaces`."""
        subject = f"sa:gate-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), subject=subject))

    def reader(self, *namespaces: str) -> str:
        """A person's viewer token on `namespaces`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=["viewer"],
                subject=f"reader-{uuid.uuid4().hex[:6]}@example.com",
                is_service_account=False,
            )
        )

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def found(self, token: str, namespace: str, key: str) -> dict[str, Any]:
        at = {"namespace": namespace, "agent": "x", "memory_key": key}
        return await self.ok(token, "memory.get", at)

    async def capability(self, token: str) -> str:
        return str((await self.ok(token, "ops.capabilities", {}))["write_labels"])


@pytest.fixture
async def served(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Served]:
    """The real operations, gates and handlers over HTTP in this process, on a server that
    requires a token. This process sends no heartbeat, so the fleet is what the test sets,
    and records no read: each write here declares its label."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.memory.app import run_reads
    from server.settings import settings
    from server.transport import http as http_transport

    behind: set[int] = set()

    async def fleet_state(_ch: Any, migration: int) -> bool | None:
        return migration not in behind

    async def fleet_at_cached(migration: int) -> bool:
        return migration not in behind

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(machines, "fleet_state", fleet_state)
    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(run_reads, "gate", lambda: "closed")
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=60.0
        ) as http:
            yield Served(http, unique_org("label-gate"), behind, mint_test_token)
    set_current_auth(None)


def _rollout_incomplete(r: httpx.Response) -> None:
    from server.auth import machines

    assert r.status_code == 503, r.text[:400]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"], detail["retry_after_s"]) == (
        "OVERLOADED",
        "rollout_incomplete",
        30,
    )
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert r.headers["Retry-After"] == "30"


async def _stored(org: str, key: str) -> list[tuple[Any, ...]] | None:
    """The live rows of `key` in `org`, wherever they are stored, with their label columns;
    None under the Postgres authority, whose heads live in Postgres."""
    from server.core import pg

    if pg.enabled():
        return None
    rows = await ch.get_client().query_all(
        "SELECT namespace, label_set_id, input_namespaces, reach_removed FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        {"org": org, "key": key},
    )
    return [
        (
            str(r["namespace"]),
            int(r["label_set_id"]),
            list(r["input_namespaces"]),
            list(r["reach_removed"]),
        )
        for r in rows
    ]


async def _label_state(org: str) -> tuple[int, int] | None:
    """How many label sets and removal entries `org` holds in ClickHouse; None under the
    Postgres authority, which keeps them in Postgres."""
    from server.core import pg

    if pg.enabled():
        return None
    client = ch.get_client()
    return (
        await _count(client, "loom.label_sets", org),
        await _count(client, "loom.label_removals", org),
    )


async def test_a_labelled_write_waits_for_every_replica_and_stores_nothing_before(
    served: Served,
) -> None:
    s, tag = served, uuid.uuid4().hex[:6]
    r1, c = f"r1-{tag}", f"c-{tag}"
    bot, both = s.bot(r1, c), s.reader(c, r1)
    incident = {"namespace": r1, "agent": "x", "memory_key": "incident", "value": VALUE}
    await s.ok(bot, "memory.set", incident)
    write = {"namespace": c, "agent": "x", "memory_key": "summary", "value": VALUE, "labels": [r1]}

    s.behind.add(label_scope.LABEL_MIGRATION)
    assert await s.capability(both) == "pending"
    _rollout_incomplete(await s.post(bot, "memory.set", write))
    assert (await s.found(both, c, "summary"))["found"] is False
    assert await _stored(s.org, "summary") in ([], None)
    assert await _label_state(s.org) in ((0, 0), None)

    s.behind.clear()
    assert await s.capability(both) == "enforced"
    out = await s.ok(bot, "memory.set", write)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [r1]), out
    got = await s.found(both, c, "summary")
    assert (got["found"], got["namespace"], got["value"]) == (True, c, VALUE)
    assert (await s.found(s.reader(c), c, "summary"))["found"] is False
    stored = await _stored(s.org, "summary")
    if stored is not None:
        [(namespace, set_id, entries, removed)] = stored
        assert (namespace, set_id != 0, entries, removed) == (f"{c}~derived", True, [f"{r1}#0"], [])
        assert await _label_state(s.org) == (1, 0)


async def test_a_write_that_only_removes_waits_for_every_replica_to_apply_removals(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    s, tag = served, uuid.uuid4().hex[:6]
    code, c = f"code-a-{tag}", f"c-{tag}"
    entry = {"org": s.org, "namespace": code, "repo": f"example/{code}", "org_readable": True}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    bot, reader = s.bot(c), s.reader(c)
    write = {"namespace": c, "agent": "x", "memory_key": "notes", "value": VALUE, "labels": [code]}

    s.behind.add(label_scope.LABEL_READER_MIGRATION)
    _rollout_incomplete(await s.post(bot, "memory.set", write))
    assert (await s.found(reader, c, "notes"))["found"] is False
    assert await _stored(s.org, "notes") in ([], None)
    assert await _label_state(s.org) in ((0, 0), None)

    s.behind.clear()
    out = await s.ok(bot, "memory.set", write)
    assert (out["label_checked"], out["input_namespaces"]) == (True, []), out
    got = await s.found(reader, c, "notes")
    assert (got["found"], got["namespace"]) == (True, c)
    stored = await _stored(s.org, "notes")
    if stored is not None:
        assert stored == [(c, 0, [], [f"{code}#0:org_readable"])]
        assert await _label_state(s.org) == (0, 1)
