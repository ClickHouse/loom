"""Evidence pack export rows against a real ClickHouse (`loom.compliance_exports`): the org's
exports left `running` are written `failed` above their own version, and a user erasure
blanks the user's name on the exports they made and deletes the older versions that still
name them, leaving every other principal's rows whole."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration._versions_kept import versions_kept

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "human:bob@example.com"


def _ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    return get_client()


def _window() -> Any:
    from server.insights.domain.compliance import Window

    until = datetime.now(UTC).replace(microsecond=0)
    return Window(until - timedelta(days=30), until)


def _row(org: str, export_id: str, actor: str, state: str, **kw: Any) -> dict[str, Any]:
    from server.insights.store import compliance as store

    return store.row(
        org,
        export_id,
        actor=actor,
        window=_window(),
        sections=["audit", "erasures"],
        state=state,
        created_at=datetime.now(UTC),
        **kw,
    )


async def _versions(org: str) -> list[dict[str, Any]]:
    from server.core.ch import own_write_reads
    from server.insights.store import compliance as store

    with own_write_reads():
        return await _ch().query_all(
            f"SELECT export_id, actor, state, error, version FROM {store.TABLE}"
            " WHERE org = {org:String} ORDER BY export_id, version",
            params={"org": org},
        )


async def test_the_next_export_writes_an_abandoned_one_failed() -> None:
    from server.insights.store import compliance as store

    ch = _ch()
    await ch.connect()
    org = unique_org("evidence-abandoned")
    ahead = _row(org, "e-2", BOB, "running")
    ahead["version"] += 10**12  # written by a replica whose clock runs ahead
    await store.insert([_row(org, "e-1", BOB, "running"), ahead, _row(org, "e-3", BOB, "done")])
    assert await store.fail_running(org, reason="abandoned") == 2
    assert await store.running(org) == []
    from server.core.ch import own_write_reads

    with own_write_reads():
        live = await ch.query_all(
            f"SELECT export_id, state, error FROM {store.TABLE} FINAL"
            " WHERE org = {org:String} ORDER BY export_id",
            params={"org": org},
        )
    assert [(r["export_id"], r["state"], r["error"]) for r in live] == [
        ("e-1", "failed", "abandoned"),
        ("e-2", "failed", "abandoned"),
        ("e-3", "done", ""),
    ]


@pytest.mark.destructive
async def test_a_user_erasure_blanks_their_name_on_the_exports_they_made() -> None:
    from server.core.ch import own_write_reads
    from server.erasure.store import steps_compliance_exports as steps
    from server.insights.store import compliance as store
    from server.memory.domain.trust import fold_principal

    ch = _ch()
    await ch.connect()
    org = unique_org("evidence-erasure")
    hers = fold_principal(f"human:{ALICE}")
    async with versions_kept(org, store.TABLE):
        # One insert per version, as an export writes them: one block would keep only each
        # export's newest.
        for row in (
            _row(org, "e-1", hers, "running"),
            _row(org, "e-1", hers, "done", bytes_=2048, manifest_sha256="ab" * 32),
            _row(org, "e-2", BOB, "running"),
            _row(org, "e-2", BOB, "done", bytes_=1024),
        ):
            await store.insert([row])
        erased = await steps.blank_by_user(org, [ALICE])
    # Her live row rewritten with no name, then both earlier versions naming her deleted.
    assert erased == 3
    rows = await _versions(org)
    assert all(r["actor"] != hers for r in rows)
    # Bob's versions keep his name (a merge may have kept only the newest of them).
    assert {r["actor"] for r in rows if r["export_id"] == "e-2"} == {BOB}
    with own_write_reads():
        live = await ch.query_all(
            f"SELECT export_id, actor, state, bytes, manifest_sha256 FROM {store.TABLE} FINAL"
            " WHERE org = {org:String} ORDER BY export_id",
            params={"org": org},
        )
    # The export itself stays whole: its state, size and digest, with no name.
    assert [(r["export_id"], r["actor"], r["state"], r["bytes"]) for r in live] == [
        ("e-1", "", "done", 2048),
        ("e-2", BOB, "done", 1024),
    ]
    assert live[0]["manifest_sha256"] == "ab" * 32
    # A second run finds nothing left to blank.
    assert await steps.blank_by_user(org, [ALICE]) == 0
