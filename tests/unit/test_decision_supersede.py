"""decision.record `supersedes` over stubbed stores: which named decisions retire behind
the new one, how each other key is answered, and the refusals before and after the
write. The record's close is in test_decision_retirement.py (clickhouse-local)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decision_supersede as ds
from server.memory.app import decisions as svc
from tests.unit.decision_inputs import record_input

_NEW = svc.decision_key("deploy", "Roll back or hotfix the 26.5 image?")
_D = svc.decision_key("deploy", "Ship the hotfix on Fridays?")
_E = svc.decision_key("deploy", "Pin the base image?")
_F = svc.decision_key("deploy", "Canary every release?")
_NEW_ID = "new-row"


def _row(mid: str, key: str, *, user: str = "-", session: str = "-", **kw: Any) -> dict:
    return {
        "memory_id": mid,
        "namespace": "n",
        "agent": "claude",
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "memory_type": "decision",
        "value": f"text of {mid}",
        "pinned": 0,
        "tags": [],
        **kw,
    }


class _World:
    """The stores supersede_keys reads and writes: the live rows (each as written), which
    of them are locked, the standing of the successor each would retire behind, and what
    was retired, recorded and closed."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.locked: set[str] = set()
        self.behind: dict[str, float] = {}
        self.retired: list[str] = []
        self.planned: list[dict] = []
        self.settled: list[dict] = []
        self.kept: list[dict] = []
        self.closed: list[tuple[list[str], str]] = []
        self.fail = False
        self.scope_refused = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    from server.memory import store
    from server.memory.app import key_supersession
    from server.memory.app import standing as row_standing
    from server.memory.domain import lock

    w = _World([])

    def scope() -> Any:
        if w.scope_refused:
            raise AuthInsufficientError("the token's scope does not resolve")
        return WHOLE_NAMESPACE

    async def live_rows(org, namespace, keys, *, ch, scope):
        return [dict(r) for r in w.rows if r["memory_key"] in keys]

    async def behind(org, namespace, victims, *, ch=None, known=()):
        assert all(v["superseded_by"] == _NEW_ID for v in victims)
        return {v["memory_id"]: w.behind.get(v["memory_id"], 0.5) for v in victims}

    async def owe(*, org, namespace, victims, reason, agent=""):
        assert reason == "decision_supersedes"
        w.planned = list(victims)
        return "intent"

    async def supersede(org, victims, *, namespace, ch=None, skip=None, strong=False, **kw):
        assert strong, "the retirement reads read-your-writes"
        if w.fail:
            raise RuntimeError("insert failed")
        stored = {r["memory_id"]: r for r in w.rows}
        heads = [
            SimpleNamespace(
                memory_id=v["memory_id"],
                status="active",
                pinned=bool(stored[v["memory_id"]]["pinned"]),
                source_class=stored[v["memory_id"]].get("source_class", "asserted"),
                version=1,
            )
            for v in victims
        ]
        written = [h for h in heads if not skip(h)]
        w.retired += [h.memory_id for h in written]
        kw["on_written"]([{"memory_id": h.memory_id, "version": 2} for h in written])
        return len(written)

    async def settle(*, org, namespace, retired, reason, follows, agent="", intent=None):
        assert reason == "decision_supersedes" and intent == "intent"
        w.settled = list(retired)

    async def refuse(*, org, namespace, kept, path):
        w.kept = list(kept)

    async def close(org, namespace, keys, *, schema, version, status="tombstoned", ch=None):
        assert schema == "decision"
        w.closed.append((list(keys), status))

    monkeypatch.setattr(ds, "request_scope", scope)
    monkeypatch.setattr(ds, "get_client", lambda: object())
    monkeypatch.setattr(key_supersession, "live_rows", live_rows)
    monkeypatch.setattr(row_standing, "behind", behind)
    monkeypatch.setattr(lock, "refuses_retirement", lambda row: row.memory_id in w.locked)
    monkeypatch.setattr(ds, "owe_retirements", owe)
    monkeypatch.setattr(store, "supersede_duplicates", supersede)
    monkeypatch.setattr(ds, "settle_retirements", settle)
    monkeypatch.setattr(ds, "refuse_outranked", refuse)
    monkeypatch.setattr(ds, "tombstone_kind_records", close)
    return w


async def _supersede(*keys: str, user_id: str = "u1", session_id: str = "s1") -> ds.SupersedeResult:
    inp = record_input(supersedes=list(keys), user_id=user_id, session_id=session_id)
    return await ds.supersede_keys(inp, new_key=_NEW, new_memory_id=_NEW_ID, follows=[])


def _skipped(result: ds.SupersedeResult) -> dict[str, tuple[str, str]]:
    return {s.key: (s.reason, s.message) for s in result.skipped}


