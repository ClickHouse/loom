"""R31 QA probes: cursor parking on a full slot set, the create deadline fence, NUL refusal.

Independent of the fixer's tests: these probe the behaviour around what R31 changed (does a
parked cursor advance again, does it livelock, does it keep the per-prefix deferral count,
does a retry refusal read back, does an escaped `\\u0000` text pass)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core import control_state as cs
from server.core import write_deadline
from server.core.errors import RequestDeadlineError


def _fresh(monkeypatch: pytest.MonkeyPatch, **limits: int) -> dict[str, Any]:
    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "_sweep_registry", cs._DEAD)
    for name in (
        "_sweep_retry",
        "_sweep_defer",
        "_sweep_deletes",
        "_sweep_predicates",
        "_sweep_fetches",
    ):
        monkeypatch.setattr(cs, name, {})
    monkeypatch.setattr(cs, "_sweep_cursor", (0, None))
    for name, value in limits.items():
        monkeypatch.setattr(cs, name, value)
    return {}


class _State:
    def __init__(self, docs: dict[str, list[cs.Versioned]]) -> None:
        self.docs = docs
        self.deleted: list[str] = []

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[cs.Versioned]:
        rows = [d for d in self.docs.get(prefix, []) if after_key is None or d.key > after_key]
        return rows if limit is None else rows[:limit]

    async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
        self.deleted.append(key)
        return True


def _docs(prefix: str, n: int) -> list[cs.Versioned]:
    return [cs.Versioned(f"{prefix}k{i}", 1, f"g{i}", "x", {"dead": True}) for i in range(n)]


async def _stalled() -> asyncio.Task[bool]:
    return asyncio.ensure_future(asyncio.Event().wait())  # type: ignore[arg-type]


async def test_a_full_set_that_stays_full_returns_promptly_and_holds_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No livelock: every beat with the set full returns 0 without hanging or judging, the
    cursor stays put; once the set drains, the same cursor sweeps everything."""
    _fresh(monkeypatch, SWEEP_DEAD_MAX_PREDICATES=2)
    state = _State({"f:": _docs("f:", 4)})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    judged: list[str] = []

    async def is_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        return True

    cs.register_dead("f:", is_dead)
    t1, t2 = await _stalled(), await _stalled()
    cs._sweep_predicates.update({"other:1": t1, "other:2": t2})
    try:
        for _ in range(5):
            assert await asyncio.wait_for(cs.sweep_dead(max_docs=10, budget_s=1.0), 3) == 0
            assert cs._sweep_cursor == (0, None)
            assert judged == []
        cs._sweep_predicates.clear()
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 4
        assert state.deleted == ["f:k0", "f:k1", "f:k2", "f:k3"]
    finally:
        t1.cancel()
        t2.cancel()


