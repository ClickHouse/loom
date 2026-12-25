"""Writes drawn from per-item reads, in this process over HTTP on a server that requires a
token (`per_item_world`).

x signs in with a writer grant on `eng` and reads copies of `P`'s mirror: each read is an
item entry under the writer identity key of x's sign-in session, as a read of the copy
records it, so x's next `memory.set` into `eng` is attributed to those items. `eng` is
read by x, l and r; `P`'s list names x and l, `Q`'s names x alone. The cases read the
stored rows from ClickHouse, so they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest_asyncio

from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM, ITEM_INCOMPLETE
from tests.integration._resources import grant_rows
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    SHADOW,
    PerItemWorld,
    per_item,
    served,
)

# The sign-in session of x's writer token, whose writer identity key holds x's item reads.
SESSION = "s-per-item-writer"
KEY = f"wid:ses:{SESSION}"
X = principal_of(Claims("x", token_id="jti-x-writer", person="x"))


@dataclass
class Writes:
    """The per-item world, with x's writer token (`xw`)."""

    w: PerItemWorld

    async def read(self, *items: ItemRef) -> None:
        """x's reads of `items`, as item entries under x's writer identity key."""
        ident = run_reads.Ident(actor="x")
        rows = [
            run_reads._row(
                self.w.org,
                KEY,
                ITEM,
                i.mirror,
                0,
                "",
                X,
                ident,
                item=i.source_uri,
                reader_person="x",
            )
            for i in items
        ]
        await run_reads.store.insert(rows)

    async def lose_reads(self) -> None:
        """Mark x's writer identity key as having lost item reads."""
        ident = run_reads.Ident(actor="x")
        row = run_reads._row(self.w.org, KEY, ITEM_INCOMPLETE, "", 0, "", X, ident)
        await run_reads.store.insert([row])

    async def set(self, key: str, value: str, **more: Any) -> httpx.Response:
        """x's `memory.set` of `key` into `eng`."""
        body = {"org": self.w.org, "namespace": ENG, "agent": AGENT, "memory_key": key}
        sent = {"Authorization": f"Bearer {self.w.tokens['xw']}"}
        return await self.w.http.post(
            "/v1/memory.set", json={**body, "value": value, **more}, headers=sent
        )

    async def ok(self, key: str, value: str, **more: Any) -> dict[str, Any]:
        r = await self.set(key, value, **more)
        assert r.status_code == 200, f"memory.set {key}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def heads(self, key: str) -> list[dict[str, Any]]:
        """The live rows of `key` in `eng` and its shadow: namespace, user, value, label
        and the item set its label set carries."""
        rows = await self.w.store.query_all(
            "SELECT m.namespace AS namespace, m.user_id AS user_id, m.value AS value,"
            " m.input_namespaces AS entries, s.item_set_id AS item_set_id"
            " FROM loom.memory AS m FINAL"
            " LEFT JOIN loom.label_sets AS s FINAL"
            " ON s.org = m.org AND s.namespace = m.namespace AND s.label_set_id = m.label_set_id"
            " WHERE m.org = {org:String} AND m.memory_key = {key:String}"
            " AND m.tombstoned_at IS NULL"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org, "key": key},
        )
        return [dict(r) for r in rows]

    async def items_of(self, item_set_id: int) -> set[ItemRef]:
        """The items the item set `item_set_id` holds."""
        rows = await self.w.store.query_all(
            "SELECT mirror, source_uri FROM loom.label_item_sets FINAL"
            " WHERE org = {org:String} AND item_set_id = {id:UInt64}"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org, "id": item_set_id},
        )
        return {ItemRef(str(r["mirror"]), str(r["source_uri"])) for r in rows}


def detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json()["detail"])


def kept_entries(entries: Sequence[str]) -> list[str]:
    return [e for e in entries if str(e).endswith("#kept")]


@pytest_asyncio.fixture
async def writes(per_item: PerItemWorld, mint_test_token: Any) -> Writes:  # noqa: F811
    """x as a writer of `eng`: a writer grant over x's viewer one, and a token of a
    sign-in session."""
    w = per_item
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {
                "org": w.org,
                "namespace": ENG,
                "subject": "x",
                "role": "writer",
                "version": 2,
                **granted,
            }
        ],
    )
    w.tokens["xw"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
    )
    return Writes(w)
