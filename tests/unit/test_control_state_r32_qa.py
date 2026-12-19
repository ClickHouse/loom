"""R32 QA probes: the rest of the Keeper `create` state machine, and surrogate refusal.

Independent of the fixer's tests. The scripted Keeper below calls the client's own
per-attempt check (`server.core.ch._check_attempt`) before each send, as the real client
does, so `create` counts attempts the way it does in production.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core import control_state as cs
from server.core import write_deadline
from server.core.errors import RequestDeadlineError

TOMB = json.dumps({"__tombstone__": True})
EXISTS = "Transaction failed (Node exists): Op #0"


class _Keeper:
    """One KeeperMap row. `script` is the list of outcomes of successive INSERT attempts:
    `land` (row written, then the answer is an error `then`), `exists` (Node exists, no
    write), `err` (a transient error, nothing written), `deadline` (the attempt check
    refuses), `ok` (written, answered).

    `row` is there from the first read (`create` finds it before it sends anything). `late`
    is a row a foreign writer puts in between `create`'s first read, which finds no key, and
    the first attempt it sends: it is in place when that attempt is checked."""

    def __init__(
        self,
        script: list[str],
        row: dict[str, Any] | None = None,
        late: dict[str, Any] | None = None,
    ) -> None:
        self.script = list(script)
        self.row = row
        self.late = late
        self.sent: list[str] = []
        self.revives: list[dict[str, Any]] = []
        self.after_land: Any = None

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        from server.core.ch import _check_attempt

        params = dict(params or {})
        if sql == cs.REVIVE:
            self.sent.append(sql)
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
        while True:
            step = self.script.pop(0)
            if step == "deadline":
                _check_attempt()  # raises RequestDeadlineError when the test set it so
                raise AssertionError("the attempt check did not refuse")
            _check_attempt()
            self.sent.append(sql)
            if self.late is not None:
                self.row, self.late = self.late, None
            if step == "err":
                if self.script:  # a transient error: the client retries
                    continue
                raise ConnectionError("connection reset")
            if step == "exists" or self.row is not None and step in ("ok", "land"):
                raise RuntimeError(EXISTS)
            self.row = {
                "key": "f:k",
                "rev": 1,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }
            if step == "land":
                if self.after_land is not None:
                    self.after_land(self)
                # the answer is lost; the driver retries when the script says so
                if self.script:
                    continue
                raise ConnectionError("the answer was lost")
            return

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


def _live_row(gen: str = "gen-x") -> dict[str, Any]:
    return {"key": "f:k", "rev": 7, "gen": gen, "by": "by-x", "body": '{"n": "x"}'}


def _tomb_row(rev: int = 4) -> dict[str, Any]:
    return {"key": "f:k", "rev": rev, "gen": "gen-t", "by": "by-t", "body": TOMB}


# ----- (1) lost answer with no interleaving: the create returns the row it wrote -----


async def test_a_lost_answer_with_nothing_else_written_returns_revision_one() -> None:
    ch = _Keeper(["land"])
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 1
    assert ch.revives == []


async def test_a_lost_answer_whose_retry_meets_node_exists_returns_revision_one() -> None:
    """Driver retry: the first attempt landed and its answer was lost, the retry's `Node
    exists` is for our own row (at our gen)."""
    ch = _Keeper(["land", "exists"])
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 1
    assert ch.revives == []


async def test_a_lost_answer_returns_one_even_after_a_later_cas_moved_the_body() -> None:
    ch = _Keeper(["land", "exists"])

    def cas_moves(k: _Keeper) -> None:
        assert k.row is not None
        k.row = {**k.row, "rev": 2, "body": '{"n": "moved"}'}  # gen is kept by a cas

    ch.after_land = cas_moves
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 1
    assert ch.revives == []


async def test_a_lost_answer_whose_row_was_deleted_by_a_cas_only_still_returns_one() -> None:
    """A delete keeps the gen: a tombstone at this call's gen is still our insert."""
    ch = _Keeper(["land", "exists"])

    def delete(k: _Keeper) -> None:
        assert k.row is not None
        k.row = {**k.row, "rev": 2, "body": TOMB}

    ch.after_land = delete
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 1
    assert ch.revives == []


# ----- (2) `Node exists` on a first attempt: a refusal is an answer -----


async def test_a_live_key_read_first_answers_false_and_sends_nothing() -> None:
    ch = _Keeper(["exists"], row=_live_row())
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == []


async def test_a_tombstone_read_first_is_revived_in_one_conditional_write() -> None:
    ch = _Keeper(["exists"], row=_tomb_row(4))
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 5
    assert len(ch.revives) == 1 and ch.revives[0]["rev"] == 4
    assert ch.sent == [cs.REVIVE]
    assert ch.row is not None and ch.row["body"] == '{"n": "a"}'


async def test_node_exists_on_the_one_attempt_over_a_live_key_that_appeared_answers_false() -> None:
    """The first read finds no key; a foreign writer's live key is there when the insert is
    sent, which answers `Node exists`: the create answers False."""
    ch = _Keeper(["exists"], late=_live_row())
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == [cs.INSERT]


async def test_node_exists_on_the_one_attempt_over_a_tombstone_that_appeared_is_not_revived() -> (
    None
):
    """The first read finds no key; a foreign tombstone is there when the insert is sent.
    One attempt was sent and refused, but this call cannot prove its insert did not land, so
    it does not revive: the next create reads the tombstone first and revives it."""
    ch = _Keeper(["exists"], late=_tomb_row(4))
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == [cs.INSERT]


async def test_node_exists_with_no_row_read_back_answers_false() -> None:
    """The key vanished between the refusal and the read-back (a row KeeperMap can drop):
    `Node exists` is not raised, the create answers False and `mutate` decides again."""
    ch = _Keeper(["exists"], row=_live_row())

    async def gone(sql: str, params: dict[str, Any] | None = None) -> Any:
        return None

    ch.query_one = gone  # type: ignore[method-assign]
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False


async def test_an_error_that_is_not_node_exists_and_no_row_is_raised() -> None:
    ch = _Keeper(["err"])
    ch.row = None
    with pytest.raises(ConnectionError):
        await cs.KeeperControlState(ch).create("f:k", {"n": "a"})


async def test_a_transient_error_then_node_exists_over_a_foreign_tombstone_is_not_revived() -> None:
    """A transient error on attempt 1 (nothing written, but the client cannot know), the
    retry meets a tombstone: two attempts were sent, so the refusal is uncertain and the
    tombstone is not revived by this call (the next `mutate` pass does it)."""
    ch = _Keeper(["err", "exists"], late=_tomb_row(4))
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == [cs.INSERT, cs.INSERT]


async def test_the_decided_again_create_revives_a_foreign_tombstone_in_one_write() -> None:
    ch = _Keeper(["err", "exists"], late=_tomb_row(4))

    async def decide(cur: cs.Versioned | None) -> cs.Change[str]:
        return cs.write({"n": "a"}, "w") if cur is None else cs.keep("w")

    done = await cs.mutate(cs.KeeperControlState(ch), "f:k", decide)
    assert done == cs.Done("w", 5)
    # the first create sent two inserts and was refused; the decided-again create read the
    # tombstone first and revived it in one write
    assert ch.sent == [cs.INSERT, cs.INSERT, cs.REVIVE]
    assert len(ch.revives) == 1


# ----- (3) a 242 retry after the deadline -----


def _deadline_after(monkeypatch: pytest.MonkeyPatch, sends: int) -> None:
    """The write deadline holds for the first `sends` attempts and passes after."""
    state = {"n": 0}
    real = write_deadline.check

    def left() -> float:
        return 100.0 if state["n"] <= sends else -1.0

    def check(what: str) -> None:
        state["n"] += 1
        real(what)

    monkeypatch.setattr(write_deadline, "left_s", left)
    monkeypatch.setattr(write_deadline, "check", check)


async def test_a_242_retry_after_the_deadline_with_nothing_landed_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attempt 1 is refused by the server (242), nothing landed; the retry is refused by the
    deadline. No row: the deadline error is raised, not swallowed."""
    # create's own pre-check (1), attempt 1's check (2) pass; attempt 2's check (3) refuses
    _deadline_after(monkeypatch, 2)
    ch = _Keeper(["err", "deadline"])
    with pytest.raises(RequestDeadlineError):
        await cs.KeeperControlState(ch).create("f:k", {"n": "a"})
    assert ch.revives == []


async def test_a_242_retry_after_the_deadline_reads_back_a_landed_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _deadline_after(monkeypatch, 2)
    ch = _Keeper(["land", "deadline"])
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) == 1
    assert ch.revives == []


async def test_a_242_retry_after_the_deadline_over_a_foreign_tombstone_revives_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _deadline_after(monkeypatch, 2)
    ch = _Keeper(["err", "deadline"], late=_tomb_row(4))
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == [cs.INSERT]


async def test_a_deadline_that_passes_between_the_read_and_the_revive_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read finds a tombstone; the deadline passes right after that read, before
    the revive: `_revive`'s own check refuses and nothing is sent."""
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    ch = _Keeper(["exists"], row=_tomb_row(4))
    read = ch.query_one

    async def read_then_expire(sql: str, params: dict[str, Any] | None = None) -> Any:
        row = await read(sql, params)
        monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
        return row

    ch.query_one = read_then_expire  # type: ignore[method-assign]
    with pytest.raises(RequestDeadlineError):
        await cs.KeeperControlState(ch).create("f:k", {"n": "a"})
    assert ch.revives == [] and ch.sent == []


# ----- (4) lone surrogates: the validator path and the fast path -----

_BAD = [
    "\ud800",
    "\udfff",
    "\udbff",
    "\udc00",
    "a\ud83dz",  # the high half of a pair alone
    "\ude00\ud83d",  # the halves in the wrong order are two lone surrogates
    "é\ud800é",  # non-ASCII text around it
    "\ud83d\ud83d",
]


def _wrap(s: str) -> list[tuple[str, Any]]:
    deep: Any = {"leaf": s}
    for _ in range(40):
        deep = {"d": [deep]}
    return [
        ("value", {"v": s}),
        ("key", {s: 1}),
        ("list", {"xs": [1, s]}),
        ("list_in_list", {"xs": [[s]]}),
        ("dict_in_list", {"xs": [{"k": s}]}),
        ("key_in_list", {"xs": [{s: 1}]}),
        ("deep", deep),
        ("with_slow_float", {"f": -0.0, "v": s}),  # the body goes through the slow path anyway
        ("with_big_float", {"f": 1e20, "k": {s: 1}}),
    ]


@pytest.mark.parametrize("s", _BAD, ids=[ascii(b) for b in _BAD])
async def test_every_lone_surrogate_shape_is_refused_on_both_paths(s: str) -> None:
    for name, body in _wrap(s):
        assert cs._fast_body_ok(body) is False, name
        with pytest.raises(ValueError, match="surrogate"):
            cs._validate_body(body)
        with pytest.raises(ValueError, match="surrogate"):
            cs._body_text(body)
        with pytest.raises(ValueError, match="surrogate"):
            cs._body_jsonb_text(body)


async def test_a_str_subclass_with_a_lone_surrogate_is_refused() -> None:
    class S(str):
        pass

    for body in ({"v": S("\ud800")}, {S("\ud800"): 1}, {"xs": [S("\ud800")]}):
        assert cs._fast_body_ok(body) is False
        with pytest.raises(ValueError, match="surrogate"):
            cs._body_text(body)


_GOOD = [
    "\ud7ff",  # the last code point before the surrogate block
    "\ue000",  # the first one after
    "\uffff",
    "\ufffe",
    chr(0x10000),
    chr(0x10FFFF),
    "\U0001f600",
    "é",
    "日本語",
]


@pytest.mark.parametrize("s", _GOOD, ids=[ascii(g) for g in _GOOD])
async def test_valid_text_next_to_the_surrogate_block_is_accepted_on_both_paths(s: str) -> None:
    for name, body in _wrap(s):
        if name in ("with_slow_float", "with_big_float"):
            continue
        assert cs._fast_body_ok(body) is True, name
        assert json.loads(cs._body_text(body)) is not None
        assert json.loads(cs._body_jsonb_text(body)) is not None
    slow = {"f": -0.0, "v": s, s: [s]}
    assert cs._fast_body_ok(slow) is False  # -0.0 sends it down the validator path
    text = cs._body_text(slow)
    assert json.loads(text) == {"f": 0.0, "v": s, s: [s]}
    assert json.loads(cs._body_jsonb_text(slow)) == {"f": 0.0, "v": s, s: [s]}


async def test_a_pair_written_as_two_escapes_in_json_text_is_one_valid_character() -> None:
    """A body read back from storage holds the real astral character; JSON text that spells
    it as a surrogate pair parses to it, so the stored form never holds a lone surrogate."""
    body = json.loads('{"\\ud83d\\ude00": "\\ud83d\\ude00"}')
    assert body == {"\U0001f600": "\U0001f600"}
    assert cs._fast_body_ok(body) is True


async def test_a_surrogate_is_refused_before_a_keeper_cas_and_a_mutate_write() -> None:
    ch = _Keeper([])
    state = cs.KeeperControlState(ch)
    with pytest.raises(ValueError, match="surrogate"):
        await state.cas("f:k", 1, "g", {"a": {"\ud800": 1}})
    assert ch.sent == []
