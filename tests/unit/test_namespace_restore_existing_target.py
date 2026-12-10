"""`namespace.restore` into a registered target — active or soft-deleted — applies
the same admin + restricted check as `namespace.register`, and reactivating a
soft-deleted target carries its row forward. Both refuse a collection name, and a
fresh name that already holds data or grants someone else controls.
`namespace.register` keeps the row's `created_at` and `duplicate_threshold`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.core.principals import personal_name
from server.identity.api.models import (
    NamespaceDeleteInput,
    NamespaceRegisterInput,
    NamespaceRestoreInput,
    NamespaceSnapshotOutput,
    _SnapshotGrantRow,
)
from server.identity.app import namespace as h
from server.identity.app import namespace_snapshot
from server.identity.app.directory import IdentityDirectory
from server.operations.base import Role

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

ORG, NS = "clickhouse", "ops-deleted"
BORN = datetime(2025, 1, 2, 3, 4, 5)


def _deleted_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "owner_email": "owner@x",
        "description": "the original",
        "tags": ["qa"],
        "active": False,
        "kind": "memory",
        "classification": "standard",
        "visibility": "private",
        "join_policy": "closed",
        "contact_email": "owner@x",
        "password_hash": "hash",
        "duplicate_threshold": 0.93,
        "conversation_logging_enabled": False,
        "created_at": BORN,
        "updated_at": BORN,
    }
    row.update(over)
    return row


class _CH:
    def __init__(self, namespace_row: dict[str, Any] | None) -> None:
        self.namespace_row = namespace_row
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if "FROM loom.namespaces" in sql:
            row = self.namespace_row
            if row is None or ("active = true" in sql and not row["active"]):
                return None  # the filter ClickHouse would apply
            return dict(row)
        if "FROM loom.namespace_restore_progress" in sql:
            return next(
                (
                    {"details": row["details"]}
                    for row in self.rows_for("loom.namespace_restore_progress")
                    if (
                        row["org"],
                        row["namespace"],
                        row["snapshot_id"],
                        row["event"],
                        row["batch"],
                    )
                    == (
                        params["org"],
                        params["ns"],
                        params["sid"],
                        params["event"],
                        params["batch"],
                    )
                ),
                None,
            )
        if "FROM loom.namespace_grants FINAL" in sql and params and "sub" in params:
            return next(
                (
                    r
                    for r in reversed(self.rows_for("loom.namespace_grants"))
                    if r["subject"] == params["sub"]
                ),
                None,
            )
        return None  # the restore idempotency probe

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "restore_mutation_id =" in sql:
            return [
                {"version": row["version"]}
                for row in self.rows_for("loom.memory")
                if (str(row["memory_id"]), row["version"]) in params["expected"]
                and row.get("restore_mutation_id") == params["mutation"]
            ]
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.append((table, [dict(r) for r in rows]))
        if table == "loom.namespaces":
            self.namespace_row = dict(rows[-1])

    def rows_for(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserts if t == table for r in rows]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch):
    from server.observability import audit as _audit

    grants: dict[tuple[str, str, str], Role] = {}

    async def _grant(org: str, ns: str, subject: str) -> Role | None:
        return grants.get((org, ns, subject))

    async def _no_audit(*_a: Any, **_k: Any) -> str:
        return ""

    @asynccontextmanager
    async def _no_lease(*_a: Any) -> AsyncIterator[None]:
        yield

    async def _no_sources(*_a: Any) -> list[str]:
        return []

    async def _no_publication(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(h, "sources_lease", _no_lease)
    monkeypatch.setattr(h, "deactivate_namespace_sources", _no_sources)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(_audit, "emit", _no_audit)
    monkeypatch.setattr(_audit, "emit_strict", _no_audit)
    monkeypatch.setattr(
        namespace_snapshot.memory_snapshot, "publish_restore_batch", _no_publication
    )
    monkeypatch.setattr(
        namespace_snapshot.memory_snapshot, "queue_restore_embeddings", _no_publication
    )
    nc.reset()

    def _install(row: dict[str, Any] | None, caller: str, role: Role) -> _CH:
        ch = _CH(row)
        monkeypatch.setattr(h, "get_client", lambda: ch)
        monkeypatch.setattr(namespace_snapshot, "get_client", lambda: ch)
        monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: caller)
        set_current_auth(
            AuthInfo(
                subject=caller,
                org=ORG,
                namespaces=("*",),
                roles=(role,),
                is_service_account=False,
            )
        )
        return ch

    yield _install, grants
    nc.reset()
    set_current_auth(None)


def _restore_input(target: str = NS) -> NamespaceRestoreInput:
    payload = NamespaceSnapshotOutput(
        snapshot_id="88888888-8888-8888-8888-888888888888",
        org=ORG,
        source_namespace="elsewhere",
        created_at=datetime.now(UTC),
        memory_count=0,
        type_count=0,
        grant_count=0,
        audit_tail_count=0,
        include_embeddings=False,
        memories=[],
        types=[],
        grants=[],
        audit_tail=[],
    )
    return NamespaceRestoreInput(org=ORG, target_namespace=target, payload=payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [personal_name(ORG, "user:alice"), "col-team-notes", "@me"])
async def test_a_restore_into_a_collection_name_is_refused(wire, target: str) -> None:
    """A collection, an end user's personal one included, is reached only through its
    grants: a restore that found no row for the name would write a directory row, an
    admin grant and the payload's memories into it, as `namespace.register` may not."""
    install, _grants = wire
    ch = install(None, "mallory@x", Role.VIEWER)
    with pytest.raises(ValidationError):
        await namespace_snapshot.handle_namespace_restore(_restore_input(target))
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_register_refuses_a_collection_name(wire) -> None:
    install, _grants = wire
    ch = install(None, "mallory@x", Role.VIEWER)
    with pytest.raises(ValidationError):
        await h.handle_namespace_register(
            NamespaceRegisterInput(
                org=ORG, namespace=personal_name(ORG, "user:alice"), owner_email="mallory@x"
            )
        )
    assert ch.inserts == []


