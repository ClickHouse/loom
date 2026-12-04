"""A collection writer previews and registers a live worker source on their own linked
account; the caller check comes first, the registration re-fences every authority the
preview read, and the row it writes serves `knowledge.source.live`."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pydantic
import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import ErasureRunningError, OverloadedError, ValidationError
from server.identity.domain.read_scope import NARROW_REFUSED_OPS
from server.knowledge.api.models_worker_setup import (
    WorkerPreviewInput,
    WorkerPreviewOutput,
    WorkerRegisterInput,
)
from server.knowledge.app import mcp_worker_setup_preview as preview
from server.knowledge.app import mcp_worker_setup_register as register
from server.knowledge.app import mcp_worker_setup_source as setup_source
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused
from server.knowledge.app.mcp_worker_authority import (
    CurrentConnection,
    CurrentRead,
    ReaderStanding,
    RequestedResource,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.app.mcp_worker_routes import WorkerRoutes
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_setup import (
    MAX_SELECTION_GRANT_AGE_SECONDS,
    MAX_SETUP_RESOURCES,
)
from server.knowledge.domain.mcp_worker_source import (
    ReaderConnection,
    decode_worker_source,
    encode_worker_source,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as source_store
from server.knowledge.store.pg_mcp_worker_approvals import LIVE, SNAPSHOT, WorkerApproval
from server.knowledge.store.pg_mcp_worker_enrollment import AccountState
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

_WORKER = UUID(int=3)
_CONNECTION = UUID(int=4)
_DIGEST = "b" * 64
_SELECTION = [{"type": "resource", "id": "doc:one"}, {"type": "resource", "id": "doc:two"}]


def _body(**fields: Any) -> dict[str, Any]:
    body = {
        "org": "org",
        "namespace": "team",
        "name": "handbook",
        "worker_id": str(_WORKER),
        "profile_digest": _DIGEST,
        "connection_id": str(_CONNECTION),
        "mode": "live",
        "selection": _SELECTION,
    }
    return body | fields


def _auth() -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
        session_id="session",
        agent_principal="agent:assistant",
    )


class _Channel:
    """A worker that confirms access to every identity after its authority recheck."""

    def __init__(self) -> None:
        self.checked: list[Any] = []
        self.refusal: str | None = None

    @asynccontextmanager
    async def selection_proof(self):
        if self.refusal == "overloaded":
            raise WorkerReadRefused("overloaded")

        async def check(scope, *, require_current):
            if await require_current() != scope:
                raise WorkerReadRefused("denied")
            if self.refusal is not None:
                raise WorkerReadRefused(self.refusal)
            self.checked.append(scope)

        yield check


class _Setup:
    """A writer, the routes file, the approval, the linked account and the registry,
    each faked; the proof, the plan, the evidence and the row encoding run for real."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
        self.auth: AuthInfo | None = _auth()
        self.subject: str | None = "alice"
        self.channel = _Channel()
        self.routes: WorkerRoutes | None = Mock(spec=WorkerRoutes)
        self.routes.permits.side_effect = lambda worker, org, digest, mode, team: mode == "live"
        self.routes.get.side_effect = lambda worker: self.channel if worker == _WORKER else None
        self.approval: WorkerApproval | None = WorkerApproval(7, LIVE, False, True)
        self.account: AccountState | None = AccountState(9, True, None)
        self.account_reads: list[tuple] = []
        self.free = AsyncMock()
        self.inserted: list[dict[str, Any]] = []
        self.states: list[tuple] = []
        self.leases: list[tuple[str, str]] = []
        self.caller_checks: list[tuple[str, str]] = []
        for module in (preview, register, setup_source):
            monkeypatch.setattr(module, "require_worker_writer", self._writer, raising=False)
            monkeypatch.setattr(module, "current_routes", lambda: self.routes, raising=False)
        for module in (preview, register):
            monkeypatch.setattr(module, "current_auth", lambda: self.auth)
        monkeypatch.setattr(setup_source.approvals, "current", self._approval)
        monkeypatch.setattr(setup_source.accounts, "current_reader_account", self._account)
        monkeypatch.setattr(setup_source.source_ops, "_require_source_namespace", AsyncMock())
        monkeypatch.setattr(setup_source.source_ops, "_require_no_erasure", AsyncMock())
        monkeypatch.setattr(setup_source.source_ops, "_require_free", self.free)
        monkeypatch.setattr(setup_source.pg, "enabled", lambda: False)
        monkeypatch.setattr(register.source_ops, "sources_lease", self._lease)
        monkeypatch.setattr(register.source_store, "write_state", self._write_state)
        monkeypatch.setattr(source_store, "_default_client", lambda: self)

    async def _writer(self, auth, org, namespace) -> str:
        self.caller_checks.append((org, namespace))
        if self.subject is None:
            raise WorkerSetupRefused()
        return self.subject

    async def _approval(self, key):
        assert (key.org, key.namespace, key.worker_id, key.profile_digest) == (
            "org",
            "team",
            _WORKER,
            _DIGEST,
        )
        return self.approval

    async def _account(self, org, namespace, owner, worker, connection):
        self.account_reads.append((org, namespace, owner, worker, connection))
        return None if self.account is None else (_DIGEST, self.account)

    @asynccontextmanager
    async def _lease(self, org, namespace):
        self.leases.append((org, namespace))
        yield

    async def _write_state(self, org, namespace, name, **fields) -> None:
        self.states.append((org, namespace, name, fields))

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == source_store.TABLE
        self.inserted.extend(rows)

    async def preview(self, **fields: Any) -> WorkerPreviewOutput:
        return await preview.handle_worker_preview(WorkerPreviewInput(**_body(**fields)))

    async def register(self, previewed: WorkerPreviewOutput, **fields: Any):
        body = _body(fingerprint=previewed.fingerprint, evidence=previewed.evidence)
        return await register.handle_worker_register(WorkerRegisterInput(**(body | fields)))


