"""A companion that runs one live profile, for the live operation tests: its application
in this process, sending upstream through a scripted origin or protocol server
(`mapped_fakes`), with its credential records in a scripted secret mount."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker.credential_store import VaultCredentialStore
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.http_service import create_app
from loom_source_worker.live_ops import LiveOpService
from loom_source_worker.live_profiles import live_op_sha256, parse_live_profile
from loom_source_worker.mcp_client import MCPSourceConfig
from loom_source_worker.protocol import (
    AccountBinding,
    LiveOpBinding,
    LiveOpGrant,
    issue_live_op_grant,
)
from loom_source_worker.read_service import ReadLimits, ReadService
from mapped_fakes import ORIGIN, PATH, Origin
from pydantic import SecretStr
from scripted_mount import MOUNT, MOUNT_TOKEN, ScriptedMount

ORG = "acme"
ISSUER = "loom"
# The token of the profile's `bearer` service record, and of a person's own account.
SERVICE_TOKEN = "tok-service-41c2"
PERSON_TOKEN = "tok-person-9e07"
# The audience of a person's account on the account profile: its endpoint.
ACCOUNT_AUDIENCE = f"{ORIGIN}{PATH}"
LIMITS = ReadLimits(concurrent=4, concurrent_per_org=4, timeout_seconds=5, content_bytes=2_000_000)
_VAULT = "https://vault.example:8200"

# The parameters of an operation that reads one item by its id.
ID_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "maxLength": 200}},
    "required": ["id"],
    "additionalProperties": False,
}


def http_op(name: str = "get_item", **keys: Any) -> dict[str, Any]:
    """An operation that reads `/v1/items/{id}` and answers its state and update time."""
    op: dict[str, Any] = {
        "name": name,
        "description": "One item by its id.",
        "kind": "get",
        "call": {"path": ["v1", "items", {"$param": "id"}]},
        "parameters": ID_PARAMETERS,
        "golden": {"id": "one"},
        "columns": [
            {"name": "id", "path": "$.id"},
            {"name": "state", "path": "$.state"},
            {"name": "updated_at", "path": "$.updated_at", "type": "datetime"},
        ],
    }
    return op | keys


class Live:
    """One companion process serving one live profile of `live_ops` for `ORG` at
    `ORIGIN`, sent through `origin`: over the protocol server at `PATH` when an operation
    calls a tool, over HTTP otherwise. `profile` holds keys that replace the profile's
    own; with `service_record` the profile names a record for `ORG` and the mount holds
    an `anonymous` one, or a `bearer` one where the profile names `bearer_audience`."""

    def __init__(
        self,
        origin: Origin,
        live_ops: Sequence[dict[str, Any]],
        *,
        limits: ReadLimits = LIMITS,
        service_record: bool = True,
        **profile: Any,
    ) -> None:
        self.origin = origin
        self.worker_id = uuid4()
        self.key = Ed25519PrivateKey.generate()
        self.mount = ScriptedMount()
        self.store = VaultCredentialStore(
            origin=_VAULT,
            mount=MOUNT,
            worker_id=self.worker_id,
            token=lambda: SecretStr(MOUNT_TOKEN),
            timeout_seconds=5,
            _transport=self.mount.transport,
        )
        self.accounts = ApprovedProfile(
            MCPSourceConfig(endpoint=ACCOUNT_AUDIENCE, bearer_audience=ACCOUNT_AUDIENCE), (ORG,)
        )
        self.record = uuid4()
        mcp = any("tool" in op["call"] for op in live_ops)
        document: dict[str, Any] = {
            "organizations": [ORG],
            "origin": ORIGIN,
            "transport": "mcp" if mcp else "http",
            "account_profile": self.accounts.digest,
            "live_ops": list(live_ops),
            **({"mcp_path": PATH} if mcp else {}),
            **({"service_records": {ORG: str(self.record)}} if service_record else {}),
            **profile,
        }
        self.profile = parse_live_profile(
            json.dumps(document).encode(),
            {self.accounts.digest: self.accounts},
            content_bytes=limits.content_bytes,
        )
        self.ops = {op["name"]: op for op in live_ops}
        if service_record:
            bearer = self.profile.bearer_audience
            self.service_record(auth="bearer" if bearer else "anonymous")
        backend = DirectBackend(self.store, (self.accounts,))
        verifier = self.key.public_key()
        self.reads = ReadService(
            worker_id=self.worker_id,
            issuer=ISSUER,
            verifier=verifier,
            backend=backend,
            limits=limits,
        )
        self.service = LiveOpService(
            self.reads,
            limits,
            backend,
            self.store,
            {self.profile.digest: self.profile},
            issuer=ISSUER,
            worker_id=self.worker_id,
            verifier=verifier,
            transport=origin,
            resolve=origin.resolve,
        )
        self.app = create_app(self.reads, live=self.service)

    def service_record(
        self,
        auth: str = "anonymous",
        *,
        connection: UUID | None = None,
        token: str = SERVICE_TOKEN,
        **changed: Any,
    ) -> None:
        """Write the profile's service record for `ORG` as an operator does, or the one
        at `connection`, a `bearer` one holding `token`: `changed` replaces keys of its
        binding, or `state`, `audience` and `expires_at`."""
        connection = connection or self.record
        binding = {
            "worker_id": str(self.worker_id),
            "org": ORG,
            "owner": "service",
            "connection_id": str(connection),
            "generation": self.mount.version(self._path(connection)) + 1,
            "profile_digest": self.profile.digest,
        }
        record: dict[str, Any] = {"binding": binding, "state": "active", "auth": auth}
        if auth == "bearer":
            record |= {
                "audience": self.profile.bearer_audience,
                "token": token,
                "expires_at": int(time.time()) + 600,
            }
        for key in [key for key in changed if key in binding]:
            binding[key] = changed.pop(key)
        self.mount.seed(self._path(connection), record | changed)

    def connect(self, requester: str = "alice", *, versions: int = 1) -> AccountBinding:
        """A person's own account on the account profile, its record written `versions`
        times; the binding Loom signs names its first generation."""
        connection = uuid4()
        for generation in range(1, versions + 1):
            binding = {
                "worker_id": str(self.worker_id),
                "org": ORG,
                "owner": requester,
                "connection_id": str(connection),
                "generation": generation,
                "profile_digest": self.accounts.digest,
            }
            record = {
                "binding": binding,
                "state": "active",
                "auth": "bearer",
                "audience": ACCOUNT_AUDIENCE,
                "token": PERSON_TOKEN,
                "expires_at": int(time.time()) + 600,
            }
            self.mount.seed(self._path(connection), record)
        return AccountBinding(
            worker_id=self.worker_id,
            org=ORG,
            namespace="ops",
            requester=requester,
            connection_id=connection,
            connection_generation=1,
            profile_digest=self.accounts.digest,
        )

    def grant(
        self,
        op: str,
        body: bytes,
        *,
        account: AccountBinding | None = None,
        **fields: Any,
    ) -> str:
        """A grant to run `op` with `body`, under the operation's own mode and digest
        unless `fields` names others."""
        written = self.ops.get(op)
        requester = account.requester if account is not None else "alice"
        values: dict[str, Any] = {
            "request_id": uuid4(),
            "operation": "live_op",
            "binding": self.binding(requester=requester),
            "op": op,
            "op_sha256": live_op_sha256(written) if written is not None else "0" * 64,
            "credential_mode": (written or {}).get("credential_mode", "service"),
            "account": account,
            "actor": None,
            "body_sha256": hashlib.sha256(body).hexdigest(),
            **fields,
        }
        grant = LiveOpGrant(**values)
        return issue_live_op_grant(grant, issuer=ISSUER, key=self.key, lifetime_seconds=10)

    def binding(self, **changed: Any) -> LiveOpBinding:
        """The registration a grant runs for: `ORG`'s, on this worker and profile, unless
        `changed` names other values."""
        values: dict[str, Any] = {
            "worker_id": self.worker_id,
            "org": ORG,
            "namespace": "ops",
            "registration_id": uuid4(),
            "profile_digest": self.profile.digest,
            "requester": "alice",
        }
        return LiveOpBinding(**(values | changed))

    async def post(self, token: str | None, body: bytes, **headers: str) -> httpx.Response:
        sent = {"content-type": "application/json", **headers}
        if token is not None:
            sent["authorization"] = f"Bearer {token}"
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(base_url="http://worker.test", transport=transport) as loom:
            return await loom.post("/v1/live-op", content=body, headers=sent)

    async def call(
        self, op: str, params: dict[str, Any], **grant: Any
    ) -> tuple[int, dict[str, Any]]:
        """Run `op` with `params`: the status and the JSON body of the reply."""
        body = json.dumps({"params": params}).encode()
        reply = await self.post(self.grant(op, body, **grant), body)
        return reply.status_code, reply.json()

    def _path(self, connection: UUID) -> str:
        """The record's path in the mount, under the worker's own id."""
        return f"{self.worker_id}/{connection}"
