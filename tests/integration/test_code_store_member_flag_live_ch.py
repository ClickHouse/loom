"""A member's read path is the store registry's, whatever its repos row says.

`loom.code_repos.store_member` is a marker for builds that read no store: an access write
that read the row before a toggle and lands after it writes the older flag back, and an
operator entry has no row to carry it at all. A read decided by it answered 200 with
nothing for a member that reads through its store (`code.repo.pin`, `set_access`).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import repo_registry
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import repos
from server.code.store.index import content_store
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-seam"), 2)
    finally:
        sw.reset()
        repos.reset_for_tests()


async def _row(w: sw.World, ns: str, *, marker: int) -> None:
    """The member's repos row, as `add_branch` leaves it, with the flag a lost update writes."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await w.repo.insert_code_repo_row(
        {
            "org": w.org,
            "namespace": ns,
            "repo": "it/seam",
            "git_remote": "https://github.com/it/seam.git",
            "git_branch": ns,
            "row_kind": "page",
            "created_by": "member",
            "created_at": now,
            "updated_at": now,
            "store_member": marker,
        }
    )
    assert await repo_registry.read_registry()


async def test_a_member_whose_row_lost_its_flag_to_an_access_write_still_reads(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`set_access` copies the row it read before an unpin and writes it after: the
    flag it leaves is 0 on a member the store registry says reads through its store."""
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    sw.assert_serves(before, member)
    await _row(w, member, marker=0)
    assert repos.store_member_marker(w.org, member) is False

    assert (await content_store.chunk_source(w.org, member)).shared
    assert await sw.reads(w, member, monkeypatch) == before


async def test_unpinning_an_operator_configured_member_leaves_it_readable(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator entry has no repos row to carry the flag (`set_store_member_flag` writes
    nothing for it): an unpin has no flag to clear, and the member's reads stay on its
    store, as the registry places it."""
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "org": w.org,
                    "namespace": member,
                    "repo": "it/seam",
                    "git_remote": "https://github.com/it/seam.git",
                    "git_branch": "main",
                }
            ]
        ),
    )
    assert await repo_registry.read_registry()
    entry = repos.repo_for_namespace(w.org, member)
    assert entry is not None and entry.source == "config" and not entry.store_member
    assert await w.repo.set_store_member_flag(w.org, member, False) is False  # no row to carry it

    assert await store_pin.pin(w.org, member, repo=w.repo) == "pinned"
    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"

    assert await sw.own_ids(w, member) == set()
    assert (await content_store.chunk_source(w.org, member)).shared
    assert await sw.reads(w, member, monkeypatch) == before
