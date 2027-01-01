# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Mapped live operations through the real HTTP router in this process, on the test's own
ClickHouse and Postgres, run by the source worker's own live operation route
(`tests/fixtures/live/companion.py`) over a scripted MCP server and HTTP upstream:

- a public endpoint runs from its spec alone, sending no credential, and its spec adds
  no outbound host;
- a tool whose schema changed upstream reads `refused: mapping_changed`, calling
  nothing, until the operator mounts the new mapping and an admin approves it;
- the ClickHouse authority refuses a mapped add in fixed words, storing nothing;
- a headless bot on a `connected` operation reads `skipped: identity`, audited, with
  nothing sent;
- `live.source.list` shows each operation's credential mode and parameters;
- one person's `connected` answer is never served from cache to another;
- a person's active account is read past a newer revoked one, and none is read with no
  account profile named;
- a call's parameter and answer leave no trace in logs, spans or stored rows;
- an upstream's 429 pauses the source: the next call reads `rate_limited`, unsent;
- rows outside the source's placement values are withheld;
- another org, or a viewer of another namespace, reads the address as one that names
  nothing;
- a build without the mapped engine reads `unavailable: registration_refused`, sends
  nothing, and its check worker skips the source;
- an entity catalogue a mapped spec declares enters its diff and its digest, and once
  approved the catalogue worker's read finds it and the source's list shows it awaiting
  its first run."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.fixtures.live.companion import Companion
from tests.fixtures.live.companion import companion as companion  # the fixture
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    head,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import ADMIN, admin_token, registered
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

NS, NAME = "ops", "status"
SCHEMA: dict[str, Any] = {"type": "object", "properties": {"service": {"type": "string"}}}
_NO_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
# A public status endpoint, described by its spec alone.
CURRENT_STATE: dict[str, Any] = {
    "name": "current_state",
    "description": "The state of each component.",
    "kind": "query",
    "credential_mode": "none",
    "call": {"path": ["v1", "status"]},
    "result_path": "$.components",
    "parameters": _NO_PARAMETERS,
    "golden": {},
    "columns": [{"name": "name", "path": "$.name"}, {"name": "state", "path": "$.state"}],
}
# Open tickets, each placed with the team that owns it.
TICKETS: dict[str, Any] = {
    "name": "open_tickets",
    "description": "The open tickets and the team that owns each.",
    "kind": "query",
    "call": {"path": ["v1", "tickets"]},
    "result_path": "$.tickets",
    "parameters": _NO_PARAMETERS,
    "golden": {},
    "columns": [
        {"name": "key", "path": "$.key"},
        {"name": "summary", "path": "$.summary"},
        {"name": "team", "path": "$.team"},
    ],
    "item": {"id": "key", "title": "summary", "placement": "team"},
}
# The tickets whose summary holds a term, read with the source's service record.
FIND_TICKETS: dict[str, Any] = {
    "name": "find_tickets",
    "description": "The tickets whose summary holds a term.",
    "kind": "query",
    "call": {"path": ["v1", "find"], "query": {"q": {"$param": "term"}}},
    "result_path": "$.tickets",
    "parameters": {
        "type": "object",
        "properties": {"term": {"type": "string", "maxLength": 64}},
        "required": ["term"],
        "additionalProperties": False,
    },
    "golden": {"term": "login"},
    "columns": [{"name": "key", "path": "$.key"}, {"name": "summary", "path": "$.summary"}],
}
# The caller's own open tickets, read with their own account and kept a minute.
MY_TICKETS: dict[str, Any] = {
    "name": "my_tickets",
    "description": "The open tickets assigned to the caller.",
    "kind": "query",
    "credential_mode": "connected",
    "call": {"path": ["v1", "mine"]},
    "result_path": "$.tickets",
    "parameters": _NO_PARAMETERS,
    "golden": {},
    "columns": [{"name": "key", "path": "$.key"}],
    "cache_ttl_s": 60,
}


def _tool(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": "get_status",
        "inputSchema": schema,
        "outputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
    }


