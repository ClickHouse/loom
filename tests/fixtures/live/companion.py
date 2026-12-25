"""The source worker's live operation route in this process, for the server's tests.

`companion` is the worker's own `LiveOpService` and `_LiveOpRoute`, served by its own
application on the transport of a `WorkerReadChannel`, over a `VaultCredentialStore` on
the scripted secret mount (`source_worker/tests/scripted_mount.py`), which holds the
worker's credential records. Upstream rows come only from a scripted protocol server
at `MCP_PATH` and a scripted HTTP upstream, both at `ORIGIN` on the worker's upstream
transport:

- `tools` is the server's `tools/list` content by name, which a test may change.
  A `tools/call` answers `answers[tool][bearer]` for the bearer token it was sent, or
  `default[tool]` for any other bearer or none, and appends `(tool, bearer)` to
  `calls`, with "" for no bearer.
- `http` answers a request by its path, as sent, without its query; every request is
  in `requests`, and the wall-clock time it arrived, in seconds, in `received_at`.
- In `answers`, `default` and `http` a JSON value is a 200 answer (a call's structured
  result, or a body), and an `httpx.Response` is sent as it is.

`profile_for(org, live_ops)` is a live profile holding those operations for `org`, at
`ORIGIN`, whose `service` operations send the `anonymous` record it writes in the
mount. `add_profile` and `remove_profile` change the worker's profiles and install
one `WorkerRoutes` over every live profile and each organization's account profile.
`mount_ops(org, live_ops)` pins each tool call to the tool as `tools` lists it
(`definition_sha256`), so a spec names no digest, and adds the profile of those
operations.
An approved profile's digest covers its organizations, so each organization has its
own account profile, `account_profile_digest(org)`. `account(org, person, bearer)`
writes the record an enrollment of a person's account on it leaves in the mount, and
`bearers` maps each person so enrolled to the bearer token their account holds; Loom's
own account row is the test's to write.
"""

from __future__ import annotations

import ipaddress
import json
import ssl
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_WORKER = Path(__file__).resolve().parents[3] / "source_worker"
if TYPE_CHECKING:
    from loom_source_worker.direct_backend import ApprovedProfile
    from loom_source_worker.live_profiles import LiveProfile
    from starlette.types import Receive, Scope, Send

    from server.knowledge.app.mcp_worker_read import WorkerReadChannel

ORIGIN = "https://status.example.com"
MCP_PATH = "/mcp"
# The audience of a person's account on an account profile: its endpoint.
ACCOUNT_AUDIENCE = f"{ORIGIN}{MCP_PATH}"
WORKER_ORIGIN = "https://source-worker.example.test"
ISSUER = "loom"
_VAULT = "https://vault.example:8200"
# What one read of the worker admits: its `ReadLimits` and its live profiles' bound.
_CONTENT_BYTES = 2_000_000


def _result(value: Any) -> dict[str, Any]:
    """A tool result whose structured content is `value`."""
    return {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value}


class _Upstream(httpx.AsyncBaseTransport):
    """The upstream the worker sends to: the protocol server at `MCP_PATH`, and the
    HTTP upstream at every other path."""

    def __init__(self, companion: Companion) -> None:
        self._companion = companion

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        # A public address no request reaches: this transport answers each itself.
        return ipaddress.IPv6Address("2600::10")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        companion = self._companion
        companion.requests.append(request)
        companion.received_at.append(time.time())
        path = request.url.raw_path.decode("ascii").partition("?")[0]
        if path == MCP_PATH and request.method == "POST":
            return self._protocol(request)
        answer = companion.http.get(path)
        if answer is None:
            return httpx.Response(404, json={"error": "not found"})
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def _protocol(self, request: httpx.Request) -> httpx.Response:
        companion = self._companion
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "status", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": list(companion.tools.values())}
        else:
            name = message["params"]["name"]
            bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
            companion.calls.append((name, bearer))
            answer = companion.answers[name].get(bearer, companion.default.get(name))
            if isinstance(answer, httpx.Response):
                return answer
            result = _result(answer)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


