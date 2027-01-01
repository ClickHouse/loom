"""The world label tests read and write in (docs/architecture/labels.md): one org, served
in this process through the HTTP transport with sign-in required, as a replica of a fleet
whose every replica runs this build.

Its namespaces, each registered: `c`, which every caller reads; `r1` and `r2`, which the
minted subject does not; `k`, for a default label; and `w`, bot x's working namespace.
Beside them `col-all`, a collection granted to everyone in the org, which only x's token
names: a write after reading it drops it from its label as a removal.

Its callers, each a bearer minted with this process's secret (`World.bearer`), each with
a token id of its own (`World.jti`):

- `x`: a registered bot, writer on `c` and `w` and a reader of the rest;
- `ro`: a bot flagged read-only, a reader of every namespace;
- `p1`: a person, as a sign-in names them, who holds a viewer grant on every namespace;
- `p1_via_x`: the delegation token with which x reads as p1;
- `p1_agent`: p1's personal agent, which reads as p1;
- `minted`: a subject minted for an end user, neither a bot nor a person.

A bot's subject carries the world's tag (`World.subject`): a bot's name is unique across
orgs. `read_as` and `write_as` send one op as a caller, under a run when one is named
(`X-Loom-Run-Id`), and `run_begin` begins one. `assert_derivation_required` checks the
answer to a write that declares nothing after reading nothing. `boot_label_loader`
installs the label scope loader as boot does, for a world a module serves itself, and
`labelled_reads` is the fixture of it. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._resources import grant_rows, register_rows, unique_org

NAMESPACES = ("c", "r1", "r2", "k", "w")
EVERYONE_COLLECTION = "col-all"
P1 = "p1@example.com"
BASE_URL = "http://loom.test"


def assert_derivation_required(r: httpx.Response) -> None:
    """`r` refuses a bot's write that declares nothing after reading nothing: 422
    `VALIDATION_FAILED` with reason `derivation_required`, naming no namespace."""
    assert r.status_code == 422, r.text[:400]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"], detail["namespaces"]) == (
        "VALIDATION_FAILED",
        "derivation_required",
        [],
    ), detail


@dataclass
class World:
    """One org's callers and namespaces, and the client that reaches the server."""

    client: httpx.AsyncClient
    org: str = field(default_factory=lambda: unique_org("labels"))
    tag: str = field(default_factory=lambda: uuid.uuid4().hex[:6])
    jti: dict[str, str] = field(default_factory=dict)
    _bearers: dict[str, str] = field(default_factory=dict)

    def subject(self, caller: str) -> str:
        """The token subject of `caller`."""
        return {
            "x": f"sa:x{self.tag}",
            "ro": f"sa:ro{self.tag}",
            "p1": P1,
            "p1_via_x": P1,
            "p1_agent": f"sa:p1-agent{self.tag}",
            "minted": f"minted-{self.tag}",
        }[caller]

    def bearer(self, caller: str) -> str:
        """`caller`'s token, minted once."""
        if caller not in self._bearers:
            from server.auth.jwt import mint_token, new_jti

            self.jti[caller] = new_jti()
            roles = self._roles(caller)
            self._bearers[caller] = mint_token(
                self.subject(caller),
                self.org,
                list(roles),
                [],
                ns_roles=roles,
                ttl_seconds=600,
                jti=self.jti[caller],
                **self._claims(caller),
            )
        return self._bearers[caller]

    def _roles(self, caller: str) -> dict[str, str]:
        if caller == "x":
            roles = {ns: "writer" if ns in ("c", "w") else "viewer" for ns in NAMESPACES}
            return {**roles, EVERYONE_COLLECTION: "viewer"}
        if caller == "minted":
            return {ns: "writer" for ns in NAMESPACES if ns not in ("r1", "r2")}
        return dict.fromkeys(NAMESPACES, "viewer")

    def _claims(self, caller: str) -> dict[str, Any]:
        """The claims `caller`'s token carries beside its subject and roles."""
        if caller == "ro":
            return {"bot_flags": {"read_only": True}}
        if caller == "p1":
            return {"is_service_account": False}
        if caller == "p1_via_x":
            # As the consent's token endpoint mints it (server/auth/consent.py).
            consent = uuid.uuid4().hex
            return {
                "is_service_account": False,
                "parents": [consent],
                "parent_subjects": [self.subject("x")],
                "parent_iats": [int(time.time())],
                "creator": P1,
                "reads_as_creator": True,
                "ceiling_bound": True,
                "act": self.subject("x"),
                "delegation_id": consent,
            }
        if caller == "p1_agent":
            return {"creator": P1, "reads_as_creator": True}
        if caller == "minted":
            return {"is_service_account": False, "read_user_id": "end-user-1"}
        return {}

    async def read_as(
        self, caller: str, op: str, body: Mapping[str, Any], *, run: str = ""
    ) -> httpx.Response:
        """`op` sent as `caller` in the world's org, under `run` when named."""
        headers = {"Authorization": f"Bearer {self.bearer(caller)}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        return await self.client.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)

    async def write_as(
        self, caller: str, op: str, body: Mapping[str, Any], *, run: str = ""
    ) -> dict[str, Any]:
        """`op` sent as `caller`, which must succeed; its answer."""
        r = await self.read_as(caller, op, body, run=run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    async def run_begin(self, caller: str, namespace: str, **body: Any) -> str:
        """The id of the run `caller` begins in `namespace`."""
        begun = await self.write_as(
            caller,
            "run.begin",
            {"namespace": namespace, "agent": "label-world", "goal": "read", **body},
        )
        return str(begun["run_id"])

    async def _seed(self, ch: Any) -> None:
        """The namespaces, p1's grants, the collection granted to everyone and bot x's
        row."""
        from server.auth import machines
        from server.core import grant_cache
        from server.identity.app import account_admin
        from server.identity.store import collections as collections_repo

        now = datetime.now(UTC).replace(tzinfo=None)
        await register_rows(
            ch,
            [
                {
                    "org": self.org,
                    "namespace": ns,
                    "owner_email": "owner@example.com",
                    "description": "",
                    "active": True,
                    "visibility": "private",
                    "classification": "standard",
                    "created_at": now,
                    "updated_at": now,
                    "kind": "collection" if ns == EVERYONE_COLLECTION else "memory",
                }
                for ns in (*NAMESPACES, EVERYONE_COLLECTION)
            ],
        )
        await grant_rows(
            ch,
            [
                {
                    "org": self.org,
                    "namespace": ns,
                    "subject": P1,
                    "role": "viewer",
                    "granted_at": now,
                    "granted_by": "owner@example.com",
                    "revoked_at": None,
                    "version": 1,
                    "status": "active",
                }
                for ns in NAMESPACES
            ],
        )
        # As collection.create and grants.create write them.
        await collections_repo.write(collections_repo.collection_row(self.org, EVERYONE_COLLECTION))
        await grant_cache.changed(self.org, kind=grant_cache.COLLECTIONS)
        await grant_rows(
            ch,
            [
                {
                    "org": self.org,
                    "namespace": EVERYONE_COLLECTION,
                    "subject": "everyone",
                    "role": "viewer",
                    "granted_at": now,
                    "granted_by": "owner@example.com",
                    "revoked_at": None,
                    "version": 1,
                    "status": "active",
                }
            ],
        )
        _, public = machines.generate_key()
        bot = account_admin.bot_from(
            name=self.subject("x").removeprefix("sa:"),
            org=self.org,
            namespace_roles=[f"{ns}={role}" for ns, role in self._roles("x").items()],
            public_key_pem=public.decode(),
        )
        await account_admin.create_bot(bot, by="label-world", replace=False)


def boot_label_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The label scope loader boot installs, with the memory plane's writer rules; put
    back after."""
    from server.auth import namespace_labels
    from server.core import label_scope
    from server.memory.app import run_reads

    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)


@pytest.fixture
def labelled_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """`boot_label_loader`, for a case or a fixture that asks for it by name."""
    boot_label_loader(monkeypatch)


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """A fresh world, served in this process, every replica at this build."""
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.core import instances
    from server.memory.app import run_reads
    from server.memory.store import run_reads as run_reads_store
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def at_this_build(*_: Any) -> bool:
        return True

    # The gate opens on that fleet, but its deployment-wide key reads absent and takes no write:
    # a stored key makes a later process with no heartbeat refuse a bot 503 `fleet_unread`.
    async def key_absent() -> bool:
        return False

    async def no_key_write() -> None:
        return None

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(instances, "live_replicas_at", at_this_build)
    monkeypatch.setattr(instances, "fleet_at_cached", at_this_build)
    monkeypatch.setattr(run_reads, "_gate_state", run_reads.GateState())
    monkeypatch.setattr(run_reads_store, "gate_opened", key_absent)
    monkeypatch.setattr(run_reads_store, "note_gate_opened", no_key_write)
    run_reads._seen.clear()
    run_reads._families.clear()
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = HTTPApplication()
        app.include_router(http_transport.build_router())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL, timeout=60.0) as c:
            w = World(c)
            await w._seed(ch)
            yield w
    set_current_auth(None)