async def test_team_and_own_rows_retire_others_are_not_permitted(world: _World) -> None:
    world.rows = [
        _row("team-d", _D),
        _row("own-d", _D, user="u1"),
        _row("own-d-no-session", _D, user="u1", session=""),
        _row("team-e", _E),
        _row("other-e", _E, user="u2"),
        _row("own-other-session-f", _F, user="u1", session="s2"),
    ]
    result = await _supersede(_D, _E, _F)
    assert sorted(world.retired) == ["own-d", "own-d-no-session", "team-d", "team-e"]
    assert all(v["superseded_by_key"] == _NEW for v in world.settled)
    # The key still holds another person's row (or the caller's from another session):
    # it is not superseded, so its record stays open.
    assert result.superseded_keys == [_D]
    assert _skipped(result) == {
        _E: ("not_permitted", ds._OTHERS),
        _F: ("not_permitted", ds._OTHERS),
    }
    assert world.closed == [([_D], "superseded")]


async def test_unknown_for_unreadable_absent_and_malformed_keys(world: _World) -> None:
    # The read scope keeps another person's private row out of `live_rows` altogether:
    # the key reads as one that holds nothing.
    result = await _supersede(_D, "not-a-key", "decision:0123")
    unknown = ("unknown", "no live decision you can read at this key in n")
    assert _skipped(result) == dict.fromkeys([_D, "not-a-key", "decision:0123"], unknown)
    assert result.superseded_keys == [] and world.retired == [] and world.closed == []


async def test_a_scope_that_does_not_resolve_answers_every_key_unknown(world: _World) -> None:
    world.rows = [_row("team-d", _D)]
    world.scope_refused = True
    result = await _supersede(_D)
    assert [s.reason for s in result.skipped] == ["unknown"] and world.retired == []


async def test_a_memory_row_of_another_type_at_the_key_is_no_decision(world: _World) -> None:
    world.rows = [_row("note", _D, memory_type="semantic")]
    result = await _supersede(_D)
    assert [s.reason for s in result.skipped] == ["unknown"] and world.retired == []


async def test_same_key_and_dedupe(world: _World) -> None:
    world.rows = [_row("team-d", _D), _row("new-row", _NEW)]
    result = await _supersede(_NEW, _D, f" {_D} ")
    assert result.superseded_keys == [_D]
    assert _skipped(result) == {_NEW: ("same_key", ds._SAME)}
    assert world.retired == ["team-d"]


async def test_pinned_row_is_not_permitted_with_the_unpin_message(world: _World) -> None:
    world.rows = [
        _row("pinned-d", _D, pinned=1),
        _row("team-d", _D),
        _row("locked-e", _E),
        _row("trusted-f", _F, source_class="asserted"),
    ]
    world.locked = {"locked-e"}
    world.behind = {"trusted-f": -1.0}  # the new decision stands below the row it names
    result = await _supersede(_D, _E, _F)
    # A pinned row is never planned; a locked one is refused at the write, an outranked
    # one goes to review beside the new decision.
    assert {v["memory_id"] for v in world.planned} == {"team-d", "locked-e", "trusted-f"}
    assert world.retired == ["team-d"]
    assert [k["memory_id"] for k in world.kept] == ["trusted-f"]
    assert _skipped(result) == {
        _D: ("not_permitted", ds._PINNED_OR_LOCKED),
        _E: ("not_permitted", ds._PINNED_OR_LOCKED),
        _F: ("not_permitted", ds._OUTRANKED),
    }
    assert "memory.unpin" in ds._PINNED_OR_LOCKED
    assert result.superseded_keys == [] and world.closed == []


async def test_proposed_with_supersedes_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import decision as h

    async def no_write(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a refused call writes nothing")

    monkeypatch.setattr(h, "_record", no_write)
    monkeypatch.setattr(h, "active_record", no_write)
    with pytest.raises(ValidationError) as refused:
        await h.handle_decision_record(record_input(stage="proposed", supersedes=[_D]))
    assert refused.value.extra["reason"] == "supersedes_proposed"
    assert "stage decided" in refused.value.message


async def test_supersede_failure_names_the_recorded_key(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import decision as h

    followed: list[Any] = []
    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: followed.append(kw))
    world.rows = [_row("team-d", _D)]
    world.fail = True
    written = h.WrittenDecision(record_id="rec-1", memory_id=_NEW_ID)
    with pytest.raises(BackendUnavailableError) as failed:
        await h._supersede(record_input(supersedes=[_D]), _NEW, written)
    message = failed.value.message
    assert f"decision {_NEW} is recorded" in message and _D in message
    assert "call decision.record again with the same fields" in message
    # What did retire before the failure is still followed.
    assert [kw["op"] for kw in followed] == ["decision.record"]
    assert world.closed == []
