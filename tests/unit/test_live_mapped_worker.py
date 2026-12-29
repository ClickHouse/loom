# ruff: noqa: F811 — the `store`, `ch` and `companion` fixtures are imported and named in signatures
"""A mapped source end to end over the in-memory store and the source worker's own live
operation route in this process (`tests/fixtures/live/companion.py`): the digest Loom
approves an operation by is the one the mounted profile holds, a public endpoint runs from
its spec alone with no credential sent, a tool whose schema changed upstream reads
`refused: mapping_changed`, calling nothing, until the operator mounts the new mapping and
an admin approves a spec that pins it, and a `connected` operation reads each person's own
account, never answering one person from another's cached result."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from server.auth import aliases
from server.auth.jwt import AuthInfo
from server.core import pg
from server.core.errors import LoomServerError
from server.knowledge.app import mcp_worker_pg_directory
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.live.api.models_sources import (
    LiveSourceAddInput,
    LiveSourceApproveInput,
    LiveSourceSetSpecInput,
)
from server.live.app import broker, registrations
from server.live.app import sources as handlers
from server.live.app.engines import mapped as engine
from server.live.domain.model import Leg, LegResult
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.companion import Companion
from tests.fixtures.live.companion import companion as companion  # the fixture
from tests.fixtures.live.registrations import reach
from tests.unit.principals import acting_as
from tests.unit.test_live_broker_identity import _IDENTITY
from tests.unit.test_live_leg_identity import _bound, _live, _token
from tests.unit.test_live_mapped_add import _as
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse
from tests.unit.test_live_spec_ops import SpecCH, ch  # noqa: F401 — fixture reuse

ORG, NS, NAME = "acme", "team", "status"
SCHEMA: dict[str, Any] = {"type": "object", "properties": {"service": {"type": "string"}}}
# A public status endpoint, described by its spec alone.
CURRENT_STATE: dict[str, Any] = {
    "name": "current_state",
    "description": "The state of each component.",
    "kind": "query",
    "credential_mode": "none",
    "call": {"path": ["v1", "status"]},
    "result_path": "$.components",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    "golden": {},
    "columns": [{"name": "name", "path": "$.name"}, {"name": "state", "path": "$.state"}],
}
# The caller's own open tickets, read with their own account and kept a minute.
MY_TICKETS: dict[str, Any] = {
    "name": "my_tickets",
    "description": "The open tickets assigned to the caller.",
    "kind": "query",
    "credential_mode": "connected",
    "call": {"path": ["v1", "mine"]},
    "result_path": "$.tickets",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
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


def _tool_op(schema: dict[str, Any]) -> dict[str, Any]:
    """An operation calling the reviewed `get_status` tool, pinned by its definition."""
    from loom_source_worker.mapping import definition_digest
    from loom_source_worker.sync_types import ToolDefinition

    definition = ToolDefinition("get_status", schema, {"type": "object"}, True)
    return {
        "name": "get_status",
        "description": "The state of one service.",
        "kind": "status",
        "call": {
            "tool": "get_status",
            "definition_sha256": definition_digest(definition),
            "arguments": {"service": {"$param": "service"}},
        },
        "parameters": {
            "type": "object",
            "properties": {"service": {"type": "string", "maxLength": 64}},
            "required": ["service"],
            "additionalProperties": False,
        },
        "golden": {"service": "api"},
        "columns": [{"name": "state", "path": "$.state"}],
    }


@pytest.fixture
def worker(
    store: Store, ch: SpecCH, companion: Companion, monkeypatch: pytest.MonkeyPatch
) -> Companion:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert pg.enabled()
    return companion


@pytest.fixture
def accounts(worker: Companion, monkeypatch: pytest.MonkeyPatch) -> dict[str, UUID]:
    """Each person's account on the account profile, by its connection, as Loom's
    directory reads it; a person's subject is the handle their accounts are kept under."""
    held: dict[str, UUID] = {}

    async def active_account(
        org: str, ns: str, owner: str, worker_id: UUID, digest: str | None
    ) -> CurrentConnection | None:
        if (connection := held.get(owner)) is None or digest is None:
            return None
        return CurrentConnection(ReaderConnection(owner, worker_id, connection, 1, digest), True)

    async def current_connection(
        org: str, ns: str, owner: str, worker_id: UUID, connection_id: UUID
    ) -> CurrentConnection | None:
        if held.get(owner) != connection_id:
            return None
        digest = worker.account_profile_digest(org)
        return CurrentConnection(ReaderConnection(owner, worker_id, connection_id, 1, digest), True)

    async def canonical_subject(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(mcp_worker_pg_directory, "active_account", active_account)
    monkeypatch.setattr(mcp_worker_pg_directory, "current_connection", current_connection)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    # A person's own sign-in session reads as them.
    monkeypatch.setattr(settings, "auth_required", True)
    return held


def _enroll(worker: Companion, accounts: dict[str, UUID], person: str) -> None:
    accounts[person] = worker.account(ORG, person, f"token-{person}")


async def _approved(
    worker: Companion,
    live_ops: list[dict[str, Any]],
    approver: str | AuthInfo = "admin@example.com",
    **add: Any,
) -> str:
    """Add the source on the worker's newest profile, set `live_ops` and approve them as
    `approver`, a subject's own sign-in session or a token; the approved digest."""
    profile = worker.profile_for(ORG, live_ops)
    worker.add_profile(profile)
    await handlers.handle_add(
        LiveSourceAddInput(
            org=ORG,
            namespace=NS,
            name=NAME,
            engine="mapped",
            worker_id=worker.worker_id,
            profile_digest=profile.digest,
            **add,
        )
    )
    out = await handlers.handle_set_spec(
        LiveSourceSetSpecInput(org=ORG, namespace=NS, name=NAME, spec={"live_ops": live_ops})
    )
    with acting_as(approver) if isinstance(approver, AuthInfo) else _as(approver):
        await handlers.handle_approve(
            LiveSourceApproveInput(org=ORG, namespace=NS, name=NAME, digest=out.digest)
        )
    return out.digest


async def _call(op: str, params: dict[str, Any]) -> LegResult:
    registrations._HEADS.clear()  # read the registration as the last write left it
    return await broker.run_service(ORG, NS, NAME, op, params, time.monotonic() + 10)


async def _call_as(person: str, op: str) -> LegResult:
    """One call of `op`, with no parameters, in `person`'s own sign-in session."""
    registrations._HEADS.clear()
    reg = await registrations.head(ORG, NS, NAME)
    assert reg is not None
    spec = await registrations.active_spec(reg)
    assert spec is not None
    live = _live(_bound(person=person), _token(person))
    caller = replace(reach(subject=person), **{f: getattr(live, f) for f in _IDENTITY})
    one = Leg(
        id="c0",
        registration=reg,
        kind="op",
        runner=engine.run,
        operation=spec.operations[op],
        params={},
        named=True,
    )
    [result] = await broker.run([one], time.monotonic() + 10, caller)
    return result


async def test_a_public_status_endpoint_runs_from_its_spec_alone(worker: Companion) -> None:
    worker.http["/v1/status"] = {"components": [{"name": "api", "state": "operational"}]}
    await _approved(worker, [CURRENT_STATE])
    result = await _call("current_state", {})
    assert result.state == "searched"
    assert result.table is not None and result.table.rows == (("api", "operational"),)
    # The golden call and the call, neither with a credential.
    assert len(worker.requests) == 2
    assert all("authorization" not in r.headers for r in worker.requests)


async def test_a_changed_tool_schema_is_refused_until_reapproved(worker: Companion) -> None:
    worker.tools["get_status"] = _tool(SCHEMA)
    worker.default["get_status"] = {"state": "operational"}
    first = _tool_op(SCHEMA)
    old = await _approved(worker, [first])
    ok = await _call("get_status", {"service": "api"})
    assert (ok.state, ok.table and ok.table.rows) == ("searched", (("operational",),))
    called = len(worker.calls)
    # The tool's schema changes upstream: the worker calls nothing for the old mapping.
    changed = {**SCHEMA, "properties": {**SCHEMA["properties"], "region": {"type": "string"}}}
    worker.tools["get_status"] = _tool(changed)
    refused = await _call("get_status", {"service": "api"})
    assert (refused.state, refused.reason) == ("refused", "mapping_changed")
    assert len(worker.calls) == called
    # The operator mounts the new mapping beside the old one; the source still names the
    # old profile, so its calls still read mapping_changed.
    second = _tool_op(changed)
    new_profile = worker.profile_for(ORG, [second])
    worker.add_profile(new_profile)
    again = await _call("get_status", {"service": "api"})
    assert (again.state, again.reason) == ("refused", "mapping_changed")
    assert len(worker.calls) == called
    # The admin moves the source to the new profile. An approval of the old operations
    # there cannot re-pin what the worker no longer runs.
    await handlers.handle_add(
        LiveSourceAddInput(org=ORG, namespace=NS, name=NAME, profile_digest=new_profile.digest)
    )
    with _as("admin@example.com"), pytest.raises(LoomServerError) as refused_approval:
        await handlers.handle_approve(
            LiveSourceApproveInput(org=ORG, namespace=NS, name=NAME, digest=old)
        )
    assert refused_approval.value.extra["reason"] == "check_failed"
    [golden] = refused_approval.value.extra["checks"]
    assert (golden["code"], golden["operation"]) == ("golden", "get_status")
    assert "mapping_changed" in refused_approval.value.message
    assert len(worker.calls) == called
    # The admin sets and approves the new spec.
    out = await handlers.handle_set_spec(
        LiveSourceSetSpecInput(org=ORG, namespace=NS, name=NAME, spec={"live_ops": [second]})
    )
    with _as("admin@example.com"):
        await handlers.handle_approve(
            LiveSourceApproveInput(org=ORG, namespace=NS, name=NAME, digest=out.digest)
        )
    answered = await _call("get_status", {"service": "api"})
    assert answered.state == "searched"
    assert len(worker.calls) == called + 2  # the golden call and this one


async def test_a_connected_operation_reads_each_persons_own_account(
    worker: Companion, accounts: dict[str, UUID]
) -> None:
    worker.http["/v1/mine"] = {"tickets": [{"key": "T-1"}]}
    _enroll(worker, accounts, "dana")
    profile = worker.account_profile_digest(ORG)
    await _approved(worker, [MY_TICKETS], approver="dana", account_profile_digest=profile)
    # The golden call read with the approving admin's own account.
    assert worker.requests[-1].headers["authorization"] == "Bearer token-dana"
    mine = await _call_as("dana", "my_tickets")
    assert mine.state == "searched", mine
    assert mine.table is not None and mine.table.rows == (("T-1",),)
    assert worker.requests[-1].headers["authorization"] == "Bearer token-dana"
    sent = len(worker.requests)
    # Right after, another person is never answered from dana's cached result: with no
    # account of their own, nothing is sent.
    other = await _call_as("erin", "my_tickets")
    assert (other.state, other.reason) == ("skipped", "identity")
    assert len(worker.requests) == sent
    # With an account, their call reads with it.
    _enroll(worker, accounts, "erin")
    theirs = await _call_as("erin", "my_tickets")
    assert theirs.state == "searched", theirs
    assert len(worker.requests) == sent + 1
    assert worker.requests[-1].headers["authorization"] == "Bearer token-erin"


async def test_an_operator_from_another_org_approves_with_no_members_account(
    worker: Companion, accounts: dict[str, UUID]
) -> None:
    """Fails when an operator's sign-in in acme runs a connected operation's golden check
    with the account of acme's member who shares its handle: there it is `platform:dana`,
    who holds no account, so the check fails `no_account` and nothing is sent."""
    worker.http["/v1/mine"] = {"tickets": [{"key": "T-1"}]}
    _enroll(worker, accounts, "dana")
    operator = AuthInfo(
        subject="dana",
        org="ops",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
        session_id="s-1",
        first_party=True,
        issued_at=int(time.time()),
    )
    profile = worker.account_profile_digest(ORG)
    with pytest.raises(LoomServerError) as refused:
        await _approved(worker, [MY_TICKETS], approver=operator, account_profile_digest=profile)
    assert refused.value.extra["reason"] == "check_failed"
    assert "no_account" in refused.value.message
    assert worker.requests == []