@pytest.fixture
def setup(monkeypatch) -> _Setup:
    return _Setup(monkeypatch)


@pytest.mark.asyncio
async def test_a_preview_proves_every_identity_through_the_callers_account(setup) -> None:
    result = await setup.preview()
    assert result.status == "ok"
    assert (result.reader_policy, result.stores_copy, result.selected) == ("owner_only", False, 2)
    assert "stores no copy" in result.disclosure
    assert len(result.fingerprint) == 64 and result.evidence
    assert [scope.resource_id for scope in setup.channel.checked] == ["doc:one", "doc:two"]
    scope = setup.channel.checked[0]
    assert (scope.org, scope.namespace, scope.requester) == ("org", "team", "alice")
    assert (scope.connection_id, scope.connection_generation) == (_CONNECTION, 9)
    assert scope.approval_generation == 7 and scope.selection_generation == 1
    assert 0 < result.expires_at - int(time.time()) <= MAX_SELECTION_GRANT_AGE_SECONDS
    # A preview writes nothing.
    assert not setup.inserted and not setup.states and not setup.leases


@pytest.mark.asyncio
async def test_a_registration_writes_the_previewed_source_and_answers_its_id(setup) -> None:
    previewed = await setup.preview()
    result = await setup.register(previewed)
    assert result.status == "ok" and result.name == "handbook"
    assert set(result.model_dump(exclude_none=True)) == {"status", "source_id", "name"}
    assert setup.leases == [("org", "team")]
    assert setup.states == [("org", "team", "handbook", {"state_value": "", "detail": {}})]
    [row] = setup.inserted
    assert (row["org"], row["namespace"], row["name"]) == ("org", "team", "handbook")
    assert row["source_id"] == str(result.source_id) and row["active"] is True
    assert (row["kind"], row["source_kind"], row["credential_mode"]) == ("", "mcp", "worker")
    assert (row["owner_subject"], row["created_by"]) == ("alice", "alice")
    assert row["connection_id"] == str(_CONNECTION)
    assert not row["credential_enc"] and not row["secret_enc"] and not row["approval_enc"]
    stored = source_store._source(row)
    config, selected = decode_worker_source(stored)
    assert [item.id for item in selected] == ["doc:one", "doc:two"]
    assert config.mode == "live" and config.reader_policy == "owner_only"
    assert (config.worker_id, config.profile_digest) == (_WORKER, _DIGEST)
    assert (config.owner_connection_id, config.owner_connection_generation) == (_CONNECTION, 9)
    assert (config.approval_generation, config.selection_generation) == (7, 1)