def _in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _yes(self: Any, org: str, namespace: str, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(IdentityDirectory, "in_use", _yes)


@pytest.mark.asyncio
async def test_register_refuses_an_unregistered_name_in_use(wire, monkeypatch) -> None:
    """A name holding data or grants with no registry row: a fresh register would make
    any viewer in the org admin of what is already there. The refusal is the one a
    registered name's non-admin gets."""
    install, _grants = wire
    _in_use(monkeypatch)
    ch = install(None, "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError, match="not an admin"):
        await h.handle_namespace_register(
            NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="mallory@x")
        )
    assert ch.inserts == []


def _register(caller: str) -> Any:
    return h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=caller)
    )


@pytest.mark.asyncio
async def test_an_admin_of_an_unregistered_name_in_use_registers_it(wire, monkeypatch) -> None:
    """The gate's own admin check decides: an org admin, or a subject with an admin grant
    there, already controls the name, so registering it grants nothing new."""
    install, grants = wire
    _in_use(monkeypatch)
    ch = install(None, "ops@x", Role.ADMIN)
    await _register("ops@x")
    assert [r["namespace"] for r in ch.rows_for("loom.namespaces")] == [NS]
    grants[(ORG, NS, "kim@x")] = Role.ADMIN
    ch = install(None, "kim@x", Role.VIEWER)
    await _register("kim@x")
    assert [r["namespace"] for r in ch.rows_for("loom.namespaces")] == [NS]


@pytest.mark.asyncio
async def test_a_token_limited_below_admin_on_the_name_cannot_register_it(
    wire, monkeypatch
) -> None:
    """A scoped token's role on the name is its ceiling, whatever its subject's grant."""
    install, grants = wire
    _in_use(monkeypatch)
    grants[(ORG, NS, "kim@x")] = Role.ADMIN
    ch = install(None, "kim@x", Role.VIEWER)
    set_current_auth(
        AuthInfo(
            subject="kim@x",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
            ns_roles=((NS, "viewer"),),
        )
    )
    with pytest.raises(AuthInsufficientError, match="not an admin"):
        await _register("kim@x")
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_with_auth_off_an_unregistered_name_in_use_registers(wire, monkeypatch) -> None:
    """No principal to keep out: a namespace written with auth off has no row, since
    auto-registration needs a token, and registering it afterwards still works."""
    install, _grants = wire
    _in_use(monkeypatch)
    ch = install(None, "you", Role.VIEWER)
    set_current_auth(None)
    await _register("you")
    assert [r["namespace"] for r in ch.rows_for("loom.namespaces")] == [NS]


@pytest.mark.asyncio
async def test_an_admin_restores_into_an_unregistered_target_in_use(wire, monkeypatch) -> None:
    install, grants = wire
    _in_use(monkeypatch)
    grants[(ORG, NS, "kim@x")] = Role.ADMIN
    ch = install(None, "kim@x", Role.VIEWER)
    out = await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert out.restored
    assert [r["namespace"] for r in ch.rows_for("loom.namespaces")] == [NS]


