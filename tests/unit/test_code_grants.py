"""`grants.granted`: a claim that reads the conditions under it and grants or refuses."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import entry_lock, grants
from tests.unit.code_fixtures import repo_config


class _Lease:
    def __init__(self) -> None:
        self.released = 0
        self.renewing = False
        self.fenced = False

    def keep_renewed(self) -> None:
        self.renewing = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The lease store: names held, leases taken and released, in order."""
    w = SimpleNamespace(held=set(), events=[], leases=[])

    async def take_claim(org: str, namespace: str, name: str, **_: Any) -> _Lease:
        if name in w.held:
            raise entry_lock.EntryLockHeld(org, namespace, name)
        w.events.append(f"take {name}")
        w.leases.append(_Lease())
        return w.leases[-1]

    async def release(lease: _Lease) -> None:
        lease.released += 1
        w.events.append("release")

    @contextlib.asynccontextmanager
    async def holding(lease: _Lease) -> Any:
        """The renewed and fenced lease (`entry_lock.holding`), released after."""
        lease.renewing = lease.fenced = True
        try:
            yield
        finally:
            await release(lease)

    monkeypatch.setattr(entry_lock, "take_claim", take_claim)
    monkeypatch.setattr(entry_lock, "holding", holding)
    monkeypatch.setattr(grants.leases, "release_shielded", release)
    return w


async def test_the_values_are_read_under_the_claim_and_the_grant_carries_them(world: Any) -> None:
    async def read() -> dict[str, int]:
        world.events.append("read")
        return {"marker": 7}

    async with grants.granted("o", "n", "claim", read) as grant:
        world.events.append("work")
        assert grant.values == {"marker": 7}
        assert grant.lease is world.leases[0]
    assert world.events == ["take claim", "read", "work", "release"]


async def test_a_reason_releases_the_claim_and_raises_a_refusal(world: Any) -> None:
    async def read() -> str:
        return "pinned"

    with pytest.raises(grants.Refused) as refused:
        async with grants.granted(
            "o", "n", "claim", read, lambda row: f"it is {row}" if row == "pinned" else ""
        ):
            raise AssertionError("a refused claim runs nothing")
    assert refused.value.reason == "it is pinned"
    assert world.events == ["take claim", "release"]


async def test_a_held_name_raises_and_reads_nothing(world: Any) -> None:
    world.held.add("claim")

    async def read() -> None:
        raise AssertionError("conditions are read only under the claim")

    with pytest.raises(entry_lock.EntryLockHeld):
        async with grants.granted("o", "n", "claim", read):
            raise AssertionError("not granted")
    assert world.events == []


async def test_a_read_that_fails_releases_the_claim_and_raises(world: Any) -> None:
    async def read() -> None:
        raise RuntimeError("registry unread")

    with pytest.raises(RuntimeError):
        async with grants.granted("o", "n", "claim", read):
            raise AssertionError("not granted")
    assert world.events == ["take claim", "release"]


async def test_a_block_that_fails_gives_the_claim_back_and_nothing_is_rolled_back(
    world: Any,
) -> None:
    landed: list[str] = []

    async def read() -> None:
        return None

    with pytest.raises(ValueError):
        async with grants.granted("o", "n", "claim", read):
            landed.append("written")
            raise ValueError("later step failed")
    assert landed == ["written"], "no rollback: what has landed stays"
    assert world.events == ["take claim", "release"]


async def test_renew_keeps_the_lease_renewed(world: Any) -> None:
    async def read() -> None:
        return None

    async with grants.granted("o", "n", "claim", read, fence=False):
        assert world.leases[0].renewing and not world.leases[0].fenced
    assert world.events == ["take claim", "release"]


async def test_a_grant_is_renewed_and_fences_by_default(world: Any) -> None:
    async def read() -> None:
        return None

    async with grants.granted("o", "n", "claim", read):
        assert world.leases[0].renewing and world.leases[0].fenced


