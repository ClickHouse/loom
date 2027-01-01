"""`namespace.restore` into a registered target — active or soft-deleted — applies
the same admin + restricted check as `namespace.register`, and reactivating a
soft-deleted target carries its row forward. Both refuse a collection name, and a
fresh name that already holds data or grants someone else controls.
`namespace.register` keeps the row's `created_at` and `duplicate_threshold`."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.grant_cache import GrantMap
from server.core.naming import shadow_of
from server.core.principals import personal_name
from server.identity.api.models import (
    NamespaceDeleteInput,
    NamespaceRegisterInput,
    NamespaceRestoreInput,
    NamespaceSnapshotOutput,
)
from server.identity.app import namespace as h
from server.identity.app import namespace_snapshot
from server.identity.app.directory import IdentityDirectory
from server.memory.app import labels
from server.memory.domain.labels import ItemEvidence, LabelSet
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
        return None  # the restore idempotency probe

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.append((table, [dict(r) for r in rows]))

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

    monkeypatch.setattr(h, "sources_lease", _no_lease)
    monkeypatch.setattr(h, "deactivate_namespace_sources", _no_sources)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(_audit, "emit", _no_audit)
    monkeypatch.setattr(_audit, "emit_strict", _no_audit)
    # The restorer's run read nothing: a row no stored version or seal verifies is its
    # content with the payload's namespace entries alone.
    read = LabelSet((), (), "person", "person")
    monkeypatch.setattr(labels, "restore_reads", AsyncMock(return_value=(read, ItemEvidence())))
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
@pytest.mark.parametrize("taken_in", [ORG, "rival"])
async def test_a_restore_names_where_its_snapshot_was_taken_only_in_its_scoped_row(
    wire, monkeypatch, taken_in: str
) -> None:
    """A payload says where it was taken, and its caller sends it. Fails when the
    namespace row a restore creates, which every member of the target reads, names that
    org or namespace, or when the restore's audit row keeps them in fields its readers
    do not scope."""
    from server.erasure.domain.failure_reason import caller_audit_subject
    from server.observability import audit as _audit

    install, _grants = wire
    ch = install(None, "kim@x", Role.WRITER)
    recorded: list[dict[str, Any]] = []

    async def _record(**row: Any) -> str:
        recorded.append(row)
        return ""

    monkeypatch.setattr(_audit, "emit_strict", _record)
    inp = _restore_input()
    payload = inp.payload.model_copy(update={"org": taken_in})
    out = await namespace_snapshot.handle_namespace_restore(
        inp.model_copy(update={"payload": payload})
    )
    assert out.restored
    [created] = ch.rows_for("loom.namespaces")
    assert (created["namespace"], created["owner_email"]) == (NS, "kim@x")
    assert created["description"] == "Restored from a snapshot"
    [row] = recorded
    assert (row["event_type"], row["org"], row["namespace"]) == ("namespace.restore", ORG, NS)
    subject = row["subject"]
    assert (subject["source_org"], subject["source_namespace"]) == (taken_in, "elsewhere")
    stored = json.dumps(subject)
    reads = frozenset({"elsewhere"})
    whole = caller_audit_subject(row["event_type"], stored, readable_names=reads, org=ORG)
    # Only a reader of the source in the target's own org gets the row as stored.
    assert (whole == stored) is (taken_in == ORG)
    for answered in (whole, caller_audit_subject(row["event_type"], stored, org=ORG)):
        if answered != stored:
            assert "elsewhere" not in answered and "rival" not in answered
            assert json.loads(answered)["counts"] == subject["counts"]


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


def _directory_read_before_the_delete(monkeypatch: pytest.MonkeyPatch) -> Any:
    """This process's unexpired read of the org's namespace directory, taken while the
    namespace was live: another process served its delete."""
    from server.identity.app import namespace_kinds

    seen = namespace_kinds.Directory({NS: "memory"})
    monkeypatch.setitem(namespace_kinds._cache, ORG, (float("inf"), seen))
    return seen


@pytest.mark.asyncio
async def test_a_restore_that_brings_a_namespace_back_expires_this_processes_directory(
    wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when this process's read of the org's soft-deleted namespaces outlives a
    restore that brought one back: an op by memory id served here leaves a namespace it
    counts deleted out of the holders of its ids. Or when the expired read counts the
    namespace deleted, which a read that then fails would serve a fan-out."""
    from server.identity.app import namespace_kinds

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    install(_deleted_row(), "owner@x", Role.ADMIN)
    seen = _directory_read_before_the_delete(monkeypatch)
    out = await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert out.restored is True
    assert namespace_kinds._cache[ORG] == (0.0, seen)


