"""A token that carries a role per namespace (`ns_roles`) reaches the ops whose namespaces
only their handler can authorize: `memory.copy_to` (read on the source, writer on the
target), `memory.cross_promote` (admin on both), `namespace.register` (a new name, or admin
of a registered one) and `namespace.join` (the namespace's join rule). The gate has no
namespace to check for them, so it admits such a token on its best role in its own org, and
the handler checks each namespace the call names against the token's own map. A namespace
the map does not reach is refused as it is for any caller without the role there, 403
`AUTH_INSUFFICIENT`, with nothing written; a token of another org is refused too.

Every call goes through the HTTP route, so the gate is the one the server runs."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import authz
from server.auth.jwt import mint_token
from server.core import grant_cache
from server.identity.app import namespace as registry
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory import store as memory_repo
from server.memory.store import MemoryRow
from server.settings import settings
from tests.unit.join_fake import JoinCH, directory_row, wire_join

ORG = "o"
SUBJECT = "ada"
# The token the calls carry: writer on `a`, admin on `b` and `c`, nothing elsewhere.
MAP = {"a": "writer", "b": "admin", "c": "admin"}
_MID = "11111111-1111-1111-1111-111111111111"


def _token(ns_roles: dict[str, str], org: str = ORG) -> str:
    return mint_token(
        subject=SUBJECT,
        org=org,
        namespaces=list(ns_roles),
        roles=[],
        ns_roles=ns_roles,
        ttl_seconds=300,
        is_service_account=False,
    )


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)

    async def _plain(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(authz, "may_be_restricted", _plain)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return TestClient(app)


def _post(c: TestClient, op: str, body: dict[str, Any], token: str | None = None) -> Any:
    return c.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token or _token(MAP)}"}
    )


def _refused(r: Any) -> bool:
    return bool(r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT")


# ---- memory.copy_to and memory.cross_promote ----


def _memory(namespace: str) -> MemoryRow:
    return MemoryRow(
        memory_id=_MID,
        org=ORG,
        namespace=namespace,
        agent="x",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="the fact",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
        expires_at=None,
    )


@pytest.fixture
def copies(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The memory rows the copies write; every source namespace holds the memory."""
    written: list[dict[str, Any]] = []

    async def _by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return _memory(identity.namespace) if key == "k" else None

    async def _by_id(memory_id: str, *, namespace: str, **_: Any) -> MemoryRow | None:
        return _memory(namespace) if memory_id == _MID else None

    async def _insert(rows: list[dict[str, Any]], **_: Any) -> None:
        written.extend(rows)

    async def _none(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", _by_key)
    monkeypatch.setattr(memory_repo, "get_by_id", _by_id)
    monkeypatch.setattr(memory_repo, "insert_memory_versions", _insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", _none)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", _none)
    monkeypatch.setattr("server.observability.audit.emit", _none)
    return written


def _copy(source: str, target: str) -> dict[str, Any]:
    return {"from_org": ORG, "from_namespace": source, "memory_key": "k", "to_namespace": target}


def _promote(source: str, target: str) -> dict[str, Any]:
    return {
        "from_org": ORG,
        "from_namespace": source,
        "from_memory_id": _MID,
        "to_namespace": target,
    }


def test_a_copy_reads_the_source_and_writes_the_target_the_map_reaches(
    http: TestClient, copies: list[dict[str, Any]]
) -> None:
    """Fails when the gate answers the scoped token 400 IDENTITY_INCOMPLETE."""
    r = _post(http, "memory.copy_to", _copy("a", "b"))
    assert r.status_code == 200, r.text
    assert [(row["namespace"], row["cross_promoted_from_namespace"]) for row in copies] == [
        ("b", "a")
    ]


def test_a_copy_from_or_into_a_namespace_the_map_does_not_reach_is_refused(
    http: TestClient, copies: list[dict[str, Any]]
) -> None:
    for body in (_copy("a", "z"), _copy("z", "b")):
        r = _post(http, "memory.copy_to", body)
        assert _refused(r), r.text
    # Writer is the target's role: a read on it is not enough.
    r = _post(http, "memory.copy_to", _copy("a", "b"), _token({"a": "writer", "b": "viewer"}))
    assert _refused(r), r.text
    assert copies == []


def test_a_cross_promote_takes_admin_on_both_ends(
    http: TestClient, copies: list[dict[str, Any]]
) -> None:
    """Fails when the gate answers the scoped token 400 IDENTITY_INCOMPLETE."""
    r = _post(http, "memory.cross_promote", _promote("b", "c"))
    assert r.status_code == 200, r.text
    assert [(row["namespace"], row["cross_promoted_from_namespace"]) for row in copies] == [
        ("c", "b")
    ]


def test_a_cross_promote_from_a_namespace_the_token_writes_only_is_refused(
    http: TestClient, copies: list[dict[str, Any]]
) -> None:
    for body in (_promote("a", "b"), _promote("b", "a"), _promote("b", "z")):
        r = _post(http, "memory.cross_promote", body)
        assert _refused(r), r.text
    assert copies == []


# ---- namespace.register ----


@dataclass
class _Directory:
    """The registry rows `namespace.register` reads, and what it writes."""

    rows: dict[str, dict[str, Any]]
    written: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.written.append((table, rows))


def _registered(namespace: str, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "owner_email": "someone@example.com",
        "kind": "memory",
        "tags": [],
        "conversation_logging_enabled": False,
        "classification": "standard",
        "active": True,
        "created_at": datetime(2026, 9, 1),
        **over,
    }


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    """`a` and `b` are registered by someone else; `z` was registered by a first write of
    the token's subject, who holds no grant there and whom nobody else joined."""
    world = _Directory(
        {
            "a": _registered("a"),
            "b": _registered("b"),
            "z": _registered("z", owner_email=SUBJECT, tags=[AUTO_REGISTER_TAG]),
        }
    )

    @asynccontextmanager
    async def _held(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def _fetch_row(org: str, namespace: str, *, ch: Any) -> dict[str, Any] | None:
        row = world.rows.get(namespace) if org == ORG else None
        return dict(row) if row is not None else None

    class _Names:
        async def in_use(self, org: str, namespace: str, **_: Any) -> bool:
            return org == ORG and namespace in world.rows

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _nobody_else(*_: Any, **__: Any) -> bool:
        return False

    async def _alone(org: str, subject: str) -> list[str]:
        return [subject]

    async def _grant_rows(rows: list[dict[str, Any]], **_: Any) -> None:
        world.written.append(("loom.namespace_grants", rows))

    monkeypatch.setattr(registry, "get_client", lambda: world)
    monkeypatch.setattr(registry, "account_change", _held)
    monkeypatch.setattr(namespaces_repo, "fetch_row", _fetch_row)
    monkeypatch.setattr(grant_cache, "changed", _none)
    monkeypatch.setattr(grants_repo, "held_by_another", _nobody_else)
    monkeypatch.setattr(grants_repo, "insert_rows", _grant_rows)
    monkeypatch.setattr(registry, "subject_aliases", _alone)
    monkeypatch.setattr("server.auth.directory.directory", _Names)
    return world


def _register(namespace: str) -> dict[str, Any]:
    return {"org": ORG, "namespace": namespace, "owner_email": "someone@example.com"}


def test_a_new_namespace_and_one_the_map_administers_are_registered(
    http: TestClient, directory: _Directory
) -> None:
    """Fails when the gate answers the scoped token 400 IDENTITY_INCOMPLETE."""
    r = _post(http, "namespace.register", _register("b"))
    assert r.status_code == 200, r.text
    assert [(t, rows[0]["namespace"]) for t, rows in directory.written] == [
        ("loom.namespaces", "b")
    ]
    directory.written.clear()
    r = _post(http, "namespace.register", _register("fresh"))
    assert r.status_code == 200, r.text
    assert [(t, rows[0]["namespace"]) for t, rows in directory.written] == [
        ("loom.namespaces", "fresh"),
        ("loom.namespace_grants", "fresh"),
    ]
    (_, (grant,)) = directory.written[1]
    assert (grant["subject"], grant["role"]) == (SUBJECT, "admin")


def test_an_update_of_a_namespace_the_map_does_not_administer_is_refused(
    http: TestClient, directory: _Directory
) -> None:
    r = _post(http, "namespace.register", _register("a"))
    assert _refused(r), r.text
    assert directory.written == []


def test_the_owner_completes_a_first_writes_namespace_only_with_a_token_that_names_it(
    http: TestClient, directory: _Directory
) -> None:
    """The subject's first write registered `z`, which its owner may complete without an
    admin grant. A token whose map leaves `z` out acts for that owner on nothing there."""
    r = _post(http, "namespace.register", _register("z"))
    assert _refused(r), r.text
    assert directory.written == []
    r = _post(http, "namespace.register", _register("z"), _token({**MAP, "z": "writer"}))
    assert r.status_code == 200, r.text
    assert [(t, rows[0]["namespace"]) for t, rows in directory.written] == [
        ("loom.namespaces", "z")
    ]


# ---- namespace.join ----


@pytest.fixture
def join(monkeypatch: pytest.MonkeyPatch) -> JoinCH:
    """An open memory namespace the token's map does not name."""
    return wire_join(monkeypatch, directory_row(kind="memory", visibility="public"))


def test_a_scoped_token_joins_an_open_namespace(http: TestClient, join: JoinCH) -> None:
    """Fails when the gate answers the scoped token 400 IDENTITY_INCOMPLETE."""
    r = _post(http, "namespace.join", {"org": ORG, "namespace": "z", "role": "viewer"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert [(row["namespace"], row["role"], row["status"]) for row in join.inserted] == [
        ("z", "viewer", "active")
    ]


# ---- every op: the token's own org only ----


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("memory.copy_to", _copy("a", "b")),
        ("memory.cross_promote", _promote("b", "c")),
        ("namespace.register", _register("fresh")),
        ("namespace.join", {"org": ORG, "namespace": "z"}),
    ],
)
def test_a_token_of_another_org_is_refused(
    http: TestClient,
    copies: list[dict[str, Any]],
    directory: _Directory,
    join: JoinCH,
    op: str,
    body: dict[str, Any],
) -> None:
    r = _post(http, op, body, _token(MAP, org="other"))
    assert _refused(r), r.text
    assert copies == [] and directory.written == [] and join.inserted == []
