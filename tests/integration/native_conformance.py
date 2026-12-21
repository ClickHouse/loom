"""The CI adapters that prove a native kind's capability words with the worker's
conformance harness. Each is a `SourceReader` over the kind's own client and its own
removal lookup, whose HTTP calls replay a recorded epoch of
`tests/fixtures/native_conformance/<kind>/`; `NATIVE_PROVEN` names the words each proves
(`server.knowledge.domain.native_proof`), and `test_native_conformance.py` runs them.

ADAPTERS maps a kind to its factory as an import path, so a unit test can read the kinds
without importing the worker's package."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, ClassVar, Literal

import httpx
import pytest

from server.clients import linear, upstream_draw
from server.knowledge.app import source_sync, source_sync_linear
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest

ADAPTERS: dict[str, str] = {"linear": "tests.integration.native_conformance:linear_subject"}
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "native_conformance"

# The recorded project and the key the recording was made with: neither is a real one.
LINEAR_KEY = "lin_api_conformance-fixture"
LINEAR_PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
_DOCUMENT_BYTES = 1_000_000

# The client of the epoch the running call reads: the client module asks for one client,
# and the harness keeps readers of two epochs at once.
_CLIENT: ContextVar[httpx.AsyncClient | None] = ContextVar(
    "native_conformance_client", default=None
)


def _routed() -> httpx.AsyncClient:
    client = _CLIENT.get()
    assert client is not None, "a call outside an adapter's reader"
    return client


async def _free(*args: Any, **kwargs: Any) -> None:
    """No scope's upstream budget is open in the harness: every draw passes."""


class LinearReader:
    """The tracker's documents of one project, listed, fetched and looked up through the
    client and the native turn's removal lookup."""

    budgeted: ClassVar[bool] = True

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._titles: dict[str, str] = {}

    async def _call[T](self, call: Callable[[], Awaitable[T]]) -> T:
        from loom_source_worker.sync_types import ReaderError

        token = _CLIENT.set(self._client)
        try:
            return await call()
        except linear.RateLimited:
            raise ReaderError("rate_limited") from None
        except linear.CredentialRefused:
            raise ReaderError("reconnect_required") from None
        except linear.LinearError:
            raise ReaderError("upstream_unavailable") from None
        finally:
            _CLIENT.reset(token)

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Any]:
        from loom_source_worker.sync_types import Listed, Page

        cursor = checkpoint or ""
        while True:
            nodes, cursor = await self._call(
                functools.partial(linear.documents_page, LINEAR_KEY, LINEAR_PROJECT, after=cursor)
            )
            items = []
            for node in nodes:
                self._titles[node["id"]] = node["title"]
                items.append(
                    Listed(
                        node["id"], node["updatedAt"], node["updatedAt"], node["title"], node["url"]
                    )
                )
            if not cursor:
                yield Page(items, [], "", complete=not checkpoint)
                return
            yield Page(items, [], cursor, False, more=True)

    async def fetch(self, document_id: str, *, deadline: float) -> Any:
        from loom_source_worker.sync_types import SyncDocument

        doc = await self._call(
            lambda: linear.document(LINEAR_KEY, document_id, max_bytes=_DOCUMENT_BYTES)
        )
        return SyncDocument(
            id=document_id,
            title=self._titles.get(document_id, document_id),
            text=str(doc.get("content") or ""),
            link=str(doc.get("url") or ""),
            revision=str(doc.get("updatedAt") or ""),
            modified_at=str(doc.get("updatedAt") or ""),
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """The native turn's own lookup: gone on its evidence alone."""
        turn = source_sync.TurnResult()
        gone = await self._call(
            lambda: source_sync_linear._document_gone(
                LINEAR_KEY, document_id, {LINEAR_PROJECT}, turn
            )
        )
        return "gone" if gone is True else "unknown"


def linear_subject(fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The `linear` kind as the harness qualifies it, over the recording in `fixtures`."""
    from loom_source_worker.conformance.fake_upstream import Faults, Recorded
    from loom_source_worker.conformance.fixtures import fixtures_digest
    from loom_source_worker.conformance.harness import Subject
    from loom_source_worker.conformance.spec import Conformance

    monkeypatch.setattr(linear, "get_client", _routed)
    monkeypatch.setattr(upstream_draw, "draw", _free)
    monkeypatch.setattr(upstream_draw, "observed", _free)

    # The readers' clients, closed once the harness is done with them.
    clients: list[httpx.AsyncClient] = []

    async def make_reader(upstream: Recorded | None, faults: Faults) -> Any:
        assert upstream is not None, "CI proves a native kind on its recording alone"
        clients.append(client := httpx.AsyncClient(transport=upstream.transport(faults)))
        return LinearReader(client)

    async def aclose() -> None:
        while clients:
            await clients.pop().aclose()

    block = Conformance(
        words=tuple(sorted(NATIVE_PROVEN["linear"])),
        fixtures=str(fixtures),
        fixtures_sha256=fixtures_digest(fixtures),
    )
    return Subject(native_digest("linear"), block, make_reader, "service", aclose=aclose)