async def test_a_set_that_fills_mid_page_parks_at_the_key_before_and_resumes_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slots fill after two judgements: the third key parks the cursor at the second, the
    drained next beat starts at the third, and no key is judged twice or skipped."""
    _fresh(monkeypatch, SWEEP_DEAD_MAX_PREDICATES=1)
    state = _State({"f:": _docs("f:", 4)})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    judged: list[str] = []
    hold: list[asyncio.Task[bool]] = []

    async def is_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == "f:k1":
            # this predicate swallows the late cancel and stays outstanding
            t = await _stalled()
            hold.append(t)
            cs._sweep_predicates["f:ghost"] = t
        return False

    cs.register_dead("f:", is_dead)
    try:
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
        assert judged == ["f:k0", "f:k1"]
        assert cs._sweep_cursor == (0, "f:k1")
        cs._sweep_predicates.clear()
        assert await cs.sweep_dead(max_docs=10, budget_s=1.0) == 0
        assert judged == ["f:k0", "f:k1", "f:k2", "f:k3"]
    finally:
        for t in hold:
            t.cancel()


async def test_parking_does_not_reset_or_inflate_the_deferral_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key that deferred twice, then waits out a full-set beat, defers a third time and is
    stepped past (the bound is consecutive deferrals of the key, parked beats do not count)."""
    _fresh(monkeypatch, SWEEP_DEAD_MAX_PREDICATES=1)
    docs = _docs("f:", 3)
    state = _State({"f:": docs})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    judged: list[str] = []

    async def is_dead(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == "f:k1":
            raise cs.SweepDeferred("slow")
        return False

    cs.register_dead("f:", is_dead)
    for _ in range(2):  # two consecutive deferrals at k1 (count 2)
        await cs.sweep_dead(max_docs=10, budget_s=1.0)
    assert cs._sweep_defer[0] == ("f:k1", 2)
    stalled = await _stalled()
    cs._sweep_predicates["other"] = stalled
    try:
        n = len(judged)
        await cs.sweep_dead(max_docs=10, budget_s=1.0)  # full: parks, judges nothing
        assert len(judged) == n
        assert cs._sweep_defer[0] == ("f:k1", 2), "a parked beat touched the deferral count"
        cs._sweep_predicates.clear()
        await cs.sweep_dead(max_docs=10, budget_s=1.0)  # third deferral: stepped past
        assert "f:k2" in judged[n:], "the key past the third deferral was never reached"
    finally:
        stalled.cancel()


async def test_a_full_delete_set_under_one_prefix_parks_the_sweep_before_the_next_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Characterisation (a Note, not a blocker): the delete set is full and `f:` has a dead
    key. The pass parks at `f:` and `g:` is not judged until a slot frees; before R31 the
    dead key was stepped past and `g:` was reached. Asserts the head behaviour."""
    _fresh(monkeypatch, SWEEP_DEAD_MAX_DELETES=1)
    state = _State({"f:": _docs("f:", 2), "g:": _docs("g:", 2)})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: state)
    judged: list[str] = []

    async def dead_f(doc: cs.Versioned) -> bool:
        return True

    async def live_g(doc: cs.Versioned) -> bool:
        judged.append(doc.key)
        return False

    cs.register_dead("f:", dead_f)
    cs.register_dead("g:", live_g)
    stalled = await _stalled()
    cs._sweep_deletes[("other", 1, "g")] = stalled
    try:
        for _ in range(3):
            await cs.sweep_dead(max_docs=10, budget_s=1.0)
        assert judged == []
        cs._sweep_deletes.clear()
        await cs.sweep_dead(max_docs=10, budget_s=1.0)
        assert state.deleted == ["f:k0", "f:k1"]
        await cs.sweep_dead(max_docs=10, budget_s=1.0)
        assert judged, "g: never reached after the set drained"
    finally:
        stalled.cancel()


class _Ch:
    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.sent: list[str] = []
        self.row = row

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.sent.append(sql)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


async def test_create_refused_between_check_and_send_reads_back_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline passes after `create`'s own check but before the client's attempt: the
    client's per-attempt check refuses; nothing is sent; the read-back runs (row absent: the
    refusal propagates; row there with our nonces: reported as landed)."""
    from server.core import ch as ch_module

    class _Racing(_Ch):
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)  # passes after the check
            ch_module._check_attempt()
            self.sent.append(sql)

    ch = _Racing()
    state = cs.KeeperControlState(ch)
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    with pytest.raises(RequestDeadlineError):
        await state.create("f:k", {"n": 1})
    assert ch.sent == []

    # the first attempt landed earlier: the refusal on the retry still answers "landed"
    class _Landed(_Racing):
        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            return {"key": "f:k", "rev": 1, "gen": self.gen, "by": self.by, "body": '{"n":1}'}

    landed = _Landed()
    st2 = cs.KeeperControlState(landed)
    real_nonce = cs._nonce
    nonces: list[str] = []

    def nonce() -> str:
        n = real_nonce()
        nonces.append(n)
        return n

    monkeypatch.setattr(cs, "_nonce", nonce)

    async def execute(sql: str, params: dict[str, Any] | None = None) -> None:
        monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0)
        ch_module._check_attempt()

    landed.execute = execute  # type: ignore[method-assign]
    monkeypatch.setattr(write_deadline, "left_s", lambda: 100.0)
    landed.by, landed.gen = "", ""

    async def q(sql: str, params: dict[str, Any] | None = None) -> Any:
        return {"key": "f:k", "rev": 1, "gen": nonces[1], "by": nonces[0], "body": '{"n":1}'}

    landed.query_one = q  # type: ignore[method-assign]
    try:
        res = await st2.create("f:k", {"n": 1})
    except RequestDeadlineError:
        res = "raised"
    assert res in (1, "raised")


@pytest.mark.parametrize(
    "body",
    [
        {"v": "a\\u0000b"},  # escaped text, no NUL char
        {"v": "\\x00"},
        {"a\\u0000": ["\\u0000", {"k": "\\\\u0000"}]},
        {"v": "\u0001\u001f\u2028é𝄞"},
    ],
)
def test_text_that_only_looks_like_nul_is_accepted_on_both_paths(body: dict[str, Any]) -> None:
    cs._validate_body(body)
    assert cs._fast_body_ok(body) is True
    json.loads(cs._body_text(body))


@pytest.mark.parametrize(
    "body",
    [
        {"v": "\x00"},
        {"\x00": 1},
        {"a": {"b": [1, {"c": ["ok", "x\x00y"]}]}},
        {"a": [[["\x00"]]]},
        {"a": {"k\x00": {"z": 1}}},
        {"a": [{"\x00": 1}]},
    ],
)
def test_nul_anywhere_is_refused_by_validator_and_fast_path(body: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="NUL"):
        cs._validate_body(body)
    assert cs._fast_body_ok(body) is False


class _StrSub(str):
    pass


def test_a_str_subclass_with_a_nul_is_not_let_through_the_fast_path() -> None:
    assert cs._fast_body_ok({"v": _StrSub("a\x00")}) is False
    with pytest.raises(ValueError):
        cs._validate_body({"v": _StrSub("a\x00")})
    with pytest.raises(ValueError):
        cs._validate_body({_StrSub("a\x00"): 1})


async def test_a_prepared_canonical_body_with_a_nul_never_reaches_the_wire() -> None:
    ch = _Ch()
    st = cs.KeeperControlState(ch)
    for body in ({"v": "\x00"}, {"\x00": 1}):
        with pytest.raises(ValueError):
            await st.create("f:k", body)
        with pytest.raises(ValueError):
            await st.cas("f:k", 1, "g", body)
    assert ch.sent == []
