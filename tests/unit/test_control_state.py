"""`server.core.control_state`: a key changes by compare-and-set on its revision and
incarnation, and a lost one decides again idempotently.

The statements run against a scripted client (what ClickHouse answers to each), the loop
against an in-memory key with the revision and incarnation check a Keeper key has. The same
promises hold on a real Keeper in `tests/integration/test_control_state_live_ch.py`.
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
        self.echo_by = False  # the key reads back with the nonce and generation sent last

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sent.append((sql, dict(params or {})))
        if self.raises is not None:
            raise self.raises

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.row is not None and self.echo_by:
            sent = self.sent[-1][1]
            return {
                **self.row,
                "by": sent.get("by", self.row["by"]),
                "gen": sent.get("gen", self.row.get("gen", "")),
            }
        return self.row

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [self.row] if self.row else []


def _row(rev: int, by: str = "x", gen: str = "g1", **body: Any) -> dict[str, Any]:
    return {"key": "f:k", "rev": rev, "by": by, "gen": gen, "body": json.dumps(body)}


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


async def test_a_node_exists_reads_back_its_own_nonce_and_not_someone_elses() -> None:
    """The driver's retry of an insert whose first answer was lost sees `Node exists`; its own
    `(rev, by, gen)` answers True, another writer's key answers False."""
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row, ch.echo_by = RuntimeError("Node exists"), _row(1), True
    assert await state.create("f:k", {"n": 0}) is True
    ch.echo_by = False
    assert await state.create("f:k", {"n": 0}) is False


async def test_a_create_whose_answer_was_lost_reads_back_as_ours_when_its_nonce_is() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(1), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) is True


async def test_a_lost_insert_retry_under_mutate_creates_the_key_once() -> None:
    class _Retried(_Ch):
        def __init__(self) -> None:
            super().__init__()
            self.attempted = False

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            self.sent.append((sql, dict(params or {})))
            self.attempted = True
            raise RuntimeError("Transaction failed (Node exists): Op #0")

        async def query_one(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            if not self.attempted:
                return None
            _, sent = self.sent[-1]
            return {**_row(1), "by": sent["by"], "gen": sent["gen"]}

    ch = _Retried()
    state = cs.KeeperControlState(ch)
    decided = 0

    async def create(cur: cs.Versioned | None) -> cs.Change[str]:
        nonlocal decided
        decided += 1
        assert cur is None
        return cs.write({"n": 0}, "created")

    assert await cs.mutate(state, "f:k", create) == cs.Done("created", 1)
    assert decided == 1 and len(ch.sent) == 1, "one decision and one insert: the retry owns the key"


async def test_a_write_lands_only_when_the_key_reads_back_at_the_next_revision_with_its_nonce() -> (
    None
):
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row, ch.echo_by = _row(4), True
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is True, "rev 3 -> 4 by this write"
    assert ch.sent[-1][1]["gen"] == "g1"
    ch.echo_by = False  # another writer's nonce at the same revision: this write lost
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    ch.row = _row(9)  # the key moved well past: ours may have landed and been replaced; not landed
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    assert "keeper_map_strict_mode = 1" in ch.sent[0][0] and "rev = {rev:UInt64}" in ch.sent[0][0]
    assert "gen = {gen:String}" in ch.sent[0][0]


async def test_a_stale_write_against_a_recreated_key_is_refused() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = _row(1, gen="new-incarnation")
    assert await state.cas("f:k", 1, "old-incarnation", {"n": 1}) is False
    assert ch.sent[-1][1]["gen"] == "old-incarnation"


async def test_a_lost_race_is_an_answer_and_a_lost_answer_is_read_back() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row = RuntimeError("KEEPER_EXCEPTION: Bad version"), _row(5)
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(4), True
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is True
    ch.echo_by = False
    with pytest.raises(RuntimeError):
        await state.cas("f:k", 3, "g1", {"n": 1})


async def test_a_delete_is_done_when_the_key_is_gone_whoever_deleted_it() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = None
    assert await state.delete_if("f:k", 2, "g1") is True
    ch.row = _row(3)
    assert await state.delete_if("f:k", 2, "g1") is False
    ch.raises = RuntimeError("Bad version")
    assert await state.delete_if("f:k", 2, "g1") is False


async def test_a_stale_delete_against_a_recreated_key_is_refused() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = _row(1, gen="new-incarnation")
    assert await state.delete_if("f:k", 1, "old-incarnation") is False
    assert ch.sent[-1][1]["gen"] == "old-incarnation"


async def test_the_dead_keys_of_a_feature_are_swept_at_the_revision_and_incarnation_read(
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
    assert params["gen"] == "g1"


async def test_a_sweep_is_bounded_in_documents_and_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(5)]
    deleted: list[tuple[str, str]] = []

    class _State:
        async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[cs.Versioned]:
            return docs if limit is None else docs[:limit]

        async def delete_if(self, key: str, rev: int, gen: str) -> bool:
            deleted.append((key, gen))
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return True

    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 2
    assert len(deleted) == 2

    deleted.clear()
    now = [0.0]
    monkeypatch.setattr(cs.time, "monotonic", lambda: now[0])

    async def slow(doc: cs.Versioned) -> bool:
        now[0] += 2.0
        return True

    cs.register_dead("f:", slow)
    assert await cs.sweep_dead(max_docs=100, budget_s=1.0) == 1
    assert len(deleted) == 1


def _prefix_of(row: dict[str, Any]) -> Any:
    async def read_prefix(_prefix: str, *, limit: int | None = None) -> list[cs.Versioned]:
        return [cs.Versioned("f:k", int(row["rev"]), str(row["gen"]), "x", json.loads(row["body"]))]

    return read_prefix


class _Keys:
    """A key with the revision and incarnation check of Keeper, for the loop."""

    def __init__(self, lose: int = 0) -> None:
        self.value: tuple[int, str, dict[str, Any]] | None = None
        self.lose, self.sends = lose, 0

    async def read(self, key: str) -> cs.Versioned | None:
        if self.value is None:
            return None
        return cs.Versioned(key, self.value[0], self.value[1], "w", self.value[2])

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        self.sends += 1
        if self.value is not None:
            return False
        self.value = (1, "g0", body)
        return True

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        self.sends += 1
        if self.lose:
            self.lose -= 1
            assert self.value is not None
            r, g, b = self.value
            self.value = (r + 1, g, {**b, "other": True})  # a writer wins
            return False
        assert self.value is not None and self.value[0] == rev and self.value[1] == gen
        self.value = (rev + 1, gen, body)
        return True


async def test_a_change_creates_a_key_that_is_not_there_then_changes_it_by_revision() -> None:
    keys = _Keys()

    async def add(cur: cs.Versioned | None) -> cs.Change[int]:
        n = 0 if cur is None else cur.body["n"]
        return cs.write({"n": n + 1}, n)

    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(0, 1)
    assert (await cs.mutate(keys, "f:k", add)) == cs.Done(1, 2)
    assert keys.value == (2, "g0", {"n": 2})


async def test_a_write_that_lost_decides_again_from_what_the_winner_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=2)
    keys.value = (1, "g0", {"n": 0})
    seen: list[dict[str, Any]] = []
    sent: list[int] = []

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        assert cur is not None
        seen.append(dict(cur.body))
        return cs.write({**cur.body, "n": cur.body["n"] + 1}, None)

    done = await cs.mutate(keys, "f:k", add, before_write=lambda: sent.append(1))
    assert len(seen) == 3 and "other" not in seen[0] and seen[2]["other"] is True
    assert sent == [1, 1, 1], "told before every write that may land"
    assert done.rev == keys.value[0] and keys.value[2]["n"] == 1


