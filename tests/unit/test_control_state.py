"""`server.core.control_state`: a key changes by compare-and-set, and a lost one decides again.

The statements run against a scripted client (what ClickHouse answers to each), the loop
against an in-memory key with the revision check a Keeper key has. The same promises hold on a
real Keeper in `tests/integration/test_control_state_live_ch.py`.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core import control_state as cs
from server.core.errors import OverloadedError


class _Ch:
    """A client that answers each statement as the test scripts, and remembers them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.raises: Exception | None = None
        self.row: dict[str, Any] | None = None
        self.echo_by = False  # the key reads back with the nonce of the write sent last

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sent.append((sql, dict(params or {})))
        if self.raises is not None:
            raise self.raises

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.row is not None and self.echo_by:
            return {**self.row, "by": self.sent[-1][1]["by"]}
        return self.row

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [self.row] if self.row else []


def _row(rev: int, by: str = "x", **body: Any) -> dict[str, Any]:
    return {"key": "f:k", "rev": rev, "by": by, "body": json.dumps(body)}


async def test_a_create_that_finds_the_key_is_false_and_any_other_error_is_raised() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": 0}) is True
    ch.raises = RuntimeError("Transaction failed (Node exists): Op #0")
    assert await state.create("f:k", {"n": 0}) is False
    ch.raises = RuntimeError("connection reset")
    ch.row = None
    with pytest.raises(RuntimeError):
        await state.create("f:k", {"n": 0})


async def test_a_create_whose_answer_was_lost_reads_back_as_ours_when_its_nonce_is() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(1), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) is True


async def test_a_write_lands_only_when_the_key_reads_back_at_the_next_revision_with_its_nonce() -> (
    None
):
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row, ch.echo_by = _row(4), True
    assert await state.cas("f:k", 3, {"n": 1}) is True, "rev 3 -> 4 by this write"
    ch.echo_by = False  # another writer's nonce at the same revision: this write lost
    assert await state.cas("f:k", 3, {"n": 1}) is False
    ch.row = _row(9)  # the key moved well past: ours may have landed and been replaced; not landed
    assert await state.cas("f:k", 3, {"n": 1}) is False
    assert "keeper_map_strict_mode = 1" in ch.sent[0][0] and "rev = {rev:UInt64}" in ch.sent[0][0]


async def test_a_lost_race_is_an_answer_and_a_lost_answer_is_read_back() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row = RuntimeError("KEEPER_EXCEPTION: Bad version"), _row(5)
    assert await state.cas("f:k", 3, {"n": 1}) is False
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(4), True
    assert await state.cas("f:k", 3, {"n": 1}) is True
    ch.echo_by = False
    with pytest.raises(RuntimeError):
        await state.cas("f:k", 3, {"n": 1})


async def test_a_delete_is_done_when_the_key_is_gone_whoever_deleted_it() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = None
    assert await state.delete_if("f:k", 2) is True
    ch.row = _row(3)
    assert await state.delete_if("f:k", 2) is False
    ch.raises = RuntimeError("Bad version")
    assert await state.delete_if("f:k", 2) is False


async def test_the_dead_keys_of_a_feature_are_swept_at_the_revision_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _Ch()
    ch.row = _row(2, dead=True)
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    seen: list[str] = []

    async def is_dead(doc: cs.Versioned) -> bool:
        seen.append(doc.key)
        return bool(doc.body["dead"])

    # Only this feature's hook: the features other modules registered at import (the store's
    # reads) would be handed this scripted row for their own prefix.
    monkeypatch.setattr(cs, "_DEAD", {})
    cs.register_dead("f:", is_dead)
    ch.row = None  # the read after the delete finds the key gone
    monkeypatch.setattr(state, "read_prefix", _prefix_of(_row(2, dead=True)))
    assert await cs.sweep_dead() == 1
    assert seen == ["f:k"]
    sql, params = ch.sent[-1]
    assert sql.startswith("ALTER TABLE loom.control_state DELETE") and params["rev"] == 2


def _prefix_of(row: dict[str, Any]) -> Any:
    async def read_prefix(_prefix: str) -> list[cs.Versioned]:
        return [cs.Versioned("f:k", int(row["rev"]), "x", json.loads(row["body"]))]

    return read_prefix


class _Keys:
    """A key with the revision check of Keeper, for the loop."""

    def __init__(self, lose: int = 0) -> None:
        self.value: tuple[int, dict[str, Any]] | None = None
        self.lose, self.sends = lose, 0

    async def read(self, key: str) -> cs.Versioned | None:
        return None if self.value is None else cs.Versioned(key, self.value[0], "w", self.value[1])

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        self.sends += 1
        if self.value is not None:
            return False
        self.value = (1, body)
        return True

    async def cas(self, key: str, rev: int, body: dict[str, Any]) -> bool:
        self.sends += 1
        if self.lose:
            self.lose -= 1
            assert self.value is not None
            self.value = (self.value[0] + 1, {**self.value[1], "other": True})  # a writer wins
            return False
        assert self.value is not None and self.value[0] == rev
        self.value = (rev + 1, body)
        return True


async def test_a_change_creates_a_key_that_is_not_there_then_changes_it_by_revision() -> None:
    keys = _Keys()

    async def add(cur: cs.Versioned | None) -> cs.Change[int]:
        n = 0 if cur is None else cur.body["n"]
        return cs.write({"n": n + 1}, n)

    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(0, 1)
    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(1, 2)
    assert keys.value == (2, {"n": 2})


async def test_a_write_that_lost_decides_again_from_what_the_winner_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=2)
    keys.value = (1, {"n": 0})
    seen: list[dict[str, Any]] = []
    sent: list[int] = []

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        assert cur is not None
        seen.append(dict(cur.body))
        return cs.write({**cur.body, "n": cur.body["n"] + 1}, None)

    done = await cs.mutate(keys, "f:k", add, before_write=lambda: sent.append(1))
    assert len(seen) == 3 and "other" not in seen[0] and seen[2]["other"] is True
    assert sent == [1, 1, 1], "told before every write that may land"
    assert done.rev == keys.value[0] and keys.value[1]["n"] == 1


async def test_a_decision_that_writes_nothing_sends_nothing_and_reports_the_revision() -> None:
    keys = _Keys()
    keys.value = (7, {"n": 3})

    async def already(cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.keep("done already")

    assert await cs.mutate(keys, "f:k", already) == cs.Done("done already", 7)
    assert keys.sends == 0


async def test_a_key_that_keeps_moving_is_overloaded_not_looped_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=10**6)
    keys.value = (1, {"n": 0})

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        return cs.write({"n": 1}, None)

    with pytest.raises(OverloadedError):
        await cs.mutate(keys, "f:k", add)
    assert keys.sends == cs.ATTEMPTS