@pytest.mark.asyncio
async def test_the_registered_row_serves_the_owners_live_read(setup) -> None:
    result = await setup.register(await setup.preview())
    stored = source_store._source(setup.inserted[0])

    async def standing(request):
        return ReaderStanding("alice")

    async def source(org, namespace, name):
        return stored

    async def connection(org, namespace, owner, worker, connection_id):
        binding = ReaderConnection(owner, worker, connection_id, 9, _DIGEST)
        return CurrentConnection(binding, True)

    async def approval(org, namespace, worker, digest, mode, team):
        return 7 if (mode, team) == ("live", False) else None

    read = CurrentRead(
        RequestedResource("org", "team", "handbook", "doc:two"),
        standing,
        source,
        connection,
        AsyncMock(return_value=None),
        approval,
    )
    scope = await read.resolve()
    assert scope.source_id == result.source_id and scope.resource_id == "doc:two"
    assert (scope.requester, scope.connection_id, scope.approval_generation) == (
        "alice",
        _CONNECTION,
        7,
    )
    # An unselected identity is not served.
    other = replace(read, request=RequestedResource("org", "team", "handbook", "doc:three"))
    with pytest.raises(WorkerReadRefused, match="denied"):
        await other.resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["preview", "register"])
async def test_a_refused_caller_is_denied_before_anything_else_is_read(setup, op) -> None:
    previewed = await setup.preview()
    setup.channel.checked.clear()
    setup.account_reads.clear()
    setup.subject = None
    setup.routes = None  # still `denied`, never `unavailable`
    result = await (setup.preview() if op == "preview" else setup.register(previewed))
    assert result.status == "denied"
    assert not setup.account_reads and not setup.channel.checked and not setup.inserted
    setup.auth = None
    assert (await (setup.preview() if op == "preview" else setup.register(previewed))).status == (
        "denied"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [{"mode": "snapshot"}, {"mode": "selected_refresh"}, {"team_access": True}],
    ids=["snapshot", "selected_refresh", "team"],
)
async def test_only_an_owner_only_live_source_is_served(setup, fields) -> None:
    previewed = await setup.preview()
    setup.channel.checked.clear()
    assert (await setup.preview(**fields)).status == "unavailable"
    assert (await setup.register(previewed, **fields)).status == "unavailable"
    assert setup.caller_checks and not setup.channel.checked and not setup.inserted


@pytest.mark.asyncio
async def test_without_routes_a_writer_hears_unavailable(setup) -> None:
    previewed = await setup.preview()
    setup.routes = None
    assert (await setup.preview()).status == "unavailable"
    assert (await setup.register(previewed)).status == "unavailable"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval",
    [None, WorkerApproval(7, LIVE, False, False), WorkerApproval(7, SNAPSHOT, False, True)],
    ids=["none", "inactive", "not-live"],
)
async def test_a_profile_not_approved_for_live_reads_is_unavailable(setup, approval) -> None:
    setup.approval = approval
    assert (await setup.preview()).status == "unavailable"
    assert not setup.channel.checked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account", [None, AccountState(9, False, None)], ids=["unlinked", "revoked"]
)
async def test_an_account_the_caller_has_not_linked_is_denied(setup, account) -> None:
    setup.account = account
    assert (await setup.preview()).status == "denied"
    assert setup.account_reads == [("org", "team", "alice", _WORKER, _CONNECTION)]
    assert not setup.channel.checked


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["SOURCE_EXISTS", "SOURCE_WORKER_OWNED"])
async def test_a_held_name_answers_name_taken(setup, code) -> None:
    previewed = await setup.preview()
    setup.free.side_effect = ValidationError("taken", code=code)
    assert (await setup.preview()).status == "name_taken"
    assert (await setup.register(previewed)).status == "name_taken"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_another_registry_refusal_is_the_adds_own_error(setup) -> None:
    setup.free.side_effect = ValidationError("full", code="SOURCE_QUOTA")
    with pytest.raises(ValidationError, match="full"):
        await setup.preview()