@pytest.mark.asyncio
async def test_a_register_that_brings_a_namespace_back_expires_this_processes_directory(
    wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when this process's read of the org's soft-deleted namespaces outlives a
    register that brought one back, or when the expired read counts the namespace
    deleted, as for a restore. A register of a live namespace expires nothing, and one
    that soft-deletes it expires the read again."""
    from server.identity.app import namespace_kinds

    install, grants = wire
    grants[(ORG, NS, "owner@x")] = Role.ADMIN
    ch = install(_deleted_row(), "owner@x", Role.ADMIN)
    seen = _directory_read_before_the_delete(monkeypatch)
    back = NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="owner@x", active=True)
    await h.handle_namespace_register(back)
    (row,) = ch.rows_for("loom.namespaces")
    assert row["active"] is True
    assert namespace_kinds._cache[ORG] == (0.0, seen)
    ch.namespace_row = row
    monkeypatch.setitem(namespace_kinds._cache, ORG, (float("inf"), seen))
    await h.handle_namespace_register(back)
    assert namespace_kinds._cache[ORG] == (float("inf"), seen)
    await h.handle_namespace_register(back.model_copy(update={"active": False}))
    assert ch.rows_for("loom.namespaces")[-1]["active"] is False
    assert namespace_kinds._cache[ORG] == (0.0, seen)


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
async def test_the_auto_registered_owner_edits_the_registration_again_after_completing_it(
    wire,
) -> None:
    # A completion that sends no tags keeps the `auto-registered` marker, so the owner
    # changes the row again while nobody else holds a live grant, still granted nothing.
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    install, _grants = wire
    row = _deleted_row(active=True, owner_email="alice@x", tags=[AUTO_REGISTER_TAG])
    ch = install(row, "alice@x", Role.VIEWER)
    for policy in ("approval", "open"):
        await h.handle_namespace_register(
            NamespaceRegisterInput(org=ORG, namespace=NS, owner_email="alice@x", join_policy=policy)
        )
        written = ch.rows_for("loom.namespaces")[-1]
        assert written["join_policy"] == policy and written["tags"] == [AUTO_REGISTER_TAG]
        ch.namespace_row = written
    assert ch.rows_for("loom.namespace_grants") == []


@pytest.mark.asyncio
async def test_the_auto_registered_owner_cannot_complete_a_name_another_holds(
    wire,
) -> None:
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    install, _grants = wire
    row = _deleted_row(active=True, owner_email="alice@x", tags=[AUTO_REGISTER_TAG])
    ch = install(row, "alice@x", Role.VIEWER)

    # Who else holds a live grant: someone does, on the name asked about.
    async def _another_holds(sql: str, params: Any = None, **_k: Any) -> Any:
        held = "FROM loom.namespace_grants" in sql and "NOT IN" in sql
        return [{"namespace": ns} for ns in params["ns"]] if held else []

    ch.query_all = _another_holds  # type: ignore[method-assign]
    with pytest.raises(AuthInsufficientError):
        await _register("alice@x")
    assert ch.rows_for("loom.namespaces") == []


def _released_on_claim(monkeypatch: pytest.MonkeyPatch, ch: _CH, *modules: Any) -> None:
    """A release that lands while the change waits for the account's claim: the
    row the change reads is the released one, never the one before it."""

    @asynccontextmanager
    async def released_meanwhile(org: str, namespace: str) -> AsyncIterator[None]:
        assert ch.namespace_row is not None
        ch.namespace_row.update(active=False, owner_email="", contact_email="", password_hash="")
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
async def test_a_restore_records_itself_after_its_memories_commit(wire, monkeypatch) -> None:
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

    async def _insert(rows: Any, *, ch: Any) -> tuple[bool, list[Any]]:
        order.append(f"memories:{len(rows)}")
        return True, []  # a batch's publication left to the delivery worker

    async def _record(*_a: Any, subject: dict[str, Any], **_k: Any) -> str:
        order.append(f"audit:{subject['counts']}")
        return ""

    monkeypatch.setattr(snapshot_rows, "insert_version_rows", _insert)
    monkeypatch.setattr(_audit, "emit_strict", _record)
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
    out = await namespace_snapshot.handle_namespace_restore(
        inp.model_copy(update={"payload": payload})
    )
    assert out.restored is True and out.publication_pending is True
    # No stored version matches the row and it carries no seal: the caller's content.
    counts = {"memories": 1, "types": 0, "grants": 0, "erased_skipped": 0, "written_as_content": 1}
    assert order == ["memories:1", f"audit:{counts}"]


@pytest.mark.asyncio
async def test_a_row_protection_leaves_out_is_not_counted_as_written(wire, monkeypatch) -> None:
    """Fails when the answer counts a row as written as the caller's content while memory
    protection left it out, before the restore wrote (`without_protected`) or while it
    wrote (`insert_version_rows`): each such row is counted in `skipped_protected` alone."""
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import snapshot_rows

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

    async def _judged(rows: Any, *, ch: Any) -> tuple[list[Any], int]:
        kept = [r for r in rows if r["memory_key"] != "before"]
        return kept, len(rows) - len(kept)

    async def _insert(rows: Any, *, ch: Any) -> tuple[bool, list[Any]]:
        return False, [r for r in rows if r["memory_key"] == "during"]

    monkeypatch.setattr(snapshot_rows, "without_protected", _judged)
    monkeypatch.setattr(snapshot_rows, "insert_version_rows", _insert)
    inp = _restore_input()
    memories = [
        _SnapshotMemoryRow(
            memory_id=f"3333333{i}-3333-3333-3333-333333333333",
            agent="a",
            user_id="-",
            session_id="-",
            run_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f'"{key}"',
            confidence=1.0,
            source_trace="",
            pinned=False,
        )
        for i, key in enumerate(("before", "during", "written"))
    ]
    payload = inp.payload.model_copy(update={"memories": memories, "memory_count": 3})
    out = await namespace_snapshot.handle_namespace_restore(
        inp.model_copy(update={"payload": payload})
    )
    assert out.counts == {
        "memories": 3,
        "types": 0,
        "grants": 0,
        "erased_skipped": 0,
        "written_as_content": 1,
        "skipped_protected": 2,
    }


@pytest.mark.asyncio
async def test_a_row_the_insert_left_out_retires_no_version_under_the_other_name(
    wire, monkeypatch
) -> None:
    """Both restored keys hold a live version under the other name, the target's derived
    shadow. Fails when the restore retires the one of the key whose row the insert left
    out because its memory turned protected while it wrote (`insert_version_rows`): no
    restored row took its place, so its writer never asked for its removal. The written
    key's version there is retired, as a keyed write's is."""
    import server.memory.store as memory_repo
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import handlers, snapshot_rows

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
    retired: list[Any] = []

    async def _insert(rows: Any, *, ch: Any) -> tuple[bool, list[Any]]:
        return False, [r for r in rows if r["memory_key"] == "during"]

    async def _heads(keys: Any, **_: Any) -> dict[Any, Any]:
        # Each key's live version under the shadow, and none under the target.
        return {
            k: {"namespace": k[1], "memory_key": k[5], "content_sha256": "c" * 64, "value": '"v"'}
            for k in keys
            if k[1] == shadow_of(NS)
        }

    async def _tombstone(rows: Any, *, trace: str, op: str, superseded: bool) -> list[Any]:
        assert (trace, op, superseded) == ("superseded:label", "namespace.restore", True)
        retired.extend(rows)
        return list(rows)

    monkeypatch.setattr(snapshot_rows, "insert_version_rows", _insert)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", _heads)
    monkeypatch.setattr(handlers, "tombstone_unannounced", _tombstone)
    inp = _restore_input()
    memories = [
        _SnapshotMemoryRow(
            memory_id=f"3333333{i}-3333-3333-3333-333333333333",
            agent="a",
            user_id="-",
            session_id="-",
            run_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f'"{key}"',
            confidence=1.0,
            source_trace="",
            pinned=False,
        )
        for i, key in enumerate(("during", "written"))
    ]
    payload = inp.payload.model_copy(update={"memories": memories, "memory_count": 2})
    out = await namespace_snapshot.handle_namespace_restore(
        inp.model_copy(update={"payload": payload})
    )
    assert (out.counts["written_as_content"], out.counts["skipped_protected"]) == (1, 1)
    assert [(r["namespace"], r["memory_key"]) for r in retired] == [(shadow_of(NS), "written")]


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

    async def _insert(rows: Any, *, ch: Any) -> tuple[bool, list[Any]]:
        written.append(len(rows))
        return False, []

    async def _record(*_a: Any, subject: dict[str, Any], **_k: Any) -> str:
        audited.append(subject)
        return ""

    monkeypatch.setattr(suite_gate, "_reader", _reader)
    monkeypatch.setattr(snapshot_rows, "insert_version_rows", _insert)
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
            "drifted": 0,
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
    read: list[list[Any]] = []

    async def _heads(keys: list[Any], **_: Any) -> dict[Any, Any]:
        read.append(list(keys))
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
            if k[1] == NS
        }

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)

    out = await namespace_snapshot.handle_namespace_restore(inp)

    assert out.restored is True and written == [1] and len(audited) == 1
    # Only the head of the row the suites would hold is read, then once the rows are in the
    # key's version under the target's derived shadow, which holds none.
    assert read == [
        [(ORG, NS, "a", "-", "-", _HELD_KEY)],
        [(ORG, shadow_of(NS), "a", "-", "-", _HELD_KEY)],
    ]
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


@pytest.mark.asyncio
async def test_a_restore_stamps_what_its_grants_widen_before_and_after_them(
    wire, monkeypatch
) -> None:
    """Fails when a restore whose snapshot grants a new person writes the grant with no
    stamp of a source read by every reader of the target before it (a crash after the
    write would leave the source widened unstamped) or after it (a grant landing in
    between would go unseen)."""
    from server.identity.api.models import _SnapshotGrantRow
    from server.knowledge.app import collection_wide_ack

    install, grants = wire
    _in_use(monkeypatch)
    grants[(ORG, NS, "kim@x")] = Role.ADMIN
    ch = install(None, "kim@x", Role.VIEWER)
    stamps: list[tuple[str, Any, int]] = []
    found = collection_wide_ack.Widening.unread(NS)

    async def stamp_widened(org: str, namespace: str, subjects: Any) -> Any:
        stamps.append(("before", list(subjects), len(ch.inserts)))
        return found

    async def stamp_written(org: str, *checked: Any) -> list[Any]:
        stamps.append(("after", list(checked), len(ch.rows_for("loom.namespace_grants"))))
        return []

    monkeypatch.setattr(collection_wide_ack, "stamp_widened", stamp_widened)
    monkeypatch.setattr(collection_wide_ack, "stamp_written", stamp_written)
    restore = _restore_input()
    payload = restore.payload.model_copy(
        update={
            "grants": [_SnapshotGrantRow(subject="dee@x", role="viewer", granted_by="ops")],
            "grant_count": 1,
        }
    )
    out = await namespace_snapshot.handle_namespace_restore(
        restore.model_copy(update={"payload": payload})
    )
    assert out.restored
    granted = [r["subject"] for r in ch.rows_for("loom.namespace_grants")]
    assert "dee@x" in granted
    # The first over the subjects before any write, the namespace row included, the
    # second after every grant row, from what the first found.
    assert stamps == [("before", ["kim@x", "dee@x"], 0), ("after", [found], len(granted))]


@pytest.mark.asyncio
async def test_a_restore_its_stamp_refuses_writes_nothing_and_its_resend_completes(
    wire, monkeypatch
) -> None:
    """Fails when a restore into a new target writes its namespace row before the stamp
    of what its grants widen: refused there while the versions the live processes run
    cannot be read, it would leave a namespace its caller owns with no admin grant, and
    the resend, which refuses an owner who holds no admin, could never finish it."""
    from server.core.errors import BackendUnavailableError
    from server.knowledge.app import collection_wide_ack

    install, grants = wire
    _in_use(monkeypatch)
    grants[(ORG, NS, "kim@x")] = Role.ADMIN
    ch = install(None, "kim@x", Role.VIEWER)

    async def unread() -> bool:
        raise BackendUnavailableError("versions unread", reason="fleet_unread", retryable=True)

    monkeypatch.setattr(collection_wide_ack, "keeping", unread)
    with pytest.raises(BackendUnavailableError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.inserts == []

    async def not_kept() -> bool:
        return False

    monkeypatch.setattr(collection_wide_ack, "keeping", not_kept)
    out = await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert out.restored
    [admin] = ch.rows_for("loom.namespace_grants")
    assert (admin["subject"], admin["role"]) == ("kim@x", "admin")


@pytest.mark.asyncio
async def test_a_restore_its_checks_refuse_stamps_nothing(wire, monkeypatch) -> None:
    """Fails when the stamp before a restore's writes runs ahead of the target's checks:
    a caller who may not restore into a namespace would stamp its sources due."""
    from server.knowledge.app import collection_wide_ack

    install, _grants = wire
    stamped: list[str] = []

    async def stamp_widened(org: str, namespace: str, subjects: Any) -> Any:
        stamped.append(namespace)
        return collection_wide_ack.Widening.inert(namespace)

    monkeypatch.setattr(collection_wide_ack, "stamp_widened", stamp_widened)
    ch = install(_deleted_row(active=True), "mallory@x", Role.VIEWER)
    with pytest.raises(AuthInsufficientError):
        await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert (stamped, ch.inserts) == ([], [])


RESOLVE_SUBJECT = h.resolve_subject  # `wire` fakes it


def _operator_of_another_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller: a platform admin of another org who shares the handle `alice@x` with a
    member of this one, spelled as the handlers spell it (`resolve_subject`), holding no
    platform grant."""

    async def _no_grants(*_a: Any) -> GrantMap:
        return GrantMap(ranks={})

    monkeypatch.setattr(h, "resolve_subject", RESOLVE_SUBJECT)
    monkeypatch.setattr(grant_cache, "grant_map", _no_grants)
    set_current_auth(
        AuthInfo(
            subject="alice@x",
            org="ops",
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=False,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["register", "restore"])
async def test_an_operator_of_another_org_registers_and_restores_nothing(
    wire, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """The creator of a namespace administers it, and a platform admin row is no platform
    grant: fails when the operator registers a new name or restores into a target, as
    itself or as the member who shares its handle, or writes anything first."""
    install, _grants = wire
    ch = install(None, "alice@x", Role.VIEWER)
    _operator_of_another_org(monkeypatch)
    with pytest.raises(AuthInsufficientError, match="creates no namespace"):
        if call == "register":
            await _register("alice@x")
        else:
            await namespace_snapshot.handle_namespace_restore(_restore_input())
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_an_operator_completes_no_namesake_members_registration(wire, monkeypatch) -> None:
    """A first write by the member `alice@x` named her owner: fails when the operator who
    shares her handle completes the registration as its owner."""
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    install, _grants = wire
    row = _deleted_row(active=True, owner_email="alice@x", tags=[AUTO_REGISTER_TAG])
    ch = install(row, "alice@x", Role.VIEWER)
    _operator_of_another_org(monkeypatch)
    with pytest.raises(AuthInsufficientError):
        await _register("alice@x")
    assert ch.rows_for("loom.namespaces") == []