@pytest.mark.asyncio
async def test_a_restore_refuses_an_unregistered_target_in_use(wire, monkeypatch) -> None:
    install, _grants = wire
    _in_use(monkeypatch)
    ch = install(None, "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError, match="not an admin"):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_viewer_cannot_restore_into_a_soft_deleted_namespace(wire) -> None:
    install, _grants = wire
    ch = install(_deleted_row(), "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.rows_for("loom.namespace_grants") == []
    assert ch.rows_for("loom.namespaces") == []


@pytest.mark.asyncio
async def test_register_refuses_the_same_viewer_the_same_way(wire) -> None:
    install, _grants = wire
    install(_deleted_row(), "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError):
        await h.handle_namespace_register(
            NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="mallory@x")
        )


@pytest.mark.asyncio
async def test_a_registered_name_and_one_in_use_refuse_a_non_admin_alike(wire, monkeypatch) -> None:
    install, _grants = wire
    install(_deleted_row(active=True), "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError) as registered:
        await _register("mallory@x")
    _in_use(monkeypatch)
    install(None, "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError) as in_use:
        await _register("mallory@x")
    assert str(registered.value) == str(in_use.value)


@pytest.mark.asyncio
async def test_a_restricted_soft_deleted_target_refuses_a_wildcard_admin(wire) -> None:
    install, _grants = wire
    nc._cache[ORG] = (1e12, frozenset({NS}))
    ch = install(_deleted_row(classification="restricted"), "ops@x", Role.ADMIN)
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.rows_for("loom.namespace_grants") == []


@pytest.mark.asyncio
async def test_an_admin_restore_reactivates_the_row_it_found(wire) -> None:
    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    old = _deleted_row(classification="restricted")
    nc._cache[ORG] = (1e12, frozenset({NS}))
    # a named claim plus a direct admin grant passes the restricted check
    ch = install(old, "owner@x", Role.ADMIN)
    set_current_auth(
        AuthInfo(
            subject="owner@x",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    out = await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert out.restored is True
    (row,) = ch.rows_for("loom.namespaces")
    assert row["active"] is True and row["updated_at"] > BORN
    assert {k: v for k, v in row.items() if k not in ("active", "updated_at")} == {
        k: v for k, v in old.items() if k not in ("active", "updated_at")
    }
    assert row["classification"] == "restricted" and row["password_hash"] == "hash"


def test_register_keeps_created_at_and_duplicate_threshold() -> None:
    now = datetime(2026, 9, 28, 12, 0, 0)
    inp = NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="owner@x")
    row = h.registry_row(inp, _deleted_row(active=True), now)
    assert row["created_at"] == BORN and row["updated_at"] == now
    assert row["duplicate_threshold"] == pytest.approx(0.93)
    fresh = h.registry_row(inp, None, now)
    assert fresh["created_at"] == now and fresh["duplicate_threshold"] is None


@pytest.mark.asyncio
async def test_a_non_admin_learns_nothing_from_the_idempotency_probe(wire) -> None:
    """The snapshot was already restored into the target: a caller who may not restore
    there is refused, not told `restored=False` — that answer would say the snapshot
    reached a namespace they do not administer."""
    install, _grants = wire
    ch = install(_deleted_row(active=True), "mallory@x", Role.VIEWER)
    probed: list[str] = []
    base = ch.query_one

    async def query_one(sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        if "FROM loom.audit_log" in sql:
            probed.append(sql)
            return {"subject": "{}"}
        return await base(sql, params, **kw)

    ch.query_one = query_one  # type: ignore[method-assign]
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert probed == []


@pytest.mark.asyncio
async def test_the_auto_registered_owner_completes_a_registration_but_cannot_restore(
    wire,
) -> None:
    # A first write names its writer owner and grants nothing. Completing the
    # registration grants nothing either; a restore writes its payload's
    # grants and an admin grant for the caller, so it needs a real admin.
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    install, _grants = wire
    row = _deleted_row(active=True, owner_email="alice@x", tags=[AUTO_REGISTER_TAG])
    ch = install(row, "alice@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.rows_for("loom.namespace_grants") == []
    await h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="alice@x")
    )
    assert ch.rows_for("loom.namespace_grants") == []


@pytest.mark.asyncio
async def test_the_auto_registered_owner_cannot_complete_a_name_another_holds(
    wire,
) -> None:
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    install, _grants = wire
    row = _deleted_row(active=True, owner_email="alice@x", tags=[AUTO_REGISTER_TAG])
    ch = install(row, "alice@x", Role.VIEWER)
    row_read = ch.query_one

    async def _another_holds(sql: str, params: Any = None, **_k: Any) -> Any:
        return {"held": 1} if "AS held" in sql else await row_read(sql, params)

    ch.query_one = _another_holds  # type: ignore[method-assign]
    with pytest.raises(AuthInsufficientError):
        await _register("alice@x")
    assert ch.rows_for("loom.namespaces") == []


def _released_on_claim(monkeypatch: pytest.MonkeyPatch, ch: _CH, *modules: Any) -> None:
    """A release that lands while the change waits for the account's claim: the
    row the change reads is the released one, never the one before it."""

    released = False

    @asynccontextmanager
    async def released_meanwhile(org: str, namespace: str) -> AsyncIterator[None]:
        nonlocal released
        if not released:
            released = True
            assert ch.namespace_row is not None
            ch.namespace_row.update(
                active=False, owner_email="", contact_email="", password_hash=""
            )
        yield

    for module in modules:
        monkeypatch.setattr(module, "account_change", released_meanwhile)


@pytest.mark.asyncio
async def test_no_account_rewrite_puts_back_a_row_released_meanwhile(wire, monkeypatch) -> None:
    from server.core import ch as core_ch
    from server.identity.app import conversation_logging

    install, grants = wire
    grants[(ORG, NS, "ops@x")] = Role.ADMIN
    changes = [
        lambda: conversation_logging.set_conversation_logging(ORG, NS, True),
        lambda: namespace_snapshot.handle_namespace_restore(_restore_input()),
        lambda: h.handle_namespace_delete(NamespaceDeleteInput(org=ORG, namespace=NS)),
        lambda: h.handle_namespace_register(
            NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="ops@x")
        ),
    ]
    for change in changes:
        ch = install(_deleted_row(active=True), "ops@x", Role.ADMIN)
        monkeypatch.setattr(core_ch, "get_client", lambda ch=ch: ch)
        _released_on_claim(monkeypatch, ch, h, namespace_snapshot, conversation_logging)
        await change()
        assert all(r["password_hash"] == "" for r in ch.rows_for("loom.namespaces"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "skipped"),
    [({"memories": 2, "types": 0, "grants": 0, "erased_skipped": 1}, 1), ({"memories": 2}, 0)],
)
async def test_a_replay_answers_the_counts_of_the_restore_it_repeats(
    wire, counts: dict[str, int], skipped: int
) -> None:
    """A replay writes nothing and answers what its restore recorded; a restore by a build
    before `erased_skipped` left out nothing."""
    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    ch = install(_deleted_row(active=True), "owner@x", Role.ADMIN)
    set_current_auth(
        AuthInfo(
            subject="owner@x",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    base = ch.query_one

    async def query_one(sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        if "FROM loom.audit_log" in sql:
            return {
                "subject": json.dumps(
                    {"snapshot_id": "88888888-8888-8888-8888-888888888888", "counts": counts}
                )
            }
        return await base(sql, params, **kw)

    ch.query_one = query_one  # type: ignore[method-assign]
    out = await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert out.restored is False
    assert out.counts["erased_skipped"] == skipped and out.counts["memories"] == 2
    assert ch.rows_for("loom.namespaces") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_finish", [False, True])
async def test_a_restore_records_itself_after_its_memories_commit(
    wire, monkeypatch, concurrent_finish: bool
) -> None:
    """The restore's audit row, which marks it done for a replay, is written once its
    memories are committed, with the counts a replay answers."""
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import snapshot_rows
    from server.observability import audit as _audit

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    install(_deleted_row(active=True), "owner@x", Role.ADMIN)
    set_current_auth(
        AuthInfo(
            subject="owner@x",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    order: list[str] = []

    async def _insert(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        order.append(f"memories:{len(rows)}")

    pending = True
    lookups: list[tuple[str, str, str]] = []

    async def _pending(org: str, namespace: str, mutation: str) -> bool:
        lookups.append((org, namespace, mutation))
        return pending

    async def _record(*_a: Any, subject: dict[str, Any], **_k: Any) -> str:
        order.append(f"audit:{subject['counts']}")
        return ""

    monkeypatch.setattr(snapshot_rows, "commit_restore_batch", _insert)
    monkeypatch.setattr(snapshot_rows, "publication_pending", _pending)
    monkeypatch.setattr(_audit, "emit_strict", _record)
    if concurrent_finish:
        finish = namespace_snapshot._finish_restore

        async def _finish_after_another_caller(run, plan, erased):
            await finish(run, plan, erased)
            return await finish(run, plan, erased)

        monkeypatch.setattr(namespace_snapshot, "_finish_restore", _finish_after_another_caller)
    inp = _restore_input()
    memory = {
        "memory_id": "33333333-3333-3333-3333-333333333333",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": '"v"',
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
    }
    payload = inp.payload.model_copy(
        update={"memories": [_SnapshotMemoryRow(**memory)], "memory_count": 1}
    )
    request = inp.model_copy(update={"payload": payload})
    out = await namespace_snapshot.handle_namespace_restore(request)
    assert out.restored == (not concurrent_finish)
    assert out.publication_pending
    replay = await namespace_snapshot.handle_namespace_restore(request)
    assert not replay.restored and replay.publication_pending
    pending = False
    published = await namespace_snapshot.handle_namespace_restore(request)
    assert not published.restored and not published.publication_pending
    assert len(lookups) == 3 and all(item == lookups[0] for item in lookups)
    assert lookups[0][:2] == (ORG, NS) and lookups[0][2]
    counts = {"memories": 1, "types": 0, "grants": 0, "erased_skipped": 0}
    assert order == ["memories:1", f"audit:{counts}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["legacy", "incompatible", "new", "new_rebind"])
async def test_restore_of_authenticated_capture_waits_for_every_resolver(
    wire, monkeypatch, scenario
) -> None:
    """A restore must not introduce a captured row while a legacy resolver is live."""
    from server.core import ch as core_ch
    from server.core import instances
    from server.core.errors import BackendUnavailableError, ValidationError
    from server.identity.api.models import _SnapshotMemoryRow
    from server.settings import settings

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    target = (
        None
        if scenario in {"new", "new_rebind"}
        else _deleted_row(active=True, default_conflict_policy="auto_reinforce")
    )
    ch = install(target, "owner@x", Role.ADMIN)
    monkeypatch.setattr(settings, "deployment", "rolling-test")
    monkeypatch.setattr(core_ch, "get_client", lambda: ch)

    async def live_rows(_ch: Any) -> list[dict[str, Any]]:
        instance = (
            "legacy-resolver"
            if scenario == "legacy"
            else instances.NAMESPACE_RESTORE_PROGRESS_MARKER + "current"
        )
        return [{"instance_id": instance, "schema_version": 128}]

    monkeypatch.setattr(instances, "read_live", live_rows)
    memory_id = "33333333-3333-3333-3333-333333333333"
    value = '"captured"'
    value_json = "{}"
    content_sha256 = "ab" * 32
    inp = _restore_input()
    memory = _SnapshotMemoryRow(
        memory_id=memory_id,
        agent="agent",
        user_id="-",
        session_id="-",
        run_id="-",
        memory_key="captured",
        memory_type="semantic",
        capture_origin="codex",
        value=value,
        value_json=value_json,
        content_sha256=content_sha256,
        confidence=1.0,
        source_trace="",
        pinned=False,
    )
    payload = _capture_payload(inp.payload.model_copy(update={"memories": [memory]}))

    request = inp.model_copy(
        update={"payload": payload, "rebind_agent": "other" if scenario == "new_rebind" else None}
    )
    if scenario in {"new", "new_rebind"}:

        async def insert(rows, **kwargs):
            await kwargs["before_write"]()
            assert kwargs["capture_sources"][0]["memory_key"] == memory.memory_key
            if scenario == "new":
                assert (
                    ch.rows_for("loom.namespaces")[0]["default_conflict_policy"] == "manual_review"
                )
            assert rows[0]["capture_origin"] == ("" if scenario == "new_rebind" else "codex")
            return None

        monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", insert)
        assert (await namespace_snapshot.handle_namespace_restore(request)).restored
        return
    error, message = (
        (BackendUnavailableError, "unsupported resolver")
        if scenario == "legacy"
        else (ValidationError, "manual_review")
    )
    with pytest.raises(error, match=message):
        await namespace_snapshot.handle_namespace_restore(request)

    assert ch.inserts == []


# ------------------------------------------------- recoverable batch boundaries


def _capture_payload(payload: NamespaceSnapshotOutput) -> NamespaceSnapshotOutput:
    from server.settings import settings

    memories = [row.model_copy(update={"capture_origin": "codex"}) for row in payload.memories]
    proof = namespace_snapshot._captured_proof(
        payload.org,
        payload.source_namespace,
        payload.snapshot_id,
        memories,
        str(settings.jwt_secret),
    )
    return payload.model_copy(
        update={"memories": memories, "memory_count": len(memories), "capture_proof": proof}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True])
async def test_restore_creator_can_finish_grant_after_namespace_insert(
    wire, monkeypatch, delegated: bool
) -> None:
    from server.auth import delegation

    install, _grants = wire
    caller = "sa:restore" if delegated else "owner@x"
    ch = install(None, caller, Role.WRITER)
    auth = AuthInfo(
        subject=caller,
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN if delegated else Role.WRITER,),
        is_service_account=delegated,
        creator="owner@x" if delegated else "",
    )
    set_current_auth(auth)
    grant_active = True

    async def creator_active(*_a: Any) -> bool:
        return True

    async def live_grant(org: str, ns: str, subject: str) -> Role | None:
        if grant_active and any(
            (row["org"], row["namespace"], row["subject"], row["role"])
            == (org, ns, subject, "admin")
            for row in ch.rows_for("loom.namespace_grants")
        ):
            return Role.ADMIN
        return None

    monkeypatch.setattr(delegation, "creator_account_active", creator_active)
    monkeypatch.setattr(authz, "grant_role_for", live_grant)
    inp = _restore_input()
    restored_grant = _SnapshotGrantRow(subject="reader@x", role="viewer", granted_by="owner@x")
    inp.payload.grants = [restored_grant]
    inp.payload.grant_count = 1
    grant = h.insert_admin_grant

    async def interrupt(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("grant not sent")

    monkeypatch.setattr(h, "insert_admin_grant", interrupt)
    with pytest.raises(ConnectionError, match="grant not sent"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert ch.namespace_row is not None and ch.namespace_row["restore_setup_id"]
    assert ch.rows_for("loom.namespace_grants") == []

    monkeypatch.setattr(h, "insert_admin_grant", grant)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "other@x")
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(inp)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: caller)
    finish = namespace_snapshot._finish_restore

    async def interrupt_after_setup(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("response lost after setup")

    monkeypatch.setattr(namespace_snapshot, "_finish_restore", interrupt_after_setup)
    with pytest.raises(ConnectionError, match="response lost after setup"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert any(row["event"] == "setup" for row in ch.rows_for("loom.namespace_restore_progress"))

    monkeypatch.setattr(namespace_snapshot, "_finish_restore", finish)
    scoped = replace(auth, namespaces=(NS,), ns_roles=((NS, "admin"),))
    narrowed = [
        replace(scoped, ns_roles=((NS, "writer"),)),
        replace(scoped, write_namespaces=("other",)),
    ]
    if delegated:
        narrowed.append(replace(auth, roles=(Role.WRITER,)))
    before = list(ch.inserts)
    for token in narrowed:
        set_current_auth(token)
        with pytest.raises(AuthInsufficientError):
            await namespace_snapshot.handle_namespace_restore(inp)
        assert ch.inserts == before

    set_current_auth(auth)
    grant_active = False
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert ch.inserts == before
    grant_active = True

    set_current_auth(scoped if delegated else auth)
    result = await namespace_snapshot.handle_namespace_restore(inp)
    assert result.restored
    assert not (await namespace_snapshot.handle_namespace_restore(inp)).restored
    admin, reader = ch.rows_for("loom.namespace_grants")
    assert (admin["subject"], admin["role"]) == ("owner@x", "admin")
    assert (reader["subject"], reader["role"]) == ("reader@x", "viewer")


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True])
async def test_restore_refuses_setup_with_a_scoped_writer_ceiling(wire, delegated: bool) -> None:
    install, _grants = wire
    caller = "sa:restore" if delegated else "owner@x"
    ch = install(None, caller, Role.WRITER)
    set_current_auth(
        AuthInfo(
            subject=caller,
            org=ORG,
            namespaces=(NS,),
            roles=(Role.WRITER,),
            is_service_account=delegated,
            creator="owner@x" if delegated else "",
            ns_roles=((NS, "writer"),),
        )
    )
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.inserts == []


@pytest.fixture
def resumable_restore(wire, monkeypatch):
    from server.identity.api.models import _SnapshotMemoryRow
    from server.settings import settings

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    ch = install(
        _deleted_row(active=True, default_conflict_policy="manual_review"), "owner@x", Role.ADMIN
    )
    monkeypatch.setattr(settings, "ch_restore_batch_rows", 1)
    monkeypatch.setattr(settings, "pg_restore_batch_rows", 1)
    inp = _restore_input()
    payload = inp.payload.model_copy(
        update={
            "memories": [
                _SnapshotMemoryRow(
                    memory_id=f"33333333-3333-3333-3333-33333333333{i}",
                    agent="a",
                    user_id="-",
                    session_id="-",
                    run_id="-",
                    memory_key=f"key-{i}",
                    memory_type="semantic",
                    pinned=False,
                    value=f'"fact {i}"',
                    confidence=1.0,
                    source_trace="",
                )
                for i in range(3)
            ],
            "memory_count": 3,
        }
    )
    return ch, inp.model_copy(update={"payload": _capture_payload(payload)})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stripped", "forged", "renamed"])
async def test_a_modified_captured_snapshot_cannot_prepare_the_target(
    resumable_restore, monkeypatch, change
) -> None:
    ch, inp = resumable_restore
    payload = inp.payload
    lookup = ch.query_one

    async def capture_count(sql: str, params: Any = None, **kwargs: Any) -> Any:
        if "FROM loom.namespace_snapshots" in sql:
            assert "select_sequential_consistency = 1" in sql
            return {"captured_count": len(payload.memories)}
        return await lookup(sql, params, **kwargs)

    monkeypatch.setattr(ch, "query_one", capture_count)
    if change == "stripped":
        payload = payload.model_copy(
            update={
                "capture_proof": "",
                "source_namespace": "another-source",
                "memories": [
                    row.model_copy(update={"capture_origin": ""}) for row in payload.memories
                ],
            }
        )
    elif change == "forged":
        payload = payload.model_copy(update={"capture_proof": "0" * 64})
    else:
        first, *remaining = payload.memories
        payload = payload.model_copy(
            update={"memories": [first.model_copy(update={"memory_key": "renamed"}), *remaining]}
        )

    with pytest.raises(PreconditionFailedError, match="provenance cannot be verified"):
        await namespace_snapshot.handle_namespace_restore(
            inp.model_copy(update={"payload": payload})
        )
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_captured_restore_claims_each_batch_separately(
    resumable_restore, monkeypatch
) -> None:
    ch, inp = resumable_restore
    now = 0
    claims: list[tuple[int, int]] = []
    held = False

    @asynccontextmanager
    async def claim(*_scope: str):
        nonlocal held
        assert not held
        held = True
        entered = now
        try:
            yield
        finally:
            held = False
            assert now - entered < 20
            claims.append((entered, now))

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        nonlocal now
        assert held and len(rows) == 1 and rows[0]["capture_origin"] == "codex"
        now += 8
        await ch.insert("loom.memory", rows)

    async def publish(*_a: Any, **_k: Any) -> None:
        assert not held

    monkeypatch.setattr(namespace_snapshot, "account_change", claim)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "queue_restore_embeddings", publish)
    result = await namespace_snapshot.handle_namespace_restore(inp)
    assert now == 24
    assert [(start, end) for start, end in claims if end > start] == [(0, 8), (8, 16), (16, 24)]
    assert result.restored and result.counts["memories"] == 3
    assert ch.rows_for("loom.namespace_grants") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize("postgres", [False, True])
async def test_restore_recovers_only_its_committed_versions(
    resumable_restore, monkeypatch, after_commit: bool, postgres: bool
) -> None:
    ch, inp = resumable_restore
    pg_revisions: list[dict[str, Any]] = []
    sends: list[str] = []
    journal_table = "loom.namespace_restore_progress"

    async def pg_fetch(
        sql: str, org: str, ns: str, ids: list[Any], versions: list[int], mutation: str
    ) -> Any:
        assert "loom.memory_revisions" in sql and (org, ns) == (ORG, NS)
        expected = {
            (str(memory_id), version) for memory_id, version in zip(ids, versions, strict=True)
        }
        return [
            {"version": r["version"]}
            for r in pg_revisions
            if (str(r["memory_id"]), r["version"]) in expected
            and r.get("restore_mutation_id") == mutation
        ]

    async def not_pending(*_a: Any) -> bool:
        return False

    async def no_erasure(_org: str, _ns: str, memories: Any) -> tuple[Any, int]:
        return list(memories), 0

    async def bump_policy(org: str, *_scopes: str) -> None:
        assert org == ORG

    if postgres:
        monkeypatch.setattr(namespace_snapshot.pg, "enabled", lambda: True)
        monkeypatch.setattr(namespace_snapshot.pg, "fetch", pg_fetch)
        monkeypatch.setattr(namespace_snapshot.pg, "bump_policy", bump_policy)
        monkeypatch.setattr(namespace_snapshot.memory_snapshot, "without_erased", no_erasure)
        monkeypatch.setattr(namespace_snapshot.memory_snapshot, "publication_pending", not_pending)

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        (row,) = rows
        sends.append(row["memory_key"])
        lost_reply = sends == ["key-0", "key-1"]
        if lost_reply and not after_commit:
            raise ConnectionError("before commit")
        await before_write(SimpleNamespace(fetch=pg_fetch) if postgres else None)
        if postgres:
            pg_revisions.append(dict(row))
        else:
            await ch.insert("loom.memory", rows)
        if lost_reply:
            raise ConnectionError("after commit")

    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    with pytest.raises(ConnectionError, match="commit"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert [r["batch"] for r in ch.rows_for(journal_table) if r["event"] == "batch"] == [0]

    # A newer unrelated version, even of the same content, is not a restore receipt.
    authority = pg_revisions if postgres else ch.rows_for("loom.memory")
    newest = authority[-1]
    newer = {**newest, "version": newest["version"] + 500, "restore_mutation_id": ""}
    if postgres:
        pg_revisions.append(newer)
    else:
        await ch.insert("loom.memory", [newer])
    result = await namespace_snapshot.handle_namespace_restore(inp)
    assert sends == (
        ["key-0", "key-1", "key-2"] if after_commit else ["key-0", "key-1", "key-1", "key-2"]
    )
    assert result.restored and result.counts == {
        "memories": 3,
        "types": 0,
        "grants": 0,
        "erased_skipped": 0,
    }
    assert ch.rows_for("loom.namespace_grants") == []
    assert not (await namespace_snapshot.handle_namespace_restore(inp)).restored
    with pytest.raises(PreconditionFailedError, match="different restore payload"):
        await namespace_snapshot.handle_namespace_restore(
            inp.model_copy(update={"rebind_agent": "other"})
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", ["fresh", "old_history", "explicit"])
async def test_restore_retry_respects_earliest_history_expiry(
    resumable_restore, monkeypatch, expiry: str
) -> None:
    ch, inp = resumable_restore
    assert ch.namespace_row is not None
    ch.namespace_row["retention_days"] = 30
    now = BORN.timestamp()
    monkeypatch.setattr(
        namespace_snapshot,
        "time",
        SimpleNamespace(time=lambda: now, time_ns=lambda: int(now) * 1_000_000_000),
    )
    created = datetime.fromtimestamp(now - (2 * 86_400 if expiry == "old_history" else 0), UTC)
    expires = datetime.fromtimestamp(now, UTC) if expiry == "explicit" else None
    inp = inp.model_copy(
        update={
            "payload": inp.payload.model_copy(
                update={
                    "memories": [
                        memory.model_copy(update={"created_at": created, "expires_at": expires})
                        for memory in inp.payload.memories
                    ]
                }
            )
        }
    )
    sends = []

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        sends.append(rows[0]["memory_key"])
        if len(sends) == 1:
            raise ConnectionError("restore insert did not answer")
        await ch.insert("loom.memory", rows)

    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    with pytest.raises(ConnectionError, match="restore insert"):
        await namespace_snapshot.handle_namespace_restore(inp)
    if expiry != "fresh":
        with pytest.raises(PreconditionFailedError, match="may have removed"):
            await namespace_snapshot.handle_namespace_restore(inp)
        assert sends == ["key-0"]
    else:
        assert (await namespace_snapshot.handle_namespace_restore(inp)).restored
        assert sends == ["key-0", "key-0", "key-1", "key-2"]


@pytest.mark.asyncio
async def test_postgres_restore_refuses_replay_after_receipt_payload_cleanup(monkeypatch) -> None:
    from server.memory.store import restore_progress

    async def fetch(sql: str, *_parameters: Any) -> list[dict[str, Any]]:
        assert "r.row IS NULL" in sql
        return [{"version": 7, "cleared": True}]

    monkeypatch.setattr(restore_progress.pg, "enabled", lambda: True)
    monkeypatch.setattr(restore_progress.pg, "fetch", fetch)
    with pytest.raises(PreconditionFailedError, match="history cleanup"):
        await restore_progress.committed_versions(
            object(), ORG, NS, "restore", [("00000000-0000-0000-0000-000000000007", 7)]
        )


@pytest.mark.asyncio
async def test_erasure_removing_an_unacknowledged_receipt_prevents_replay(
    resumable_restore, monkeypatch
) -> None:
    ch, inp = resumable_restore
    sends: list[str] = []

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        sends.extend(r["memory_key"] for r in rows)
        await ch.insert("loom.memory", rows)
        raise ConnectionError("response lost")

    async def erasure(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"scope_type": "namespace", "scope_value": NS}]

    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    with pytest.raises(ConnectionError):
        await namespace_snapshot.handle_namespace_restore(inp)
    ch.inserts = [(table, rows) for table, rows in ch.inserts if table != "loom.memory"]
    monkeypatch.setattr(namespace_snapshot.erasure_ledger, "unfinished_reaching", erasure)
    with pytest.raises(PreconditionFailedError, match="may have removed"):
        await namespace_snapshot.handle_namespace_restore(inp)
    with pytest.raises(PreconditionFailedError, match="evidence was removed"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert sends == ["key-0"]


@pytest.mark.asyncio
async def test_two_retries_share_batch_checkpoints(resumable_restore, monkeypatch) -> None:
    ch, inp = resumable_restore
    lock = asyncio.Lock()

    @asynccontextmanager
    async def claim(*_scope: str):
        async with lock:
            yield

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        await ch.insert("loom.memory", rows)

    async def publish(*_a: Any, **_k: Any) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(namespace_snapshot, "account_change", claim)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "queue_restore_embeddings", publish)
    first, second = await asyncio.gather(
        namespace_snapshot.handle_namespace_restore(inp),
        namespace_snapshot.handle_namespace_restore(inp),
    )
    assert first.counts == second.counts
    assert first.restored != second.restored
    assert [r["memory_key"] for r in ch.rows_for("loom.memory")] == ["key-0", "key-1", "key-2"]


@pytest.mark.asyncio
async def test_clickhouse_checkpoint_does_not_skip_pending_embeddings(
    resumable_restore, monkeypatch
) -> None:
    ch, inp = resumable_restore
    queued: list[str] = []

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        await ch.insert("loom.memory", rows)

    async def queue(rows: Any, mutation: str, *, ch: Any) -> None:
        assert any(
            row["event"] == "batch" for row in ch.rows_for("loom.namespace_restore_progress")
        )
        if not queued:
            queued.append("interrupted")
            raise ConnectionError("embedding write interrupted")
        queued.extend(row["memory_key"] for row in rows)

    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "queue_restore_embeddings", queue)
    with pytest.raises(ConnectionError, match="embedding write interrupted"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert len(ch.rows_for("loom.memory")) == 1
    assert (await namespace_snapshot.handle_namespace_restore(inp)).restored
    assert len(ch.rows_for("loom.memory")) == 3
    assert queued == ["interrupted", "key-0", "key-1", "key-2"]


@pytest.mark.asyncio
async def test_later_capture_batch_rechecks_target_policy(resumable_restore, monkeypatch) -> None:
    ch, inp = resumable_restore

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        await ch.insert("loom.memory", rows)

    async def publish(*_a: Any, **_k: Any) -> None:
        assert ch.namespace_row is not None
        ch.namespace_row["default_conflict_policy"] = "auto_reinforce"

    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "queue_restore_embeddings", publish)
    with pytest.raises(ValidationError, match="manual_review"):
        await namespace_snapshot.handle_namespace_restore(inp)
    assert [row["memory_key"] for row in ch.rows_for("loom.memory")] == ["key-0"]


@pytest.mark.asyncio
@pytest.mark.suite_gate
async def test_restore_rechecks_suite_holds_before_admitting_each_batch(
    resumable_restore, monkeypatch
) -> None:
    from server.core.errors import ChecksRequiredError
    from server.memory.domain.suite_gate import Check, SuiteAnswer
    from server.memory.store import suite_gate

    ch, inp = resumable_restore
    holds = False

    async def read_pairs(org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        answered = frozenset((org, namespace, key, digest) for key, digest in pairs)
        return SuiteAnswer(
            answered=answered,
            checks={
                pair: Check(
                    suite="restore", revision=1, state="missing", passed=0, failed=0, unavailable=0
                )
                for pair in answered
                if holds and pair[2] == "key-1"
            },
        )

    async def commit(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        await ch.insert("loom.memory", rows)

    async def publish(rows: Any, _mutation: str, *, ch: Any) -> None:
        nonlocal holds
        if rows[0]["memory_key"] == "key-0":
            holds = True

    monkeypatch.setattr(suite_gate, "read_pairs", read_pairs)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "commit_restore_batch", commit)
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "queue_restore_embeddings", publish)
    with pytest.raises(ChecksRequiredError) as refused:
        await namespace_snapshot.handle_namespace_restore(inp)
    assert [hold.memory_key for hold in refused.value.held] == ["key-1"]
    assert [row["memory_key"] for row in ch.rows_for("loom.memory")] == ["key-0"]
    attempts = ch.rows_for("loom.namespace_restore_progress")
    assert [row["batch"] for row in attempts if row["event"] == "attempt"] == [0]

    holds = False
    assert (await namespace_snapshot.handle_namespace_restore(inp)).restored
    assert [row["memory_key"] for row in ch.rows_for("loom.memory")] == ["key-0", "key-1", "key-2"]


# ------------------------------------------------- a required regression suite

_HELD_KEY, _HELD_TEXT = "metric/net_revenue/definition", "Net revenue is gross less refunds."


def _held_restore(wire: Any, monkeypatch: pytest.MonkeyPatch, **memory: Any) -> tuple[Any, ...]:
    """An administrator's restore of one memory under a key a required suite covers
    with no results recorded, into the soft-deleted target. Returns the client, the
    input, the batches handed to the insert and the audit rows written."""
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import snapshot_rows
    from server.memory.domain.suite_gate import Check, SuiteAnswer
    from server.memory.store import suite_gate
    from server.observability import audit as _audit

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    ch = install(_deleted_row(), "owner@x", Role.ADMIN)
    set_current_auth(
        AuthInfo(
            subject="owner@x",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )

    async def _reader(org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        named = [(org, namespace, key, sha) for key, sha in pairs]
        return SuiteAnswer(frozenset(named), {p: Check("finance", 2, "missing") for p in named})

    written: list[int] = []
    audited: list[dict[str, Any]] = []

    async def _insert(rows: Any, *, ch: Any, before_write: Any, **_kw: Any) -> None:
        await before_write()
        written.append(len(rows))

    async def _record(*_a: Any, subject: dict[str, Any], **_k: Any) -> str:
        audited.append(subject)
        return ""

    monkeypatch.setattr(suite_gate, "_reader", _reader)
    monkeypatch.setattr(snapshot_rows, "commit_restore_batch", _insert)
    monkeypatch.setattr(_audit, "emit_strict", _record)
    row = {
        "memory_id": "33333333-3333-3333-3333-333333333333",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "memory_key": _HELD_KEY,
        "memory_type": "semantic",
        "value": json.dumps(_HELD_TEXT),
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
        **memory,
    }
    inp = _restore_input()
    payload = inp.payload.model_copy(
        update={"memories": [_SnapshotMemoryRow(**row)], "memory_count": 1}
    )
    return ch, inp.model_copy(update={"payload": payload}), written, audited


@pytest.mark.asyncio
@pytest.mark.suite_gate
async def test_a_restore_a_required_suite_holds_changes_no_namespace_row_and_no_grant(
    wire, monkeypatch
) -> None:
    """Fails when a restore a required suite refuses reactivates its soft-deleted
    target, writes the caller's grant, writes a memory or records itself as done: the
    same snapshot could then not be restored once results exist."""
    from server.core.errors import ChecksRequiredError
    from server.core.hashing import sha256_value

    ch, inp, written, audited = _held_restore(wire, monkeypatch)

    with pytest.raises(ChecksRequiredError) as refused:
        await namespace_snapshot.handle_namespace_restore(inp)

    assert (ch.inserts, written, audited) == ([], [], [])
    assert refused.value.extra["held_total"] == 1
    assert refused.value.extra["held"] == [
        {
            "memory_key": _HELD_KEY,
            "suite": "finance",
            "revision": 2,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "content_sha256": sha256_value(_HELD_TEXT),
        }
    ]


@pytest.mark.asyncio
@pytest.mark.suite_gate
async def test_a_restore_of_text_the_target_serves_is_not_held(wire, monkeypatch) -> None:
    """Fails when a restore of the text a covered key already serves is refused: it
    serves no new text, whatever the suite holds for it."""
    import server.memory.store as store

    ch, inp, written, audited = _held_restore(wire, monkeypatch)
    read: list[Any] = []

    async def _heads(keys: list[Any], **_: Any) -> dict[Any, Any]:
        read.extend(keys)
        return {
            k: store.MemoryRow(
                memory_id="44444444-4444-4444-4444-444444444444",
                org=ORG,
                namespace=NS,
                agent="a",
                user_id="-",
                session_id="-",
                memory_key=_HELD_KEY,
                memory_type="semantic",
                value=_HELD_TEXT,
                confidence=1.0,
                version=7,
                pinned=True,
                created_at=BORN,
                expires_at=None,
            )
            for k in keys
        }

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)

    out = await namespace_snapshot.handle_namespace_restore(inp)

    assert out.restored is True and written == [1] and len(audited) == 1
    # Preflight and batch admission both check the only head the suites would hold.
    assert read == [(ORG, NS, "a", "-", "-", _HELD_KEY)] * 2
    assert [r["active"] for r in ch.rows_for("loom.namespaces")] == [True]


@pytest.mark.asyncio
@pytest.mark.suite_gate
async def test_a_restore_refusal_carries_the_hash_of_a_high_row(wire, monkeypatch) -> None:
    """Fails when the refusal withholds the content hash of a held row graded `high`:
    the payload carried the row's value, and results are recorded under that hash."""
    from server.core.errors import ChecksRequiredError
    from server.core.hashing import sha256_value

    _ch, inp, _written, _audited = _held_restore(wire, monkeypatch, sensitivity="high")

    with pytest.raises(ChecksRequiredError) as refused:
        await namespace_snapshot.handle_namespace_restore(inp)

    (entry,) = refused.value.extra["held"]
    assert entry["content_sha256"] == sha256_value(_HELD_TEXT)
    assert sha256_value(_HELD_TEXT) in refused.value.message
