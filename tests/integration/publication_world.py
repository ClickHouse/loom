"""Publication requests in the per-item world, in this process over HTTP (`per_item_writes`).

x writes into `eng` as a writer and holds no declassify role, so x's row drawn from `P`
is kept for x and x cannot publish it. l, whom `P`'s list names, administers `eng`, so l
holds its declassify role and writes it: l is the one holder of a request to publish x's
row to `eng`, and signs in to the dashboard (`ld`). r reads `eng` and no list names r.
`request` sends x's `memory.publish_request`; `read` sends a caller's
`memory.get_by_id`. The cases read the stored rows from ClickHouse, so they skip under the
Postgres authority, as `served` does.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest_asyncio

from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    SHADOW,
    TEXT,
    Disclosing,
    Writes,
    detail,
    item_id,
    kept_entries,
    per_item,
    served,
    writes,
)


class Requesting(Disclosing):
    """The disclosure world with no admin grant for x, l's admin grant on `eng`, and l's
    dashboard token (`ld`)."""

    async def request(
        self, memory_id: str, target: str | None = ENG, *, dry_run: bool = False, who: str = "xw"
    ) -> httpx.Response:
        body: dict[str, Any] = {"memory_id": memory_id, "dry_run": dry_run}
        if target is not None:
            body["target"] = target
        return await self.call(who, "memory.publish_request", body)

    async def opened(self, memory_id: str, target: str = ENG) -> dict[str, Any]:
        """x's open request of `memory_id` to `target`."""
        r = await self.request(memory_id, target)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["requested"] is True and out["request"]["state"] == "open", out
        return dict(out["request"])

    async def state(self, memory_id: str, target: str | None = ENG) -> dict[str, Any] | None:
        """The row's open or last request as x's drawer reads it (a dry run)."""
        r = await self.request(memory_id, target, dry_run=True)
        assert r.status_code == 200, r.text
        return r.json()["request"]

    async def read(self, who: str, memory_id: str) -> dict[str, Any]:
        r = await self.call(who, "memory.get_by_id", {"memory_id": memory_id})
        assert r.status_code == 200, r.text
        return dict(r.json())

    async def requests_view(self, who: str = "ld") -> list[dict[str, Any]]:
        r = await self.call(who, "governance.labelled_list", {"namespace": ENG, "view": "requests"})
        assert r.status_code == 200, r.text
        return list(r.json()["requests"])

    async def decline(self, request_id: str, who: str = "ld") -> bool:
        r = await self.call(who, "memory.publish_decline", {"request_id": request_id})
        assert r.status_code == 200, r.text
        return bool(r.json()["declined"])

    async def stored(self) -> list[dict[str, Any]]:
        """Every version of the org's request rows."""
        rows = await self.w.store.query_all(
            "SELECT request_id, state, holders FROM loom.publication_requests"
            " WHERE org = {org:String} SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org},
        )
        return [dict(r) for r in rows]


@pytest_asyncio.fixture
async def requesting(writes: Writes) -> Requesting:  # noqa: F811
    d = Requesting(writes)
    await d.grant("l", ENG, "admin", version=2)
    d.dashboard("l", ENG)
    d.dashboard("x", ENG, session=SESSION)
    return d