@pytest.mark.asyncio
async def test_an_erasure_that_may_reach_the_collection_is_denied(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(
        setup_source.source_ops,
        "_require_no_erasure",
        AsyncMock(side_effect=ErasureRunningError("erasing")),
    )
    assert (await setup.register(previewed)).status == "denied"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["denied", "reconnect", "unsupported", "timeout", "unavailable"])
async def test_a_refused_proof_answers_its_status(setup, reason) -> None:
    setup.channel.refusal = reason
    expected = {"reconnect": "denied", "unsupported": "denied"}.get(reason, reason)
    assert await setup.preview() == WorkerPreviewOutput(status=expected)


@pytest.mark.asyncio
async def test_a_proof_already_running_answers_overloaded(setup) -> None:
    setup.channel.refusal = "overloaded"
    assert (await setup.preview()).status == "overloaded"


@pytest.mark.asyncio
async def test_a_caller_who_loses_the_collection_mid_proof_is_denied(setup, monkeypatch) -> None:
    async def writer(auth, org, namespace) -> str:
        setup.caller_checks.append((org, namespace))
        if len(setup.caller_checks) > 2:
            raise WorkerSetupRefused()
        return "alice"

    monkeypatch.setattr(setup_source, "require_worker_writer", writer)
    assert (await setup.preview()).status == "denied"


@pytest.mark.asyncio
async def test_a_changed_preview_answers_stale(setup) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, fingerprint="0" * 64)).status == "stale"
    # Another selection or mode than the one previewed is another registration.
    reordered = list(reversed(_SELECTION))
    assert (await setup.register(previewed, selection=reordered)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["a", "not-sealed-here", "x" * 4096])
