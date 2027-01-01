"""`speaker_decisions.purge`: a decision with history takes more than one purge call (its
history and entity mutations are sent unwaited), so the purge waits for the decision
tables' mutations and calls again with the keys left, within `PURGE_SETTLE_S`, and
answers the keys still unconfirmed for the caller to keep.

A defect these fail on: a first call that leaves a key answered as done, a confirmed key
purged again, a wait past the bound, a busy mutation table spun on without a pause, or a
key written since its judgement purged, or taken for one whose purge waits."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import decision_purge, speaker_decisions
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources

_A = ("eng", "extractor", "-", "-", "decision:a")
_B = ("eng", "extractor", "-", "-", "decision:b")


class Store:
    """Keys a purge call confirms only once `calls_to_confirm` calls named them."""

    def __init__(self, calls_to_confirm: dict[Any, int]) -> None:
        self.left = dict(calls_to_confirm)
        self.calls: list[list[Any]] = []
        self.sleeps: list[float] = []
        self.mutations_running = 0  # reads of system.mutations still answering one

    async def purge_decisions(self, org: str, keys: list[Any], **kw: Any) -> int:
        assert kw == {
            "cause": "erasure",
            "pass_id": "e1",
            "vectors": "now",
            "saga": "e1",
            "held_at": None,
            "held_there": None,
        }
        self.calls.append(list(keys))
        for k in keys:
            self.left[k] -= 1
        return sum(1 for k in keys if self.left[k] <= 0)

    async def edges_of_decisions(self, org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {k: [SimpleNamespace(state="live")] for k in keys if self.left[k] > 0}

    async def unfinished_mutations(self) -> dict[str, int]:
        if self.mutations_running:
            self.mutations_running -= 1
            return {"memory_versions": 1}
        return {}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store({_A: 1, _B: 3})
    now = [0.0]

    async def sleep(seconds: float) -> None:
        s.sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(decision_purge, "purge_decisions", s.purge_decisions)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", s.edges_of_decisions)
    monkeypatch.setattr(purge_store, "unfinished_mutations", s.unfinished_mutations)
    monkeypatch.setattr(speaker_decisions.asyncio, "sleep", sleep)
    monkeypatch.setattr(speaker_decisions.time, "monotonic", lambda: now[0])
    return s


async def test_a_key_with_history_is_called_again_until_confirmed(store: Store) -> None:
    store.mutations_running = 2
    assert await speaker_decisions.purge("o", [_B, _A, _B], erasure_id="e1") == []
    # The confirmed key is not purged again; each retry waits for the mutations first.
    assert store.calls == [[_A, _B], [_B], [_B]]
    assert len(store.sleeps) == 4 and all(s == speaker_decisions.PURGE_POLL_S for s in store.sleeps)


async def test_keys_still_unconfirmed_at_the_bound_are_answered(store: Store) -> None:
    store.mutations_running = 10**6  # a backlog that outlasts the wait
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == [_B]
    assert store.calls == [[_A, _B]]
    assert sum(store.sleeps) == pytest.approx(speaker_decisions.PURGE_SETTLE_S)


async def test_a_call_that_confirms_every_key_reads_nothing_more(store: Store) -> None:
    store.left[_B] = 1
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == []
    assert store.calls == [[_A, _B]] and store.sleeps == []


async def test_no_keys_cost_no_call(store: Store) -> None:
    assert await speaker_decisions.purge("o", [], erasure_id="e1") == []
    assert store.calls == []


async def test_the_purge_writes_as_the_speaker_erasure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the purge's link erase and the holders' sets it sends fall back to the
    source sync worker's actor: a link row they write would name that worker, not the
    erasure, as its writer."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
    from server.memory.app.provenance import writer_actor

    actors: list[str] = []
    purge = store.purge_decisions

    async def purge_as(org: str, keys: list[Any], **kw: Any) -> int:
        actors.append(writer_actor(SYNC_WORKER_ACTOR))
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_as)
    await speaker_decisions.purge("o", [_A], erasure_id="e1")
    assert actors == [SPEAKER_ERASURE_ACTOR]


async def test_a_purge_over_held_heads_leaves_a_key_written_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`purge_held` hands each call the head versions its caller judged under each name, a
    key with none left out of that name's map, and leaves out a key the purge answers was
    written since, purging the rest."""
    calls: list[tuple[list[Any], Any, Any]] = []

    async def purge_decisions(org: str, keys: list[Any], **kw: Any) -> int:
        calls.append((list(keys), kw["held_at"], kw["held_there"]))
        if _B in keys:
            raise decision_purge.HeadsMoved([_B[4]])
        return len(keys)

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    held = {_A: (5, 9), _B: (None, 4)}
    left, moved = await speaker_decisions.purge_held("o", [_B, _A], held, erasure_id="e1")
    assert (left, moved) == ([], [_B])
    assert calls == [
        ([_A, _B], {"decision:a": 5}, {"decision:a": 9, "decision:b": 4}),
        ([_A], {"decision:a": 5}, {"decision:a": 9}),
    ]


async def test_a_key_whose_head_under_the_other_name_moved_is_told_from_one_that_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge leaves a key whose head under the other name stands at another version than
    its caller judged unconfirmed rather than naming it (`_purge_other_name`): `purge_held`
    reads the heads of the keys left and leaves that key out, where a key whose head there
    is gone, or stands where it was judged, waits."""
    _c = ("eng", "extractor", "-", "-", "decision:c")
    _d = ("eng", "extractor", "-", "-", "decision:d")

    async def purge(org: str, keys: list[Any], **kw: Any) -> list[Any]:
        return [k for k in keys if k != _A]

    async def head_rows(org: str, keys: list[Any]) -> dict[Any, Any]:
        heads = {
            _B: (None, speaker_decisions.Head(7, "human:ada")),
            _c: (None, speaker_decisions.Head(8, "")),
            _d: (None, None),
        }
        return {k: heads[k] for k in keys}

    monkeypatch.setattr(speaker_decisions, "purge", purge)
    monkeypatch.setattr(speaker_decisions, "head_rows", head_rows)
    held = {_A: (5, 9), _B: (None, 4), _c: (3, 8), _d: (3, 6)}
    keys = [_d, _c, _B, _A]
    left, moved = await speaker_decisions.purge_held("o", keys, held, erasure_id="e1")
    assert (left, moved) == ([_c, _d], [_B])