async def test_a_third_writer_superseding_a_landed_write_re_decides_to_one_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The compare-and-set can land and a third writer replace it before the read-back; the
    decision runs again on a state that already holds its effect and writes nothing."""
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)

    class _Superseded:
        def __init__(self) -> None:
            self.rev, self.gen, self.body = 1, "g0", {"n": 0}
            self.cas_sends = 0

        async def read(self, key: str) -> cs.Versioned | None:
            return cs.Versioned(key, self.rev, self.gen, "w", dict(self.body))

        async def create(self, key: str, body: dict[str, Any]) -> bool:
            raise AssertionError("the key exists")

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            self.cas_sends += 1
            assert (rev, gen) == (self.rev, self.gen)
            self.rev += 1
            self.body = body  # this write landed
            self.rev += 1
            self.body = {**body, "third": True}  # a third writer replaced it before read-back
            return False

    keys = _Superseded()
    applies = 0

    async def apply_once(cur: cs.Versioned | None) -> cs.Change[str]:
        nonlocal applies
        assert cur is not None
        if cur.body.get("applied") is True:
            return cs.keep("applied")
        applies += 1
        return cs.write({**cur.body, "applied": True}, "applied")

    done = await cs.mutate(keys, "f:k", apply_once)
    assert done == cs.Done("applied", 3)
    assert applies == 1 and keys.cas_sends == 1
    assert keys.body == {"n": 0, "applied": True, "third": True}


async def test_a_decision_that_writes_nothing_sends_nothing_and_reports_the_revision() -> None:
    keys = _Keys()
    keys.value = (7, "g0", {"n": 3})

    async def already(cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.keep("done already")

    assert await cs.mutate(keys, "f:k", already) == cs.Done("done already", 7)
    assert keys.sends == 0


async def test_a_key_that_keeps_moving_is_overloaded_not_looped_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    keys = _Keys(lose=10**6)
    keys.value = (1, "g0", {"n": 0})

    async def add(cur: cs.Versioned | None) -> cs.Change[None]:
        return cs.write({"n": 1}, None)

    with pytest.raises(OverloadedError):
        await cs.mutate(keys, "f:k", add)
    assert keys.sends == cs.ATTEMPTS