async def test_the_route_a_grant_read_is_the_blocks_until_the_claim_is_given_up(
    world: Any,
) -> None:
    from server.code.store.index import content_store

    async def read() -> str:
        return "crs-x"

    async with grants.granted("o", "n", "claim", read, route=lambda store: store):
        assert content_store.chunk_source("o", "n").store == "crs-x"
        assert content_store.chunk_source("o", "other").store == ""
    assert content_store.granted_route("o", "n") is None


@pytest.mark.parametrize(
    ("left", "wait"),
    [(None, 900.0), (2000.0, 900.0), (100.0, 40.0), (30.0, 0.0)],
    ids=["no request", "a long request", "a short one", "past the share kept for writes"],
)
def test_a_wait_for_the_refresh_lease_ends_before_the_request_s_writes_must(
    monkeypatch: pytest.MonkeyPatch, left: float | None, wait: float
) -> None:
    """As long as a pass may hold the lease, and in a request at most until the share of its
    write deadline its writes keep (`HANDOFF_BEFORE_DEADLINE_S`): each wait of the request, the
    branches of `code.repo.remove_all` included, draws on what is left."""
    from server.core import write_deadline

    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda _name: 900.0)
    monkeypatch.setattr(write_deadline, "left_s", lambda: left)

    assert grants.refresh_wait_s() == wait


async def test_a_lease_that_could_not_be_asked_for_is_busy(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether another holds it is not known, so nothing is written, and the caller is told to
    retry as for a held one."""
    from server.core.errors import ValidationError

    async def unavailable(*_: Any, **__: Any) -> Any:
        raise entry_lock.EntryLockUnavailable("entry lease x: Keeper is down")

    monkeypatch.setattr(entry_lock, "take_claim", unavailable)
    monkeypatch.setattr(grants, "refresh_wait_s", lambda: 0.0)
    for claim in (
        grants.copy_claim("o", "n"),
        grants.refresh_claim("o", "n"),
        grants.store_claim("o", "crs-" + "0" * 24),
    ):
        with pytest.raises(ValidationError) as refused:
            async with claim:
                raise AssertionError("nothing runs without the lease")
        assert refused.value.to_detail()["code"] == "BUSY"


async def test_a_route_is_given_up_before_the_lease_it_was_read_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`content_store.routed` saves and restores a map of the process, so a route that outlived
    its lease would be restored over the one a pin took under that lease."""
    from types import SimpleNamespace

    from server.code.app.index import grants, ingest_pass, repo_registry
    from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
    from server.code.domain.index import repos
    from server.code.store.index import content_store

    monkeypatch.setattr(repos, "content_store_of", lambda *_: "crs-x")
    monkeypatch.setattr(repos, "still_listed", lambda *_: True)
    monkeypatch.setattr(repo_registry, "replaced", lambda _cfg: False)
    monkeypatch.setattr(grants, "route_decided", AsyncMock(return_value=True))
    cfg = repo_config(org="o", namespace="n")
    plan = SimpleNamespace(cfg=cfg, repo=None, bootstrap=False, walk=False, documents=False)

    async def commit_phase(_repos, _result, _budget, _held, routes):
        assert await routes.take(cfg)
        return [plan]

    at_release: list[str | None] = []

    async def release(_lease: object) -> None:
        at_release.append(content_store.granted_route("o", "n"))

    monkeypatch.setattr(ingest_pass, "_commit_phase", commit_phase)
    for name in ("_post_steps", "_ingest_served", "_record_tier_health"):
        monkeypatch.setattr(ingest_pass, name, AsyncMock())
    monkeypatch.setattr(ingest_pass.leases, "release_shielded", release)

    await ingest_pass._serve(
        CodeIngestResult(),
        PassBudget(0.0, float("inf")),
        [cfg],
        {},
        {("o", "n"): object()},
        ingest_pass._Routes(),
    )
    assert at_release == [None]
