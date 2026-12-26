"""A scripted server and a scripted reader for the tests of the service worker."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, Literal

import httpx
from loom_source_worker.loom_client import DOCUMENT_TURNS
from loom_source_worker.service_backend import Profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import Listed, Page, SourceReader, SyncDocument

DIGEST = "d" * 64


def closed(schema: Any) -> Any:
    """`schema` with every object closed, so a field the op does not declare is refused."""
    if isinstance(schema, list):
        return [closed(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {key: closed(value) for key, value in schema.items()}
    if "properties" in schema:
        out["additionalProperties"] = False
    return out


class Loom:
    """`LoomOps` for one source, `team/wiki`. `due` claims answer a turn and the rest
    answer `none`; an op named in `fails` raises instead of answering."""

    org = "acme"

    def __init__(self, *, reader: str = "pages", digest: str = DIGEST, due: int = 1) -> None:
        self.reader, self.digest, self.due = reader, digest, due
        self.retry_after_s = 45
        # How long a claimed turn lasts.
        self.turn_ends_in_s = 600
        self.fails: dict[str, Exception] = {}
        # Every op that was sent, with its arguments, and each put_batch call's key.
        self.ops: list[tuple[str, dict[str, Any]]] = []
        self.keys: list[str] = []
        # Set when a put arrives; a put then waits for `release`.
        self.put_arrived = asyncio.Event()
        self.release: asyncio.Event | None = None
        # The claim answer's `server_features` and the turn's `qualify`: None leaves each
        # out, as a build before them does.
        self.features: list[str] | None = None
        self.qualify: dict[str, Any] | None = None
        # What a put of a file answers without its bytes, and the bytes of each upload.
        self.probe_status = "upload_required"
        self.uploaded: list[bytes] = []
        # Every request the worker's HTTP client sent (`over_http`).
        self.wire: list[httpx.Request] = []

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [arguments for name, arguments in self.ops if name == op]

    def _record(self, op: str, arguments: dict[str, Any]) -> None:
        self.ops.append((op, arguments))
        if op in self.fails:
            raise self.fails[op]

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        self._record("claim", {"readers": readers, "profile_digests": digests})
        if self.due <= 0:
            return {"status": "none", "retry_after_s": self.retry_after_s}
        self.due -= 1
        source = {
            "namespace": "team",
            "name": "wiki",
            "source_id": "source-1",
            "reader": self.reader,
            "ref": "docs",
            "generation": 1,
            "profile_digest": self.digest,
            "selection": "listed",
            "changed_since": False,
            "items": [{"id": "space"}],
            "full": True,
            "checkpoint": "",
            "remaining_documents": 100,
        }
        if self.qualify is not None:
            source["qualify"] = self.qualify
        answer: dict[str, Any] = {
            "status": "claimed",
            "claim": "w1.1.claim",
            "turn_ends_in_s": self.turn_ends_in_s,
            "source": source,
        }
        if self.features is not None:
            answer["server_features"] = list(self.features)
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        return {"items": [], "next": ""}

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        self._record("put", arguments)
        self.put_arrived.set()
        if self.release is not None:
            await self.release.wait()
        if arguments.get("payload_kind") == "original" and not arguments.get("upload_id"):
            return {"status": self.probe_status}
        return {"status": "stored", "source_uri": "source-doc:source-1:" + arguments["document_id"]}

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
        self._record("put_batch", arguments)
        self.keys.append(key)
        uri = "source-doc:source-1:"
        stored = [
            {"status": "stored", "source_uri": uri + e["document_id"]} for e in arguments["entries"]
        ]
        return {"results": stored}

    async def upload(self, *, chunks: AsyncIterator[bytes], **named: Any) -> dict[str, Any]:
        self._record("upload", named)
        self.uploaded.append(b"".join([chunk async for chunk in chunks]))
        return {"upload_id": f"{len(self.uploaded):08x}-0000-4000-8000-000000000000"}

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("commit", arguments)
        answer = {"status": "ok", "next_due_s": 900, "source_id": "source-1", "retired": 0}
        if "qualification" in arguments:
            answer["qualification"] = "stored"
        return answer


def over_http(
    loom: Loom, refuse: Callable[[str, httpx.Request], httpx.Response | None] | None = None
) -> httpx.MockTransport:
    """`loom` as `POST /v1/{op}` serves it. `refuse` is asked first, with the op's short
    name and the request: a response it answers is sent in place of the op's."""

    async def serve(request: httpx.Request) -> httpx.Response:
        loom.wire.append(request)
        if request.url.path == "/v1/knowledge.upload":
            return await _upload(loom, request)
        op = request.url.path.removeprefix("/v1/knowledge.source.worker.")
        refused = refuse(op, request) if refuse is not None else None
        if refused is not None:
            return refused
        arguments = json.loads(request.content)
        assert arguments.pop("org") == loom.org
        if op == "claim":
            answer = await loom.claim(arguments["readers"], arguments["profile_digests"])
        elif op == "put_batch":
            answer = await loom.put_batch(arguments, key=request.headers["Idempotency-Key"])
        else:
            answer = await getattr(loom, op)(arguments)
        return httpx.Response(200, json=answer)

    return httpx.MockTransport(serve)


async def _upload(loom: Loom, request: httpx.Request) -> httpx.Response:
    """A claim upload as the upload route takes it: the claim in its header, the rest in
    the query, the file in the body."""
    params, data = request.url.params, await request.aread()
    assert params["org"] == loom.org and len(data) == int(request.headers["content-length"])

    async def body() -> AsyncIterator[bytes]:
        yield data

    answer = await loom.upload(
        namespace=params["namespace"],
        source=params["source"],
        claim=request.headers["x-loom-source-claim"],
        filename=params["filename"],
        content_type=params["content_type"],
        sha256=params["sha256"],
        size=len(data),
        chunks=body(),
    )
    return httpx.Response(201, json=answer)


def refusal(status: int, code: str, **detail: Any) -> httpx.Response:
    """A refusal as the server answers one: its code and message under `detail`."""
    return httpx.Response(status, json={"detail": {"code": code, "message": "no", **detail}})


class Pages:
    """A reader class: it lists and fetches the `documents` of its profile, a map of
    id to text, and refuses a profile without one."""

    budgeted = True
    absence_retires = True

    def __init__(self, profile: Profile) -> None:
        documents = profile.config.get("documents")
        if not isinstance(documents, dict):
            raise ValueError("a pages profile names its documents")
        self.profile, self.documents = profile, documents
        self.bound: list[SyncBinding] = []

    def reader(self, binding: SyncBinding) -> SourceReader:
        self.bound.append(binding)
        return self

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        items = [Listed(key, "r1", "", "Title of " + key, "") for key in sorted(self.documents)]
        yield Page(items, [], "end", True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        return SyncDocument(
            id=document_id,
            title="Title of " + document_id,
            text=self.documents[document_id],
            link="",
            revision="r1",
            modified_at="",
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"