async def test_evidence_not_sealed_here_answers_stale(setup, evidence) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, evidence=evidence)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_is_bound_to_its_source_name(setup) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, name="another")).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_sealed_under_another_secret_answers_stale(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(settings, "jwt_secret", "another-unit-test-secret")
    assert (await setup.register(previewed)).status == "stale"


@pytest.mark.asyncio
async def test_expired_evidence_answers_stale(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    later = previewed.expires_at
    monkeypatch.setattr(register, "time", SimpleNamespace(time=lambda: later))
    assert (await setup.register(previewed)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        lambda s: setattr(s, "approval", WorkerApproval(8, LIVE, False, True)),
        lambda s: setattr(s, "account", AccountState(10, True, None)),
    ],
    ids=["approval-generation", "account-generation"],
)
async def test_the_registration_refences_the_approval_and_account(setup, change) -> None:
    previewed = await setup.preview()
    change(setup)
    assert (await setup.register(previewed)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_the_registration_rechecks_the_caller_under_the_lease(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    checks = len(setup.caller_checks)
    calls = iter(["alice", None])

    async def writer(auth, org, namespace) -> str:
        setup.caller_checks.append((org, namespace))
        subject = next(calls)
        if subject is None:
            raise WorkerSetupRefused()
        return subject

    for module in (register, setup_source):
        monkeypatch.setattr(module, "require_worker_writer", writer)
    assert (await setup.register(previewed)).status == "denied"
    assert len(setup.caller_checks) == checks + 2 and setup.leases
    assert not setup.inserted


@pytest.mark.asyncio
async def test_another_writer_cannot_register_the_callers_preview(setup) -> None:
    previewed = await setup.preview()
    setup.subject = "bob"
    assert (await setup.register(previewed)).status == "stale"
    assert setup.account_reads[-1][2] == "bob"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_from_one_collection_does_not_register_in_another(
    setup, monkeypatch
) -> None:
    previewed = await setup.preview()

    async def approval(key):
        return setup.approval

    monkeypatch.setattr(setup_source.approvals, "current", approval)
    result = await setup.register(previewed, namespace="other")
    assert result.status == "stale"
    assert ("org", "other") in setup.caller_checks
    assert setup.account_reads[-1][:2] == ("org", "other")
    assert not setup.inserted


@pytest.mark.asyncio
async def test_a_busy_source_lease_answers_overloaded(setup, monkeypatch) -> None:
    previewed = await setup.preview()

    @asynccontextmanager
    async def busy(org, namespace):
        raise OverloadedError("busy")
        yield

    monkeypatch.setattr(register.source_ops, "sources_lease", busy)
    assert (await setup.register(previewed)).status == "overloaded"


def test_only_the_registration_writes_an_active_worker_row() -> None:
    row = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=UUID(int=8),
        owner="alice",
        config=_config(),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )
    with pytest.raises(ValueError, match="only inactive"):
        source_store._raw_columns(row)


@pytest.mark.asyncio
async def test_the_registration_writer_refuses_any_other_row(monkeypatch) -> None:
    client = SimpleNamespace(insert=AsyncMock())
    monkeypatch.setattr(source_store, "_default_client", lambda: client)
    row = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=UUID(int=8),
        owner="alice",
        config=_config(),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )
    native = KnowledgeSource(
        org="org", namespace="team", name="handbook", kind="gdrive", source_id=str(UUID(int=8))
    )
    history = row.worker_history
    damaged = replace(row, worker_history=replace(history, config_json=json.dumps({"other": "x"})))
    for refused in (replace(row, active=False), native, damaged, replace(row, secret_enc="x")):
        with pytest.raises(ValueError):
            await source_store.insert_worker_registration(refused)
    client.insert.assert_not_awaited()
    await source_store.insert_worker_registration(row)
    client.insert.assert_awaited_once()


def _config():
    from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig

    return WorkerSourceConfig(
        version=1,
        worker_id=_WORKER,
        profile_digest=_DIGEST,
        approval_generation=7,
        owner_connection_id=_CONNECTION,
        owner_connection_generation=9,
        selection_generation=1,
        mode="live",
        reader_policy="owner_only",
    )


def test_no_wire_field_names_the_owner_or_the_source_id() -> None:
    fields = set(WorkerPreviewInput.model_fields)
    assert fields == {
        "org",
        "namespace",
        "name",
        "worker_id",
        "profile_digest",
        "connection_id",
        "mode",
        "team_access",
        "selection",
    }
    assert set(WorkerRegisterInput.model_fields) == fields | {"fingerprint", "evidence"}


@pytest.mark.parametrize(
    "fields",
    [
        {"selection": []},
        {"selection": [_SELECTION[0], _SELECTION[0]]},
        {
            "selection": [
                {"type": "resource", "id": f"doc:{i}"} for i in range(MAX_SETUP_RESOURCES + 1)
            ]
        },
        {"name": "Handbook"},
        {"name": "h"},
        {"profile_digest": "B" * 64},
    ],
    ids=["empty", "duplicate", "too-many", "upper-case", "short", "digest"],
)
def test_an_invalid_setup_is_refused_as_input(fields) -> None:
    with pytest.raises(pydantic.ValidationError):
        WorkerPreviewInput(**_body(**fields))


def test_the_setup_ops_need_a_writer_with_a_whole_namespace_token() -> None:
    preview_op = OPERATIONS_BY_NAME["knowledge.source.worker_preview"]
    register_op = OPERATIONS_BY_NAME["knowledge.source.worker_register"]
    assert preview_op.required_role == register_op.required_role == Role.WRITER
    assert preview_op.idempotent and not preview_op.audit
    assert not register_op.idempotent and register_op.audit
    assert {preview_op.name, register_op.name} <= NARROW_REFUSED_OPS
    assert preview_op.maturity == register_op.maturity == "experimental"