# An operation calling the reviewed `get_status` tool, pinned by its definition when it is
# mounted (`Companion.mount_ops`).
GET_STATUS: dict[str, Any] = {
    "name": "get_status",
    "description": "The state of one service.",
    "kind": "status",
    "call": {"tool": "get_status", "arguments": {"service": {"$param": "service"}}},
    "parameters": {
        "type": "object",
        "properties": {"service": {"type": "string", "maxLength": 64}},
        "required": ["service"],
        "additionalProperties": False,
    },
    "golden": {"service": "api"},
    "columns": [{"name": "state", "path": "$.state"}],
}


class Scene:
    """One org's mapped source on the worker: the sign-in session of its admin, `ADMIN`,
    who registers it, a viewer's token, a bot's own with no person behind it, and people's
    own sign-in sessions."""

    def __init__(self, served: Any, mint: Any, worker: Companion, pg: Any) -> None:
        self.served, self.mint, self.worker, self.pg = served, mint, worker, pg
        self.org = unique_org("live-mapped")
        self.admin = admin_token(mint, self.org, NS, session=True)
        self.viewer = token(mint, self.org, NS, "viewer")
        self.where = {"org": self.org, "namespace": NS, "name": NAME}

    def person(self, name: str, role: str = "viewer") -> str:
        """`name`'s own sign-in session, at `role` on the namespace."""
        minted: str = self.mint(
            org=self.org,
            namespaces=[NS],
            roles=[role],
            subject=name,
            is_service_account=False,
            session_id=str(uuid4()),
        )
        return minted

    async def add(self, **fields: Any) -> httpx.Response:
        sent: httpx.Response = await post(
            self.served, self.admin, "live.source.add", {**self.where, **fields}
        )
        return sent

    async def approved(
        self, live_ops: list[dict[str, Any]], *, accounts: tuple[str, ...] = (), **add: Any
    ) -> str:
        """The source of `live_ops`, registered by the admin (`fixtures_live.registered`)
        with the add fields `add` holds, each person of `accounts` enrolled; the digest of
        the live profile it runs on."""
        row = await registered(
            self.served,
            self.admin,
            self.org,
            NS,
            name=NAME,
            spec={"live_ops": live_ops},
            engine="mapped",
            companion=self.worker,
            accounts=accounts,
            **add,
        )
        return str(row["profile_digest"])

    async def set_spec(
        self, live_ops: list[dict[str, Any]], *, catalogues: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        sent: dict[str, Any] = {"live_ops": live_ops}
        if catalogues:
            sent["catalogues"] = catalogues
        set_ = await post(
            self.served, self.admin, "live.source.set_spec", {**self.where, "spec": sent}
        )
        assert set_.status_code == 200, set_.text[:800]
        return dict(set_.json())

    async def source(self) -> dict[str, Any]:
        """The admin's `live.source.list` row of the source."""
        listed = await post(
            self.served, self.admin, "live.source.list", {"org": self.org, "namespace": NS}
        )
        assert listed.status_code == 200, listed.text[:800]
        [row] = [r for r in listed.json()["sources"] if r["name"] == NAME]
        return dict(row)

    async def respec(self, live_ops: list[dict[str, Any]]) -> None:
        digest = (await self.set_spec(live_ops))["digest"]
        approved = await post(
            self.served, self.admin, "live.source.approve", {**self.where, "digest": digest}
        )
        assert approved.status_code == 200, approved.text[:800]
        assert approved.json()["check_state"] == "ready"

    async def call(
        self, op: str, params: dict[str, Any] | None = None, *, bearer: str = "", org: str = ""
    ) -> dict[str, Any]:
        body = {
            "org": org or self.org,
            "calls": [{"op": f"{NS}/{NAME}/{op}", "params": params or {}, "id": "c"}],
        }
        answered = await post(self.served, bearer or self.viewer, "live.query", body)
        assert answered.status_code == 200, answered.text[:800]
        [result] = answered.json()["calls"]
        return dict(result)

    async def outcomes(self) -> dict[str, int]:
        """The source's live legs over the last day by outcome, once ClickHouse took the
        audit row of every leg answered so far."""
        from server.live.store import audit_reads
        from tests.fixtures.live.audit import drained

        await drained()
        found: dict[str, int] = {}
        for _ in range(100):
            rows = await audit_reads.outcomes_24h(self.org, [NS])
            found = {r["outcome"]: int(r["n"]) for r in rows if r["source_name"] == NAME}
            if found:
                break
            await asyncio.sleep(0.1)
        return found


@pytest.fixture
async def scene(
    pg_authority: str, served: Any, mint_test_token: Any, companion: Companion, pg_conn: Any
) -> Scene:
    return Scene(served, mint_test_token, companion, pg_conn)


@pytest.fixture
def clickhouse_authority() -> None:
    """Skips unless this process runs on the ClickHouse storage authority."""
    from server.core import pg

    if pg.enabled():
        pytest.skip("this deployment runs on the Postgres storage authority")


async def test_a_public_status_endpoint_runs_from_its_spec_alone(scene: Scene) -> None:
    scene.worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    await scene.approved([CURRENT_STATE])
    out = await scene.call("current_state")
    assert out["status"] == "ok", out
    assert out["rows"] == [{"name": "api", "state": "operational"}]
    # The golden call and the call, neither with a credential.
    assert len(scene.worker.requests) == 2
    assert all("authorization" not in r.headers for r in scene.worker.requests)


async def test_a_changed_tool_schema_is_refused_until_reapproved(scene: Scene) -> None:
    worker = scene.worker
    worker.tools["get_status"] = _tool(SCHEMA)
    worker.default["get_status"] = {"state": "operational"}
    old = await scene.approved([GET_STATUS])
    ok = await scene.call("get_status", {"service": "api"})
    assert (ok["status"], ok["rows"]) == ("ok", [{"state": "operational"}])
    called = len(worker.calls)

    # The tool's schema changes upstream: every call is refused, and the tool is not called.
    changed = {**SCHEMA, "properties": {**SCHEMA["properties"], "region": {"type": "string"}}}
    worker.tools["get_status"] = _tool(changed)
    refused = await scene.call("get_status", {"service": "api"})
    assert (refused["status"], refused["reason"]) == ("refused", "mapping_changed")
    assert "nothing was sent" in refused["rewrite"]["text"]
    assert len(worker.calls) == called

    # The operator mounts the new mapping beside the old one. The source still names the
    # old profile, so its calls are still refused.
    [second], new = worker.mount_ops(scene.org, [GET_STATUS])
    assert new != old
    again = await scene.call("get_status", {"service": "api"})
    assert (again["status"], again["reason"]) == ("refused", "mapping_changed")
    assert len(worker.calls) == called

    # The admin moves the source to the new profile, sets the new spec and approves it.
    moved = await scene.add(profile_digest=new)
    assert moved.status_code == 200, moved.text[:800]
    assert moved.json()["check_state"] == "pending"
    await scene.respec([second])
    answered = await scene.call("get_status", {"service": "api"})
    assert answered["status"] == "ok", answered
    # The operator removes the old profile; the source runs on the new one.
    worker.remove_profile(old)
    assert (await scene.call("get_status", {"service": "api"}))["status"] == "ok"


async def test_a_mapped_spec_adds_no_outbound_host(scene: Scene) -> None:
    _, digest = scene.worker.mount_ops(scene.org, [CURRENT_STATE])
    added = await scene.add(
        engine="mapped", worker_id=str(scene.worker.worker_id), profile_digest=digest
    )
    assert added.status_code == 200, added.text[:800]
    set_ = await scene.set_spec([CURRENT_STATE])
    # The worker alone reaches the profile's origin: Loom lists no host to send to.
    assert set_["hosts_added"] == []


# The entity catalogue of `current_state`: each component's record, keyed by its name.
COMPONENTS: dict[str, Any] = {
    "operation": "current_state",
    "entity_kind": "component",
    "columns": {"key": "name"},
}


async def test_a_mapped_spec_carries_its_catalogue_through_approval(
    scene: Scene, ch_client: Any
) -> None:
    """Fails when a mapped spec drops the catalogue it declares: the set would show no
    catalogue line and keep its digest, so an approval would never name the scheduled
    read, and the catalogue worker would find nothing to run."""
    from server.core.ch import own_write_reads
    from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
    from server.live.store import specs
    from server.memory.domain.entity_kinds import EntitySpec

    scene.worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    kind = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}")
    ch_client.insert(
        "loom.namespace_ontology",
        [[scene.org, NS, "entity_type", "component", "accepted", kind.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    await scene.approved([CURRENT_STATE])
    bare = (await scene.source())["active_spec"]
    declared = await scene.set_spec([CURRENT_STATE], catalogues=[COMPONENTS])
    assert (declared["state"], declared["changed"], declared["changes"]) == ("pending", [], [])
    [change] = declared["catalogue_changes"]
    assert (change["operation"], change["change"]) == ("current_state", "added")
    assert declared["digest"] != bare

    approved = await post(
        scene.served,
        scene.admin,
        "live.source.approve",
        {**scene.where, "digest": declared["digest"]},
    )
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    with own_write_reads():
        found, _ = await specs.approved_catalogues()
    [mine] = [a for a in found if a.org == scene.org]
    assert (mine.namespace, mine.source_name, mine.spec_digest) == (NS, NAME, declared["digest"])
    assert [CatalogueDeclaration.model_validate(c) for c in mine.catalogues] == [
        CatalogueDeclaration.model_validate(COMPONENTS)
    ]
    [card] = (await scene.source())["catalogues"]
    assert (card["operation"], card["entity_kind"], card["state"]) == (
        "current_state",
        "component",
        "first_run",
    )


async def test_the_clickhouse_authority_refuses_a_mapped_registration(
    clickhouse_authority: None, served: Any, mint_test_token: Any
) -> None:
    from server.live.app.engines import mapped as engine

    org = unique_org("live-mapped")
    refused = await post(
        served,
        token(mint_test_token, org, NS, "admin"),
        "live.source.add",
        {
            "org": org,
            "namespace": NS,
            "name": NAME,
            "engine": "mapped",
            "worker_id": str(uuid4()),
            "profile_digest": "a" * 64,
        },
    )
    assert refused.status_code == 422, refused.text[:800]
    detail = refused.json()["detail"]
    assert (detail["message"], detail["reason"]) == (
        engine.MAPPED_NEEDS_POSTGRES,
        "engine_unavailable",
    )
    assert await head(org, NS, NAME) is None


async def test_a_headless_bot_on_a_connected_operation_is_skipped_for_identity(
    scene: Scene,
) -> None:
    scene.worker.http["/v1/mine"] = {"tickets": [{"key": "T-1"}]}
    await scene.approved([MY_TICKETS])
    sent = len(scene.worker.requests)
    # The viewer's token is a bot's own: no person stands behind it.
    out = await scene.call("my_tickets")
    assert (out["status"], out["reason"]) == ("skipped", "identity"), out
    assert len(scene.worker.requests) == sent
    assert await scene.outcomes() == {"skipped:identity": 1}


async def test_two_operations_list_with_their_modes_and_parameters(scene: Scene) -> None:
    from server.live.domain.model import MODE_WORDS

    scene.worker.http["/v1/find"] = {"tickets": [{"key": "T-1", "summary": "Login fails"}]}
    scene.worker.http["/v1/mine"] = {"tickets": [{"key": "T-1"}]}
    await scene.approved([FIND_TICKETS, MY_TICKETS])
    listed = await post(
        scene.served, scene.admin, "live.source.list", {"org": scene.org, "namespace": NS}
    )
    assert listed.status_code == 200, listed.text[:800]
    [row] = listed.json()["sources"]
    shown = {
        card["id"]: (
            card["credential_mode"],
            [(p["name"], p["type"], p["required"], p["max_length"]) for p in card["params"]],
        )
        for card in row["operations"]
    }
    assert shown == {
        "find_tickets": ("service", [("term", "string", True, 64)]),
        "my_tickets": ("connected", []),
    }
    # The source's catalogue card lists the same operations and parameters, with whose
    # credential each reads.
    catalog = await post(
        scene.served, scene.admin, "knowledge.catalog", {"org": scene.org, "namespace": NS}
    )
    assert catalog.status_code == 200, catalog.text[:800]
    [card] = [
        c for c in catalog.json()["sources"] if (c["type"], c["name"]) == ("registration", NAME)
    ]
    carded = {
        op["id"]: (
            op["credential_mode"],
            [(p["name"], p["type"], p["required"]) for p in op["params"]],
        )
        for op in card["live"]["operations"]
    }
    assert carded == {
        "find_tickets": ("service", [("term", "string", True)]),
        "my_tickets": ("connected", []),
    }
    got = await post(
        scene.served,
        scene.admin,
        "knowledge.get",
        {"org": scene.org, "namespace": NS, "source_uri": f"catalog://{NS}/registration/{NAME}"},
    )
    assert got.status_code == 200, got.text[:800]
    content = str(got.json()["content"])
    assert "| operation | title | reads as | parameters | probe |" in content, content
    for line in (
        f"| `{NS}/{NAME}/find_tickets` | find tickets | {MODE_WORDS['service']} | `term` string |",
        f"| `{NS}/{NAME}/my_tickets` | my tickets | {MODE_WORDS['connected']} | none |",
    ):
        assert line in content, content


async def test_a_persons_connected_answer_is_never_served_to_another(scene: Scene) -> None:
    worker = scene.worker
    worker.http["/v1/mine"] = {"tickets": [{"key": "T-1"}]}
    await scene.approved([MY_TICKETS], accounts=("ann",))
    mine = await scene.call("my_tickets", bearer=scene.person("ann"))
    assert (mine["status"], mine["rows"]) == ("ok", [{"key": "T-1"}]), mine
    assert worker.requests[-1].headers["authorization"] == f"Bearer {worker.bearers['ann']}"
    assert worker.bearers["ann"] != worker.bearers[ADMIN]
    sent = len(worker.requests)
    # Right after, within the operation's cache time: another person with no account of
    # their own reads none of ann's rows, and nothing is sent.
    other = await scene.call("my_tickets", bearer=scene.person("erin"))
    assert (other["status"], other["reason"]) == ("skipped", "identity"), other
    assert "rows" not in other or not other["rows"]
    assert len(worker.requests) == sent


async def test_a_persons_active_account_is_read_past_a_newer_revoked_one(scene: Scene) -> None:
    from server.knowledge.app import mcp_worker_pg_directory

    worker, profile = scene.worker.worker_id, scene.worker.account_profile_digest(scene.org)
    active, now = uuid4(), datetime.now(UTC)
    # ann's active account, then a revoked one written after it; bob's revoked one alone.
    for subject, connection, generation, live, written in (
        ("ann", active, 3, True, now - timedelta(minutes=1)),
        ("ann", uuid4(), 5, False, now),
        ("bob", uuid4(), 2, False, now),
    ):
        await scene.pg.execute(
            "INSERT INTO loom.mcp_worker_accounts (org, namespace, agent, subject, session_id,"
            " actor, source_class, worker_id, profile_digest, connection_id, generation, active,"
            " updated_at) VALUES ($1, $2, '-', $3, '-', $4, 'asserted', $5, $6, $7, $8, $9, $10)",
            scene.org,
            NS,
            subject,
            f"human:{subject}",
            worker,
            profile,
            connection,
            generation,
            live,
            written,
        )

    async def account(subject: str, digest: str | None = profile) -> Any:
        return await mcp_worker_pg_directory.active_account(scene.org, NS, subject, worker, digest)

    found = await account("ann")
    assert found is not None and found.active
    assert (found.binding.connection_id, found.binding.connection_generation) == (active, 3)
    assert await account("bob") is None
    # A source that names no account profile reads no account.
    assert await account("ann", None) is None


async def test_a_call_leaves_no_trace_of_its_parameter_or_answer(
    scene: Scene, ch_client: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    spans = _captured_spans(monkeypatch)
    asked, answered = f"zq{uuid4().hex[:16]}", f"zq{uuid4().hex[:16]}"
    scene.worker.http["/v1/find"] = {"tickets": [{"key": "T-1", "summary": answered}]}
    await scene.approved([FIND_TICKETS])
    caplog.set_level(logging.DEBUG)
    out = await scene.call("find_tickets", {"term": asked})
    assert (out["status"], out["rows"]) == ("ok", [{"key": "T-1", "summary": answered}]), out
    # The worker was sent the parameter: Loom passed it on and kept nothing of it.
    assert asked in str(scene.worker.requests[-1].url)
    assert await scene.outcomes() == {"searched": 1}
    # Loom's own lines: the source worker logs in its own process, not in Loom's.
    lines = [r.getMessage() for r in caplog.records if r.name.split(".")[0] == "server"]
    traced = json.dumps(
        [
            (s.name, dict(s.attributes or {}), [dict(e.attributes or {}) for e in s.events])
            for s in spans.get_finished_spans()
        ],
        default=str,
    )
    for canary in (asked, answered):
        assert not [line for line in lines if canary in line], canary
        assert canary not in traced
        assert _clickhouse_tables_holding(ch_client, scene.org, canary) == []
        assert await _postgres_tables_holding(scene.pg, scene.org, canary) == []


async def test_an_upstream_rate_limit_pauses_the_next_call(scene: Scene) -> None:
    worker = scene.worker
    worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    await scene.approved([CURRENT_STATE])
    worker.http["/v1/status"] = httpx.Response(429, headers={"Retry-After": "30"})
    sent = len(worker.requests)
    limited = await scene.call("current_state")
    assert (limited["status"], limited["retry_after_s"]) == ("rate_limited", 30), limited
    assert len(worker.requests) == sent + 1
    # Inside the pause, a call reads rate_limited and is not sent.
    held = await scene.call("current_state", bearer=scene.admin)
    assert held["status"] == "rate_limited", held
    assert len(worker.requests) == sent + 1


async def test_rows_outside_the_placement_values_are_withheld(scene: Scene) -> None:
    scene.worker.http["/v1/tickets"] = {
        "tickets": [
            {"key": "T-1", "summary": "Login fails", "team": "team-a"},
            {"key": "T-2", "summary": "Export slow", "team": "team-b"},
        ]
    }
    await scene.approved([TICKETS], placement_values=["team-a"])
    out = await scene.call("open_tickets")
    assert out["status"] == "ok", out
    assert out["rows"] == [{"key": "T-1", "summary": "Login fails", "team": "team-a"}]


async def test_another_tenant_reads_the_address_as_one_that_names_nothing(scene: Scene) -> None:
    scene.worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    await scene.approved([CURRENT_STATE])
    sent = len(scene.worker.requests)
    other_org = unique_org("live-mapped-other")
    outsiders = [
        (token(scene.mint, other_org, NS, "admin"), other_org),
        (token(scene.mint, scene.org, "elsewhere", "viewer"), scene.org),
    ]
    for bearer, org in outsiders:
        hidden = await scene.call("current_state", bearer=bearer, org=org)
        missing = await scene.call("nothing_here", bearer=bearer, org=org)
        assert hidden["status"] == missing["status"] == "not_found"
        assert hidden.get("source") is None and missing.get("source") is None
        assert hidden["rewrite"]["operations"] == missing["rewrite"]["operations"] == []
    assert len(scene.worker.requests) == sent


async def test_an_engine_without_an_adapter_reads_registration_refused(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.live.app import engines
    from server.live.store import sources, specs
    from server.live.workers import checks as check_pass

    scene.worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    digest = await scene.approved([CURRENT_STATE])
    sent = len(scene.worker.requests)
    # A build one release behind has no mapped engine.
    monkeypatch.delitem(engines.ENGINES, "mapped")
    out = await scene.call("current_state")
    assert (out["status"], out["reason"]) == ("unavailable", "registration_refused")
    assert len(scene.worker.requests) == sent
    # Its check worker skips the registration and writes nothing.
    before = await head(scene.org, NS, NAME)
    assert before is not None
    read: list[int] = []

    async def due_now(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        read.append(1)
        return [before]

    due_probes = specs.probes_due

    async def own_probes(*args: Any, **kw: Any) -> list[Any]:
        return [op for op in await due_probes(*args, **kw) if op.org == scene.org]

    monkeypatch.setattr(sources, "due_for_check", due_now)
    monkeypatch.setattr(specs, "probes_due", own_probes)  # another test's sources stay out
    assert await check_pass.run_pass() == {
        "checked": 0,
        "refused": 0,
        "probed": 0,
        "probe_failing": 0,
        "probes_left": 0,
    }
    after = await head(scene.org, NS, NAME)
    assert read and after is not None
    assert [after[k] for k in ("version", "check_items", "checked_at")] == [
        before[k] for k in ("version", "check_items", "checked_at")
    ]
    assert len(scene.worker.requests) == sent
    readd = await scene.add(profile_digest=digest)
    assert readd.status_code == 422, readd.text[:800]
    assert readd.json()["detail"]["reason"] == "engine_unavailable"


# ---- where a canary could be kept


def _captured_spans(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An exporter holding every span Loom's handlers start from here on."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    real_get_tracer = trace.get_tracer

    def get_tracer(name: str, *a: Any, **kw: Any) -> Any:
        if name == "loom.handlers":
            return provider.get_tracer(name)
        return real_get_tracer(name, *a, **kw)

    monkeypatch.setattr(trace, "get_tracer", get_tracer)
    return exporter


# A paged result is kept for its handle: the one place a call's rows may be stored.
_HOLDS_RESULTS = "live_handles"


def _clickhouse_tables_holding(ch_client: Any, org: str, text: str) -> list[str]:
    """The `loom` tables with an `org` column that hold `text` in a row of `org`."""
    tables = ch_client.query(
        "SELECT t.name FROM system.tables AS t INNER JOIN system.columns AS c "
        "ON c.database = t.database AND c.table = t.name "
        "WHERE t.database = 'loom' AND c.name = 'org' AND t.engine LIKE '%MergeTree' "
        "AND t.name != {held:String} ORDER BY t.name",
        parameters={"held": _HOLDS_RESULTS},
    ).result_rows
    return [
        name
        for (name,) in tables
        if ch_client.query(
            "SELECT count() FROM (SELECT formatRow('TSV', *) AS row "
            f"FROM loom.`{name}` WHERE org = {{org:String}}) "
            "WHERE positionUTF8(row, {text:String}) > 0",
            parameters={"org": org, "text": text},
        ).result_rows[0][0]
    ]


async def _postgres_tables_holding(pg: Any, org: str, text: str) -> list[str]:
    """The `loom` tables with an `org` column that hold `text` in a row of `org`."""
    tables = await pg.fetch(
        "SELECT c.table_name FROM information_schema.columns AS c "
        "JOIN information_schema.tables AS t "
        "ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
        "WHERE c.table_schema = 'loom' AND c.column_name = 'org' "
        "AND t.table_type = 'BASE TABLE' AND c.table_name != $1 ORDER BY 1",
        _HOLDS_RESULTS,
    )
    held = []
    for row in tables:
        name = row["table_name"]
        found = await pg.fetchval(
            f'SELECT count(*) FROM loom."{name}" AS r WHERE r.org::text = $1 '
            "AND strpos(r::text, $2) > 0",
            org,
            text,
        )
        if found:
            held.append(name)
    return held
