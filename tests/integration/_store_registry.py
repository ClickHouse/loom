"""Seed and read the registry of stores in the integration tests.

A test states a registry as rows of the contract's shape (a repository row and the member
rows that name its store, each row merged into what the key already holds, as a newer row
version replaced an older one), and reads it back the same way. The write is the key's own
compare-and-set (`CodeRepo.cas_store_key`), so a test that seeds a store is also a writer the
control must agree with.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from server.code.app.index.store_control.keeper import state
from server.code.domain.index import stores
from server.code.store.index import CodeRepo
from server.code.store.index.store_control import STORE_KEY_PREFIX

_HEAD = (
    "store",
    "repository",
    "repo_key",
    "git_remote",
    "trunk_namespace",
    "id_seed",
    "profile_digest",
    "rho_admit",
    "rho_evict",
    "external",
    "pinned",
    "active",
)


def _iso(v: Any) -> str:
    return v.isoformat() if isinstance(v, datetime) else str(v or state.now())


def _entry(row: dict[str, Any]) -> dict[str, Any]:
    out = {c: row[c] for c in _HEAD if c in row}
    for c in ("external", "active"):
        if c in out:
            out[c] = bool(out[c])
    return out


async def seed_registry(repo: CodeRepo, rows: list[dict[str, Any]]) -> None:
    """Merge `rows` into the keys of their stores, creating a key for a store that has none."""
    by_store: dict[tuple[str, str], list[dict[str, Any]]] = {}
    names: dict[tuple[str, str], str] = {}
    for r in rows:
        if r.get("row_kind") == stores.REPOSITORY_ROW:
            names[(str(r["org"]), str(r["namespace"]))] = str(r["namespace"])
    for r in rows:
        store = (
            str(r["namespace"])
            if r.get("row_kind") == stores.REPOSITORY_ROW
            else str(r.get("repository") or "")
        )
        by_store.setdefault((str(r["org"]), store), []).append(r)
    for (org, store), group in by_store.items():
        head = next((r for r in group if r.get("row_kind") == stores.REPOSITORY_ROW), None)
        existing = next(
            (
                k
                for k in await repo.store_keys()
                if k.body["org"] == org and k.body["repository"]["namespace"] == store
            ),
            None,
        )
        if existing is None:
            if head is None:
                raise AssertionError(f"{org}/{store}: a member row with no store to join")
            identity = str(head.get("repo_key") or "") or f"test:{store}:{os.urandom(4).hex()}"
            body = state.new_body(
                org,
                {
                    "namespace": store,
                    "retiring": False,
                    "updated_at": _iso(head.get("updated_at")),
                    **_entry(head),
                },
                {},
            )
            key = state.key_for(org, identity)
            rev = 0
        else:
            body, key, rev = state.edited(existing.body), existing.key, existing.rev
        for r in group:
            if r.get("row_kind") == stores.REPOSITORY_ROW:
                body["repository"].update(_entry(r))
                if "retiring" in r:
                    body["repository"]["retiring"] = bool(r["retiring"])
            else:
                m = body["members"].setdefault(
                    str(r["namespace"]),
                    {**state.member_entry(store), "active": False, "updated_at": state.now()},
                )
                m.update({**_entry(r), "repository": store})
                m["updated_at"] = _iso(r.get("updated_at"))
        if existing is None:
            assert await repo.create_store_key(key, body)
        else:
            assert await repo.cas_store_key(key, rev, existing.gen, body)


async def drop_org(org: str) -> None:
    """Remove the control documents of `org`'s stores: a test's teardown, where the rows of
    the earlier registry were deleted by org. The documents outlive a test's database rows
    (KeeperMap), and a namespace name a test reuses would meet the last test's member."""
    from server.core.control_state import control_state

    state_store = control_state()
    for doc in await state_store.read_prefix(f"{STORE_KEY_PREFIX}{org}:"):
        await state_store.delete_if(doc.key, doc.rev, doc.gen)


async def registry_rows(repo: CodeRepo | None = None) -> list[dict[str, Any]]:
    """Every row of the registry, as the contract hands them out."""
    return [r for k in await (repo or CodeRepo()).store_keys() for r in state.flatten(k)]


def _put_in_postgres(docs: list[tuple[str, dict[str, Any]]]) -> None:
    """The documents into the Postgres authority's `loom.control_state`, from a synchronous
    caller: a connection of its own, in a thread with its own loop (the pool is the test
    loop's)."""
    import asyncio
    import json
    from concurrent.futures import ThreadPoolExecutor

    import asyncpg

    from server.settings import settings

    async def put() -> None:
        conn = await asyncpg.connect(settings.pg_dsn)
        try:
            for key, body in docs:
                await conn.execute(
                    "INSERT INTO loom.control_state (key, rev, by, body)"
                    " VALUES ($1, 1, 'test', $2::jsonb) ON CONFLICT (key)"
                    " DO UPDATE SET rev = 1, by = 'test', body = excluded.body",
                    key,
                    json.dumps(body, sort_keys=True),
                )
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, put()).result()


def sync_seed(ch: Any, rows: list[dict[str, Any]]) -> None:
    """Make the keys of the stores `rows` describe through a synchronous client (a test that
    builds its world with `clickhouse_connect`): one key per repository row, in the
    control-state backend of the storage authority (a second seed of a store replaces its key)."""
    import json

    from server.core import pg

    docs: list[tuple[str, dict[str, Any]]] = []

    for head in (r for r in rows if r.get("row_kind") == stores.REPOSITORY_ROW):
        org, store = str(head["org"]), str(head["namespace"])
        body = state.new_body(
            org,
            {
                "namespace": store,
                "retiring": False,
                "updated_at": state.now(),
                "store": store,
                **_entry(head),
            },
            {
                str(m["namespace"]): {
                    **state.member_entry(store),
                    **_entry(m),
                    "repository": store,
                }
                for m in rows
                if m.get("row_kind") == stores.MEMBER_ROW
                and str(m["org"]) == org
                and str(m.get("repository") or "") == store
            },
        )
        key = state.key_for(org, str(head.get("repo_key") or "") or f"test:{store}")
        docs.append((key, body))
    if pg.enabled():
        _put_in_postgres(docs)
        return
    for key, body in docs:
        ch.insert(
            "loom.control_state",
            [[key, 1, "test", json.dumps(body, sort_keys=True)]],
            column_names=["key", "rev", "by", "body"],
        )
