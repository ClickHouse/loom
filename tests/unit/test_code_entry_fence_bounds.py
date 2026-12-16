"""The entry fence's hand-off keeps the lease only as long as the switch needs it.

1. A lease lost after the switch is written is left to expire, not deleted: the fleet has not
   read the switch yet, and the TTL is what protects it (`_hold_until_settled` does the same).
2. The hand-off's last step failing for good (a delete ClickHouse reports done and leaves rows,
   `StoreRowsRemain`) is tried a bounded number of times with a growing pause, and the lease
   is then released: the fleet has read the switch, the registry refresh or the sweep runs the
   step again, and the member's ingest, pin and move are not starved by a loop that renews it.
3. A compare-and-set answered not landed keeps the pending switch: the write may have landed
   and been superseded, so its read-back cannot prove the switch absent; the block's end
   leaves the entry lease to expire for its TTL rather than releasing it.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index import entry_lock
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.core import leases

ORG = "o"


class _Lease:
    name = "o/ns"

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.lost = False

    def keep_renewed(self, on_lost: Any = None) -> None:
        return None

    def let_expire(self) -> None:
        self.events.append("expire")


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    out: list[str] = []

    async def release(lease: Any) -> None:
        out.append("release")

    monkeypatch.setattr(leases, "release_shielded", release)
    return out


async def test_a_lease_lost_after_the_switch_is_left_to_expire(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    lease = _Lease(events)

    async def take_lease(*a: Any, **k: Any) -> _Lease:
        return lease

    monkeypatch.setattr(entry_lock, "take_lease", take_lease)
    async with entry_fence.fenced(ORG, "ns", wait_s=0.0) as fence:
        fence.switch_written(object(), "code_store/k", 5)
        lease.lost = True
    assert events == ["expire", "release"], "expiry is armed before the release is attempted"


async def test_a_write_answered_not_landed_releases_the_entry_lease_instead_of_expiring(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """A compare-and-set answered False is a known loss: the pending switch mark is cleared
    and the block's end releases the entry lease rather than holding it for its TTL."""
    lease = _Lease(events)

    async def take_lease(*a: Any, **k: Any) -> _Lease:
        return lease

    monkeypatch.setattr(entry_lock, "take_lease", take_lease)
    async with entry_fence.fenced(ORG, "ns", wait_s=0.0) as fence:
        fence.switch_started()
        fence.write_not_landed()
    assert events == ["release"]


async def test_a_toggle_whose_cas_is_answered_not_landed_keeps_the_pending_switch(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """The store control's mutate tells the fence a write answered not landed; a retry
    decide that then raises leaves no pending switch, so the lease is released."""
    from server.code.app.index.store_control.keeper import registry
    from server.code.app.index.store_control.keeper import state as st
    from server.code.store.index.store_control import StoreKey

    lease = _Lease(events)

    async def take_lease(*a: Any, **k: Any) -> _Lease:
        return lease

    monkeypatch.setattr(entry_lock, "take_lease", take_lease)
    key = st.key_for(ORG, "acme/app@https://github.com/acme/app.git")
    head = {"namespace": "crs-x", "active": True, "updated_at": st.now()}
    cur = StoreKey(key, 1, "g", "w", st.new_body(ORG, head, {}))
    attempts: list[int] = []

    class _Repo:
        async def store_key(self, _key: str) -> StoreKey:
            return cur

        async def create_store_key(self, _key: str, _body: dict[str, Any]) -> Any:
            return False

        async def cas_store_key(
            self, _key: str, _rev: int, _gen: str, _body: dict[str, Any]
        ) -> bool:
            return False

    async def decide(sk: StoreKey | None) -> Any:
        assert sk is not None
        attempts.append(sk.rev)
        if len(attempts) == 1:
            changed = st.edited(sk.body)
            changed["x"] = 1
            return registry.write(changed, None)
        raise RuntimeError("the retry read failed")

    async with entry_fence.fenced(ORG, "ns", wait_s=0.0) as fence:
        with pytest.raises(RuntimeError):
            await registry.mutate(_Repo(), key, decide, fence=fence)
    assert attempts == [1, 1]
    assert events == ["expire", "release"], (
        "a lost CAS kept the pending switch: the lease is left to expire, then released"
    )


async def test_a_written_switch_is_not_cleared_by_a_not_landed_answer(events: list[str]) -> None:
    lease = _Lease(events)
    fence = entry_fence.Fence(lease)  # type: ignore[arg-type]
    fence.switch_started()
    fence.switch_written(object(), "code_store/k", 5)
    fence.write_not_landed()
    assert fence._switched and fence._repo is not None


async def test_a_last_step_that_keeps_failing_ends_the_hand_off_and_frees_the_lease(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    lease = _Lease(events)
    fence = entry_fence.Fence(lease)  # type: ignore[arg-type]
    calls = 0
    pauses: list[float] = []

    async def then() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("rows remain after the delete")

    async def reached() -> bool:
        return True

    async def sleep(s: float) -> None:
        pauses.append(s)
        if len(pauses) > 50:
            raise RuntimeError("the hand-off never ended")

    fence.switch_written(object(), "code_store/k", 5, then=then)
    monkeypatch.setattr(fence, "reached", reached)
    monkeypatch.setattr(entry_fence.asyncio, "sleep", sleep)
    await entry_fence._hold_until_settled(fence)
    assert calls == entry_fence._THEN_ATTEMPTS
    assert events == ["release"], "the fleet has read the switch: released, not left to expire"
    assert pauses == sorted(pauses) and len(pauses) == entry_fence._THEN_ATTEMPTS - 1
    assert pauses[-1] > pauses[0], "the pause grows"