class Companion:
    """One source worker that runs live profiles, with the channel Loom reaches it on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The worker package and its scripted mount, read from the repository, where the
        # worker is not installed beside the server.
        monkeypatch.syspath_prepend(str(_WORKER))
        monkeypatch.syspath_prepend(str(_WORKER / "tests"))
        from loom_source_worker.credential_store import VaultCredentialStore
        from pydantic import SecretStr
        from scripted_mount import MOUNT, MOUNT_TOKEN, ScriptedMount

        self.monkeypatch = monkeypatch
        self.worker_id = uuid4()
        self.grant_key = Ed25519PrivateKey.generate()
        self.mount = ScriptedMount()
        self.store = VaultCredentialStore(
            origin=_VAULT,
            mount=MOUNT,
            worker_id=self.worker_id,
            token=lambda: SecretStr(MOUNT_TOKEN),
            timeout_seconds=5,
            _transport=self.mount.transport,
        )
        self.tools: dict[str, dict[str, Any]] = {}
        self.answers: defaultdict[str, dict[str, Any]] = defaultdict(dict)
        self.default: dict[str, Any] = {}
        self.http: dict[str, Any] = {}
        self.calls: list[tuple[str, str]] = []
        self.requests: list[httpx.Request] = []
        self.received_at: list[float] = []
        self.bearers: dict[str, str] = {}
        self.profiles: dict[str, LiveProfile] = {}
        self.upstream = _Upstream(self)
        # Each organization's account profile, by digest: the accounts its people read
        # `connected` and `obo` operations with.
        self._accounts: dict[str, ApprovedProfile] = {}
        self._app: Any = None
        self._channels: list[WorkerReadChannel] = []
        self._build()

    def account_profile_digest(self, org: str) -> str:
        """The digest of `org`'s account profile, an approved profile at `ORIGIN` whose
        accounts hold bearer tokens for `ACCOUNT_AUDIENCE`."""
        from loom_source_worker.direct_backend import ApprovedProfile
        from loom_source_worker.mcp_client import MCPSourceConfig

        profile = ApprovedProfile(
            MCPSourceConfig(endpoint=ACCOUNT_AUDIENCE, bearer_audience=ACCOUNT_AUDIENCE), (org,)
        )
        if profile.digest not in self._accounts:
            self._accounts[profile.digest] = profile
            self._build()
        return profile.digest

    def account(self, org: str, person: str, bearer: str) -> UUID:
        """The connection of `person`'s active account on `org`'s account profile, whose
        record holds `bearer` for `ACCOUNT_AUDIENCE`."""
        connection = uuid4()
        binding = {
            "worker_id": str(self.worker_id),
            "org": org,
            "owner": person,
            "connection_id": str(connection),
            "generation": 1,
            "profile_digest": self.account_profile_digest(org),
        }
        record = {
            "auth": "bearer",
            "audience": ACCOUNT_AUDIENCE,
            "token": bearer,
            "expires_at": 2**40,
        }
        self.mount.seed(
            f"{self.worker_id}/{connection}", {"binding": binding, "state": "active", **record}
        )
        self.bearers[person] = bearer
        return connection

    def profile_for(self, org: str, live_ops: Sequence[Mapping[str, Any]]) -> LiveProfile:
        """A live profile of `live_ops` for `org`, over the protocol server when they
        call a tool and over HTTP otherwise. Its service record for `org` is an
        `anonymous` one, written in the mount, so a `service` call sends no bearer."""
        from loom_source_worker.live_profiles import parse_live_profile

        mcp = any("tool" in op["call"] for op in live_ops)
        record = uuid4()
        document: dict[str, Any] = {
            "organizations": [org],
            "origin": ORIGIN,
            "transport": "mcp" if mcp else "http",
            "account_profile": self.account_profile_digest(org),
            "service_records": {org: str(record)},
            "live_ops": list(live_ops),
        }
        if mcp:
            document["mcp_path"] = MCP_PATH
        profile = parse_live_profile(
            json.dumps(document).encode(), self._accounts, content_bytes=_CONTENT_BYTES
        )
        binding = {
            "worker_id": str(self.worker_id),
            "org": org,
            "owner": "service",
            "connection_id": str(record),
            "generation": 1,
            "profile_digest": profile.digest,
        }
        self.mount.seed(
            f"{self.worker_id}/{record}",
            {"binding": binding, "state": "active", "auth": "anonymous"},
        )
        return profile

    def definition_sha256(self, tool: str) -> str:
        """The digest a mapping pins `tool` by, over its entry in `tools`, as the worker
        reads it from `tools/list`."""
        from loom_source_worker.mapping import definition_digest
        from loom_source_worker.sync_types import ToolDefinition

        entry = self.tools[tool]
        hint = (entry.get("annotations") or {}).get("readOnlyHint")
        return definition_digest(
            ToolDefinition(tool, entry["inputSchema"], entry.get("outputSchema"), hint is True)
        )

    def mount_ops(
        self, org: str, live_ops: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], str]:
        """`live_ops` mounted as a live profile for `org`, each tool call pinned to the tool
        as `tools` lists it now: the operations as mounted, which a spec sets, and the
        profile's digest."""
        pinned = [
            {**op, "call": {**op["call"], "definition_sha256": self.definition_sha256(tool)}}
            if (tool := op["call"].get("tool")) is not None
            else dict(op)
            for op in live_ops
        ]
        profile = self.profile_for(org, pinned)
        self.add_profile(profile)
        return pinned, profile.digest

    def add_profile(self, profile: LiveProfile) -> None:
        self.profiles[profile.digest] = profile
        self._install()

    def remove_profile(self, digest: str) -> None:
        del self.profiles[digest]
        self._install()

    def channel(self, **options: Any) -> WorkerReadChannel:
        """A channel Loom reaches this worker on, closed with the worker."""
        from server.knowledge.app.mcp_worker_read import WorkerReadChannel

        settings: dict[str, Any] = {"grant_seconds": 10, "max_response_bytes": 8_000_000}
        channel = WorkerReadChannel(
            worker_id=self.worker_id,
            origin=WORKER_ORIGIN,
            issuer=ISSUER,
            signing_key=self.grant_key,
            tls=ssl.create_default_context(),
            _transport=httpx.ASGITransport(app=self._serve),
            **{**settings, **options},
        )
        self._channels.append(channel)
        return channel

    async def aclose(self) -> None:
        for channel in self._channels:
            await channel.close()
        await self.store.aclose()

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app(scope, receive, send)

    def _build(self) -> None:
        """The worker's application over its current account profiles; the live
        profiles are read on each call."""
        from loom_source_worker.direct_backend import DirectBackend
        from loom_source_worker.http_service import create_app
        from loom_source_worker.live_ops import LiveOpService
        from loom_source_worker.read_service import ReadLimits, ReadService

        backend = DirectBackend(self.store, tuple(self._accounts.values()))
        limits = ReadLimits(
            concurrent=4, concurrent_per_org=4, timeout_seconds=5, content_bytes=_CONTENT_BYTES
        )
        verifier = self.grant_key.public_key()
        reads = ReadService(
            worker_id=self.worker_id,
            issuer=ISSUER,
            verifier=verifier,
            backend=backend,
            limits=limits,
        )
        live = LiveOpService(
            reads,
            limits,
            backend,
            self.store,
            self.profiles,
            issuer=ISSUER,
            worker_id=self.worker_id,
            verifier=verifier,
            transport=self.upstream,
            resolve=self.upstream.resolve,
        )
        self._app = create_app(reads, live=live)

    def _install(self) -> None:
        """One `WorkerRoutes` over every live profile and each organization's account
        profile, as a replica loads its routes file."""
        from server.knowledge.app import mcp_worker_runtime as runtime
        from server.knowledge.app.mcp_worker_routes import WorkerProfile, WorkerRoutes

        profiles: dict[tuple[UUID, str, str], WorkerProfile] = {}
        for live in self.profiles.values():
            for org in live.organizations:
                profiles[(self.worker_id, org, live.digest)] = WorkerProfile(
                    org, live.digest, frozenset({"live"}), live_ops=True
                )
        for digest, account in self._accounts.items():
            for org in account.organizations:
                profiles[(self.worker_id, org, digest)] = WorkerProfile(
                    org, digest, frozenset({"live"})
                )
        routes = WorkerRoutes(
            MappingProxyType({self.worker_id: self.channel()}),
            MappingProxyType(profiles),
            MappingProxyType({}),
        )
        self.monkeypatch.setattr(runtime, "_routes", routes)


@pytest.fixture
async def companion(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Companion]:
    worker = Companion(monkeypatch)
    yield worker
    await worker.aclose()
