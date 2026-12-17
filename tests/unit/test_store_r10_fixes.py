"""Regression tests for the r10/r7 PR B findings (PB-F1..PB-F4): each reproduces the
mechanism before the port's fix, and guards it after."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

from server.code.app.index import store_publish
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.app.index.store_control.keeper import join as store_join
from server.code.app.index.store_control.keeper import lifecycle, snapshot
from server.code.app.index.store_control.keeper import pin as store_pin
from server.core import org_registry
from tests.unit.store_keys_fake import StoreKeysFake

ORG = "acme"
STORE = "crs-" + "a" * 24
TRUNK, DEV = "code-main", "code-dev"


def _repository(**kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": STORE,
        "row_kind": "repository",
        "store": STORE,
        "repository": "",
        "trunk_namespace": TRUNK,
        "id_seed": TRUNK,
        "active": True,
        "updated_at": datetime(2026, 12, 1, 0, 0),
        "version": 1,
        **kw,
    }


def _member(ns: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "row_kind": "member",
        "store": STORE,
        "repository": STORE,
        "pinned": 0,
        "external": 0,
        "active": True,
        "updated_at": datetime(2026, 12, 1, 0, 0),
        "version": 1,
        **kw,
    }


def _keys(monkeypatch: Any, rows: list[dict[str, Any]]) -> StoreKeysFake:
    fake = StoreKeysFake()
    fake.seed(rows)
    fake.install(monkeypatch)
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    return fake


async def test_pb_f1_drop_store_keeps_repository_active_while_live_member_remains(
    monkeypatch: Any,
) -> None:
    fake = _keys(monkeypatch, [_repository(), _member(TRUNK), _member(DEV)])
    await lifecycle.drop_store(ORG, STORE, TRUNK)
    rows = fake.by_namespace()
    assert rows[TRUNK]["active"] is False
    assert rows[DEV]["active"] is True
    assert rows[STORE]["active"] is True, "another member keeps the store live"


async def test_pb_f2_join_publish_holds_the_member_write_fence(monkeypatch: Any) -> None:
    fake = _keys(monkeypatch, [_repository(), _member(DEV, store="", pinned=1, joining=True)])
    entered: list[tuple[str, str]] = []

    @contextlib.asynccontextmanager
    async def member_write(org: str, ns: str, **_kw: Any) -> AsyncIterator[None]:
        entered.append((org, ns))
        yield

    async def publish(*_a: Any, **_kw: Any) -> store_publish.Published:
        assert entered == [(ORG, DEV)], "join.step published without member_write"
        return store_publish.Published(done=False, refused="cut")

    monkeypatch.setattr(entry_fence, "member_write", member_write)
    monkeypatch.setattr(store_publish, "publish", publish)
    out = await store_join.step(ORG, DEV, repo=fake)
    assert out == store_join.PUBLISHING
    assert entered == [(ORG, DEV)]


async def test_pb_f3_resume_pending_respects_work_refused(monkeypatch: Any) -> None:
    calls: list[tuple[str, str]] = []

    async def pending(_repo: Any) -> list[tuple[str, str]]:
        return [(ORG, TRUNK), ("other", "code-x")]

    async def unpin(org: str, ns: str, *, repo: Any) -> str:
        calls.append((org, ns))
        return store_pin.UNPINNED

    monkeypatch.setattr(store_pin, "pending", pending)
    monkeypatch.setattr(store_pin, "unpin", unpin)

    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=None))
    assert await store_pin.resume_pending(object()) == []
    assert calls == [], "a shut cell gate resumes no unpin"

    refused = {ORG: "suspended"}
    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=refused))
    monkeypatch.setattr(org_registry, "takes_work", lambda org, r: org not in r)
    await store_pin.resume_pending(object())
    assert calls == [("other", "code-x")], "a suspended org is skipped"


class _Fence:
    def switch_started(self) -> None:
        return None

    def write_not_landed(self) -> None:
        return None

    def switch_written(self, *_a: Any, **_kw: Any) -> None:
        return None

    async def settle(self, *, wait: bool = True) -> bool:
        return True


async def test_pb_f4_operator_pin_clears_a_stale_joining_mark(monkeypatch: Any) -> None:
    fake = _keys(monkeypatch, [_repository(), _member(DEV, store="", pinned=0, joining=True)])
    fake.set_store_member_flag = AsyncMock()  # type: ignore[attr-defined]
    fake.recompute_store_stats = AsyncMock()  # type: ignore[attr-defined]
    fake._ch = None
    monkeypatch.setattr(store_pin.fleet, "require_fleet_reads_stores", AsyncMock())
    monkeypatch.setattr(store_pin, "_copy", AsyncMock())
    monkeypatch.setattr(store_pin, "_read_back", AsyncMock())
    monkeypatch.setattr(store_pin, "_restat", AsyncMock())

    @contextlib.asynccontextmanager
    async def fenced(org: str, ns: str, *, wait_s: float) -> AsyncIterator[_Fence]:
        yield _Fence()

    monkeypatch.setattr(entry_fence, "fenced", fenced)
    assert await store_pin.pin(ORG, DEV, repo=fake) == store_pin.PINNED
    row = fake.by_namespace()[DEV]
    assert row["pinned"] == 1
    assert row["joining"] is False, "an operator pin must not keep the sweep's joining mark"
