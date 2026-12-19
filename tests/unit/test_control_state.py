"""`server.core.control_state`: a key changes by compare-and-set on its revision and
incarnation, and a lost one decides again idempotently.

The statements run against a scripted client (what ClickHouse answers to each), the loop
against an in-memory key with the revision and incarnation check a Keeper key has. The same
promises hold on a real Keeper in `tests/integration/test_control_state_live_ch.py`.
"""

from __future__ import annotations

import json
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
