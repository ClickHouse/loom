"""`server.core.control_state`: a key changes by compare-and-set on its revision and
incarnation, and a lost one decides again idempotently.

The statements run against a scripted client (what ClickHouse answers to each), the loop
against an in-memory key with the revision and incarnation check a Keeper key has. The same
promises hold on a real Keeper in `tests/integration/test_control_state_live_ch.py`.
"""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from typing import Any, Literal

import pytest

from server.core import control_state as cs
from server.core.errors import OverloadedError


class _Ch:
    """A client that answers each statement as the test scripts, and remembers them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.raises: Exception | None = None
        self.row: dict[str, Any] | None = None
        self.rows: list[dict[str, Any]] | None = None
        self.prefix_calls: list[tuple[str, dict[str, Any]]] = []
        self.echo_by = False  # the key reads back with the nonce and generation sent last

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sent.append((sql, dict(params or {})))
        if self.raises is not None:
            raise self.raises

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.row is not None and self.echo_by:
            if not self.sent:
                return None  # the read before the insert: the row is what the insert makes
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
        self.prefix_calls.append((sql, dict(params or {})))
        if self.rows is not None:
            return list(self.rows)
        return [self.row] if self.row else []


def _row(rev: int, by: str = "x", gen: str = "g1", **body: Any) -> dict[str, Any]:
    return {"key": "f:k", "rev": rev, "by": by, "gen": gen, "body": json.dumps(body)}


async def test_a_create_that_finds_the_key_is_false_and_any_other_error_is_raised() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": 0}) == 1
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
    assert await state.create("f:k", {"n": 0}) == 1
    ch.echo_by = False
    assert await state.create("f:k", {"n": 0}) is False


async def test_a_create_whose_answer_was_lost_reads_back_as_ours_when_its_nonce_is() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(1), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) == 1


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
    assert sql.startswith("ALTER TABLE loom.control_state UPDATE") and params["rev"] == 2
    assert params["gen"] == "g1"
    assert params["body"] == cs.TOMBSTONE_JSON
    assert "DELETE" not in sql


async def test_a_sweep_is_bounded_in_documents_and_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(5)]
    deleted: list[tuple[str, str]] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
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
    assert await cs.sweep_dead(max_docs=100, budget_s=1.0) == 0
    assert len(deleted) == 0
    # the budget was spent on f:k0's predicate after is_dead confirmed it dead: the cursor
    # stays before it, so the next pass examines the known-dead key again and deletes it.
    assert cs._sweep_cursor == (0, None)


def _prefix_of(row: dict[str, Any]) -> Any:
    async def read_prefix(
        _prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[cs.Versioned]:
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

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        self.sends += 1
        if self.value is not None:
            return False
        self.value = (1, "g0", body)
        return 1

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

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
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


async def test_a_create_reads_back_its_gen_after_a_later_cas_advanced_the_rev() -> None:
    ch = _Ch()
    ch.raises, ch.row, ch.echo_by = RuntimeError("timeout"), _row(6, by="later-writer"), True
    assert await cs.KeeperControlState(ch).create("f:k", {"n": 0}) == 1


async def test_read_and_read_prefix_skip_tombstones() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    tomb = {**_row(4, gen="g1"), "body": cs.TOMBSTONE_JSON}
    ch.row = tomb
    assert await state.read("f:k") is None
    live = _row(2, gen="g2", n=2)
    live["key"] = "f:b"
    ch.rows = [tomb, live]
    assert [v.key for v in await state.read_prefix("f:")] == ["f:b"]
    sql, params = ch.prefix_calls[-1]
    assert "ORDER BY key" in sql and "body != {tombstone:String}" in sql
    assert params["tombstone"] == cs.TOMBSTONE_JSON
    ch.prefix_calls.clear()
    assert [v.key for v in await state.read_prefix("f:", limit=1, after_key="f:a")] == ["f:b"]
    sql, params = ch.prefix_calls[-1]
    assert "AND key > {after:String}" in sql and params["after"] == "f:a"
    assert params["limit"] == 1


async def test_a_delete_posts_a_tombstone_at_the_next_revision_with_the_same_gen() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = None
    assert await state.delete_if("f:k", 2, "g1") is True
    sql, params = ch.sent[-1]
    assert sql == cs.TOMBSTONE_UPDATE
    assert "DELETE" not in sql
    assert (params["rev"], params["gen"]) == (2, "g1")
    assert params["body"] == cs.TOMBSTONE_JSON
    assert "by" not in params and "by =" not in sql, "a delete keeps the replaced value's nonce"
    assert "body != {tombstone:String}" in sql


async def test_cas_and_delete_never_match_a_tombstone() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.row = {**_row(3, gen="g1"), "body": cs.TOMBSTONE_JSON}
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False
    sql, params = ch.sent[-1]
    assert "body != {tombstone:String}" in sql
    assert params["gen"] == "g1"
    assert await state.delete_if("f:k", 3, "g1") is True, "tombstone is gone"
    sql, params = ch.sent[-1]
    assert "body != {tombstone:String}" in sql


async def test_a_create_revives_a_tombstone_with_a_new_gen_and_the_next_revision() -> None:
    class _Revive:
        def __init__(self) -> None:
            self.sent: list[tuple[str, dict[str, Any]]] = []
            self.row = {
                "key": "f:k",
                "rev": 4,
                "gen": "old-gen",
                "by": "x",
                "body": cs.TOMBSTONE_JSON,
            }

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            params = dict(params or {})
            self.sent.append((sql, params))
            if sql == cs.INSERT:
                raise RuntimeError("Node exists")
            assert sql == cs.REVIVE
            assert (params["rev"], params["old_gen"]) == (4, "old-gen")
            self.row = {
                "key": "f:k",
                "rev": 5,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }

        async def query_one(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            return self.row

    ch = _Revive()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": 1}) == 5
    assert ch.sent[-1][0] == cs.REVIVE
    revived = await state.read("f:k")
    assert revived is not None and (revived.rev, revived.body) == (5, {"n": 1})
    assert revived.gen != "old-gen"


async def test_a_create_that_revives_and_is_tombstoned_again_reports_the_written_rev() -> None:
    class _Retombed:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.row = {
                "key": "f:k",
                "rev": 4,
                "gen": "old-gen",
                "by": "x",
                "body": cs.TOMBSTONE_JSON,
            }

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            params = dict(params or {})
            self.sent.append(sql)
            if sql == cs.INSERT:
                raise RuntimeError("Node exists")
            assert sql == cs.REVIVE
            # our revive landed at rev 5, then a third writer tombstoned it at rev 6
            self.row = {
                "key": "f:k",
                "rev": 6,
                "gen": params["gen"],
                "by": "third",
                "body": cs.TOMBSTONE_JSON,
            }

        async def query_one(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            return self.row

    ch = _Retombed()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": 1}) == 5
    assert await state.read("f:k") is None


async def test_mutate_treats_an_equal_body_as_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = _Keys()
    keys.value = (7, "g0", {"n": 3})

    async def same(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": 3}, "same")

    assert await cs.mutate(keys, "f:k", same) == cs.Done("same", 7)
    assert keys.sends == 0


async def test_mutate_stores_a_nested_edit_and_its_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision that shallow-copies the body and edits a nested object writes a new body
    at the next revision; the baseline it is compared against is the body as read."""

    class _Fresh:
        def __init__(self) -> None:
            self.rev, self.gen, self.body = 1, "g0", {"nested": {"ready": False}}

        async def read(self, key: str) -> cs.Versioned | None:
            return cs.Versioned(key, self.rev, self.gen, "w", json.loads(json.dumps(self.body)))

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            raise AssertionError("the key exists")

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            assert (rev, gen) == (self.rev, self.gen)
            self.rev += 1
            self.body = json.loads(json.dumps(body))
            return True

    keys = _Fresh()

    async def mark_ready(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        body = dict(cur.body)
        body["nested"]["ready"] = True
        return cs.write(body, "ok")

    done = await cs.mutate(keys, "f:k", mark_ready)
    assert done == cs.Done("ok", 2)
    assert (keys.rev, keys.body) == (2, {"nested": {"ready": True}})


@pytest.mark.parametrize("stall", ["predicate", "delete"])
async def test_a_stalled_key_cannot_starve_the_next_key(
    monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    """A predicate or delete await is bounded by the remaining page time: a key that never
    returns ends the pass at its own key and the next pass moves on to the next one."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    docs = [cs.Versioned(f"f:{name}", 1, f"g{name}", "x", {"dead": True}) for name in ("a", "b")]
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            if stall == "delete" and key == "f:a":
                await asyncio.sleep(60)
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if stall == "predicate" and doc.key == "f:a":
            await asyncio.sleep(60)
        return True

    cs.register_dead("f:", is_dead)
    started = time.monotonic()
    first = await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=0.05), timeout=2.0)
    assert first == 0 and time.monotonic() - started < 1.0
    assert deleted == []
    second = await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=1.0), timeout=2.0)
    assert second == 1 and deleted == ["f:b"]


async def test_the_sweep_cursor_continues_past_a_live_page_and_across_prefixes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = {
        "f:a": cs.Versioned("f:a", 1, "ga", "x", {"dead": False}),
        "f:b": cs.Versioned("f:b", 1, "gb", "x", {"dead": False}),
        "f:c": cs.Versioned("f:c", 1, "gc", "x", {"dead": False}),
        "f:d": cs.Versioned("f:d", 1, "gd", "x", {"dead": True}),
        "f:e": cs.Versioned("f:e", 1, "ge", "x", {"dead": True}),
        "g:a": cs.Versioned("g:a", 1, "gg", "x", {"dead": True}),
    }
    deleted: list[str] = []
    calls: list[tuple[str, int | None, str | None]] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append((prefix, limit, after_key))
            keys = sorted(
                k
                for k, doc in docs.items()
                if k.startswith(prefix)
                and k not in deleted
                and (after_key is None or k > after_key)
            )
            if limit is not None:
                keys = keys[:limit]
            return [docs[k] for k in keys]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return bool(doc.body["dead"])

    cs.register_dead("f:", is_dead)
    cs.register_dead("g:", is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 0
    assert calls[0] == ("f:", 2, None)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 1
    assert calls[-1] == ("f:", 2, "f:b")
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 2
    assert set(deleted) == {"f:d", "f:e", "g:a"}
    assert ("g:", 1, None) in calls
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 0


async def test_a_delete_whose_answer_was_lost_reads_back_as_gone() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    ch.raises, ch.row = RuntimeError("timeout"), None
    assert await state.delete_if("f:k", 2, "g1") is True
    ch.raises, ch.row = RuntimeError("timeout"), _row(2)
    with pytest.raises(RuntimeError):
        await state.delete_if("f:k", 2, "g1")


def test_is_tombstone_matches_only_the_exact_boolean_flag() -> None:
    assert cs.is_tombstone(cs.TOMBSTONE_BODY)
    assert cs.is_tombstone({"__tombstone__": True})
    for body in (
        {"__tombstone__": 1},
        {"__tombstone__": 1.0},
        {"__tombstone__": False},
        {"__tombstone__": "true"},
        {"__tombstone__": True, "n": 1},
        {},
        None,
    ):
        assert not cs.is_tombstone(body), body


async def test_create_and_cas_reject_the_reserved_tombstone_body() -> None:
    from server.core.pg_control_state import PgControlState

    ch = _Ch()
    state = cs.KeeperControlState(ch)
    with pytest.raises(ValueError):
        await state.create("f:k", cs.TOMBSTONE_BODY)
    with pytest.raises(ValueError):
        await state.cas("f:k", 1, "g1", dict(cs.TOMBSTONE_BODY))
    assert ch.sent == []
    pg_state = PgControlState()
    with pytest.raises(ValueError):
        await pg_state.create("f:k", cs.TOMBSTONE_BODY)
    with pytest.raises(ValueError):
        await pg_state.cas("f:k", 1, "g1", dict(cs.TOMBSTONE_BODY))


async def test_a_crafted_non_boolean_tombstone_flag_is_an_ordinary_body() -> None:
    ch = _Ch()
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"__tombstone__": 1}) == 1
    ch.row = _row(1, **{"__tombstone__": 1})
    got = await state.read("f:k")
    assert got is not None and got.body == {"__tombstone__": 1}


async def test_mutate_refuses_to_write_the_reserved_tombstone_body() -> None:
    keys = _Keys()
    keys.value = (3, "g0", {"n": 0})

    async def tombstone(cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write(dict(cs.TOMBSTONE_BODY), "x")

    with pytest.raises(ValueError):
        await cs.mutate(keys, "f:k", tombstone)
    assert keys.sends == 0


def _jsonb_read(value: Any) -> Any:
    """A body as Postgres jsonb renders it: a number with no fraction reads back as an
    integer (`1e20` -> 100000000000000000000), a fraction keeps its scale (`1.0` stays a
    float), a floating zero has no sign (`-0.0` -> `0.0`), and a boolean stays a boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value == 0:
            return 0.0
        text = format(Decimal(str(value)), "f")
        return float(text) if "." in text else int(text)
    if isinstance(value, dict):
        return {k: _jsonb_read(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonb_read(v) for v in value]
    return value


class _JsonbKeys(_Keys):
    """`_Keys` whose bodies read back as Postgres jsonb stores them."""

    async def read(self, key: str) -> cs.Versioned | None:
        got = await super().read(key)
        if got is None:
            return None
        return cs.Versioned(got.key, got.rev, got.gen, got.by, _jsonb_read(got.body))

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        return await super().create(key, _jsonb_read(body))

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        return await super().cas(key, rev, gen, _jsonb_read(body))


@pytest.mark.parametrize("shape", ["keeper", "jsonb"])
async def test_mutate_treats_a_number_round_trip_as_the_same_body_on_both_stores(
    shape: str,
) -> None:
    """Review 4970216705: Postgres jsonb reads `1e20` back as the integer
    100000000000000000000, so the same decision must be a no-op on both stores while a
    switch between a number and a boolean is a real write."""
    keys: _Keys = _Keys() if shape == "keeper" else _JsonbKeys()
    stored = {"n": 1e20}
    keys.value = (1, "g0", _jsonb_read(stored) if shape == "jsonb" else stored)

    async def same_number(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": 1e20}, "same")

    assert await cs.mutate(keys, "f:k", same_number) == cs.Done("same", 1)
    assert keys.sends == 0, "the same decision wrote again after the numeric round trip"

    async def number_to_bool(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": True}, "bool")

    assert await cs.mutate(keys, "f:k", number_to_bool) == cs.Done("bool", 2)
    assert keys.sends == 1, "a boolean is not the number 1"

    async def same_bool(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": True}, "still")

    assert await cs.mutate(keys, "f:k", same_bool) == cs.Done("still", 2)
    assert keys.sends == 1


_TRICKY_NUMBERS: list[tuple[str, dict[str, Any]]] = [
    ("negative_zero", {"n": -0.0}),
    ("exponent_integral", {"n": 1e20}),
    ("unit_float", {"n": 1.0}),
    ("large_integer", {"n": 2**53 + 1}),
    ("small_fraction", {"n": 1e-7}),
    ("extreme_integral", {"n": 1e308}),
    ("subnormal", {"n": 5e-324}),
    ("large_float", {"n": float(2**53 + 2)}),
    ("negative_zero_integer", {"n": -0}),
    ("booleans_in_list", {"xs": [True, 1, False, 0, 1.0, 0.0]}),
    (
        "nested",
        {
            "m": {"xs": [-0.0, 1e20, 1.0, 2**53 + 1, 1e-7]},
            "k": [{"n": -0.0}, {"n": 1e20}],
        },
    ),
]


@pytest.mark.parametrize("shape", ["keeper", "jsonb"])
@pytest.mark.parametrize(
    ("name", "body"), _TRICKY_NUMBERS, ids=[name for name, _ in _TRICKY_NUMBERS]
)
async def test_mutate_round_trips_tricky_numbers_as_a_no_op(
    shape: str, name: str, body: dict[str, Any]
) -> None:
    """A number the two backends read back in another spelling (`-0.0` as `0.0`, `1e20`
    as an integer) is the same body, nested in lists and maps too."""
    keys: _Keys = _Keys() if shape == "keeper" else _JsonbKeys()
    keys.value = (1, "g0", _jsonb_read(body) if shape == "jsonb" else body)

    async def same(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write(body, "same")

    assert await cs.mutate(keys, "f:k", same) == cs.Done("same", 1)
    assert keys.sends == 0, f"{shape}: {name} asked for another write after the round trip"


async def test_mutate_writes_numbers_in_the_canonical_form_both_backends_round_trip() -> None:
    keys = _Keys()

    async def body(_cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write({"z": [1e20, -0.0, 1.0, 2**53 + 1, 1e-7]}, "ok")

    assert await cs.mutate(keys, "f:k", body) == cs.Done("ok", 1)
    assert keys.value is not None
    written = keys.value[2]["z"]
    assert written == [100000000000000000000, 0.0, 1.0, 2**53 + 1, 1e-7]
    assert [type(v) for v in written] == [int, float, float, int, float]
    assert not (written[1] < 0 or str(written[1]).startswith("-"))


async def test_keeper_writes_a_number_body_in_the_canonical_form() -> None:
    ch = _Ch()
    assert await cs.KeeperControlState(ch).create("f:k", {"n": -0.0, "m": [1e20]}) == 1
    params = ch.sent[-1][1]
    assert json.loads(params["body"]) == {"m": [100000000000000000000], "n": 0.0}
    assert type(json.loads(params["body"])["m"][0]) is int
    assert type(json.loads(params["body"])["n"]) is float


async def test_mutate_detects_a_json_type_change_as_a_real_write() -> None:
    for old, new in ((1, True), (True, 1.0), (1.0, 1)):
        keys = _Keys()
        keys.value = (7, "g0", {"n": old})

        async def retype(cur: cs.Versioned | None, new: Any = new) -> cs.Change[str]:
            assert cur is not None
            return cs.write({"n": new}, "changed")

        assert await cs.mutate(keys, "f:k", retype) == cs.Done("changed", 8)
        assert keys.sends == 1, f"{old!r} -> {new!r}"


@pytest.mark.parametrize(
    ("name", "body", "path"),
    [
        ("int_key", {1: "a"}, "$[1]"),
        ("bool_key", {True: "a"}, "$[True]"),
        ("none_key", {None: "a"}, "$[None]"),
        ("float_key", {1.5: "a"}, "$[1.5]"),
        ("nested", {"m": {"xs": [{"k": {0: "a"}}]}}, "$.m.xs[0].k[0]"),
        ("mixed_keys", {1: "a", "b": 2}, "$[1]"),
    ],
)
async def test_a_non_string_object_key_is_refused_on_every_write_entry(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], path: str
) -> None:
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    ch = _Ch()
    keeper = cs.KeeperControlState(ch)
    with pytest.raises(ValueError) as err:
        await keeper.create("f:k", body)
    assert path in str(err.value) and "must be a string" in str(err.value)
    with pytest.raises(ValueError):
        await keeper.cas("f:k", 1, "g1", body)
    assert ch.sent == []

    sent: list[Any] = []

    async def fetchrow(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        sent.append(args)
        return {"rev": 2}

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    pg_store = PgControlState()
    with pytest.raises(ValueError) as pg_err:
        await pg_store.create("f:k", body)
    assert path in str(pg_err.value)
    with pytest.raises(ValueError):
        await pg_store.cas("f:k", 1, "g1", body)
    assert sent == []

    keys = _Keys()

    async def decide(_cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write(body, "bad")

    with pytest.raises(ValueError) as mutate_err:
        await cs.mutate(keys, "f:k", decide)
    assert path in str(mutate_err.value)
    assert keys.sends == 0


def test_the_body_validator_accepts_string_keyed_json_and_names_nested_paths() -> None:
    cs._validate_body({"a": {"b-c": [1, 2.5, "x", None, True, {"d": []}]}})
    with pytest.raises(ValueError) as err:
        cs._validate_body({"a": {"b-c": [{2: "x"}]}})
    assert "$.a['b-c'][0][2]" in str(err.value)


async def test_a_dict_or_list_subclass_body_is_validated_and_canonicalized() -> None:
    class _Map(dict):
        pass

    class _Seq(list):
        pass

    ch = _Ch()
    state = cs.KeeperControlState(ch)
    body = _Map({"n": _Map({"x": 1e20}), "xs": _Seq([-0.0, 1.0])})
    assert await state.create("f:k", body) == 1
    written = json.loads(ch.sent[-1][1]["body"])
    assert written == {"n": {"x": 100000000000000000000}, "xs": [0.0, 1.0]}
    assert [type(v) for v in written["xs"]] == [float, float]
    with pytest.raises(ValueError, match="must be a string"):
        await state.create("f:k2", _Map({"bad": _Map({1: "a"})}))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 1e309])
async def test_a_non_finite_number_is_refused_with_the_validators_own_message(
    monkeypatch: pytest.MonkeyPatch, value: float
) -> None:
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    keys = _Keys()

    async def decide(_cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write({"m": [{"n": value}]}, "bad")

    with pytest.raises(ValueError) as err:
        await cs.mutate(keys, "f:k", decide)
    assert "control-state body number at $.m[0].n is not finite" in str(err.value)
    assert "invalid literal" not in str(err.value)
    assert keys.sends == 0

    ch = _Ch()
    with pytest.raises(ValueError) as keeper_err:
        await cs.KeeperControlState(ch).create("f:k", {"n": value})
    assert "control-state body number at $.n is not finite" in str(keeper_err.value)
    assert ch.sent == []

    sent: list[Any] = []

    async def fetchrow(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        sent.append(args)
        return {"rev": 1}

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    with pytest.raises(ValueError) as pg_err:
        await PgControlState().create("f:k", {"n": value})
    assert "control-state body number at $.n is not finite" in str(pg_err.value)
    assert sent == []


async def test_mutate_reports_the_revive_revision_when_the_revived_key_vanishes() -> None:
    """A tombstone appears between the outer read and `create`: the create revives it at
    rev 3, then a third writer tombstones the key again before the read-back. `Done.rev` is
    the revision the write made (3), not one observed outside the write."""

    class _Vanishing:
        def __init__(self) -> None:
            self.sent = 0

        async def read(self, key: str) -> cs.Versioned | None:
            return None

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            self.sent += 1
            return 3

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            raise AssertionError("no cas")

    keys = _Vanishing()

    async def revive(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": 1}, "revived")

    assert await cs.mutate(keys, "f:k", revive) == cs.Done("revived", 3)
    assert keys.sent == 1


async def test_a_deferred_predicate_keeps_the_key_and_the_next_sweep_judges_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned(f"f:{k}", 1, f"g{k}", "x", {"dead": True}) for k in "abc"]
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [
                d for d in docs if d.key not in deleted and (after_key is None or d.key > after_key)
            ]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    defer = {"b": True}

    async def is_dead(doc: cs.Versioned) -> bool:
        if doc.key == "f:b" and defer["b"]:
            raise cs.SweepDeferred("budget spent")
        return True

    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(max_docs=10, budget_s=30) == 1
    assert deleted == ["f:a"]
    assert cs._sweep_cursor == (0, "f:a"), "the cursor stays at the key before the deferred one"
    defer["b"] = False
    assert await cs.sweep_dead(max_docs=10, budget_s=30) == 2
    assert deleted == ["f:a", "f:b", "f:c"]


async def test_a_budget_smaller_than_the_key_count_defers_without_starving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    keys = [f"f:k{i}" for i in range(7)]
    docs = [cs.Versioned(k, 1, f"g{i}", "x", {"dead": i >= 4}) for i, k in enumerate(keys)]
    deleted: list[str] = []
    judged = {"n": 0}

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [
                d for d in docs if d.key not in deleted and (after_key is None or d.key > after_key)
            ]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if judged["n"] >= 2:
            raise cs.SweepDeferred("budget spent")
        judged["n"] += 1
        return bool(doc.body["dead"])

    cs.register_dead("f:", is_dead)
    for _ in range(4):
        judged["n"] = 0
        await cs.sweep_dead(max_docs=100, budget_s=30)
    assert deleted == keys[4:], "every dead key behind the budget was judged on a later sweep"
    assert cs._sweep_cursor == (0, None)


async def test_a_forever_deferring_key_yields_to_later_keys_and_prefixes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    p_keys = [f"p:k{i}" for i in range(6)]
    q_key = "q:k0"
    docs = [cs.Versioned(k, 1, f"g{i}", "x", {"dead": True}) for i, k in enumerate(p_keys)]
    docs.append(cs.Versioned(q_key, 1, "gq", "x", {"dead": True}))
    deleted: list[str] = []
    judged: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [
                d
                for d in docs
                if d.key.startswith(prefix)
                and d.key not in deleted
                and (after_key is None or d.key > after_key)
            ]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def p_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == p_keys[0]:
            raise cs.SweepDeferred("budget spent")
        return True

    async def q_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        return True

    cs.register_dead("p:", p_dead)
    cs.register_dead("q:", q_dead)
    with caplog.at_level("WARNING"):
        assert await cs.sweep_dead(max_docs=100, budget_s=30) == 1
        assert deleted == [q_key], "the later prefix was starved by the deferring one"
        assert judged == [p_keys[0], q_key]
        assert cs._sweep_defer == {0: (p_keys[0], 1)}
        assert await cs.sweep_dead(max_docs=100, budget_s=30) == 0
        assert judged.count(p_keys[0]) == 2
        assert cs._sweep_defer == {0: (p_keys[0], 2)}
        assert await cs.sweep_dead(max_docs=100, budget_s=30) == 5
        assert deleted == [q_key, *p_keys[1:]], "later keys were starved forever"
        assert p_keys[0] not in deleted, "the deferring key was deleted"
        assert judged.count(p_keys[0]) == 3
        assert await cs.sweep_dead(max_docs=100, budget_s=30) == 0
        assert judged.count(p_keys[0]) == 4, "the stepped-past key was not retried on wrap"
        assert p_keys[0] not in deleted
    warnings = [r.getMessage() for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 1, "the step-past was not logged exactly once"
    assert p_keys[0] in warnings[0] and "p:" in warnings[0]


async def test_a_deferral_on_a_different_key_resets_the_consecutive_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 2)
    keys = ["p:k0", "p:k1"]
    docs = [cs.Versioned(k, 1, f"g{i}", "x", {"dead": True}) for i, k in enumerate(keys)]
    judged: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [d for d in docs if d.key.startswith(prefix)]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            raise AssertionError("a deferring predicate never deletes")

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def always_defers(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        raise cs.SweepDeferred("budget spent")

    cs.register_dead("p:", always_defers)
    with caplog.at_level("WARNING"):
        await cs.sweep_dead(max_docs=10, budget_s=30)
        assert cs._sweep_defer == {0: ("p:k0", 1)}
        await cs.sweep_dead(max_docs=10, budget_s=30)
    assert judged == ["p:k0", "p:k0", "p:k1"]
    assert cs._sweep_defer == {0: ("p:k1", 1)}, (
        "a deferral on another key of the prefix did not reset the count"
    )
    warnings = [r for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 1 and "p:k0" in warnings[0].getMessage()


async def test_two_prefixes_each_with_a_stuck_key_still_progress(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    p_keys = [f"p:k{i}" for i in range(4)]
    q_keys = [f"q:k{i}" for i in range(4)]
    docs = [
        cs.Versioned(k, 1, f"g{i}", "x", {"dead": True}) for i, k in enumerate([*p_keys, *q_keys])
    ]
    deleted: list[str] = []
    stuck = {p_keys[0], q_keys[0]}

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [
                d
                for d in docs
                if d.key.startswith(prefix)
                and d.key not in deleted
                and (after_key is None or d.key > after_key)
            ]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if doc.key in stuck:
            raise cs.SweepDeferred("budget spent")
        return True

    cs.register_dead("p:", is_dead)
    cs.register_dead("q:", is_dead)
    with caplog.at_level("WARNING"):
        for _ in range(12):
            await cs.sweep_dead(max_docs=100, budget_s=30)
    assert sorted(deleted) == sorted([*p_keys[1:], *q_keys[1:]])
    assert p_keys[0] not in deleted and q_keys[0] not in deleted
    warnings = [r for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 2


async def test_a_live_verdict_clears_the_deferral_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    keys = ["f:k0", "f:k1", "f:k2"]
    docs = [cs.Versioned(k, 1, f"g{i}", "x", {"dead": False}) for i, k in enumerate(keys)]
    script = iter(["defer", "defer", "live", "defer"])
    mode = {"k0": "live"}

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [d for d in docs if d.key.startswith(prefix)]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            raise AssertionError("a live key is never deleted")

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if doc.key == keys[0]:
            if mode["k0"] == "defer":
                raise cs.SweepDeferred("budget spent")
            return False
        return False

    cs.register_dead("f:", is_dead)
    states = []
    for step in script:
        mode["k0"] = step
        cs._sweep_cursor = (0, None)
        cs._sweep_retry.clear()
        await cs.sweep_dead(max_docs=10, budget_s=30)
        states.append(dict(cs._sweep_defer))
    assert states == [{0: (keys[0], 1)}, {0: (keys[0], 2)}, {}, {0: (keys[0], 1)}], (
        f"a deferral after a live verdict counted as consecutive: {states}"
    )


async def test_a_key_stepping_past_at_max_deferrals_one_moves_on_in_one_sweep(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 1)
    keys = ["f:k0", "f:k1"]
    docs = [cs.Versioned(k, 1, f"g{i}", "x", {"dead": True}) for i, k in enumerate(keys)]
    deleted: list[str] = []
    judged: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [d for d in docs if d.key not in deleted]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == keys[0]:
            raise cs.SweepDeferred("budget spent")
        return True

    cs.register_dead("f:", is_dead)
    with caplog.at_level("WARNING"):
        assert await cs.sweep_dead(max_docs=10, budget_s=30) == 1
    assert judged == keys, "the setting was not read: the later key waited a sweep"
    assert deleted == [keys[1]] and keys[0] not in deleted
    warnings = [r.getMessage() for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 1 and keys[0] in warnings[0]


async def test_a_raising_is_dead_does_not_pin_the_sweep_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = {
        "f:a": cs.Versioned("f:a", 1, "ga", "x", {"dead": False}),
        "f:b": cs.Versioned("f:b", 1, "gb", "x", {"bad": True}),
        "f:c": cs.Versioned("f:c", 1, "gc", "x", {"dead": True}),
        "g:a": cs.Versioned("g:a", 1, "gd", "x", {"dead": True}),
    }
    deleted: list[str] = []
    calls: list[tuple[str, int | None, str | None]] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append((prefix, limit, after_key))
            keys = sorted(
                k
                for k in docs
                if k.startswith(prefix)
                and k not in deleted
                and (after_key is None or k > after_key)
            )
            if limit is not None:
                keys = keys[:limit]
            return [docs[k] for k in keys]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if doc.key == "f:b":
            raise ValueError("malformed at")
        return bool(doc.body["dead"])

    cs.register_dead("f:", is_dead)
    cs.register_dead("g:", is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 0
    assert calls[-1] == ("f:", 2, None)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 2
    assert ("f:", 2, "f:b") in calls
    assert deleted == ["f:c", "g:a"]


async def test_a_raising_delete_if_does_not_pin_the_sweep_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(3)]
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            if key == "f:k1":
                raise ValueError("delete failed")
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return True

    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 1
    assert deleted == ["f:k0"]
    assert await cs.sweep_dead(max_docs=2, budget_s=30) == 1
    assert deleted == ["f:k0", "f:k2"]


async def test_a_slow_page_does_not_leave_the_sweep_at_the_same_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page fetch has its own budget: a fetch that takes a whole `budget_s` still
    leaves the document work its own budget, so the pass advances past the page instead of
    returning at the cursor it started from."""
    monkeypatch.setattr(cs, "_DEAD", {})
    now = [0.0]
    deleted: list[str] = []

    class _SlowPage:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            now[0] += 1.0  # the fetch consumes the whole document budget
            return [cs.Versioned("f:k0", 1, "g0", "x", {"dead": True})]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _SlowPage())
    monkeypatch.setattr(cs.time, "monotonic", lambda: now[0])

    async def is_dead(doc: cs.Versioned) -> bool:
        return True

    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(max_docs=1, budget_s=1.0) == 1
    assert deleted == ["f:k0"]
    assert cs._sweep_cursor == (0, "f:k0")


async def test_mutate_reports_the_written_revision_when_a_later_write_advanced_the_key() -> None:
    class _Developed:
        def __init__(self) -> None:
            self.reads = 0

        async def read(self, key: str) -> cs.Versioned | None:
            self.reads += 1
            if self.reads == 1:
                return None
            return cs.Versioned(key, 9, "g2", "later", {"n": 9})

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            return 3

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            raise AssertionError("no cas")

    keys = _Developed()

    async def revive(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": 1}, "revived")

    assert await cs.mutate(keys, "f:k", revive) == cs.Done("revived", 3)
    assert keys.reads == 1, "the confirmed create is answered without a second read"


async def test_mutate_keeps_a_confirmed_create_when_a_followup_read_would_fail() -> None:
    class _ReadFailsAfterCreate:
        def __init__(self) -> None:
            self.created = False

        async def read(self, key: str) -> cs.Versioned | None:
            if not self.created:
                return None
            raise RuntimeError("connection reset")

        async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
            self.created = True
            return 4

        async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
            raise AssertionError("no cas")

    keys = _ReadFailsAfterCreate()

    async def revive(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": 1}, "revived")

    assert await cs.mutate(keys, "f:k", revive) == cs.Done("revived", 4)


async def test_a_retried_insert_refused_after_sending_reads_back_its_own_write() -> None:
    """`RequestDeadlineError` can come from the retry after a first attempt was sent and its
    answer lost: `create` reads back and a key at this call's `gen` answers revision 1."""
    from server.core.errors import RequestDeadlineError

    sent: dict[str, Any] = {}
    reads = 0

    class _Retried:
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            assert sql == cs.INSERT
            sent.update(params or {})
            raise RequestDeadlineError("a ClickHouse insert was not started")

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            nonlocal reads
            reads += 1
            if not sent:
                return None  # no key before the insert
            return {
                "key": "f:k",
                "rev": 1,
                "gen": sent["gen"],
                "by": sent["by"],
                "body": sent["body"],
            }

    state = cs.KeeperControlState(_Retried())
    assert await state.create("f:k", {"n": 1}) == 1
    assert reads == 2, "a refused retry still reads back: the first attempt may have landed"


async def test_a_retried_insert_refused_against_a_live_foreign_key_answers_false() -> None:
    """The first read finds no key, so the insert is attempted; its refusal reads back another
    writer's live key and `create` answers False, not raises."""
    from server.core.errors import RequestDeadlineError

    reads = 0
    attempted: list[str] = []

    class _LiveForeign:
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            attempted.append(sql)
            raise RequestDeadlineError("a ClickHouse insert was not started")

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            nonlocal reads
            reads += 1
            if reads == 1:
                return None  # no key before the insert: the insert is sent
            return {
                "key": "f:k",
                "rev": 1,
                "gen": "another-writer",
                "by": "x",
                "body": '{"n": 2}',
            }

    state = cs.KeeperControlState(_LiveForeign())
    assert await state.create("f:k", {"n": 1}) is False
    assert attempted == [cs.INSERT], "the insert was attempted"
    assert reads == 2, "the read before the insert, then the refusal's read-back finds the key"


async def test_a_refused_insert_with_no_row_is_raised_after_read_back() -> None:
    from server.core.errors import RequestDeadlineError

    reads = 0

    class _Refused:
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            raise RequestDeadlineError("a ClickHouse insert was not started")

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            nonlocal reads
            reads += 1
            return None

    state = cs.KeeperControlState(_Refused())
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert reads == 2, "the read before the insert, then the refusal's read-back"


async def test_a_retried_insert_refused_on_a_tombstone_is_refused_before_the_alter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    class _Tombstone:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.reads = 0

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            self.sent.append(sql)
            # the deadline passes while the insert is in flight: its retry is refused
            monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
            raise RequestDeadlineError("a ClickHouse insert was not started")

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            self.reads += 1
            if not self.sent:
                return None  # no key before the insert
            return {
                "key": "f:k",
                "rev": 4,
                "gen": "old-gen",
                "by": "x",
                "body": cs.TOMBSTONE_JSON,
            }

    ch = _Tombstone()
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    # A refused retry is uncertain (the first attempt may have landed): the tombstone it
    # reads back is not revived, so no ALTER is sent and `mutate` decides again.
    assert await state.create("f:k", {"n": 1}) is False
    assert ch.reads == 2
    assert ch.sent == [cs.INSERT], (
        "read-back reaches _revive, whose deadline check refuses the ALTER"
    )


async def test_a_revive_after_the_write_deadline_passes_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    class _Tombstone:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            self.sent.append(sql)

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            # the deadline passes while the tombstone is being read
            monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
            return {
                "key": "f:k",
                "rev": 4,
                "gen": "old-gen",
                "by": "x",
                "body": cs.TOMBSTONE_JSON,
            }

    ch = _Tombstone()
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert ch.sent == [], "no REVIVE after the write deadline passed"


async def test_pg_delete_if_returns_true_on_its_returning_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    calls: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        calls.append(sql)
        if sql == pg_control_state.TOMBSTONE_UPDATE:
            return {"rev": 2}
        raise AssertionError("a RETURNING row needs no read-back")

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    assert await PgControlState().delete_if("f:k", 1, "g1") is True
    assert calls == [pg_control_state.TOMBSTONE_UPDATE]


async def test_pg_delete_if_reads_back_only_when_no_row_comes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    calls: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        calls.append(sql)
        if sql == pg_control_state.TOMBSTONE_UPDATE:
            return None
        return {
            "key": "f:k",
            "rev": 3,
            "gen": "g2",
            "by": "x",
            "body": {"n": 2},
        }

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    assert await PgControlState().delete_if("f:k", 1, "g1") is False
    assert calls == [pg_control_state.TOMBSTONE_UPDATE, f"{pg_control_state.READ} WHERE key = $1"]


async def test_pg_revive_past_the_write_deadline_is_refused_before_its_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.core import pg, write_deadline
    from server.core.errors import RequestDeadlineError
    from server.core.pg_control_state import PgControlState
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(write_deadline, "DEADLINE_S", 600.0)
    sent: list[str] = []

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            sent.append(sql)
            if sql.startswith("INSERT"):
                return []
            clock.advance(600.0)  # the deadline passes before the revive
            return [
                {
                    "key": "f:k",
                    "rev": 4,
                    "gen": "old-gen",
                    "by": "x",
                    "body": dict(cs.TOMBSTONE_BODY),
                }
            ]

    @asynccontextmanager
    async def connection() -> Any:
        yield _Conn()

    monkeypatch.setattr(pg, "connection", connection)
    write_deadline.start()
    with pytest.raises(RequestDeadlineError):
        await PgControlState().create("f:k", {"n": 1})
    assert sent[0].startswith("INSERT")
    assert sent[1].startswith("SELECT key, rev, by, gen, body")
    assert all(not sql.startswith("UPDATE") for sql in sent), "no revive UPDATE after the deadline"


async def test_pg_control_state_dispatches_no_write_a_pool_checkout_ran_past(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline is checked again at dispatch, after the pool checkout: a revive, a
    compare-and-set and a delete that started their call with the deadline live, and whose
    checkout overran it, send no UPDATE. The existing tests expire the clock before the
    checkout starts (the entry check refuses); this one expires it DURING the checkout of
    the UPDATE, which only a dispatch-time check sees. A normal checkout sends each
    statement once: the dispatch check is a clock read, never a round trip."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.core import pg, write_deadline
    from server.core.errors import RequestDeadlineError
    from server.core.pg_control_state import PgControlState
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(write_deadline, "DEADLINE_S", 600.0)
    sent: list[str] = []
    slow = {"at": 0, "ms": 50.0}
    checkouts = {"n": 0}

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            sent.append(sql)
            if sql.startswith("SELECT"):
                return [
                    {
                        "key": "f:k",
                        "rev": 4,
                        "gen": "old-gen",
                        "by": "x",
                        "body": dict(cs.TOMBSTONE_BODY),
                    }
                ]  # the read-back finds a tombstone: the revive is next
            return []  # the INSERT lands nowhere; an UPDATE answers no row

    @asynccontextmanager
    async def connection() -> Any:
        checkouts["n"] += 1
        if checkouts["n"] == slow["at"]:
            clock.advance(slow["ms"] / 1000)  # the checkout itself overruns the deadline
        yield _Conn()

    monkeypatch.setattr(pg, "connection", connection)
    state = PgControlState()

    def fresh_deadline() -> None:
        write_deadline._deadline.set(None)
        write_deadline.start()
        clock.advance(600.0 - 0.001)  # 1 ms left; the slow checkout spends 50 ms of it

    # The revive: the create's INSERT and the tombstone read check out in time, the
    # revive's own checkout overruns — the UPDATE must never dispatch.
    fresh_deadline()
    checkouts["n"] = 0
    slow["at"] = 3
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert [s.split()[0] for s in sent] == ["INSERT", "SELECT"], "the revive UPDATE was sent"

    # The compare-and-set and the delete are single UPDATEs: their one checkout overruns.
    for call in (
        lambda: state.cas("f:k", 1, "g1", {"n": 1}),
        lambda: state.delete_if("f:k", 1, "g1"),
    ):
        fresh_deadline()
        checkouts["n"] = 0
        slow["at"] = 1
        sent.clear()
        with pytest.raises(RequestDeadlineError):
            await call()
        assert sent == [], "the UPDATE was sent past a checkout that overran the deadline"

    # The normal path: no overrun, one round trip per statement (the check is a clock read).
    fresh_deadline()
    slow["at"] = 0
    sent.clear()
    assert await state.cas("f:k", 1, "g1", {"n": 1}) is False
    assert sum(s.startswith("UPDATE") for s in sent) == 1, "the dispatch check cost a round trip"


async def test_a_mutate_lease_fence_that_moves_during_checkout_refuses_at_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mutate`'s `before_write` fence also runs at dispatch, composed with the backend's
    deadline fence: a lease that moved during the write's pool checkout (after the entry
    check passed) still refuses the write — the fence is not only the caller's pre-call check."""
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.core.pg_control_state import PgControlState

    sent: list[str] = []
    checkouts = {"n": 0}
    lost = {"moved": False}

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            sent.append(sql)
            if sql.startswith("UPDATE") or sql.startswith("INSERT"):
                pytest.fail("the write dispatched after the lease moved")
            return []  # the read: no row

    @asynccontextmanager
    async def connection() -> Any:
        checkouts["n"] += 1
        if checkouts["n"] > 1:
            # the entry moved while this call waited for a connection, after its entry check
            lost["moved"] = True
        yield _Conn()

    monkeypatch.setattr(pg, "connection", connection)

    def fence() -> None:
        if lost["moved"]:
            raise RuntimeError("the entry lease moved")

    async def decide(cur: Any) -> cs.Change[None]:
        return cs.write({"n": 1}, None)

    with pytest.raises(RuntimeError, match="lease moved"):
        await cs.mutate(PgControlState(), "f:k", decide, before_write=fence)
    assert all(s.startswith("SELECT") for s in sent), "only the read reached the driver"


async def test_pg_control_state_cas_and_delete_are_refused_past_the_write_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_control_state, write_deadline
    from server.core.errors import RequestDeadlineError
    from server.core.pg_control_state import PgControlState

    calls: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        calls.append(sql)
        return None

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    state = PgControlState()
    with pytest.raises(RequestDeadlineError):
        await state.cas("f:k", 1, "g1", {"n": 1})
    with pytest.raises(RequestDeadlineError):
        await state.delete_if("f:k", 1, "g1")
    assert calls == []


async def test_keeper_cas_and_delete_are_refused_past_the_write_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`KeeperControlState.cas` and `delete_if` check the write deadline before their
    `ALTER … UPDATE`, as `PgControlState` and the Keeper revive do: past the deadline a
    ClickHouse-authority request must not change or tombstone a live document."""
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    ch = _Ch()
    ch.row, ch.echo_by = _row(2), True
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    with pytest.raises(RequestDeadlineError):
        await state.cas("f:k", 1, "g1", {"n": 1})
    with pytest.raises(RequestDeadlineError):
        await state.delete_if("f:k", 1, "g1")
    assert ch.sent == [], "no UPDATE and no TOMBSTONE_UPDATE after the write deadline passed"
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    assert await state.cas("f:k", 1, "g1", {"n": 1}) is True, "a write before the deadline lands"
    ch.row = None
    assert await state.delete_if("f:k", 2, "g1") is True, "a delete before the deadline lands"


class _LandedThenTombstoned:
    """Keeper that applies our compare-and-set to the row, then a concurrent delete
    tombstones the key at `rev + 2` of the same generation; the read-back sees the
    tombstone, which `read` skips."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.row: dict[str, Any] = {
            "key": "f:k",
            "rev": 3,
            "gen": "g1",
            "by": "x",
            "body": '{"n": 0}',
        }

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        params = dict(params or {})
        self.sent.append((sql, params))
        if sql == cs.INSERT:  # a create that would revive the deleted key
            self.row = {
                "key": "f:k",
                "rev": 6,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }
            return
        assert sql == cs.UPDATE and (params["rev"], params["gen"]) == (3, "g1")
        self.row = {
            "key": "f:k",
            "rev": 5,
            "gen": params["gen"],
            "by": params["by"],  # the delete keeps the nonce of the value it replaced
            "body": cs.TOMBSTONE_JSON,
        }

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


async def test_a_cas_that_landed_and_was_tombstoned_answers_landed() -> None:
    """A delete that lands right after our compare-and-set hides its nonce from `read`,
    which skips tombstones. The read-back reads tombstones too, so the write still
    answers landed and `mutate` does not decide again into a `create` that revives the
    deleted key."""
    ch = _LandedThenTombstoned()
    state = cs.KeeperControlState(ch)
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is True, "landed, then superseded by a delete"
    assert await state.read("f:k") is None, "the key reads as gone"


class _LostThenTombstoned:
    """Keeper where our compare-and-set loses to another writer's compare-and-set at
    `rev + 1` and a delete then tombstones that incarnation at `rev + 2`, keeping the
    winner's nonce; the read-back sees the tombstone, which names another writer."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.row: dict[str, Any] = {
            "key": "f:k",
            "rev": 3,
            "gen": "g1",
            "by": "x",
            "body": '{"n": 0}',
        }

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        params = dict(params or {})
        self.sent.append((sql, params))
        assert sql == cs.UPDATE and (params["rev"], params["gen"]) == (3, "g1")
        self.row = {
            "key": "f:k",
            "rev": 5,
            "gen": params["gen"],
            "by": "other-writer",
            "body": cs.TOMBSTONE_JSON,
        }

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


async def test_a_cas_that_lost_and_saw_a_tombstone_of_another_writer_answers_not_landed() -> None:
    """A same-generation tombstone past `rev + 1` is not evidence our write landed: another
    writer's compare-and-set can land at `rev + 1` and a delete tombstone it at `rev + 2`.
    The tombstone keeps the nonce of the value it replaced, so one naming another writer
    answers not landed; `mutate` decides again from the key as read."""
    ch = _LostThenTombstoned()
    state = cs.KeeperControlState(ch)
    assert await state.cas("f:k", 3, "g1", {"n": 1}) is False, (
        "a tombstone of another writer's value is not our write"
    )
    assert await state.read("f:k") is None, "the key reads as gone"


async def test_a_landed_then_tombstoned_cas_does_not_retry_into_a_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The false-negative compare-and-set that reads back as a later tombstone of the same
    generation must not send `mutate` back to `decide` with no key: the retry would
    `create` and revive the key the delete had just tombstoned."""
    monkeypatch.setattr(cs, "PAUSE_S", 0.0)
    ch = _LandedThenTombstoned()
    state = cs.KeeperControlState(ch)

    async def bump(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is not None
        return cs.write({"n": cur.body["n"] + 1}, "bumped")

    assert await cs.mutate(state, "f:k", bump) == cs.Done("bumped", 4)
    assert [sql for sql, _ in ch.sent] == [cs.UPDATE], (
        "the landed write is not retried into a create"
    )


async def test_a_dead_document_the_budget_left_undeleted_is_examined_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_dead` confirmed the document dead but the page budget was spent before
    `delete_if`: the cursor stays at the previous key, so the next pass examines this key
    again instead of paging past a confirmed-dead document until the prefix wraps."""
    monkeypatch.setattr(cs, "_DEAD", {})
    now = [0.0]
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(2)]
    deleted: list[str] = []
    slow = [True]

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    monkeypatch.setattr(cs.time, "monotonic", lambda: now[0])

    async def is_dead(doc: cs.Versioned) -> bool:
        if slow[0]:
            now[0] += 2.0  # the predicate itself spends the page's document budget
        return True

    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
    assert deleted == []
    assert cs._sweep_cursor == (0, None), "the cursor stays before the key confirmed dead"

    slow[0] = False
    assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 2
    assert deleted == ["f:k0", "f:k1"]


async def test_a_stuck_page_fetch_cannot_hold_the_sweep_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page fetch has its own time budget and the bound is not a cancel: a
    read_prefix stuck in its driver await, even one that swallows cancellation, cannot
    hold the pass open (or a shutdown draining it) past the page budget — the pass
    returns with the cursor where it was and the next pass asks for the page again."""
    monkeypatch.setattr(cs, "_DEAD", {})
    release = asyncio.Event()
    cancels: list[bool] = []

    class _StuckPage:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    cancels.append(True)  # a wedged driver await swallows the cancel
            return []

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _StuckPage())
    cs.register_dead("f:", lambda doc: _true())

    started = cs.time.monotonic()
    task = asyncio.create_task(cs.sweep_dead(budget_s=0.05))
    try:
        done, _ = await asyncio.wait({task}, timeout=1.0)
        assert done == {task}, (
            "the pass outlived the page budget on a cancellation-swallowing fetch"
        )
        assert task.result() == 0
        assert cs.time.monotonic() - started < 1.0, "the pass outlived the page budget"
        assert cs._sweep_cursor == (0, None), "a page that never arrived leaves the cursor alone"
    finally:
        release.set()
        if not task.done():
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
        await asyncio.sleep(0.05)  # let the abandoned fetch finish on the released gate


async def _true() -> bool:
    return True


async def test_repeated_timeouts_leave_one_tracked_delete_per_document(
    monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder
) -> None:
    """A short page wraps the cursor back onto the same dead key (review 4949745588):
    four passes over a `delete_if` waiting on an unset event with a 50 ms budget leave
    one outstanding delete for that (key, rev, gen), not four — and the shutdown drain
    waits for the one it tracks instead of letting it outlive `_drain_dead_sweep`."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    release = asyncio.Event()
    deletes: list[tuple[str, int, str]] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return [cs.Versioned("f:k", 1, "g1", "x", {"dead": True})]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deletes.append((key, rev, gen))
            await release.wait()  # a delete waiting on an event nobody sets
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())

    for _ in range(4):  # four passes, each with a 50 ms page budget
        assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
    assert deletes == [("f:k", 1, "g1")], "a late delete stacked on the same document"
    assert list(cs._sweep_deletes) == [("f:k", 1, "g1")], "the outstanding delete is not tracked"
    task = next(iter(cs._sweep_deletes.values()))
    assert not task.done(), "the tracked delete finished without the event being set"

    await asyncio.wait_for(cs.drain_dead_deletes(), timeout=2.0)  # what shutdown drains
    assert task.done() and task.cancelled(), "shutdown left the abandoned delete running"
    assert cs._sweep_deletes == {}, "a drained delete stayed tracked"
    release.set()
    assert not any("never retrieved" in str(w.message) for w in recwarn)


async def test_an_outstanding_delete_is_skipped_and_the_set_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrap dedupe and the bound (review 4949745588): a short page wraps the cursor
    back onto the key whose delete is still outstanding, and the pass that returns to it
    skips the key — no second delete stacks on the first. Once the outstanding set holds
    `SWEEP_DEAD_MAX_DELETES` deletes, a later dead key is passed over too, and the drain
    cancels every tracked delete."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_registry", cs._DEAD)  # not a replaced registry: no reset
    monkeypatch.setattr(cs, "_sweep_retry", {})
    outstanding: dict[tuple[str, int, str], asyncio.Task[bool]] = {}
    monkeypatch.setattr(cs, "_sweep_deletes", outstanding)
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DELETES", 1)
    release = asyncio.Event()
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(2)]
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            await release.wait()  # this key's delete stalls at the page bound
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())

    # the wrap's shape: `f:k0`'s delete from an earlier pass is still outstanding, and
    # the bound is already full — the whole page is examined and nothing is deleted.
    stalled = asyncio.ensure_future(release.wait())
    outstanding[("f:k0", 1, "g0")] = stalled
    assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
    assert deleted == [], "a second delete stacked on the document already in flight"
    assert ("f:k1", 1, "g1") not in outstanding, "a second delete went out past the bound"

    # the bound lifts: the wrap examines `f:k0` again (skipped again) and reaches `f:k1`,
    # whose stalled delete the pass abandons — tracked, not orphaned.
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DELETES", 2)
    assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
    assert deleted == ["f:k1"], "the passed-over key was not retried once the bound lifted"
    assert ("f:k1", 1, "g1") in outstanding, "the abandoned delete was not tracked"

    tracked = dict(outstanding)
    await asyncio.wait_for(cs.drain_dead_deletes(), timeout=2.0)  # what shutdown drains
    assert all(t.cancelled() for t in tracked.values()), "shutdown left a tracked delete running"
    assert not outstanding, "a drained delete stayed tracked"
    release.set()
    await asyncio.sleep(0.05)  # the test's own stalled task lands on the released gate


@pytest.mark.parametrize("stall", ["hang", "raise"])
async def test_a_timed_out_prefix_does_not_starve_the_healthy_one(
    monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    """A slow first prefix must not pin the cursor (review 4949745575): with a `a:` whose
    second page times out (stuck fetch, or the driver's own read timeout) and an
    immediately available `f:`, every pass fetches `a:` once, rotates past it, and visits
    `f:` — the dead key under `f:` is deleted on the first pass that reaches it, and the
    slow prefix keeps its page position for the passes that return to it."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    release = asyncio.Event()
    calls: list[tuple[str, int | None, str | None]] = []
    docs = {
        "a:a0": cs.Versioned("a:a0", 1, "g1", "x", {"dead": False}),
        "a:a1": cs.Versioned("a:a1", 1, "g2", "x", {"dead": False}),
        "f:f0": cs.Versioned("f:f0", 1, "g3", "x", {"dead": True}),
    }
    deleted: list[str] = []
    slow_pages = [0]

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append((prefix, limit, after_key))
            if prefix == "a:":
                slow_pages[0] += 1
                if slow_pages[0] > 1:
                    if stall == "hang":
                        while not release.is_set():
                            try:
                                await asyncio.shield(release.wait())
                            except asyncio.CancelledError:
                                pass  # a wedged driver await swallows the cancel
                        return []
                    raise TimeoutError("the driver's own read timeout")
                return [docs["a:a0"], docs["a:a1"]]
            return [d for k, d in docs.items() if k.startswith(prefix) and k not in deleted]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    monkeypatch.setattr(cs, "_sweep_fetches", {})

    async def is_dead(doc: cs.Versioned) -> bool:
        return bool(doc.body["dead"])

    cs.register_dead("a:", is_dead)
    cs.register_dead("f:", is_dead)
    try:
        for _ in range(4):  # first page healthy, then three timed-out pages
            assert (
                await asyncio.wait_for(cs.sweep_dead(max_docs=2, budget_s=0.05), timeout=2.0) <= 1
            )
        assert deleted == ["f:f0"], "a slow prefix starved the healthy one"
        if stall == "hang":
            # the abandoned fetch is still outstanding, so passes 3 and 4 start no
            # second copy of it (review 4951221841): `a:` is fetched twice in all —
            # the healthy first page and the stalled second — and `f:` is still visited.
            assert [c[0] for c in calls].count("a:") == 2 and [c[0] for c in calls].count("f:") == 3
            assert "a:" in cs._sweep_fetches, "the abandoned page read is not tracked"
        else:
            assert [c[0] for c in calls].count("a:") == 4 and [c[0] for c in calls].count("f:") == 3
            # the slow prefix kept its page position: every pass after the first resumes
            # `a:` after the live page it already examined, not at the prefix's first key.
            assert calls.count(("a:", 2, "a:a1")) == 3, "the timed-out prefix lost its position"
        # a pass that never reaches the prefix cannot clear its saved position
        # (review 4951221832): `a:`'s position survives the passes that skip it.
        assert cs._sweep_retry == {0: "a:a1"}, "an intervening pass cleared the saved position"
    finally:
        release.set()
        await asyncio.sleep(0.05)  # let the abandoned fetches finish on the released gate
        if stall == "hang":
            assert cs._sweep_fetches == {}, "a landed page read stayed tracked"


async def test_a_repeated_pass_starts_no_second_copy_of_a_stalled_page_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4951221841: cancellation alone leaves a pending read. Eight passes over a
    page fetch that swallows the cancel fetch the prefix once, not eight times — the
    outstanding read is tracked by prefix and a pass that wraps back onto it starts no
    second copy. The shutdown drain cancels it and empties the tracked set."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    release = asyncio.Event()
    fetches: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            fetches.append(prefix)
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    pass  # a wedged driver await swallows the cancel
            return []

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    try:
        for _ in range(8):
            assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
        assert fetches == ["f:"], f"a stalled read was re-fetched: {fetches}"
        assert "f:" in cs._sweep_fetches, "the outstanding page read is not tracked"
        tracked = cs._sweep_fetches["f:"]
        await asyncio.wait_for(cs.drain_dead_deletes(), timeout=5.0)  # what shutdown drains
        assert not tracked.done(), "the drain cancelled a read that was never given a cancel"
        assert cs._sweep_fetches == {}, "a drained page read stayed tracked"
    finally:
        release.set()
        await asyncio.sleep(0.05)  # let the abandoned fetch finish on the released gate


async def test_a_child_cancelled_predicate_or_delete_skips_its_key_and_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4954304911: a predicate or delete task cancelled independently (its own
    driver or pool layer gave up) is the child's cancellation, never the sweep's —
    propagating it ended the pass before the cursor save, so three sweeps each re-read
    the page, re-cancelled on the same key and never deleted the later one. The pass
    skips the cancelled key like any failed document and deletes what follows."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    monkeypatch.setattr(cs, "_sweep_predicates", {})
    deleted: list[str] = []
    pages: list[int] = []
    docs = {
        "p:a": cs.Versioned("p:a", 1, "g1", "x", {"dead": True}),
        "p:b": cs.Versioned("p:b", 1, "g2", "x", {"dead": True}),
        "p:c": cs.Versioned("p:c", 1, "g3", "x", {"dead": True}),
    }

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [d for k, d in docs.items() if k not in deleted]
            pages.append(len(rows))
            return rows

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            if key == "p:b":
                raise asyncio.CancelledError  # the delete's own driver gave up on it
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if doc.key == "p:a":
            raise asyncio.CancelledError  # the predicate's own pool gave up on it
        return bool(doc.body["dead"])

    cs.register_dead("p:", is_dead)
    for _ in range(3):  # three beats: the cancelled children must not pin the cursor
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) <= 1
    assert deleted == ["p:c"], f"a cancelled child pinned the sweep: {deleted} {pages}"
    # every pass examined the page and moved past both cancelled keys; p:c is gone from
    # the page from pass 2 on (deleted on pass 1), the two cancelled keys stay on it.
    assert pages == [3, 2, 2], pages
    assert cs._sweep_predicates == {} and cs._sweep_deletes == {}


async def test_cancelling_the_sweep_cancels_an_in_flight_predicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dev′ sibling of the page-fetch cancel test, on the new child-cancel arm: a
    cancellation of the sweep itself lands on the `wait` arm of `_bounded` and must
    still propagate as `CancelledError` (the sweep stops, the cursor stays) — the
    failed-document conversion is only for a child that was cancelled on its own. The
    in-flight predicate is cancelled by the sweep's cancel path; one that swallows the
    cancel stays tracked for the drain, never leaked untracked."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    predicates: dict[str, asyncio.Task[bool]] = {}
    monkeypatch.setattr(cs, "_sweep_predicates", predicates)
    release = asyncio.Event()

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return [cs.Versioned("f:k0", 1, "g0", "x", {"dead": True})]

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        while not release.is_set():
            try:
                await asyncio.shield(release.wait())
            except asyncio.CancelledError:
                pass  # a predicate awaiting an event nobody sets swallows the cancel
        return True

    cs.register_dead("f:", is_dead)
    try:
        sweep = asyncio.create_task(cs.sweep_dead(max_docs=10, budget_s=0.5))
        await asyncio.sleep(0.05)  # the predicate is in flight, tracked
        assert "f:k0" in predicates, "the in-flight predicate is not tracked"
        stalled = predicates["f:k0"]
        sweep.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sweep  # the sweep's own cancel propagates; it is not a failed document
        assert "f:k0" in predicates, "a swallowed cancel dropped the live predicate untracked"
        assert not stalled.done(), "a cancel-swallowing predicate died on a swallowed cancel"
        release.set()
        await asyncio.sleep(0.05)  # the released predicate lands; its callback pops it
        assert predicates == {}, "a landed predicate stayed tracked"
        assert stalled.done() and not stalled.cancelled(), "the predicate never ended"
    finally:
        release.set()
        await asyncio.sleep(0.05)


async def test_a_stalled_predicate_is_tracked_once_bounded_and_drained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4954304918: a predicate that swallows the abandon-cancel stays live, so
    three passes must start one predicate for that key, not three — the outstanding set
    is tracked by key, bounded, skips a duplicate launch, and shutdown drains it. A
    second key past the bound is passed over, not stacked on."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    predicates: dict[str, asyncio.Task[bool]] = {}
    monkeypatch.setattr(cs, "_sweep_predicates", predicates)
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_PREDICATES", 1)  # one stalled predicate fills it
    release = asyncio.Event()
    started: list[str] = []
    docs = {
        "f:k0": cs.Versioned("f:k0", 1, "g0", "x", {"dead": True}),
        "f:k1": cs.Versioned("f:k1", 1, "g1", "x", {"dead": True}),
    }

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return list(docs.values())

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        started.append(doc.key)
        if doc.key == "f:k0":
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    pass  # a predicate awaiting an event nobody sets swallows the cancel
        return bool(doc.body["dead"])

    cs.register_dead("f:", is_dead)
    try:
        # eight passes (F-C1's repro shape): the old code started and leaked one live
        # predicate per pass — eight tasks still live after the drain. Now: one start.
        for _ in range(8):
            assert await cs.sweep_dead(max_docs=10, budget_s=0.05) == 0
        # pass 1 launched f:k0's predicate and abandoned it alive (tracked, its
        # swallowed cancel leaving it pending); passes 2-8 skipped the key (still
        # outstanding) and passed f:k1 over (bound full) — one live predicate in all.
        assert started == ["f:k0"], f"passes stacked predicates: {started}"
        assert "f:k0" in predicates, "the stalled predicate is not tracked"
        stalled = predicates["f:k0"]
        await asyncio.wait_for(cs.drain_dead_deletes(), timeout=10.0)  # what shutdown drains
        assert predicates == {}, "a drained predicate stayed tracked"
        assert not stalled.done(), "a cancel-swallowing predicate died on a swallowed cancel"
        assert len(predicates) == 0 and not stalled.done(), (
            "F-C1: the leaked predicate stayed live and untracked past the drain"
        )
        release.set()
        await asyncio.sleep(0.05)  # let the released predicate finish on the released gate
        assert stalled.done(), "the drained predicate never ended"
    finally:
        release.set()
        await asyncio.sleep(0.05)


async def test_a_failing_page_read_rotates_past_and_starves_no_later_prefix(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """QA′ probe 11: a `read_prefix` that raises anything but the driver's own
    `TimeoutError` (a broken query, a decoder error) must not escape `sweep_dead` and
    pin the cursor on its prefix — every later prefix would be starved on every beat.
    The failed read rotates past like a timed-out one: the pass visits the later
    prefixes, the failing prefix keeps its saved position for the pass that returns to
    it, and the landed-with-exception fetch is already dropped from the tracked set."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    calls: list[str] = []
    deleted: list[str] = []
    dead = cs.Versioned("f:f0", 1, "g2", "x", {"dead": True})

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append(prefix)
            if prefix == "a:":
                raise RuntimeError("query failed")  # a broken query, not a slow one
            return [] if deleted else [dead]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return bool(doc.body["dead"])

    cs.register_dead("a:", is_dead)
    cs.register_dead("f:", is_dead)
    # three beats: the failing `a:` must not stop `f:`'s dead key from being deleted
    with caplog.at_level("WARNING"):
        for _ in range(3):
            assert await cs.sweep_dead(max_docs=10, budget_s=1.0) <= 1
    assert deleted == ["f:f0"], f"a failing prefix starved the later one: {calls} {deleted}"
    assert calls.count("a:") == 3 and calls.count("f:") == 3, calls
    # the failed read saved its position like a timed-out one and re-armed for the next
    # pass: the fetch landed with its exception, so it left the tracked set on landing.
    assert cs._sweep_fetches == {}, "a read that landed with an exception stayed tracked"
    assert cs._sweep_retry == {0: None}, "the failing prefix lost its saved position"
    # the swallowed exception is named in the log, not silenced: a programming error in
    # the fetch path stays visible while the sweep keeps sweeping
    assert any("RuntimeError: query failed" in r.getMessage() for r in caplog.records), (
        "a swallowed page-read error left no trace"
    )


async def test_a_read_that_reraises_its_cancel_rotates_like_a_failing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dev′ hostile form of the generic-error arm: a driver that PROPAGATES its
    cancellation (asyncpg does) lands `fetch.result()`'s re-raise on the sweep — a
    `CancelledError` is a `BaseException`, so `except Exception` does not catch it and
    it escapes as if the sweep itself were cancelled, pinning the cursor on that prefix
    forever. The read's cancel is the fetch's, never the sweep's: the pass rotates past
    and goes on to the later prefix."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    calls: list[str] = []
    deleted: list[str] = []
    dead = cs.Versioned("f:f0", 1, "g2", "x", {"dead": True})

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append(prefix)
            if prefix == "a:":
                # a driver propagating a cancellation its own layer saw: the fetch
                # lands cancelled before the page budget, so `fetch.result()` re-raises
                raise asyncio.CancelledError
            return [] if deleted else [dead]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return bool(doc.body["dead"])

    cs.register_dead("a:", is_dead)
    cs.register_dead("f:", is_dead)
    # two passes: `a:`'s re-raised cancel must rotate on both, never escape as the
    # sweep's own cancellation and never pin the cursor on `a:`.
    for _ in range(2):
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) <= 1
    assert deleted == ["f:f0"], f"a cancelled read starved the later prefix: {calls}"
    assert calls == ["a:", "f:", "a:", "f:"], f"a cancelled read pinned the cursor: {calls}"
    assert cs._sweep_fetches == {} and cs._sweep_retry == {0: None}


async def test_a_lone_failing_prefix_is_retried_and_never_permanently_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_rotate_past` at the last prefix: with one registered prefix the rotation wraps
    the cursor back onto that same prefix, so a failing prefix is rotated past for the
    rest of the pass but retried on every later pass — rotation is a rotation, never a
    permanent drop."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    calls: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append(prefix)
            raise RuntimeError("query failed")

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    for _ in range(3):
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
    assert calls == ["f:", "f:", "f:"], f"the lone failing prefix was dropped: {calls}"
    assert cs._sweep_retry == {0: None} and cs._sweep_fetches == {}


async def test_a_replaced_registry_cancels_the_abandoned_page_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced registry starts the sweep over (the round-3 rule, now with page reads):
    an abandoned fetch belongs to the old registry's prefixes, so the new sweep cancels
    it and drops it from the tracked set rather than inherit it, and a later pass starts
    no copy of the old prefix again."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    fetches_map: dict[str, asyncio.Task[list[cs.Versioned]]] = {}
    # the shared dict, as in the outstanding-delete test: the sweep and the registry
    # adoption both see it, so the test can watch what the adoption cancels and drops.
    monkeypatch.setattr(cs, "_sweep_fetches", fetches_map)
    release = asyncio.Event()
    fetches: list[str] = []
    swallowed: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            fetches.append(prefix)
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    swallowed.append(prefix)  # a wedged driver await swallows the cancel
            return []

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    try:
        cs.register_dead("f:", lambda doc: _true())
        assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
        stalled = fetches_map["f:"]
        # let the abandoned read resume on its swallowed cancel and re-arm its await:
        # a cancel that lands before it re-arms is a no-op (the waiter is already
        # cancelled), and passes are seconds apart, so the re-armed read is the norm.
        await asyncio.sleep(0.05)
        # a replaced registry: the abandoned read is the new sweep's to cancel, not inherit
        monkeypatch.setattr(cs, "_DEAD", {})
        cs.register_dead("g:", lambda doc: _true())
        assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
        assert fetches == ["f:", "g:"], "the replaced registry re-fetched the old prefix"
        assert "f:" not in fetches_map, "a replaced registry inherited the old page read"
        # the fetch saw two cancels: the pass abandoning it, and the new sweep adopting
        # the replaced registry — it swallowed both and stayed live in between.
        assert swallowed.count("f:") == 2, f"the abandoned read saw {swallowed}"
        assert not stalled.done(), "a cancel-swallowing read died on a cancel it swallowed"
        assert "g:" in fetches_map, "the new registry's abandoned read is untracked"
        await asyncio.sleep(0.05)  # the pass's abandon-cancel reaches the coroutine
        assert swallowed.count("g:") == 1, "the new sweep's own abandoned read was not cancelled"
    finally:
        release.set()
        await asyncio.sleep(0.05)  # let the abandoned reads finish on the released gate


async def test_a_saved_page_position_survives_a_pass_that_never_reaches_its_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4951221832: with `max_docs=1`, a second page of `a:` times out while `f:`
    keeps the passes busy; the intervening passes must not clear `a:`'s saved position
    before one visits it. When a pass finally returns to `a:`, its fetch resumes after
    the key `a:` already examined, not at the prefix's first key."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    release = asyncio.Event()
    calls: list[tuple[str, int | None, str | None]] = []
    docs = {
        "a:a0": cs.Versioned("a:a0", 1, "g1", "x", {"dead": False}),
        "a:a1": cs.Versioned("a:a1", 1, "g2", "x", {"dead": False}),
        "f:f0": cs.Versioned("f:f0", 1, "g3", "x", {"dead": False}),
    }
    slow_pages = [0]

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            calls.append((prefix, limit, after_key))
            if prefix == "a:":
                slow_pages[0] += 1
                if slow_pages[0] > 1:
                    while not release.is_set():
                        try:
                            await asyncio.shield(release.wait())
                        except asyncio.CancelledError:
                            pass  # a wedged driver await swallows the cancel
                    return []
                return [docs["a:a0"]]
            rows = [d for k, d in docs.items() if k.startswith(prefix)]
            rows = [d for d in rows if after_key is None or d.key > after_key]
            return rows if limit is None else rows[:limit]

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        return bool(doc.body["dead"])

    cs.register_dead("a:", is_dead)
    cs.register_dead("f:", is_dead)
    try:
        # pass 1: `a:`'s first page is full (one live key, max_docs=1) and keeps the
        # cursor; pass 2: `a:`'s second page stalls, the pass rotates to `f:`'s page;
        # passes 3 and 4 are busy with `f:` and never reach `a:`.
        for _ in range(4):
            assert (
                await asyncio.wait_for(cs.sweep_dead(max_docs=1, budget_s=0.05), timeout=2.0) == 0
            )
        assert cs._sweep_retry == {0: "a:a0"}, "an intervening pass cleared the saved position"
        assert calls.count(("a:", 1, "a:a0")) == 1, (
            "a pass that never reached the prefix re-fetched its stalled read"
        )
        release.set()
        await asyncio.sleep(0.05)  # the abandoned fetch lands on the released gate
        # the pass that finally returns to `a:` pops the saved position there and then
        assert await asyncio.wait_for(cs.sweep_dead(max_docs=1, budget_s=0.5), timeout=2.0) == 0
        assert ("a:", 1, "a:a0") in calls, "the resumed fetch restarted the prefix"
        assert cs._sweep_retry == {}, "the popped position was re-saved by a healthy page"
    finally:
        release.set()
        await asyncio.sleep(0.05)


# — the leader's sweep is fenced by the term its beat captured (review 4947581275):
# a detached pass that outlives its term must not tombstone a key the new leader holds.


async def test_a_sweep_that_outlived_its_term_leaves_the_new_leaders_key_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handover: term 7's sweep reads a key, term 8 takes over without changing that
    key, the dead predicate (paused after the read) then returns true — and the sweep's
    delete, fenced by term 7 in the same statement, matches no row: the Postgres row
    stays live."""
    from server.core import election_fence
    from server.core.pg_control_state import PgControlState

    monkeypatch.setattr(cs, "_DEAD", {})
    row = {"key": "f:k", "rev": 3, "gen": "g7", "by": "x", "body": {"dead": True}}
    held: list[int | None] = [7]  # the election's current token: term 8 takes over mid-pass
    predicate_reads = asyncio.Event()
    predicate_resumes = asyncio.Event()
    sent: list[tuple[str, tuple[Any, ...]]] = []
    deleted: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        if sql.startswith("SELECT"):
            return dict(row)
        fenced = "loom.leases" in sql
        unfenced, token = args[5], args[6]
        if fenced and not unfenced and token != held[0]:
            return None  # the fence matches no row: this term has ended
        row["rev"] += 1
        row["body"] = dict(cs.TOMBSTONE_BODY)
        deleted.append(str(args[0]))
        return {"rev": row["rev"]}

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return [dict(row)] if not cs.is_tombstone(row["body"]) else []

    from server.core import pg_control_state

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    monkeypatch.setattr(pg_control_state.pg, "fetch", fetch)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: PgControlState())

    async def is_dead(doc: cs.Versioned) -> bool:
        if not predicate_reads.is_set():
            predicate_reads.set()
            await predicate_resumes.wait()  # paused after term 7 read the key
        return True

    cs.register_dead("f:", is_dead)
    sweep = asyncio.create_task(cs.sweep_dead(term=election_fence.Term(7), budget_s=30.0))
    await asyncio.wait_for(predicate_reads.wait(), timeout=1.0)
    held[0] = 8  # term 8 takes over; the key is not touched
    predicate_resumes.set()
    assert await asyncio.wait_for(sweep, timeout=1.0) == 0
    assert deleted == [], "a former leader's sweep tombstoned the new leader's key"
    assert row["body"] == {"dead": True}, "the row must stay live"
    assert any("loom.leases" in sql for sql, _ in sent), "the delete carried the term fence"

    # the positive control: the same sweep in the term that still holds deletes the key.
    predicate_reads.clear()  # the resume gate stays set: the predicate answers at once
    cs.register_dead("f:", is_dead)
    assert await cs.sweep_dead(term=election_fence.Term(8), budget_s=30.0) == 1
    assert deleted == ["f:k"] and cs.is_tombstone(row["body"])


async def test_a_features_delete_is_not_term_fenced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A feature's `delete_if` (no captured term — a request handler has no election term)
    sends the unfenced statement: fencing it by the current task's term would refuse every
    delete a non-leader's change makes."""
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    calls: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        calls.append(sql)
        return {"rev": 2}

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    assert await PgControlState().delete_if("f:k", 1, "g1") is True
    assert calls == [pg_control_state.TOMBSTONE_UPDATE]
    assert "loom.leases" not in pg_control_state.TOMBSTONE_UPDATE
    assert "loom.leases" in pg_control_state.TOMBSTONE_UPDATE_FENCED


async def test_the_sweep_hands_its_term_to_every_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """The captured term travels through `sweep_dead` into each `delete_if` call."""
    from server.core import election_fence

    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned("f:k", 1, "g1", "x", {"dead": True})]
    terms: list[Any] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return list(docs)

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            terms.append(term)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    term = election_fence.Term(7)
    assert await cs.sweep_dead(term=term) == 1
    assert terms == [term]


# — a cancellation-swallowing predicate or delete await cannot hold the sweep (4947581311):
# both waits are bounded independently of cancellation, like the page fetch.


@pytest.mark.parametrize("stall", ["predicate", "delete"])
async def test_a_cancellation_swallowing_await_cannot_hold_the_sweep_open(
    monkeypatch: pytest.MonkeyPatch, stall: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The reviewer's move: the cancellation-swallowing wait the stuck-page test shows for
    the page fetch, placed into `is_dead`, then into `delete_if`. With `budget_s=0.05` the
    pass must return within its own bound (the bound is `asyncio.wait`, not a cancel), the
    next pass must reach the next key, and the abandoned await's late result is collected."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    docs = [cs.Versioned(f"f:{name}", 1, f"g{name}", "x", {"dead": True}) for name in ("a", "b")]
    release = asyncio.Event()
    give_up = False
    deleted: list[str] = []

    async def swallow() -> None:
        """A driver/pool wait under a shield that swallows every cancel (as a wedged
        await does): no cancel ever lands on the shielded wait."""
        nonlocal give_up
        inner = asyncio.ensure_future(release.wait())
        while not give_up:
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError:
                pass  # the stuck await swallows the cancel
        inner.cancel()

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            if stall == "delete" and key == "f:a":
                await swallow()
                if give_up:
                    return False
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def is_dead(doc: cs.Versioned) -> bool:
        if stall == "predicate" and doc.key == "f:a":
            await swallow()
        return True

    cs.register_dead("f:", is_dead)
    try:
        with caplog.at_level("WARNING"):
            first = await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=0.05), timeout=1.0)
        assert first == 0
        assert deleted == []
        assert any("not returned" in r.getMessage() for r in caplog.records), (
            "the bound-out await was not logged as abandoned"
        )
        # the next pass is not held by the still-active stalled task: it reaches the next key
        assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=1.0), timeout=1.0) == 1
        assert "f:b" in deleted
    finally:
        give_up = True
        release.set()
        await asyncio.sleep(0.05)  # let the abandoned await land its late result


async def test_a_bound_out_delete_lands_late_and_its_result_is_collected(
    monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder
) -> None:
    """The abandoned delete keeps running after the pass moved on; when it lands late its
    result is collected (no unretrieved-exception warning), and the cursor already moved
    past its key so a later pass never re-examines a key whose delete is still in flight."""
    monkeypatch.setattr(cs, "_DEAD", {})
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(2)]
    release = asyncio.Event()
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            if key == "f:k0":
                await release.wait()  # a delete stuck in its driver await
                deleted.append(key)
                return True
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=0.05), timeout=1.0) == 0
    assert deleted == []
    # the cursor moved past the stalled key: the next pass starts after it
    cursor_after = cs._sweep_cursor
    assert cursor_after[1] == "f:k0"
    release.set()
    await asyncio.sleep(0.05)  # the abandoned delete lands its late result
    assert deleted == ["f:k0"]
    assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=1.0), timeout=1.0) == 1
    assert "f:k1" in deleted
    assert not any("never retrieved" in str(w.message) for w in recwarn)


# — the sweep term fails closed: an omitted term is NO_TERM,
# which matches no row, so a leader-only sweep can never silently delete unfenced.


async def test_a_sweep_without_a_term_deletes_nothing_on_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sweep_dead()` omitting `term` runs the Postgres delete fenced by NO_TERM: the
    token is None, no lease row holds a NULL token, and the sweep tombstones nothing —
    the fail-open default (an unfenced delete) is gone."""
    from server.core import election_fence, pg_control_state
    from server.core.pg_control_state import PgControlState

    monkeypatch.setattr(cs, "_DEAD", {})
    row = {"key": "f:k", "rev": 1, "gen": "g1", "by": "x", "body": {"dead": True}}
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        if sql.startswith("SELECT"):
            return dict(row)
        # the fence: unfenced, or a token that holds the lease row. NO_TERM is fenced
        # with a NULL token, which matches no lease row: the UPDATE matches nothing.
        unfenced, token = args[5], args[6]
        if not unfenced and token is None:
            return None
        row["rev"] += 1
        row["body"] = dict(cs.TOMBSTONE_BODY)
        return {"rev": row["rev"]}

    async def fetch(sql: str, *args: Any) -> list[Any]:
        return [dict(row)] if not cs.is_tombstone(row["body"]) else []

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    monkeypatch.setattr(pg_control_state.pg, "fetch", fetch)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: PgControlState())
    cs.register_dead("f:", lambda doc: _true())

    assert await cs.sweep_dead() == 0, "a sweep with no term deleted a row"
    assert any("loom.leases" in sql for sql, _ in sent), "the delete lost its fence"
    fenced = [
        (sql, args) for sql, args in sent if "loom.leases" in sql and sql.startswith("UPDATE")
    ]
    assert fenced, "the sweep delete did not carry the term fence"
    assert fenced[0][1][6] is None, "NO_TERM must send a NULL token"
    assert row["body"] == {"dead": True}, "the row must stay live"

    # an explicit NO_TERM behaves the same, and UNFENCED is the intentional unfenced sweep.
    assert await cs.sweep_dead(term=election_fence.NO_TERM) == 0
    assert row["body"] == {"dead": True}
    assert await cs.sweep_dead(term=election_fence.UNFENCED) == 1
    assert cs.is_tombstone(row["body"]), "an explicit UNFENCED sweep must still delete"


async def test_the_intentional_unfenced_delete_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """`delete_if(term=None)` — the feature/request path — keeps the unfenced statement,
    and an explicit `UNFENCED` term deletes unfenced too: only the sweep fails closed."""
    from server.core import election_fence, pg_control_state
    from server.core.pg_control_state import PgControlState

    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        calls.append((sql, args))
        return {"rev": 2}

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    state = PgControlState()
    assert await state.delete_if("f:k", 1, "g1") is True
    assert await state.delete_if("f:k", 2, "g1", term=election_fence.UNFENCED) is True
    assert calls[0][0] == pg_control_state.TOMBSTONE_UPDATE, "the feature path stays unfenced"
    # UNFENCED rides the fenced statement with its unfenced arg true: the fence is true
    # for an unfenced term, so the delete still lands without reading any lease token.
    assert calls[1][0] == pg_control_state.TOMBSTONE_UPDATE_FENCED
    assert calls[1][1][5] is True and calls[1][1][6] is None


# — an abandoned `_bounded` task never leaks: the outer
# cancellation cancels and collects the inner task, and a stalled predicate is
# cancelled at its bound instead of abandoned alive on every pass.


async def test_cancelling_the_sweep_cancels_and_collects_the_inner_task(
    monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder
) -> None:
    """The shutdown drain's move: the sweep task is cancelled while its predicate is
    inside `_bounded`. The inner task must not be left running — the cancellation
    cancels it, awaits its end, and leaves a collector on it, so no task survives the
    pass holding a driver or pool resource and no late exception goes unread."""
    monkeypatch.setattr(cs, "_DEAD", {})
    inner: list[asyncio.Task[Any]] = []
    started = asyncio.Event()

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return [cs.Versioned("f:k", 1, "g1", "x", {"dead": True})]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            raise AssertionError("the predicate never returned")

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def never_returns(doc: cs.Versioned) -> bool:
        inner.append(asyncio.current_task())
        started.set()
        await asyncio.sleep(100)  # cancellable: the drain's cancel must land
        return True

    cs.register_dead("f:", never_returns)
    sweep = asyncio.create_task(cs.sweep_dead(budget_s=30.0))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    sweep.cancel()  # what `_drain_dead_sweep` does at shutdown
    with pytest.raises(asyncio.CancelledError):
        await sweep
    await asyncio.sleep(0)  # let done callbacks run
    assert inner and inner[0].cancelled(), "the cancellation left the inner task running"
    assert not [t for t in inner if not t.done()], "a task survived the cancelled pass"
    assert not any("never retrieved" in str(w.message) for w in recwarn)


async def test_a_never_returning_predicate_is_cancelled_at_its_bound(
    monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder
) -> None:
    """A predicate that never returns is abandoned alive on every pass today, so one live
    task per stalled key accumulates. Its late bool is discarded anyway, so `_bounded`
    cancels it at the bound (`cancel_late`): after two passes over the same stalled key
    the two abandoned predicate tasks are done, no live task accumulated, and nothing
    warns unread."""
    monkeypatch.setattr(cs, "_DEAD", {})
    stalled: list[asyncio.Task[Any]] = []
    started = asyncio.Event()

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            return [cs.Versioned("f:k", 1, "g1", "x", {"dead": True})]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            raise AssertionError("the predicate never returned")

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())

    async def never_returns(doc: cs.Versioned) -> bool:
        stalled.append(asyncio.current_task())
        started.set()
        await asyncio.sleep(100)
        return True

    cs.register_dead("f:", never_returns)
    before = len(asyncio.all_tasks())
    for _ in range(2):  # two passes; the cursor moves past the stalled key each time
        started.clear()
        assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=0.05), timeout=1.0) == 0
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await asyncio.sleep(0.05)  # the cancelled predicate task lands
    assert len(stalled) == 2
    assert all(t.cancelled() or t.done() for t in stalled), (
        "a bound-out predicate stayed alive: stalled tasks accumulate per pass"
    )
    assert len(asyncio.all_tasks()) <= before, "the passes accumulated live tasks"
    assert not any("never retrieved" in str(w.message) for w in recwarn)


async def test_cancelling_the_sweep_cancels_a_page_fetch_in_flight(
    monkeypatch: pytest.MonkeyPatch, recwarn: pytest.WarningsRecorder
) -> None:
    """The shutdown drain while the sweep is inside its page fetch: cancelling the sweep
    task cancels the inner read too (the `_fetch_page` CancelledError branch), so no page
    read outlives the cancelled pass and the tracked map empties once it lands."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    inner: list[asyncio.Task[Any]] = []
    started = asyncio.Event()

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            task = asyncio.current_task()
            assert task is not None
            inner.append(task)
            started.set()
            await asyncio.sleep(100)  # cancellable: the drain's cancel must land
            return []

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    sweep = asyncio.create_task(cs.sweep_dead(budget_s=30.0))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    sweep.cancel()  # what `_drain_dead_sweep` does at shutdown
    with pytest.raises(asyncio.CancelledError):
        await sweep
    await asyncio.sleep(0)  # let done callbacks run
    assert inner and inner[0].cancelled(), "the cancelled pass left its page fetch running"
    assert cs._sweep_fetches == {}, "a cancelled page fetch stayed tracked"
    assert not any("never retrieved" in str(w.message) for w in recwarn)


async def test_two_stalled_page_reads_are_tracked_together_and_drained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary: two features' page reads stall in the same pass. Each prefix is tracked
    once, repeated passes start no second copy of either, and one shutdown drain cancels
    and empties both — one stuck backend hides no second."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    fetches_map: dict[str, asyncio.Task[list[cs.Versioned]]] = {}
    monkeypatch.setattr(cs, "_sweep_fetches", fetches_map)
    release = asyncio.Event()
    fetches: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            fetches.append(prefix)
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    pass  # a wedged driver await swallows the cancel
            return []

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("a:", lambda doc: _true())
    cs.register_dead("f:", lambda doc: _true())
    try:
        for _ in range(3):
            assert await asyncio.wait_for(cs.sweep_dead(budget_s=0.05), timeout=2.0) == 0
        assert fetches == ["a:", "f:"], f"a stalled read was re-fetched: {fetches}"
        assert sorted(fetches_map) == ["a:", "f:"], "a stalled page read is untracked"
        await asyncio.wait_for(cs.drain_dead_deletes(), timeout=6.0)
        assert fetches_map == {}, "a drained page read stayed tracked"
    finally:
        release.set()
        await asyncio.sleep(0.05)  # let the abandoned reads finish on the released gate


async def test_a_pending_delete_stays_in_the_shutdown_drain_until_it_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4970216717: after the sweep abandons a cancellation-swallowing delete and
    `drain_dead_deletes` empties its own map, the delete is still a registered deferred
    task: `background.drain_task_sets(timeout_s=0)` stays False (the check
    `provider_barrier.retire_process` relies on) until the delete's wait is released."""
    from server.core import background

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    monkeypatch.setattr(cs, "_sweep_predicates", {})
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "SWEEP_DRAIN_DELETE_S", 0.01)
    monkeypatch.setattr(background, "_registered_tasks", set())
    release = asyncio.Event()
    writes: list[str] = []

    class _Ch:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            return [
                {"key": "f:a", "rev": 1, "by": "x", "gen": "g1", "body": json.dumps({"dead": True})}
            ]

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
            return None

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            while not release.is_set():
                try:
                    await asyncio.shield(release.wait())
                except asyncio.CancelledError:
                    pass  # the driver await swallows the drain's cancel
            writes.append(sql)

    state = cs.KeeperControlState(_Ch())
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    cs.register_dead("f:", lambda doc: _true())
    tracked: list[asyncio.Task[Any]] = []
    try:
        assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=0.05), timeout=1.0) == 0
        assert cs._sweep_deletes, "the sweep did not track the abandoned delete"
        tracked = list(cs._sweep_deletes.values())
        await asyncio.wait_for(cs.drain_dead_deletes(), timeout=2.0)
        assert cs._sweep_deletes == {}, "the drain did not clear its own pending delete map"
        assert writes == []
        assert not await background.drain_task_sets(timeout_s=0), (
            "a still-pending delete vanished from the shutdown drain"
        )
        release.set()
        await asyncio.wait_for(asyncio.gather(*tracked, return_exceptions=True), timeout=1.0)
        await asyncio.sleep(0)
        assert writes, "the released delete did not record its write"
        assert await background.drain_task_sets(timeout_s=0), (
            "the finished delete stayed in the shutdown drain"
        )
    finally:
        release.set()
        if tracked:
            await asyncio.wait_for(asyncio.gather(*tracked, return_exceptions=True), timeout=1.0)


async def test_keeper_create_is_refused_past_the_write_deadline_before_its_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4984195980: `create` checks the write deadline before its first statement, as
    `cas`, `delete_if` and `_revive` do: a create past the deadline sends nothing."""
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    ch = _Ch()
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert ch.sent == [], "an INSERT went out after the write deadline passed"
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    assert await state.create("f:k", {"n": 1}) == 1, "a create before the deadline lands"


async def test_keeper_create_checks_the_write_deadline_on_every_insert_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4984195980: the insert runs under `checked_attempts`, so the client's own
    242 retry is refused once the deadline has passed; the refusal reads back like any other
    insert error (the first attempt may have landed)."""
    from server.core import ch as ch_module
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError

    attempts = 0
    reads = 0

    class _Retrying:
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            nonlocal attempts
            ch_module._check_attempt()  # the first attempt
            attempts += 1
            monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
            ch_module._check_attempt()  # the 242 retry: refused
            attempts += 1

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            nonlocal reads
            reads += 1
            return None

    state = cs.KeeperControlState(_Retrying())
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert attempts == 1, "the retry past the deadline was sent"
    assert reads == 2, "the read before the insert, then the refused retry's read-back"


@pytest.mark.parametrize(
    ("name", "body", "path", "what"),
    [
        ("value", {"v": "a\u0000b"}, "$.v", "string"),
        ("key", {"a\u0000b": 1}, "$['a\\x00b']", "object key"),
        ("nested_value", {"m": {"xs": [{"k": "x\u0000"}]}}, "$.m.xs[0].k", "string"),
        ("nested_key", {"m": {"xs": [{"\u0000k": 1}]}}, "$.m.xs[0]['\\x00k']", "object key"),
        ("list_item", {"xs": ["ok", "\u0000"]}, "$.xs[1]", "string"),
    ],
)
async def test_a_string_with_a_nul_is_refused_before_any_write_on_both_backends(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], path: str, what: str
) -> None:
    """Review 4984229987: KeeperMap stores a NUL in a string and Postgres refuses it
    (SQLSTATE 22P05), so the shared validator refuses it, as a value or as an object key
    at any depth, with the path in the message, before a write on either backend."""
    from server.core import pg_control_state
    from server.core.pg_control_state import PgControlState

    ch = _Ch()
    keeper = cs.KeeperControlState(ch)
    with pytest.raises(ValueError) as err:
        await keeper.create("f:k", body)
    assert path in str(err.value) and "NUL" in str(err.value) and what in str(err.value)
    with pytest.raises(ValueError):
        await keeper.cas("f:k", 1, "g1", body)
    assert ch.sent == []

    sent: list[Any] = []

    async def fetchrow(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        sent.append(args)
        return {"rev": 2}

    monkeypatch.setattr(pg_control_state.pg, "fetchrow", fetchrow)
    pg_store = PgControlState()
    with pytest.raises(ValueError) as pg_err:
        await pg_store.create("f:k", body)
    assert path in str(pg_err.value) and "NUL" in str(pg_err.value)
    with pytest.raises(ValueError):
        await pg_store.cas("f:k", 1, "g1", body)
    assert sent == []

    keys = _Keys()

    async def decide(_cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write(body, "bad")

    with pytest.raises(ValueError) as mutate_err:
        await cs.mutate(keys, "f:k", decide)
    assert path in str(mutate_err.value)
    assert keys.sends == 0


async def test_a_string_without_a_nul_is_still_written() -> None:
    ch = _Ch()
    assert await cs.KeeperControlState(ch).create("f:k", {"v": "a\\u0000b", "k\n": "é"}) == 1
    assert len(ch.sent) == 1


async def test_a_full_predicate_set_parks_the_cursor_before_the_unexamined_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4984195971: with the outstanding predicate set full the key was not judged,
    so the cursor stays at the key before it (as a budget miss leaves it) and the next beat
    examines it once a slot frees, instead of paging past it for the round."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_registry", cs._DEAD)
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_deletes", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    outstanding: dict[str, asyncio.Task[bool]] = {}
    monkeypatch.setattr(cs, "_sweep_predicates", outstanding)
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_PREDICATES", 1)
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(3)]
    judged: list[str] = []
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    async def is_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", is_dead)
    stalled = asyncio.ensure_future(asyncio.Event().wait())  # k0's predicate, still live
    try:
        outstanding["f:k0"] = stalled
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
        assert judged == [], "a key was judged with the predicate set full"
        assert cs._sweep_cursor == (0, "f:k0"), "the cursor paged past the unexamined key"
        outstanding.clear()  # a slot frees
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 2
        assert deleted == ["f:k1", "f:k2"], "the parked key was not examined on the next beat"
    finally:
        stalled.cancel()


async def test_a_full_delete_set_parks_the_cursor_before_the_undeleted_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4984195971: a key confirmed dead that the full outstanding-delete set left
    undeleted keeps the cursor at the key before it, as a budget miss does."""
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_registry", cs._DEAD)
    monkeypatch.setattr(cs, "_sweep_retry", {})
    monkeypatch.setattr(cs, "_sweep_predicates", {})
    monkeypatch.setattr(cs, "_sweep_fetches", {})
    outstanding: dict[tuple[str, int, str], asyncio.Task[bool]] = {}
    monkeypatch.setattr(cs, "_sweep_deletes", outstanding)
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DELETES", 1)
    docs = [cs.Versioned(f"f:k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(2)]
    deleted: list[str] = []

    class _State:
        async def read_prefix(
            self, prefix: str, *, limit: int | None = None, after_key: str | None = None
        ) -> list[cs.Versioned]:
            rows = [doc for doc in docs if after_key is None or doc.key > after_key]
            return rows if limit is None else rows[:limit]

        async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
            deleted.append(key)
            return True

    monkeypatch.setattr(cs, "control_state", lambda _ch=None: _State())
    cs.register_dead("f:", lambda doc: _true())
    stalled = asyncio.ensure_future(asyncio.Event().wait())  # k0's delete, still live
    try:
        outstanding[("f:k0", 1, "g0")] = stalled
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
        assert deleted == []
        assert cs._sweep_cursor == (0, "f:k0"), "the cursor paged past the undeleted dead key"
        outstanding.clear()  # a slot frees
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 1
        assert deleted == ["f:k1"], "the parked dead key was not deleted on the next beat"
    finally:
        stalled.cancel()


class _InterleavedKeeper:
    """A KeeperMap row the test moves as writers act: the create's insert lands, other writers
    delete, revive and delete again, and the insert's answer is lost after all that."""

    def __init__(self, *, retried: bool) -> None:
        self.row: dict[str, Any] | None = None
        self.retried = retried
        self.sent: list[str] = []
        self.revives: list[dict[str, Any]] = []

    def _others(self) -> None:
        assert self.row is not None
        tomb = {"__tombstone__": True}
        self.row = {**self.row, "rev": 2, "body": json.dumps(tomb)}  # writer B deletes
        self.row = {**self.row, "rev": 3, "gen": "gen-b", "by": "by-b", "body": '{"n": "b"}'}
        self.row = {**self.row, "rev": 4, "body": json.dumps(tomb)}  # writer B deletes again

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        from server.core.ch import _check_attempt

        params = dict(params or {})
        self.sent.append(sql)
        if sql == cs.REVIVE:
            assert self.row is not None and self.row["rev"] == params["rev"]
            assert self.row["gen"] == params["old_gen"]
            self.revives.append(params)
            self.row = {
                "key": "f:k",
                "rev": params["rev"] + 1,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }
            return
        assert sql == cs.INSERT
        _check_attempt()
        if self.row is not None:
            raise RuntimeError("Transaction failed (Node exists): Op #0")
        self.row = {
            "key": "f:k",
            "rev": 1,
            "gen": params["gen"],
            "by": params["by"],
            "body": params["body"],
        }
        self._others()
        if self.retried:
            _check_attempt()  # the driver's retry meets the key the first attempt created
            raise RuntimeError("Transaction failed (Node exists): Op #0")
        raise RuntimeError("connection reset")

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


@pytest.mark.parametrize("retried", [False, True], ids=["connection_error", "driver_retry"])
async def test_a_create_whose_insert_landed_and_was_deleted_twice_does_not_revive_the_key(
    retried: bool,
) -> None:
    """Review 4986729947: the insert lands at revision 1, a second writer deletes (2),
    revives (3) and deletes (4), and the insert's answer surfaces as an error. The read-back
    finds a tombstone of another incarnation; the create must not revive it, which would write
    its body a second time and undo their delete."""
    ch = _InterleavedKeeper(retried=retried)
    state = cs.KeeperControlState(ch)
    assert await state.create("f:k", {"n": "a"}) is False
    assert ch.revives == [], "an uncertain insert revived a tombstone it never saw"
    assert ch.row is not None and ch.row["rev"] == 4 and ch.row["gen"] == "gen-b"
    assert is_tombstone_row(ch.row), "the other writer's delete stands"


def is_tombstone_row(row: dict[str, Any]) -> bool:
    return cs.is_tombstone(json.loads(row["body"]))


async def test_a_create_that_decides_again_after_an_uncertain_insert_writes_once() -> None:
    """The decided-again create is a new call: its insert meets the tombstone once and
    revives it from the revision it read, one write on top of the other writer's delete."""
    ch = _InterleavedKeeper(retried=True)
    state = cs.KeeperControlState(ch)

    async def decide(cur: cs.Versioned | None) -> cs.Change[str]:
        assert cur is None
        return cs.write({"n": "a"}, "created")

    done = await cs.mutate(state, "f:k", decide)
    assert done == cs.Done("created", 5)
    assert len(ch.revives) == 1 and ch.revives[0]["rev"] == 4
    assert ch.row is not None and ch.row["rev"] == 5 and ch.row["body"] == '{"n": "a"}'


async def test_a_refused_insert_on_its_one_attempt_revives_the_tombstone_it_found() -> None:
    """`Node exists` on the one attempt sent is an answer: the key was there, this insert
    did not land, and the tombstone read back is the one in the way."""
    ch = _InterleavedKeeper(retried=False)
    ch.row = {
        "key": "f:k",
        "rev": 4,
        "gen": "gen-b",
        "by": "by-b",
        "body": json.dumps({"__tombstone__": True}),
    }
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 5
    assert len(ch.revives) == 1 and ch.revives[0]["rev"] == 4


async def test_a_postgres_create_whose_insert_answer_is_lost_revives_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 4986729947 on Postgres: the insert is one statement, so a lost answer raises
    out of `create` before any read-back or revive; the row another writer deleted, revived
    and deleted again stays as that writer left it."""
    from server.core import pg, pg_control_state
    from server.core.errors import LoomServerError
    from server.core.pg_control_state import PgControlState

    sent: list[str] = []

    async def fetchrow(sql: str, *args: Any, **_kwargs: Any) -> Any:
        sent.append(sql)
        raise LoomServerError("the connection was lost after the insert was sent")

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    with pytest.raises(LoomServerError):
        await PgControlState().create("f:k", {"n": "a"})
    assert sent == [pg_control_state.INSERT], "nothing but the insert was sent"


async def test_a_postgres_create_that_met_a_tombstone_revives_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conflicting insert on Postgres is an answer (`DO NOTHING` returned no row): the
    tombstone read back is the one in the way and the revive is the call's one write."""
    from server.core import pg, pg_control_state
    from server.core.pg_control_state import PgControlState

    sent: list[str] = []

    async def fetchrow(sql: str, *args: Any, **_kwargs: Any) -> Any:
        sent.append(sql)
        if sql == pg_control_state.INSERT:
            return None
        if sql == pg_control_state.REVIVE:
            assert args[1] == 4 and args[2] == "gen-b"
            return {"rev": 5}
        return {"key": "f:k", "rev": 4, "gen": "gen-b", "by": "by-b", "body": cs.TOMBSTONE_BODY}

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    assert await PgControlState().create("f:k", {"n": "a"}) == 5
    assert sent.count(pg_control_state.REVIVE) == 1


_SURROGATE_BODIES = [
    ("value", {"v": "\ud800"}, "$.v", "string"),
    ("low_value", {"v": "a\udfffb"}, "$.v", "string"),
    ("key", {"\ud800": 1}, "$['\\ud800']", "object key"),
    ("nested_value", {"m": {"xs": [{"k": "x\udc00"}]}}, "$.m.xs[0].k", "string"),
    ("nested_key", {"m": {"xs": [{"\udbff": 1}]}}, "$.m.xs[0]['\\udbff']", "object key"),
    ("list_item", {"xs": ["ok", "\ud800"]}, "$.xs[1]", "string"),
    (
        "colliding_pair",
        {chr(0x10000): 1, "\ud800\udc00": 2},
        "$['\\ud800\\udc00']",
        "object key",
    ),
]


@pytest.mark.parametrize(
    ("name", "body", "path", "what"),
    _SURROGATE_BODIES,
    ids=[b[0] for b in _SURROGATE_BODIES],
)
async def test_a_lone_surrogate_is_refused_before_any_write_on_both_backends(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], path: str, what: str
) -> None:
    """Reviews 4986729953 and 4986739532: a lone surrogate has no UTF-8 encoding. Postgres
    refuses it (SQLSTATE 22000) and KeeperMap would store its escape, where two distinct keys
    (`chr(0x10000)` and the pair `"\\ud800\\udc00"`) serialize alike; both stores refuse it
    at any depth, as a value or as a key, with the path in the message, before a write, and
    the fast path does not let it through."""
    from server.core import pg
    from server.core.pg_control_state import PgControlState

    assert cs._fast_body_ok(body) is False, "the fast path accepted a lone surrogate"
    ch = _Ch()
    keeper = cs.KeeperControlState(ch)
    with pytest.raises(ValueError) as err:
        await keeper.create("f:k", body)
    assert path in str(err.value) and "surrogate" in str(err.value) and what in str(err.value)
    with pytest.raises(ValueError):
        await keeper.cas("f:k", 1, "g1", body)
    assert ch.sent == []

    sent: list[Any] = []

    async def fetchrow(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        sent.append(args)
        return {"rev": 2}

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    pg_store = PgControlState()
    with pytest.raises(ValueError) as pg_err:
        await pg_store.create("f:k", body)
    assert path in str(pg_err.value) and "surrogate" in str(pg_err.value)
    with pytest.raises(ValueError):
        await pg_store.cas("f:k", 1, "g1", body)
    assert sent == []

    keys = _Keys()

    async def decide(_cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write(body, "bad")

    with pytest.raises(ValueError) as mutate_err:
        await cs.mutate(keys, "f:k", decide)
    assert path in str(mutate_err.value)
    assert keys.sends == 0


async def test_valid_astral_text_is_accepted_and_sent_on_both_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.core.pg_control_state import PgControlState

    body = {chr(0x10000): "\U0001f600", "é": ["\u00e9", chr(0x10FFFF)]}
    assert cs._fast_body_ok(body) is True
    ch = _Ch()
    assert await cs.KeeperControlState(ch).create("f:k", body) == 1
    assert json.loads(ch.sent[0][1]["body"]) == body

    sent: list[str] = []

    async def fetchrow(sql: str, *args: Any, **_kwargs: Any) -> dict[str, Any]:
        sent.append(args[3])
        return {"rev": 1}

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    assert await PgControlState().create("f:k", body) == 1
    assert json.loads(sent[0]) == body


def test_the_keeper_insert_turns_off_the_servers_keeper_retry() -> None:
    """A server-side retry of a landed create would answer `Node exists`, which `create` reads
    as a key that was already there; the insert must reach Keeper once per client attempt."""
    assert "insert_keeper_max_retries = 0" in cs.INSERT
