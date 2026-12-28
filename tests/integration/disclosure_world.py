"""Disclosures in the per-item world, in this process over HTTP (`per_item_writes`).

x administers `eng`, so x holds its declassify role (the default role is admin), and signs
in to the dashboard (`xd`, a token the dashboard's sign-in minted). x reads the copies `P`
and `Q`, whose lists name x, and writes into `eng`, which l and r read too: `P`'s list
names l, neither list names r. `disclose` sends a disclosure's preview (`dry_run`) and
then its confirm with the preview's hash and items; `grant` and `dashboard` give a person
another grant and a dashboard token. The deployment journals its governance changes in
ClickHouse, so a confirm's widening is journaled. The cases read the stored rows from
ClickHouse, so they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth.jwt import mint_token
from server.core import governance_journal, grant_cache
from server.core.datetimes import naive_utc_now
from tests.integration._resources import grant_rows
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    SHADOW,
    Writes,
    detail,
    kept_entries,
    per_item,
    served,
    writes,
)

TEXT = "The list price rises four percent next quarter."


def item_id(item: Any) -> str:
    return f"knowledge:{item.mirror}/{item.source_uri}"


@dataclass
class Disclosing:
    """The per-item writes, with x's dashboard token (`xd`) and x's admin grant on `eng`."""

    writes: Writes

    @property
    def w(self) -> Any:
        return self.writes.w

    async def grant(self, subject: str, namespace: str, role: str, version: int = 1) -> None:
        """A grant of `role` on `namespace` to `subject`, over its grants of lower versions.
        The row is stored directly, so this process's cached grants are dropped here, as a
        grant the server writes drops them (`grant_cache.changed`)."""
        now = naive_utc_now()
        row = {"org": self.w.org, "namespace": namespace, "subject": subject, "role": role}
        granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
        await grant_rows(self.w.store, [{**row, "version": version, **granted}])
        grant_cache.clear()

    def dashboard(self, who: str, *namespaces: str, session: str = "") -> str:
        """The name of `who`'s token the dashboard's sign-in minted, on `namespaces`, whose
        roles are its grants'; `session` is its sign-in session (`who`'s own by default)."""
        name = f"{who}d"
        self.w.tokens[name] = mint_token(
            subject=who,
            org=self.w.org,
            namespaces=list(namespaces),
            roles=["admin"],
            is_service_account=False,
            session_id=session or f"s-{who}-dashboard",
            first_party=True,
            sign_in_client="dashboard",
        )
        return name

    async def call(self, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
        sent = {"Authorization": f"Bearer {self.w.tokens[who]}"}
        return await self.w.http.post(f"/v1/{op}", json={"org": self.w.org, **body}, headers=sent)

    async def kept(self, key: str, *items: Any, value: str = TEXT) -> str:
        """x's row of `key`, holding `value`, kept after reading `items`; its memory id. A
        second kept row takes a text of its own: a write that restates a live row of its
        writer is merged into that row and answers its id."""
        await self.writes.read(*items)
        out = await self.writes.ok(key, value)
        assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
        return str(out["memory_id"])

    async def labelled(self, key: str, *items: Any) -> str:
        """x's row of `key` labelled for the readers every list of `items` admits."""
        await self.writes.read(*items)
        out = await self.writes.ok(key, TEXT, per_item_outcome="labelled")
        assert out["withheld"] is None, out
        return str(out["memory_id"])

    async def preview(self, memory_id: str, target: str = ENG, who: str = "xd") -> httpx.Response:
        body = {"memory_id": memory_id, "disclosure": {"target": target}, "dry_run": True}
        return await self.call(who, "memory.update_by_id", body)

    async def confirm(
        self,
        memory_id: str,
        preview: dict[str, Any],
        *,
        target: str = ENG,
        items: list[str] | None = None,
        who: str = "xd",
    ) -> httpx.Response:
        sent = preview["items"] if items is None else items
        body = {
            "memory_id": memory_id,
            "disclosure": {"target": target, "disclose_items": sent},
            "preview_sha256": preview["preview_sha256"],
        }
        return await self.call(who, "memory.update_by_id", body)

    async def disclose(self, memory_id: str) -> dict[str, Any]:
        """The preview of `memory_id`'s disclosure to `eng`, then its confirm; the preview."""
        r = await self.preview(memory_id)
        assert r.status_code == 200, r.text
        preview = r.json()["disclosure_preview"]
        done = await self.confirm(memory_id, preview)
        assert done.status_code == 200 and done.json()["updated"] is True, done.text
        return dict(preview)

    async def audit_rows(self) -> list[dict[str, Any]]:
        rows = await self.w.store.query_all(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'memory.disclosed'"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org},
        )
        return [dict(r) for r in rows]

    async def journal_rows(self) -> list[dict[str, Any]]:
        rows = await self.w.store.query_all(
            "SELECT kind, effect, namespace FROM loom.governance_outbox"
            " WHERE org = {org:String} AND kind = 'memory.disclose'"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org},
        )
        return [dict(r) for r in rows]


@pytest_asyncio.fixture
async def disclosing(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> Disclosing:  # noqa: F811
    # A deployment with no journal store journals nothing (`governance_journal.record`).
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    w = writes.w
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {
                "org": w.org,
                "namespace": ENG,
                "subject": "x",
                "role": "admin",
                "version": 3,
                **granted,
            }
        ],
    )
    w.tokens["xd"] = mint_token(
        subject="x",
        org=w.org,
        namespaces=[ENG],
        roles=["admin"],
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
        sign_in_client="dashboard",
    )
    return Disclosing(writes)
