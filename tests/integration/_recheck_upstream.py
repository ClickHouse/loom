"""Mirrored copies whose upstream answers a search's live permission recheck
(`recheck_permissions`) as the test says, served by the application in this process.

`install` writes each copy as a mirrored source's sync leaves it: one active mirrored
source per copy, one mirror they share, and the copy's row and chunk in the mirror under
an access list that admits `owner`, so a search by that person finds every copy and a
fresh read names it (`fresh.item_of`). `Upstream` stands in for the source kind's reader:
it answers each stored address with its current access list, a rate limit, or no answer
until past the leg's deadline, and counts its calls by address. `serve` puts it in place
of the shipped reader, under a credential that opens."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration import _mirrored_copy
from tests.integration._mirrored_copy import MirroredCopy

# What every copy is embedded as, so a search for it finds them all.
QUERY = "minutes of the harbour board"
OWNER = "source-owner"


@dataclass
class Upstream:
    """The answers of the stood-in upstream by stored address: the item's current access
    list, a rate limit for an address in `rate_limited`, and for one in `hanging` an
    answer only once the leg's deadline passed."""

    access: dict[str, Any] = field(default_factory=dict)
    rate_limited: set[str] = field(default_factory=set)
    hanging: set[str] = field(default_factory=set)
    calls: Counter[str] = field(default_factory=Counter)

    async def read(self, src: Any, address: str, opts: Any) -> Any:
        from server.knowledge.app.read_item import ItemRead, ReadUnavailable

        self.calls[address] += 1
        if address in self.rate_limited:
            return ReadUnavailable("rate_limited", retry_after_s=30.0)
        if address in self.hanging:
            await asyncio.sleep(max(0.0, opts.deadline - time.monotonic()) + 1.0)
        return ItemRead(state="present", access=self.access[address])

    def revoke(self, copy: MirroredCopy) -> None:
        """Take the caller off the item's list upstream; its stored list still admits it."""
        from server.knowledge.domain.access_list import AccessList

        self.access[copy.uri] = AccessList(owner="someone-else")


def serve(monkeypatch: pytest.MonkeyPatch, upstream: Upstream) -> None:
    """Answer every re-read of a `gdrive` copy from `upstream`, under a credential that
    opens."""
    from server.knowledge.app import read_item, sources

    read_item.reader_for("gdrive")  # the shipped readers register first
    # It reads each item's access list, as the shipped reader does for a mirrored source.
    entry = read_item.ReaderEntry(upstream.read, lambda address: True, reads_access=True)
    monkeypatch.setitem(read_item.READERS, "gdrive", entry)
    monkeypatch.setattr(sources, "credential_of", lambda src, *, warn=True: "read-only")


async def install(
    org: str,
    namespace: str,
    uris: list[str],
    upstream: Upstream,
    *,
    owner: str = OWNER,
    mirror: str = "",
) -> list[MirroredCopy]:
    """A copy at each of `uris`, stored and, in `upstream`, current under an access list
    that admits `owner`. Each copy's text holds a nonce of its own. `mirror`: the one the
    namespace has already, since it has one."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import mirrors, sources

    if not mirror:
        mirror = new_mirror_name()
        await mirrors.add_mirror(org, namespace, mirror)
    now = datetime.now(UTC).replace(microsecond=0)
    admits = AccessList(owner=owner)
    copies: list[MirroredCopy] = []
    for n, uri in enumerate(uris):
        name, item = f"drive-{n}", f"file-{n}"
        text = f"{QUERY} {uuid.uuid4().hex}"
        copy = MirroredCopy(org, namespace, mirror, str(uuid.uuid4()), text, public_uri=uri)
        await sources.insert_source(
            KnowledgeSource(
                org=org,
                namespace=namespace,
                name=name,
                kind="gdrive",
                source_id=copy.source,
                created_at=now,
                items=[{"type": "file", "id": item}],
                access="mirrored",
                active=True,
            )
        )
        await mirrors.record_listing(org, mirror, copy.source, name, now)
        copy.row = await _mirrored_copy.document(
            org,
            mirror,
            copy.uri,
            text,
            title=f"Board minutes {n}",
            embed=QUERY,
            access_json=to_json(admits),
            tags=("source-id:" + copy.source,),
            actor=SYNC_WORKER_ACTOR,
            metadata={"source_kind": "gdrive", "source_name": name, "ingested_from": item},
        )
        upstream.access[copy.uri] = admits
        copies.append(copy)
    return copies


def token(mint_test_token: Any, org: str, namespace: str) -> str:
    """`OWNER`'s viewer token on `namespace`, a person's."""
    return str(
        mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["viewer"],
            subject=OWNER,
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )
    )


@dataclass
class Caller:
    """A person's calls to the application in this process, each under a request id of
    its own, which `last_request` names."""

    http: httpx.AsyncClient
    org: str
    namespace: str
    token: str
    last_request: str = ""

    def _headers(self) -> dict[str, str]:
        self.last_request = uuid.uuid4().hex
        return {"Authorization": f"Bearer {self.token}", "X-Request-Id": self.last_request}

    async def op(self, name: str, **body: Any) -> dict[str, Any]:
        r = await self.http.post(
            f"/v1/{name}",
            json={"org": self.org, "namespace": self.namespace, **body},
            headers=self._headers(),
        )
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    async def loom_op(self, name: str, **arguments: Any) -> dict[str, Any]:
        """`name` through MCP's `loom_op`: the tool result."""
        call = {
            "name": "loom_op",
            "arguments": {
                "op": name,
                "arguments": {"org": self.org, "namespace": self.namespace, **arguments},
            },
        }
        r = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                **self._headers(),
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        result = dict(r.json()["result"])
        assert result.get("isError") is not True, result
        return result


@asynccontextmanager
async def application(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The application in this process, requiring auth, and a client of it."""
    from server.main import app
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60
        ) as http,
    ):
        yield http


async def leg_rows(ch_client: Any, org: str, *, expect: int) -> list[tuple[str, str, dict]]:
    """The `live.leg` audit rows of `org` as (namespace, request id, subject), once
    ClickHouse holds `expect` of them: the broker's insert does not wait."""
    import json

    rows: list[tuple[str, str, dict]] = []
    for _ in range(100):
        found = ch_client.query(
            "SELECT namespace, request_id, subject FROM loom.audit_log "
            "WHERE org = {org:String} AND event_type = 'live.leg'",
            parameters={"org": org},
        ).result_rows
        rows = [(ns, rid, json.loads(subject)) for ns, rid, subject in found]
        if len(rows) >= expect:
            break
        await asyncio.sleep(0.1)
    return rows
