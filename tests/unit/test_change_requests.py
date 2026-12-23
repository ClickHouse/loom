"""What a refused agent asks a person to change: the call a refusal offers, the identity
of an asked change, and when one waits or is settled (`server.memory.domain.change_requests`,
`server.memory.app.change_requests`)."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.app import change_requests as app
from server.memory.domain import change_requests as domain
from server.memory.domain import protection
from server.memory.domain.protection import (
    AGENT,
    MemoryProtectedError,
    RefusedChange,
    enforce_protection,
)
from server.memory.store import build_memory_version_row, protection_gate
from server.memory.store import change_requests as store
from server.memory.store.rows import MemoryRow, identity_key
from server.observability import invocation
from tests.unit.schema_ddl import columns

_AT = datetime(2026, 12, 3, 9, 30)
_HELD = "no deploys on Fridays"
_NEW = "no deploys on Fridays after 14:00 UTC"
_MID = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a10"
# above 2^53, where a JavaScript number rounds
_VERSION = 1_796_000_000_123_456_789


def _head(**over: Any) -> MemoryRow:
    value = over.pop("value", _HELD)
    return MemoryRow(
        **{
            "org": "o",
            "namespace": "n",
            "agent": "ann",
            "user_id": "-",
            "session_id": "-",
            "memory_id": _MID,
            "memory_key": "deploy/freeze",
            "memory_type": "semantic",
            "value": value,
            "content_sha256": sha256_value(value),
            "confidence": 1.0,
            "version": _VERSION,
            "pinned": True,
            "created_at": _AT,
            "expires_at": None,
            **over,
        }
    )


def _refused(head: MemoryRow, value: str) -> MemoryProtectedError:
    """The refusal of an agent's version of `head` that says `value`."""
    row = build_memory_version_row(
        head, value=json.dumps(value), content_sha256=sha256_value(value)
    )
    with pytest.raises(MemoryProtectedError) as refused:
        enforce_protection([row], {identity_key(row): head}, protection=frozenset({("o", "n")}))
    return refused.value


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """An agent's call over MCP on a fleet that holds requests; the rows of the memory."""
    rows: list[dict[str, Any]] = []

    async def ready(_migration: int) -> bool:
        return True

    async def for_memory(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(app, "fleet_at_cached", ready)
    monkeypatch.setattr(store, "for_memory", for_memory)
    monkeypatch.setattr(invocation, "call_transport", lambda: "mcp")
    return rows


def _ask(fingerprint: str, requester: str = "r1", **over: Any) -> dict[str, Any]:
    return {
        "fingerprint": fingerprint,
        "requester": requester,
        "asked_agent": "bot",
        "asked_at": _AT,
        "state": "open",
        "decided_at": None,
        **over,
    }


def _decided(fingerprint: str, state: str, at: datetime = _AT) -> dict[str, Any]:
    return _ask(fingerprint, "", state=state, decided_at=at)


# ---- the call a refusal offers --------------------------------------------------------


async def test_next_is_bound_to_the_version_read(asked: list[dict[str, Any]]) -> None:
    refusal = _refused(_head(), _NEW)
    async with _leaving(refusal):
        pass
    detail = refusal.to_detail()
    assert detail["next"] == {
        "op": "memory.suggest_change",
        "arguments": {
            "org": "o",
            "namespace": "n",
            "memory_id": _MID,
            "action": "text",
            "value": _NEW,
            "if_version": str(_VERSION),
        },
    }
    app.SuggestChangeInput(**detail["next"]["arguments"])  # accepted as it stands
    assert (
        detail["message"]
        == str(refusal)
        == (
            "`deploy/freeze` is protected and was not changed: it is pinned, and in this namespace "
            "only a person can change it. Keep following it. If it is wrong or out of date, tell the "
            "user what you would change, or send `next`, which puts your text in Review for a person "
            "to decide. Do not save your version under another key."
        )
    )
    assert _NEW not in str(refusal) and _NEW not in repr(refusal.change)


class _leaving:
    """The block a commit runs in: the refusal leaves it, counted and explained."""

    def __init__(self, refusal: MemoryProtectedError) -> None:
        self.refusal = refusal

    async def __aenter__(self) -> None:
        with pytest.raises(MemoryProtectedError):
            async with protection_gate.refusals():
                raise self.refusal

    async def __aexit__(self, *_: object) -> None:
        return None


async def test_a_change_with_no_text_asks_for_the_action_alone(
    asked: list[dict[str, Any]],
) -> None:
    refusal = protection.refusal(_head(), "pin", "delete")
    await app.explain(refusal)
    assert "value" not in refusal.extra["next"]["arguments"]
    assert "puts your request in Review" in refusal.message
    assert "another key" not in refusal.message


async def test_a_long_text_is_added_by_the_agent(asked: list[dict[str, Any]]) -> None:
    refusal = _refused(_head(), "x" * (domain.MAX_NEXT_VALUE + 1))
    await app.explain(refusal)
    assert "value" not in refusal.extra["next"]["arguments"]
    assert "add your text as `value`" in refusal.message


async def test_rejected_answer_has_no_next(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked.append(_decided(domain.fingerprint("text", _NEW), "rejected"))
    monkeypatch.setattr(app, "naive_utc_now", lambda: _AT + timedelta(days=20))
    refusal = _refused(_head(), f" {_NEW}\n")
    await app.explain(refusal)
    assert "next" not in refusal.extra and refusal.extra["rejected_on"] == "2026-12-03"
    assert "A person rejected this change on 3 December." in refusal.message
    monkeypatch.setattr(app, "naive_utc_now", lambda: _AT + timedelta(days=40))
    again = _refused(_head(), _NEW)
    await app.explain(again)
    assert "on 3 December 2026." in again.message


@pytest.mark.parametrize("why", ["rollout", "worker", "person", "secret", "store", "one of many"])
async def test_nothing_is_offered_that_could_not_be_filed(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    async def rolling_out(_migration: int) -> bool:
        return False

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("the store is unreachable")

    text = _NEW
    if why == "rollout":
        monkeypatch.setattr(app, "fleet_at_cached", rolling_out)
    elif why == "worker":
        monkeypatch.setattr(invocation, "call_transport", lambda: "")
    elif why == "person":
        monkeypatch.setattr(app.reviewers, "own_call", lambda: True)
    elif why == "store":
        monkeypatch.setattr(store, "for_memory", down)
    elif why == "secret":
        text = "the card is 4111 1111 1111 1111"
    refusal = _refused(_head(), text)
    before = refusal.to_detail()
    with protection.unanswered() if why == "one of many" else nullcontext():
        await app.explain(refusal)
    assert refusal.to_detail() == before and "next" not in before


# ---- one asked change -----------------------------------------------------------------


def test_fingerprint_ignores_spacing() -> None:
    one = domain.fingerprint("text", "cafe\u0301  closes\nat 5")
    assert one == domain.fingerprint("text", " caf\u00e9 closes at 5 ")
    assert one != domain.fingerprint("text", "caf\u00e9 closes at 6")
    # The keys of an object are not its order; an action that gives no text ignores one.
    assert domain.fingerprint("text", {"a": 1, "b": 2}) == domain.fingerprint(
        "text", {"b": 2, "a": 1}
    )
    assert domain.fingerprint("delete", "x") == domain.fingerprint("delete")
    assert domain.fingerprint("delete") != domain.fingerprint("retire")


def test_one_session_is_one_asker() -> None:
    named = domain.requester("human:ann", "s-1", "r-1", "q-1")
    assert named == domain.requester("human:ann", "s-1", "r-2", "q-2")
    assert named != domain.requester("human:bob", "s-1", "r-1", "q-1")
    by_run = domain.requester("human:ann", "-", "r-1", "q-1")
    assert by_run == domain.requester("human:ann", "", "r-1", "q-2")
    assert domain.requester("a", "-", "-", "q-1") != domain.requester("a", "-", "-", "q-2")


def test_open_after_accept_and_a_later_ask() -> None:
    fp = domain.fingerprint("text", _NEW)
    later = _AT + timedelta(hours=1)
    ask = _ask(fp)
    assert domain.History.of([ask], fp).open
    for state in ("accepted", "closed"):
        rows = [ask, _decided(fp, state)]
        assert not domain.History.of(rows, fp).open
        assert domain.History.of([*rows, _ask(fp, "r2", asked_at=later)], fp).open
    rejected = domain.History.of(
        [ask, _decided(fp, "rejected"), _ask(fp, "r2", asked_at=later)], fp
    )
    assert not rejected.open and rejected.rejected_on == _AT.date()
    assert len(rejected.askers) == 2
    assert domain.History.of([ask], domain.fingerprint("delete")).askers == {}


_LATER = _AT + timedelta(days=30)
_FAR = _AT + timedelta(days=3650)
_FARTHER = _FAR + timedelta(days=1)


@pytest.mark.parametrize(
    ("action", "head", "base", "settled"),
    [
        ("text", _head(), _head(), False),
        ("text", _head(value=_NEW), _head(), True),
        ("delete", _head(), _head(), False),
        ("delete", None, _head(), True),
        ("delete", _head(tombstoned_at=_LATER), _head(), True),
        ("move", _head(status="superseded"), _head(), True),
        ("reject", _head(status="rejected"), _head(), True),
        ("reject", _head(expires_at=datetime(2020, 1, 1)), _head(), True),
        ("unpin", _head(), _head(), False),
        ("unpin", _head(pinned=False), _head(), True),
        ("unverify", _head(verified_by="human:ann", verified_sha256=sha256_value(_HELD)),
         _head(), False),
        ("unverify", _head(verified_by="human:ann", verified_sha256="0" * 64), _head(), True),
        ("unverify", _head(verified_by="human:ann", verified_sha256=sha256_value(_HELD),
                           verified_via=AGENT), _head(), True),
        ("lower", _head(confidence=0.4), _head(), True),
        ("lower", _head(), _head(), False),
        ("lower", _head(confidence=0.4), None, False),
        ("expire", _head(expires_at=_FAR), _head(), True),
        ("expire", _head(expires_at=_FAR), _head(expires_at=_FARTHER), True),
        ("expire", _head(expires_at=_FARTHER), _head(expires_at=_FAR), False),
        ("expire", _head(expires_at=_FAR), None, False),
        ("retire", _head(tags=["set-aside:premise"]), _head(), True),
        ("retire", _head(tags=["set-aside:premise"]), _head(tags=["set-aside:premise"]), False),
        ("retire", _head(tags=["set-aside:premise"]), None, False),
        ("retire", _head(status="duplicate"), None, True),
    ],
)  # fmt: skip
def test_settled_table(action: str, head: Any, base: Any, settled: bool) -> None:
    assert domain.is_settled(action, sha256_value(_NEW), head, base) is settled


def _group(memory_id: str, fingerprint: str, at: datetime, **over: Any) -> domain.Group:
    made = {
        "memory_id": memory_id, "memory_key": memory_id, "fingerprint": fingerprint,
        "action": "text", "value_sha256": "", "base_version": 1, "base_sha256": "a",
        "agent": "ann", "user_id": "-", "session_id": "-", "asked_by": "", "asked_agent": "bot",
        "asked": 1, "agents": 1, "last_asked": at, "last_version": 7, **over,
    }  # fmt: skip
    return domain.Group(**made)


def test_one_card_a_memory_the_last_asked_first() -> None:
    hours = [_AT + timedelta(hours=h) for h in range(4)]
    groups = [_group("m1", "f1", hours[0]), _group("m2", "f2", hours[1]),
              _group("m1", "f3", hours[2]), _group("hidden", "f4", hours[3])]  # fmt: skip
    made = domain.cards(groups, {"m1": _head(), "m2": _head()})
    assert [[g.fingerprint for g in c.groups] for c in made] == [["f3", "f1"], ["f2"]]
    moved = _group(_MID, "f", _AT, base_version=1, base_sha256=sha256_value("older"))
    assert domain.moved_since(moved, _head())
    # A pin or a tag writes a version and keeps the text.
    kept = _group(_MID, "f", _AT, base_version=1, base_sha256=sha256_value(_HELD))
    assert not domain.moved_since(kept, _head())


def test_each_row_sets_every_column() -> None:
    """A row that left one out would store its DEFAULT over the version before it."""
    ask = store.ask_row(
        RefusedChange("o", "n", _MID, "deploy/freeze", _VERSION, "text", _NEW),
        fingerprint="f" * 64,
        requester="r1",
        identity={"agent": "ann", "user_id": "-", "session_id": "-"},
        reason="",
        base_sha256="",
        asked_by="process:bot",
        asked_agent="bot",
        asked_session="",
        now=_AT,
    )
    decision = store.decision_row("o", "n", _group(_MID, "f" * 64, _AT), "closed")
    assert set(ask) == set(decision) == set(columns("memory_change_requests"))


def test_a_closed_row_stands_below_a_persons_decision() -> None:
    group = _group(_MID, "f" * 64, _AT)
    closed = store.decision_row("o", "n", group, "closed")
    assert (closed["version"], closed["decided_at"]) == (group.last_version, _AT)
    person = store.decision_row("o", "n", group, "rejected", decided_by="human:ann",
                                decided_at=_LATER)  # fmt: skip
    assert person["version"] > closed["version"] and person["requester"] == ""
    assert person["suggested_value"] == person["reason"] == ""
