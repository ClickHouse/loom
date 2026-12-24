"""The application in this process, served over HTTP and MCP with sign-in required, and a
source whose items a sync writes with facets, for the integration tests of facet counts
and groupings that call the ops as a person or an agent would.

`facet_app` opens every fleet gate the reads and writes ask (the link writers, the link
reads and the person-grouping migration), so a test reads what it wrote. `synced` writes
each item through the sync's own write, under the source's profile, as a sync stores it.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit

ITEM_BASE = "https://tracker.example.com/acme/"
# The kind of a seeded source (`seed_source`): its items are file-store items of the shape
# `synced` writes (`id`, `name`, `modifiedTime`).
ITEM_KIND = "gdrive"


@contextlib.asynccontextmanager
async def facet_app(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """A client of the application in this process, which requires sign-in, with every
    fleet gate open."""
    from server.auth import machines
    from server.core.ch import set_query_tag
    from server.knowledge.app import (
        coverage_sources,
        item_links_read,
        item_links_write,
        links_expand,
    )
    from server.main import app
    from server.settings import settings

    async def opened(*_: Any) -> bool:
        return True

    for module, name in (
        (item_links_write, "links_open"),
        (item_links_write, "may_hold_rows"),
        (item_links_read, "fleet_at_cached"),
        (links_expand, "fleet_at_cached"),
        (machines, "fleet_at"),
    ):
        monkeypatch.setattr(module, name, opened)
    monkeypatch.setattr(settings, "auth_required", True)
    set_query_tag("test.facet_app")
    coverage_sources.reset()
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60
            ) as client:
                yield client
    finally:
        coverage_sources.reset()


def facet(field: str, value_type: str) -> dict[str, Any]:
    """A profile's facet rule reading `field` of an item's metadata as `value_type`."""
    return {
        "id": field,
        "field": field,
        "type": value_type,
        "rule": {"kind": "field", "path": field},
    }


async def synced(
    ch_client: Any,
    org: str,
    ns: str,
    facets: Sequence[Mapping[str, Any]],
    items: Mapping[str, Mapping[str, Any]],
    *,
    name: str = "reports",
    admin: str = "",
) -> None:
    """The source `name` of `ns`, its profile declaring `facets` and applied by `admin` (a
    person who administers `ns`, such as a collection's creator; a service account when
    ''), with each of `items` ({id: its metadata, `modified` its time}) written by the sync
    at `ITEM_BASE + id`, and its sync state that of a pass that just ended well."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import source_profile, source_sync
    from server.knowledge.domain.source_profile import SourceProfile
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as sources_store
    from server.memory.domain.provenance import pipeline_actor
    from server.operations.base import Role
    from tests.integration._in_process import drain
    from tests.integration._source_states import rewrite_detail
    from tests.integration._sources import seed_source

    seed_source(ch_client, org, ns, name, kind=ITEM_KIND)
    src = await sources_store.get_source(org, ns, name)
    assert src is not None
    caller = AuthInfo(
        subject=admin or "ops@example.com",
        org=org,
        namespaces=(ns,),
        roles=(Role.ADMIN,),
        is_service_account=not admin,
    )
    token = current_auth_var.set(caller)
    try:
        await source_profile.apply(src, SourceProfile.model_validate({"facets": list(facets)}))
    finally:
        current_auth_var.reset(token)
    for item, meta in items.items():
        held = {k: v for k, v in meta.items() if k != "modified"}
        with pipeline_actor(SYNC_WORKER_ACTOR):
            assert await source_sync.write_document(
                src,
                {"id": item, "name": f"Report {item}", "modifiedTime": meta["modified"]},
                ITEM_BASE + item,
                f"Crash report {item} of the checkout.",
                ingested_format="",
                extra_metadata=held,
            )
    await drain()
    synced_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    rewrite_detail(
        ch_client, org, ns, name, lambda d: {**d, "status": "ok", "last_synced_at": synced_at}
    )


@dataclass
class Caller:
    """One token's calls of the ops of `org`, addressed to `ns` unless a body names
    another namespace."""

    client: httpx.AsyncClient
    org: str
    ns: str
    token: str

    async def post(self, op: str, **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        return await past_rate_limit(
            lambda: self.client.post(f"/v1/{op}", json=payload, headers=headers)
        )

    async def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        answer = dict(r.json())
        assert not answer.get("ignored_args"), answer["ignored_args"]
        return answer

    async def refused(self, op: str, status: int, **body: Any) -> dict[str, Any]:
        """The `detail` of the refusal of `op`, which answers `status`."""
        r = await self.post(op, **body)
        assert r.status_code == status, f"{op}: {r.status_code} {r.text[:600]}"
        return dict(r.json()["detail"])

    async def mcp(self, toolset: str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """The result of one MCP request on the listing `toolset`."""
        r = await past_rate_limit(
            lambda: self.client.post(
                "/mcp",
                params={"toolset": toolset},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Mcp-Session-Id": uuid.uuid4().hex,
                    "Accept": "application/json, text/event-stream",
                },
            )
        )
        assert r.status_code == 200, r.text[:600]
        body = r.json()
        assert "error" not in body, body
        return dict(body["result"])
