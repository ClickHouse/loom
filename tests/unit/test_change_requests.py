"""What a refused agent asks a person to change: the call a refusal offers, the identity
of an asked change, and when one waits or is settled (`server.memory.domain.change_requests`,
`server.memory.app.change_requests`)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import reach
from server.auth.context import set_current_auth
from server.core import ch as core_ch
from server.core import label_scope, leases, request_work
from server.core.ch import sequential_reads_active
from server.core.errors import (
    BackendUnavailableError,
    ChangeRequestLimitError,
    LabelTooWideError,
    MemoryMovedError,
    NotFoundError,
    OverloadedError,
)
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    clear_request_read_filters,
)
from server.memory.api.models_change_requests import (
    ChangeRequestDecideInput,
    ChangeRequestsInput,
    SuggestChangeInput,
)
from server.memory.app import change_requests as app
from server.memory.app import pin_guard, write
from server.memory.domain import change_requests as domain
from server.memory.domain import protection
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import (
    AGENT,
    MemoryProtectedError,
    RefusedChange,
    enforce_protection,
)
from server.memory.store import build_memory_version_row, protection_gate
from server.memory.store import change_requests as store
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.rows import MemoryRow, identity_key
from server.observability import invocation
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.claims_fake import memory_claims
from tests.unit.principals import principal
from tests.unit.schema_ddl import columns

_AT = datetime(2026, 12, 3, 9, 30)
_HELD = "no deploys on Fridays"
_NEW = "no deploys on Fridays after 14:00 UTC"
_MID = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a10"
# the caller's own memory, beside a queue of another one's changes
_OWN = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a15"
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


def _refused(head: MemoryRow, value: str, **more: Any) -> MemoryProtectedError:
    """The refusal of an agent's version of `head` that says `value`."""
    row = build_memory_version_row(
        head, value=json.dumps(value), content_sha256=sha256_value(value), **more
    )
    with pytest.raises(MemoryProtectedError) as refused:
        enforce_protection([row], {identity_key(row): head}, protection=frozenset({("o", "n")}))
    return refused.value


# The label of an ask whose asker read nothing labelled, as a row stores it, and as the
# asker's revision computes it.
_NO_LABEL = {"input_namespaces": [], "label_set_id": 0, "reach_removed": [], "label_recorded": 1}
_READ_NOTHING = LabelSet((), (), "bot", "agent")


def _texts(text: str, reason: str = "") -> domain.Asked:
    """The last ask of a change, of `text` (JSON), by an asker that read nothing labelled."""
    return domain.Asked(text, reason, domain.AskLabel())


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """An agent's call over MCP on a fleet that holds requests; the rows of the memory."""
    rows: list[dict[str, Any]] = []

    async def ready(_migration: int) -> bool:
        return True

    async def for_change(*_: Any, **__: Any) -> store.ChangeRows:
        asks = [r for r in rows if r["requester"]]
        return store.ChangeRows(rows, [domain.AskLabel.of(r) for r in asks], None, len(asks))

    async def none_deleted(*_: Any, **__: Any) -> bool:
        return False

    async def none_blocked(**_: Any) -> None:
        return None

    async def read_nothing(*_: Any, **__: Any) -> LabelSet:
        return _READ_NOTHING

    monkeypatch.setattr(write, "revision_label", read_nothing)
    monkeypatch.setattr(app, "fleet_at_cached", ready)
    monkeypatch.setattr(store, "for_change", for_change)
    monkeypatch.setattr(app.refusals, "refused_values", none_deleted)
    monkeypatch.setattr(app.blacklist_guard, "find_match", none_blocked)
    monkeypatch.setattr(invocation, "call_transport", lambda: "mcp")
    return rows


def _ask(requester: str = "r1", **over: Any) -> dict[str, Any]:
    return {
        "requester": requester,
        "asked_agent": "bot",
        "asked_at": _AT,
        "state": "open",
        "decided_at": None,
        **_NO_LABEL,
        **over,
    }


def _decided(state: str, at: datetime = _AT) -> dict[str, Any]:
    return _ask("", state=state, decided_at=at)


# ---- the call a refusal offers --------------------------------------------------------


async def test_next_is_bound_to_the_version_read(asked: list[dict[str, Any]]) -> None:
    refusal = _refused(_head(), _NEW)
    with pytest.raises(MemoryProtectedError):
        async with protection_gate.refusals():
            raise refusal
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


def _any_head(_: Any) -> bool:
    return True


async def test_a_refusal_reads_once_whether_its_caller_may_read_the_memory(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[tuple[str, str]] = []

    async def readable(org: str, namespace: str) -> Any:
        reads.append((org, namespace))
        return _any_head

    monkeypatch.setattr(app, "_readable", readable)
    refusal = _refused(_head(), _NEW)
    await app.explain(refusal)
    assert "next" in refusal.extra and reads == [("o", "n")]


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
    asked.append(_decided("rejected"))
    monkeypatch.setattr(app, "naive_utc_now", lambda: _AT + timedelta(days=20))
    refusal = _refused(_head(), f" {_NEW}\n")
    await app.explain(refusal)
    assert "next" not in refusal.extra and refusal.extra["rejected_on"] == "2026-12-03"
    assert "A person rejected this change on 3 December." in refusal.message
    monkeypatch.setattr(app, "naive_utc_now", lambda: _AT + timedelta(days=40))
    again = _refused(_head(), _NEW)
    await app.explain(again)
    assert "on 3 December 2026." in again.message


@pytest.mark.parametrize(
    "why",
    [
        "rollout",
        "worker",
        "person",
        "code member",
        "secret",
        "labelled",
        "blacklisted",
        "deleted",
        "surrogate",
        "store",
        "one of many",
        "written from elsewhere",
        "stored in the shadow",
    ],
)
async def test_nothing_is_offered_that_could_not_be_filed(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    async def rolling_out(_migration: int) -> bool:
        return False

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("the store is unreachable")

    async def deleted(_ch: Any, key: Any, values: Any, *, erasure_only: bool) -> bool:
        return key == ("o", "n", "-") and values == [_NEW] and not erasure_only

    async def blocked(*, org: str, namespace: str, value: str) -> bool:
        return (org, namespace, value) == ("o", "n", _NEW)

    text, head = _NEW, _head()
    if why == "rollout":
        monkeypatch.setattr(app, "fleet_at_cached", rolling_out)
    elif why == "worker":
        monkeypatch.setattr(invocation, "call_transport", lambda: "")
    elif why == "person":
        monkeypatch.setattr(app.reviewers, "own_call", lambda: True)
    elif why == "code member":
        monkeypatch.setattr(app, "admitted_as_code_member", lambda: True)
    elif why == "store":
        monkeypatch.setattr(store, "for_change", down)
    elif why == "secret":
        text = "the card is 4111 1111 1111 1111"
    elif why == "labelled":
        head = _head(sensitivity="high")
    elif why == "stored in the shadow":  # where a request finds no memory, read or not
        head = _head(namespace="n~derived")
        monkeypatch.setattr(app, "_readable", AsyncMock(return_value=_any_head))
    elif why == "blacklisted":
        monkeypatch.setattr(app.blacklist_guard, "find_match", blocked)
    elif why == "surrogate":
        text = f"{_NEW} \ud800"
    elif why == "deleted":
        monkeypatch.setattr(app.refusals, "refused_values", deleted)
    refusal = _refused(head, text, **({"input_namespaces": ["x"]} if "elsewhere" in why else {}))
    before = refusal.to_detail()
    with protection.unanswered() if why == "one of many" else nullcontext():
        await app.explain(refusal)
    assert refusal.to_detail() == before and "next" not in before


@pytest.mark.parametrize("unread", [False, True])
async def test_a_refusal_names_nothing_of_a_memory_its_reader_may_not_read(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, unread: bool
) -> None:
    """Whatever the write said: the same text would otherwise tell what the memory holds."""

    async def none_readable(_org: str, _namespace: str) -> Any:
        if unread:
            raise ConnectionError("the grants are unreachable")
        return lambda _head: False

    monkeypatch.setattr(app, "_readable", none_readable)
    said = []
    for refusal in (_refused(_head(), _NEW), protection.refusal(_head(), "pin", "retire")):
        await app.explain(refusal)
        said.append(refusal.to_detail())
    with protection.unanswered():  # one row of many, whose refusal the call reports
        await app.explain(refusal := protection.refusal(_head(), "pin", "retire"))
    said.append(refusal.to_detail())
    assert said[0] == said[1] == said[2]
    assert (said[0]["memory_id"], said[0]["version"]) == ("", 0)
    assert said[0]["refused_action"] == "text" and "next" not in said[0]


@pytest.mark.parametrize("labelled", ["", "holder", "written"])
def test_a_text_refused_beside_a_pin_keeps_its_label_and_whose_it_is(labelled: str) -> None:
    """A restore or a copy: the text is the row's own, and its user may have deleted it."""
    holder = PinnedHolder(
        "everywhere", _MID, "-", "-", sha256_value(_HELD), False, high=labelled == "holder"
    )
    row = _head(user_id="u1", value=_NEW, sensitivity="high" if labelled == "written" else "")
    change = pin_guard.held_change(holder, dict(row), _NEW, apart=False)
    assert change is not None
    assert (change.users, change.high) == ({"-", "u1"}, bool(labelled))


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
    """Fails when a session, a run or a principal's asks that name neither count as more
    than one asker, or two principals as one."""
    named = domain.requester("human:ann", "s-1", "r-1")
    assert named == domain.requester("human:ann", "s-1", "r-2")
    assert named != domain.requester("human:bob", "s-1", "r-1")
    by_run = domain.requester("human:ann", "-", "r-1")
    assert by_run == domain.requester("human:ann", "", "r-1")
    alone = domain.requester("a", "-", "-")
    assert alone == domain.requester("a") != domain.requester("b")
    assert alone not in {domain.requester("a", "s-1"), domain.requester("a", "", "r-1")}


def test_open_after_accept_and_a_later_ask() -> None:
    later = _ask("r2", asked_at=_AT + timedelta(hours=1))
    assert domain.History.of([_ask()]).open
    for state in ("accepted", "closed"):
        rows = [_decided(state), _ask()]
        assert not domain.History.of(rows).open
        assert domain.History.of([*rows, later]).open
    rejected = domain.History.of([_decided("rejected"), later, _ask()])
    assert not rejected.open and rejected.rejected_on == _AT.date()
    assert len(rejected.askers) == 2
    never = domain.History.of([])
    assert (never.open, never.state, never.askers) == (False, "", {})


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
        "asked": 1, "agents": 1, "last_asked": at, "last_version": 7,
        "place": domain.Place(at, memory_id, fingerprint), **over,
    }  # fmt: skip
    return domain.Group(**made)


def _window(*groups: domain.Group) -> store.Window:
    """A read of the open changes that found `groups` and no more."""
    return store.Window(list(groups), None)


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
    # The version the asker read is no longer stored: nobody knows that the text is the same.
    assert domain.moved_since(_group(_MID, "f", _AT, base_version=1, base_sha256=""), _head())


def test_each_row_sets_every_column() -> None:
    """A row that left one out would store its DEFAULT over the version before it. The
    version of every row but a `closed` decision is `put`'s to draw, once the write holds
    its place: a row built with one could be sent with a version drawn before that."""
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
        label=_READ_NOTHING,
    )
    group = _group(_MID, "f" * 64, _AT)
    decision = store.decision_row("o", "n", group, "closed")
    person = store.decision_row("o", "n", group, "rejected", decided_by="human:ann")
    assert set(decision) == set(columns("memory_change_requests"))
    assert set(ask) == set(person) == set(decision) - {"version"}


async def test_a_closed_row_stands_below_a_persons_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `closed` row keeps the version of the change's last ask; a person's decision is
    versioned by `put` once its write holds its place, newer."""
    sent: list[dict[str, Any]] = []

    @asynccontextmanager
    async def publication(
        _ch: Any, rows: Any, *, content: bool, admit: Any = None
    ) -> AsyncIterator[None]:
        await admit()
        yield

    class Sent:
        async def insert(self, table: str, rows: Any, **_: Any) -> None:
            sent.extend(rows)

    monkeypatch.setattr(store.refusals, "publication", publication)
    group = _group(_MID, "f" * 64, _AT)
    closed = store.decision_row("o", "n", group, "closed")
    assert (closed["version"], closed["decided_at"]) == (group.last_version, _AT)
    person = store.decision_row("o", "n", group, "rejected", decided_by="human:ann",
                                decided_at=_LATER)  # fmt: skip
    await store.put([closed, person], ch=Sent())
    assert sent[0] == closed and "version" not in person
    assert sent[1] == {**person, "version": sent[1]["version"]}
    assert sent[1]["version"] > closed["version"] and person["requester"] == ""
    assert person["suggested_value"] == person["reason"] == ""


async def test_a_row_is_judged_in_the_memorys_session_and_in_the_askers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unfinished erasure of either session holds the row back, and a deletion the text."""
    judged: list[Any] = []

    @asynccontextmanager
    async def publication(
        _ch: Any, rows: Any, *, content: bool, admit: Any = None
    ) -> AsyncIterator[None]:
        assert content
        judged.extend((r["user_id"], r["session_id"], json.loads(r["value"])) for r in rows)
        await admit()
        yield

    class Sent:
        async def insert(self, table: str, rows: Any, **_: Any) -> None:
            assert (table, len(rows)) == (domain.TABLE, 2)

    monkeypatch.setattr(store.refusals, "publication", publication)
    ask = store.ask_row(
        RefusedChange("o", "n", _MID, "deploy/freeze", _VERSION, "text", {"day": _NEW}),
        fingerprint="f" * 64,
        requester="r1",
        identity={"agent": "ann", "user_id": "u1", "session_id": "s-1"},
        reason="it moved",
        base_sha256="",
        asked_by="process:bot",
        asked_agent="bot",
        asked_session="s-2",
        now=_AT,
        label=_READ_NOTHING,
    )
    decision = store.decision_row("o", "n", _group(_MID, "f" * 64, _AT), "closed")
    await store.put([ask, decision], ch=Sent())
    said = [{"day": _NEW}, "it moved"]
    assert sorted(judged[:2]) == [("u1", "s-1", said), ("u1", "s-2", said)]
    assert judged[2:] == [("-", "-", [])]


async def test_a_lagging_read_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replica that holds the ask and not yet the pin lists the change as settled; the
    close reads the head again with sequential consistency."""
    unpin = _group(_MID, "f1", _AT, action="unpin")
    gone = _group("8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a11", "f2", _AT)
    put: list[dict[str, Any]] = []
    later: list[Any] = []

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(unpin, gone)

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    _stored_heads(monkeypatch, lambda: [_head(pinned=sequential_reads_active())])
    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(app, "create_deferred_task", lambda coro, name: later.append(coro))
    waiting, _ = await _judged()
    assert waiting == []
    for close in later:
        await close
    assert [(r["fingerprint"], r["state"]) for r in put] == [("f2", "closed")]


@pytest.mark.usefixtures("asked")
async def test_the_limit_counts_a_change_filed_a_moment_ago(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count made before a change was filed judges the next one, or when each
    request to a full queue counts it again."""
    waiting = [_group(_MID, f"f{n}", _AT) for n in range(domain.MAX_OPEN - 1)]
    counts: list[bool] = []

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        return _head()

    async def open_changes(*_: Any, **__: Any) -> store.Window:
        counts.append(sequential_reads_active())
        return _window(*waiting)

    async def keep(rows: Any, **_: Any) -> None:
        waiting.extend(_group(_MID, r["fingerprint"], r["asked_at"]) for r in rows)

    _stored_heads(monkeypatch, lambda: [_head()])
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(app, "_head", head)
    monkeypatch.setattr(store, "open_changes", open_changes)
    monkeypatch.setattr(store, "put", keep)

    async def ask(value: str) -> bool:
        asks = SuggestChangeInput(
            org="o", namespace="n", memory_id=_MID, action="text", value=value
        )
        return (await app.suggest(asks)).recorded

    assert await ask("the last that fits")
    for value in ("one too many", "another"):
        with pytest.raises(ChangeRequestLimitError):
            await ask(value)
    assert len(waiting) == domain.MAX_OPEN
    assert counts == [True, True]  # the second refusal is answered from memory


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize("hidden_by", ["memory", "ask"])
async def test_the_limit_counts_only_the_changes_its_caller_is_shown(
    monkeypatch: pytest.MonkeyPatch, hidden_by: str
) -> None:
    """Fails when the limit counts a change the caller is not shown: one of a memory it may
    not read, or one asked by a reader of what it may not read (`_served`). Whether its
    request is refused would then tell it that changes it cannot list wait. A caller shown
    them is refused, and its refusal, answered from memory for a while, refuses no caller
    of another label scope. A change with an ask the caller is not served costs no read of
    its memory's heads."""
    theirs = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a13"
    if hidden_by == "memory":  # a pin a labelled write stored in the derived shadow
        heads = {theirs: [_head(memory_id=theirs, namespace=shadow_of("n"), label_set_id=7)]}
        waiting = [_group(theirs, f"f{n}", _AT) for n in range(domain.MAX_OPEN)]
    else:  # a change of the caller's own memory, asked by a reader of set 7
        read = domain.AskLabel(("s",), 7)
        heads = {_MID: [_head()]}
        waiting = [_group(_MID, f"f{n}", _AT, labels=(read,)) for n in range(domain.MAX_OPEN)]
    put: list[dict[str, Any]] = []

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        return _head()

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    heads_read: list[str] = []
    _queue(monkeypatch, waiting, heads, heads_read=heads_read)
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(app, "_head", head)
    monkeypatch.setattr(store, "put", keep)
    asks = SuggestChangeInput(org="o", namespace="n", memory_id=_MID, action="text", value=_NEW)
    _reads_set(monkeypatch, 7)
    listed, _ = await app._cards("o", "n")
    assert sum(len(c.groups) for c in listed) == domain.MAX_OPEN
    with request_work.bind(request_work.RequestWork()):
        with pytest.raises(ChangeRequestLimitError):
            await app.suggest(asks)
        # The count serves no memory of the queue, so it notes none for the audit rows.
        assert (request_work.row_labels(), request_work.touched_labelled()) == ({}, False)
    _reads_set(monkeypatch, 8)
    heads_read.clear()
    assert await app._cards("o", "n") == ([], False)
    assert bool(heads_read) == (hidden_by == "memory")
    assert (await app.suggest(asks)).recorded
    assert [r["fingerprint"] for r in put] == [domain.fingerprint("text", _NEW)]


def _queue(
    monkeypatch: pytest.MonkeyPatch,
    waiting: list[domain.Group],
    heads: dict[str, list[MemoryRow]],
    counts: list[ReadFilters] | None = None,
    heads_read: list[str] | None = None,
) -> None:
    """The open changes as `waiting`, the last asked first, whoever reads them, read as
    `store.open_changes` reads them, and the heads of their memories as `heads`; each read
    of the queue notes the read scope it was sent in `counts`, and each read of heads the
    memories it names in `heads_read`."""

    async def open_changes(
        *_: Any,
        memory_ids: Collection[str] = (),
        read: ReadFilters = WHOLE_NAMESPACE,
        below: domain.Place | None = None,
        **__: Any,
    ) -> Any:
        if counts is not None:
            counts.append(read)
        places = [g.place for g in waiting]
        after = waiting[places.index(below) + 1 :] if below is not None else waiting
        kept = [g for g in after if not memory_ids or g.memory_id in memory_ids]
        window = kept[: store.OPEN_READ_MAX]
        full = len(window) == store.OPEN_READ_MAX
        return store.Window(window, window[-1].place if full else None)

    async def settling(_org: str, _ns: str, ids: Any, **__: Any) -> dict[str, list[MemoryRow]]:
        if heads_read is not None:
            heads_read.extend(ids)
        return {m: heads[m] for m in ids if m in heads}

    _opened(monkeypatch, open_changes)
    monkeypatch.setattr(app.reads, "settling_heads_by_ids", settling)


async def _judged() -> tuple[list[domain.Group], dict[str, list[MemoryRow]]]:
    """The open changes of the namespace their memories have not settled, as a read of
    the queue judges them (`_unsettled`), and the heads that read took."""
    heads: dict[str, list[MemoryRow]] = {}
    found = await store.open_changes("o", "n", label=LabelScope(("n",)))
    waiting = await app._unsettled("o", "n", found.changes, heads)
    return waiting, heads


def _opened(monkeypatch: pytest.MonkeyPatch, page: Callable[..., Awaitable[Any]]) -> None:
    """The open changes as `page` answers them, to a read of the queue and to a decision's
    read of the one it names."""

    async def one(_org: str, _ns: str, memory_id: str, fingerprint: str, **_: Any) -> Any:
        found = await page()
        return next(
            (g for g in found.changes if (g.memory_id, g.fingerprint) == (memory_id, fingerprint)),
            None,
        )

    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(store, "open_change", one)


def _bound_to(monkeypatch: pytest.MonkeyPatch, read: ReadFilters) -> None:
    """The request's read scope: `read`."""
    monkeypatch.setattr(app, "request_scope", lambda: read)


@pytest.mark.usefixtures("asked")
async def test_the_limit_judges_no_batch_past_the_one_that_reaches_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the limit reads the open changes under another read scope than the
    caller's, or reads the next of them, or the heads of the rest, once it has counted
    `MAX_OPEN` changes the caller is shown: a change of a memory it may not read counts
    none, and neither the statement after the one that reaches the limit nor the heads of
    the batch after it are read."""
    theirs = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a14"
    mine = _head(user_id="u1")
    hidden = _head(memory_id=theirs, user_id="u1", namespace=shadow_of("n"), label_set_id=7)
    _reads_set(monkeypatch, 8)
    read = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    _bound_to(monkeypatch, read)
    shown = (100, 150, 400)  # of each batch of `_BATCH`, the rest of the hidden memory
    waiting = [
        _group(_MID if n < count else theirs, f"p{b}-{n}", _AT)
        for b, count in enumerate(shown)
        for n in range(app._BATCH)
    ]
    asked: list[ReadFilters] = []
    _queue(monkeypatch, waiting, {_MID: [mine], theirs: [hidden]}, asked)
    monkeypatch.setattr(store, "OPEN_READ_MAX", app._BATCH)  # a statement a batch
    batches: list[int] = []
    settled = app._settled

    async def judged(org: str, ns: str, groups: Any, heads: Any) -> set[domain.Group]:
        batches.append(len(groups))
        return await settled(org, ns, groups, heads)

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        return mine

    monkeypatch.setattr(app, "_settled", judged)
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(app, "_head", head)
    asks = SuggestChangeInput(org="o", namespace="n", memory_id=_MID, action="text", value=_NEW)
    with pytest.raises(ChangeRequestLimitError):
        await app.suggest(asks)
    assert asked == [read, read]
    assert batches == [app._BATCH, app._BATCH]


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize(
    ("first", "second", "kept"),
    [
        (("own_user", "u1", None), ("own_user", "u2", None), False),
        (("own_session", "u1", "s1"), ("own_session", "u1", "s2"), False),
        (("namespace", None, "s1"), ("namespace", None, "s2"), True),
    ],
    ids=["user", "session", "namespace-wide"],
)
async def test_a_count_kept_at_the_limit_answers_only_callers_bound_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
    first: tuple[str, str | None, str | None],
    second: tuple[str, str | None, str | None],
    kept: bool,
) -> None:
    """Fails when a count kept at the limit answers a caller of the same labels whose read
    scope keeps it to another user or session, who is shown none of the changes counted,
    or when a caller of the whole namespace counts the queue again for each session its
    body names, which its read scope does not keep it to."""
    held = _head(user_id="u1", session_id="s1")
    waiting = [_group(_MID, f"f{n}", _AT) for n in range(domain.MAX_OPEN)]
    counts: list[ReadFilters] = []
    _queue(monkeypatch, waiting, {_MID: [held]}, counts)
    put: list[dict[str, Any]] = []

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(store, "put", keep)

    async def ask(read: tuple[str, str | None, str | None]) -> bool:
        scope, user, session = read
        own = _head(memory_id=_OWN, user_id=user or "-", session_id=session or "-")

        async def head(*_: Any) -> MemoryRow:
            return own

        monkeypatch.setattr(app, "_head", head)
        _bound_to(monkeypatch, ReadFilters(scope=scope, user_id=user, session_id=session))
        asks = SuggestChangeInput(org="o", namespace="n", memory_id=_OWN, action="text", value=_NEW)
        return (await app.suggest(asks)).recorded

    with pytest.raises(ChangeRequestLimitError):
        await ask(first)
    if kept:
        with pytest.raises(ChangeRequestLimitError):
            await ask(second)
        assert len(counts) == 1  # answered from the first caller's count
    else:
        assert await ask(second)
        assert len(counts) == 2 and len(put) == 1


async def test_a_decision_drops_the_count_kept_for_every_caller_of_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision drops only one caller's count kept at the limit: another
    caller of the namespace is refused for up to `_TOTAL_TTL_S` on a count the decision
    made wrong. A count kept for another namespace stays."""

    async def ready(*_: Any) -> None:
        return None

    async def keep(rows: Any, **_: Any) -> None:
        return None

    async def emit(event: str, **row: Any) -> None:
        return None

    _stored_heads(monkeypatch, lambda: [_head()])
    _queue(monkeypatch, [_group(_MID, "f" * 64, _AT)], {_MID: [_head()]})
    memory_claims(monkeypatch)
    monkeypatch.setattr(app, "_decides", lambda: True)
    monkeypatch.setattr(app, "require_fleet_cached", ready)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(app.audit, "emit", emit)
    for key in [("o", "n", (7,), None, None), ("o", "n", (8,), "u1", None),
                ("o", "other", (7,), None, None)]:  # fmt: skip
        app._TOTALS.put(key, domain.MAX_OPEN)
    decision = ChangeRequestDecideInput(
        org="o",
        namespace="n",
        memory_id=_MID,
        fingerprint="f" * 64,
        decision="reject",
        if_version=_VERSION,
    )
    assert (await app.decide(decision)).state == "rejected"
    assert app._TOTALS.keys_where(lambda key: True) == [("o", "other", (7,), None, None)]


@pytest.mark.usefixtures("asked")
@pytest.mark.parametrize("voided_by", ["decision", "slow_count"])
async def test_a_count_a_decision_dropped_or_that_outlived_its_life_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, voided_by: str
) -> None:
    """Fails when a count at the limit is kept after a decision dropped the namespace's
    counts while it ran, or for `_TOTAL_TTL_S` from its end where its read began longer
    ago than that: the next request would be refused on a count the decision made wrong,
    or older than a count is kept, where it counts again."""
    waiting = [_group(_MID, f"f{n}", _AT) for n in range(domain.MAX_OPEN)]
    counts: list[ReadFilters] = []
    _queue(monkeypatch, waiting, {_MID: [_head()]}, counts)
    settled = app._settled

    async def decided_meanwhile(org: str, ns: str, groups: Any, heads: Any) -> set[domain.Group]:
        app._TOTALS.pop_where(lambda key, _: key[:2] == ("o", "n"))  # as `decide` does
        return await settled(org, ns, groups, heads)

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        return _head()

    if voided_by == "decision":
        monkeypatch.setattr(app, "_settled", decided_meanwhile)
    else:  # the count's read began longer ago than a count is kept
        begun = time.monotonic() - app._TOTAL_TTL_S - 1
        monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: begun))
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(app, "_head", head)
    asks = SuggestChangeInput(org="o", namespace="n", memory_id=_MID, action="text", value=_NEW)
    for _ in range(2):
        with pytest.raises(ChangeRequestLimitError):
            await app.suggest(asks)
    assert len(counts) == 2 and app._TOTALS.keys_where(lambda key: True) == []


async def test_the_list_and_the_worklist_hold_the_first_cards_and_say_more_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list or the worklist holds more than `LISTED_MAX` cards, judges the
    batches after the one that finds a card past them, or lists a card without a change of
    its memory that a later batch holds: `truncated` and `capped` say more wait, and the
    total counts the cards held."""
    monkeypatch.setattr(app, "LISTED_MAX", 3)
    monkeypatch.setattr(app, "_BATCH", 2)
    mids = [f"8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7b0{n}" for n in range(6)]
    hours = [_AT + timedelta(hours=h) for h in range(8)]
    # Newest first: one change of each of five memories, then a batch of an older change
    # of the first and a change of a sixth.
    waiting = [_group(mids[n], f"f{n}", hours[7 - n]) for n in range(5)]
    waiting += [_group(mids[0], "f-older", hours[1]), _group(mids[5], "f5", hours[0])]
    heads = {m: [_head(memory_id=m, memory_key=f"k{n}")] for n, m in enumerate(mids)}
    _queue(monkeypatch, waiting, heads)
    judged: list[list[str]] = []
    settled = app._settled

    async def counted(org: str, ns: str, groups: Any, held: Any) -> set[domain.Group]:
        judged.append([g.fingerprint for g in groups])
        return await settled(org, ns, groups, held)

    async def texts(_org: str, _ns: str, shown: Any, **_: Any) -> dict[Any, domain.Asked]:
        return {pair: _texts(json.dumps(_NEW)) for pair in shown}

    monkeypatch.setattr(app, "_settled", counted)
    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(app, "_decides", lambda: False)
    listed = await app.list_cards(ChangeRequestsInput(org="o", namespace="n"))
    assert [c.memory_id for c in listed.cards] == mids[:3]
    assert (listed.total, listed.truncated, listed.next_cursor) == (3, True, "")
    assert [s.fingerprint for s in listed.cards[0].suggestions] == ["f0", "f-older"]
    assert judged == [["f0", "f1"], ["f2", "f3"], ["f-older"]]
    total, capped, entries = await app.waiting_for_worklist("o", "n", 2, None)  # type: ignore[arg-type]
    assert (total, capped, [e.ref for e in entries]) == (3, True, mids[:2])


@pytest.mark.parametrize(
    ("memories", "reads", "truncated"), [(2, 1, False), (3, 2, True)], ids=["held", "one_more"]
)
async def test_the_list_reads_further_only_for_a_card_past_the_cap(
    monkeypatch: pytest.MonkeyPatch, memories: int, reads: int, truncated: bool
) -> None:
    """Fails when the list stops at `LISTED_MAX` memories rather than past them: a list of
    exactly that many would read the older changes of its memories once more and answer
    none further, and one of a memory more would stop before the batch that finds it and
    not say that more wait. The first reads one statement; the second two, the older
    changes of the memories it holds being the second, and answers `truncated`."""
    monkeypatch.setattr(app, "LISTED_MAX", 2)
    monkeypatch.setattr(app, "_BATCH", 2)
    mids = [f"8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7b0{n}" for n in range(memories)]
    waiting = [_group(m, f"f{n}", _AT - timedelta(hours=n)) for n, m in enumerate(mids)]
    heads = {m: [_head(memory_id=m, memory_key=f"k{n}")] for n, m in enumerate(mids)}
    counts: list[ReadFilters] = []
    _queue(monkeypatch, waiting, heads, counts)
    monkeypatch.setattr(app, "_decides", lambda: False)

    async def texts(_org: str, _ns: str, shown: Any, **_: Any) -> dict[Any, domain.Asked]:
        return {pair: _texts(json.dumps(_NEW)) for pair in shown}

    monkeypatch.setattr(store, "texts", texts)
    listed = await app.list_cards(ChangeRequestsInput(org="o", namespace="n"))
    assert [c.memory_id for c in listed.cards] == mids[:2]
    assert (len(counts), listed.total, listed.truncated) == (reads, 2, truncated)


@pytest.mark.parametrize(
    "changed",
    [
        {"namespace": "n~derived"},
        {"memory_key": "other"},
        {"session_id": "other"},
        {"user_id": "other"},
        {},
    ],
)
async def test_a_request_by_key_never_targets_a_different_copy_of_the_id(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, str]
) -> None:
    from server.memory.app import update

    original = _head()
    returned = _head(**changed)

    async def candidates(*_: Any) -> list[dict[str, Any]]:
        return [original.model_dump()]

    async def shown(*_: Any, **__: Any) -> dict[str, MemoryRow]:
        return {_MID: returned}

    monkeypatch.setattr(update, "live_rows_for_key", candidates)
    monkeypatch.setattr(app, "get_client", object)
    monkeypatch.setattr(app, "_shown_heads", shown)
    found = await app._head_at_key("o", "n", original.memory_key)
    assert found == (None if changed else original)


async def test_an_audience_is_shown_only_the_memories_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call kept to an audience, which reads the rows of no one user, lists or
    counts the card of one user's memory, or when its answer does not echo the audience."""
    theirs = "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a12"
    heads = {_MID: _head(), theirs: _head(memory_id=theirs, memory_key="mine", user_id="u2")}

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(_group(_MID, "f1", _AT), _group(theirs, "f2", _LATER))

    async def texts(_org: str, _ns: str, shown: Any, **_: Any) -> dict[Any, domain.Asked]:
        return {pair: _texts(json.dumps(_NEW), "it moved") for pair in shown}

    _stored_heads(monkeypatch, lambda: list(heads.values()))
    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(app, "_decides", lambda: False)
    op = OPERATIONS_BY_NAME["memory.change_requests"]
    auth = principal("viewer", org="o", namespaces=("n",))
    asked = ChangeRequestsInput(org="o", namespace="n", audience="group:g")
    audience = reach.Audience("group", name="g", sent=asked.audience or "")
    set_current_auth(auth)
    try:
        with reach.bound(reach.Reach(org="o", audience=audience)):
            answer = gates.echoed(op, await app.list_cards(gates.read_scope(op, auth, asked)))
    finally:
        set_current_auth(None)
        clear_request_read_filters()
    assert [(c.memory_id, c.current.value) for c in answer.cards] == [(_MID, _HELD)]
    assert (answer.total, answer.audience) == (1, "group:g")


def test_a_card_names_the_class_of_the_memory_it_shows() -> None:
    """A card's memory names the copied class of its row, so the fence reaches a copied
    memory's text, and `""` for Loom's own text. Fails when it names none: a restored
    memory's text is then served to the reviewer unfenced."""
    assert app._current(_head(source_class="imported")).source_class == "imported"
    assert app._current(_head(source_class="asserted")).source_class == ""
    # A row written before rows stored a class is fenced as copied.
    assert app._current(_head(source_class="")).source_class == "imported"


async def _decision(
    monkeypatch: pytest.MonkeyPatch,
    *,
    listed: bool,
    moved: bool = False,
    decision: str = "accept",
    text: str = "",
) -> Any:
    """A person's decision on a change of the memory, sent with the version they read:
    `listed` when the change waits, `moved` when the memory holds a later version, and
    `text` the text the change's request stores (JSON)."""

    async def ready(_migration: int) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        return _head(version=_VERSION + 1) if moved else _head()

    async def waiting(*_: Any, **__: Any) -> Any:
        return _group(_MID, "f" * 64, _AT) if listed else None

    async def texts(*_: Any, **__: Any) -> dict[Any, Any]:
        return {(_MID, "f" * 64): _texts(text)} if text else {}

    monkeypatch.setattr(app, "_decides", lambda: True)
    monkeypatch.setattr(app, "require_fleet_cached", ready)
    monkeypatch.setattr(app, "_head", head)
    monkeypatch.setattr(app, "_open_change", waiting)
    monkeypatch.setattr(store, "texts", texts)
    return await app.decide(
        ChangeRequestDecideInput(
            org="o",
            namespace="n",
            memory_id=_MID,
            fingerprint="f" * 64,
            decision=decision,
            if_version=_VERSION,
        )
    )


@pytest.mark.parametrize(
    ("listed", "rows", "state"),
    [
        (False, [_ask()], "closed"),  # settled just now, its row not yet written
        (False, [_decided("rejected"), _ask()], "rejected"),
        (False, [], ""),
        (True, [], ""),  # erased after it was listed
    ],
)
async def test_a_decision_on_a_change_that_does_not_wait(
    asked: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    listed: bool,
    rows: list[dict[str, Any]],
    state: str,
) -> None:
    asked.extend(rows)
    said = await _decision(monkeypatch, listed=listed)
    assert (said.decided, said.state) == (False, state)


# Fails when an accept sent again after it landed is refused as a memory that moved. The
# accept revised the memory, so the repeat names the version before it, and the change it
# names waits no more: it answers the state the first call left, or `closed` where the
# decision's row is not written.
@pytest.mark.parametrize(
    ("rows", "state"),
    [([_decided("accepted"), _ask()], "accepted"), ([_ask()], "closed")],
)
async def test_an_accept_sent_again_answers_the_change_it_settled(
    asked: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    state: str,
) -> None:
    asked.extend(rows)
    said = await _decision(monkeypatch, listed=False, moved=True)
    assert (said.decided, said.state) == (False, state)


# Fails when a change that still waits is decided on a memory that moved since the person
# read it: the answer is the memory as it is now, and nothing is written.
@pytest.mark.parametrize("decision", ["accept", "reject"])
async def test_a_waiting_change_of_a_memory_that_moved_is_not_decided(
    monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    with pytest.raises(MemoryMovedError) as moved:
        await _decision(
            monkeypatch, listed=True, moved=True, decision=decision, text=json.dumps(_NEW)
        )
    assert moved.value.extra["current"]["version_text"] == str(_VERSION + 1)


# ---- rejects in flight together -------------------------------------------------------

_CLAIM = f"memory.change_request/o/n/{_MID}/{'f' * 64}"


def _decide(decision: str, memory_id: str = _MID) -> ChangeRequestDecideInput:
    """A decision on the change that waits, naming the memory as `memory_id` spells it."""
    return ChangeRequestDecideInput(
        org="o",
        namespace="n",
        memory_id=memory_id,
        fingerprint="f" * 64,
        decision=decision,
        if_version=_VERSION,
    )


def _waiting_change(
    monkeypatch: pytest.MonkeyPatch, asked: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """One asked change of the memory, which waits until a decision on it is stored. Each
    read and each write gives way to another call in flight. The decision rows stored and
    the audit events emitted."""
    asked.append(_ask())
    stored: list[dict[str, Any]] = []
    events: list[str] = []

    async def ready(_migration: int) -> None:
        return None

    async def head(*_: Any) -> MemoryRow:
        await asyncio.sleep(0)
        return _head()

    async def waiting(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(0)
        return None if stored else _group(_MID, "f" * 64, _AT)

    async def put(rows: list[dict[str, Any]], **_: Any) -> None:
        await asyncio.sleep(0)
        stored.extend(rows)
        asked.insert(0, _decided(rows[0]["state"]))

    async def emit(event: str, **_: Any) -> None:
        events.append(event)

    monkeypatch.setattr(app, "_decides", lambda: True)
    monkeypatch.setattr(app, "require_fleet_cached", ready)
    monkeypatch.setattr(app, "_head", head)
    monkeypatch.setattr(app, "_open_change", waiting)
    monkeypatch.setattr(store, "put", put)
    monkeypatch.setattr(app.audit, "emit", emit)
    return stored, events


# Fails when two rejects of one waiting change in flight together are both recorded. Each
# read the change as waiting. A reject takes the change's claim and reads the change again
# before it records, so the second one reads the first one's decision: it answers that
# state and writes no row and no audit event.
async def test_two_rejects_in_flight_record_one_decision(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored, events = _waiting_change(monkeypatch, asked)
    claims = memory_claims(monkeypatch)
    said = await asyncio.gather(app.decide(_decide("reject")), app.decide(_decide("reject")))
    assert [(s.decided, s.state) for s in said] == [(True, "rejected"), (False, "rejected")]
    assert [row["state"] for row in stored] == ["rejected"]
    assert events == ["memory.change_request"]
    assert claims.taken == [_CLAIM, _CLAIM] and not claims.held


# Fails when two rejects of one waiting change that spell the memory's id in two ways are
# both recorded. The reads take each spelling of the id, so the claim is named from the
# stored change: both rejects take one claim, and the second reads the first one's decision.
async def test_two_spellings_of_the_memory_id_take_one_claim(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored, events = _waiting_change(monkeypatch, asked)
    claims = memory_claims(monkeypatch)
    upper = _MID.upper()
    assert upper != _MID
    said = await asyncio.gather(app.decide(_decide("reject")), app.decide(_decide("reject", upper)))
    assert [(s.decided, s.state) for s in said] == [(True, "rejected"), (False, "rejected")]
    assert [row["state"] for row in stored] == ["rejected"]
    assert events == ["memory.change_request"]
    assert claims.taken == [_CLAIM, _CLAIM] and not claims.held


def _claim_held(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Another call holds every claim past any wait. The names of the claims asked for."""
    wanted: list[str] = []

    async def held(name: str, **_: Any) -> None:
        wanted.append(name)

    monkeypatch.setattr(leases, "take", held)
    return wanted


# Fails when a reject that finds the change's claim held past its wait goes on, to record
# beside the reject that holds it. It answers 503 with the reason of a held claim and
# writes nothing.
async def test_a_reject_that_waits_out_another_one_writes_nothing(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored, events = _waiting_change(monkeypatch, asked)
    wanted = _claim_held(monkeypatch)
    with pytest.raises(OverloadedError) as busy:
        await app.decide(_decide("reject"))
    refused = busy.value.extra
    assert (refused["reason"], refused["retry_after_s"]) == ("change_request_busy", 1)
    assert stored == [] and events == [] and wanted == [_CLAIM]


# Fails when an accept of a waiting change asks for the change's claim: held by a reject in
# flight, the claim would refuse the accept. The accept is decided beside it: its revision,
# its decision row and its audit event are written.
async def test_an_accept_of_a_waiting_change_takes_no_claim(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryUpdateByIdOutput
    from server.memory.app import update

    stored, events = _waiting_change(monkeypatch, asked)
    wanted = _claim_held(monkeypatch)
    revised: list[tuple[str, Any, str, bool]] = []

    async def texts(*_: Any, **__: Any) -> dict[Any, Any]:
        return {(_MID, "f" * 64): _texts(json.dumps(_NEW))}

    async def revise(
        sent: MemoryUpdateByIdInput,
        _head: MemoryRow,
        *,
        op: str,
        labelled: bool,
        drawn_from: Any = (),
    ) -> MemoryUpdateByIdOutput:
        revised.append((sent.memory_id, sent.value, op, labelled))
        return MemoryUpdateByIdOutput(updated=True)

    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(update, "revise_fetched_row", revise)
    said = await app.decide(_decide("accept"))
    assert (said.decided, said.state) == (True, "accepted")
    # The accepted text is the accepting person's revision, labelled with their reads.
    assert revised == [(_MID, _NEW, "memory.change_request_decide", True)]
    assert [row["state"] for row in stored] == ["accepted"]
    assert events == ["memory.change_request"] and wanted == []


# Fails when an accept whose revision is refused for its label settles the change. The
# accepted text is the person's revision, labelled as their memory.update_by_id of it would
# be, so a label refused there refuses the accept, 422 `label_too_wide`: no decision row
# and no audit event, and the change keeps waiting, as a reject after it shows.
async def test_an_accept_refused_for_its_label_leaves_the_change_waiting(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import update, write

    stored, events = _waiting_change(monkeypatch, asked)
    claims = memory_claims(monkeypatch)
    labelled: list[str] = []

    async def texts(*_: Any, **__: Any) -> dict[Any, Any]:
        return {(_MID, "f" * 64): _texts(json.dumps(_NEW))}

    async def too_wide(org: str, row: MemoryRow, **_: Any) -> Any:
        labelled.append(str(row.memory_id))
        # A decision of the namespace itself, whose record a label stored apart cannot keep.
        raise LabelTooWideError(
            write.REVISION_KIND_LABEL_TEXT.format(names="s"),
            namespaces=["s"],
            limit=0,
            cause="record",
        )

    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(update, "revision_label", too_wide)
    with pytest.raises(LabelTooWideError) as refused:
        await app.decide(_decide("accept"))
    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (
        422,
        "label_too_wide",
    )
    assert labelled == [_MID]
    assert stored == [] and events == []
    said = await app.decide(_decide("reject"))
    assert (said.decided, said.state) == (True, "rejected")
    assert [row["state"] for row in stored] == ["rejected"] and not claims.held


# ---- the audit rows that name the memory ----------------------------------------------

_REMOVAL = "finance#0:default_label"
# The label of a pinned head that carries a removal, as `audit_label.label_of` names it.
_REMOVAL_LABEL = {
    "namespace": "n",
    "input_namespaces": [],
    "label_set_id": 0,
    "reach_removed": [_REMOVAL],
}


def _stored_heads(monkeypatch: pytest.MonkeyPatch, heads: Callable[[], list[MemoryRow]]) -> None:
    """The store's read of heads by id (`reads._clickhouse_rows_by_ids`) over `heads()`, each
    found under the names its statement names: a served read's label scope names, or a
    write's namespace alone."""

    async def by_ids(_org: str, ids: Any, _names: str, params: Any, **_: Any) -> list[MemoryRow]:
        held = params.get("lk_n", [params.get("ns")])
        return [h for h in heads() if str(h.memory_id) in ids and h.namespace in held]

    monkeypatch.setattr(app.reads, "_clickhouse_rows_by_ids", by_ids)


async def test_a_change_is_asked_of_a_pin_stored_in_the_shadow_its_caller_reads(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.suggest_change`, or the list that judges a filed change, looks for
    the memory in the namespace alone: a pin a labelled write stored in the derived shadow
    answers 404 to an agent that reads it, or its request is closed as one whose memory is
    gone. The request is filed under the namespace, against the shadow head's version. A
    caller that reads no set of the shadow is answered as for a missing memory."""
    shadow, sets = shadow_of("n"), [(7,)]
    _stored_heads(monkeypatch, lambda: [_head(namespace=shadow, label_set_id=7)])
    put: list[dict[str, Any]] = []
    closes: list[str] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow_of(t): sets[0] for t in targets or ()})

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(
            *(_group(_MID, r["fingerprint"], _AT, value_sha256=sha256_value(_NEW)) for r in put)
        )

    def close(coro: Any, name: str) -> None:
        coro.close()
        closes.append(name)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(app, "create_deferred_task", close)
    asks = SuggestChangeInput(org="o", namespace="n", memory_id=_MID, action="text", value=_NEW)
    assert (await app.suggest(asks)).recorded
    assert [(r["namespace"], r["memory_id"], r["base_version"]) for r in put] == [
        ("n", _MID, _VERSION)
    ]
    waiting, heads = await _judged()
    assert ([g.memory_id for g in waiting], closes) == ([_MID], [])
    assert [h.namespace for h in heads[_MID]] == [shadow]
    sets[0] = ()
    with pytest.raises(NotFoundError):
        await app.suggest(asks)
    # A caller that reads no set of the shadow judges the change by the same head, so its
    # list closes nothing that waits for every other caller, and shows no card of it.
    waiting, _ = await _judged()
    assert ([g.memory_id for g in waiting], closes) == ([_MID], [])
    assert await app._cards("o", "n") == ([], False)


def _reads_set(monkeypatch: pytest.MonkeyPatch, label_set: int) -> None:
    """The request's label scope reads `label_set` of the derived shadow."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets, shadows={shadow_of(t): (label_set,) for t in targets or ()}
        )

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_a_change_is_judged_shown_and_decided_on_the_shared_version_beside_a_kept_one(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's kept version keeps the memory's id beside the shared version, in the
    derived shadow, and is theirs alone. Fails when a change request is judged, shown or
    decided on it: the person's newer kept version, which holds the asked text and no pin,
    would close the agents' requests for every reader and so tell them something of a
    version they never read, show the person's own text on the card, and an accept would
    revise the kept copy where the memory every other reader is served stays as it was."""
    kept_entry = label_scope.kept_entry("ann@acme.com")
    shared = _head()
    kept = _head(
        namespace=shadow_of("n"),
        user_id="ann@acme.com",
        label_set_id=7,
        input_namespaces=("n", kept_entry),
        version=_VERSION + 1,
        value=_NEW,
        pinned=False,
    )
    _stored_heads(monkeypatch, lambda: [shared, kept])
    _reads_set(monkeypatch, 7)
    text = _group(_MID, "f" * 64, _AT, value_sha256=sha256_value(_NEW))
    unpin = _group(_MID, "e" * 64, _AT, action="unpin")
    closes: list[str] = []
    revised: list[MemoryRow] = []
    put: list[dict[str, Any]] = []

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(text, unpin)

    def close(coro: Any, name: str) -> None:
        coro.close()
        closes.append(name)

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def texts(*_: Any, **__: Any) -> dict[Any, Any]:
        return {(_MID, "f" * 64): _texts(json.dumps(_NEW))}

    async def revise(
        input: Any, head: MemoryRow, *, op: str, labelled: bool, drawn_from: Any = None
    ) -> Any:
        revised.append(head)
        return SimpleNamespace(updated=True)

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    _opened(monkeypatch, page)
    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(app, "create_deferred_task", close)
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app, "_decides", lambda: True)
    monkeypatch.setattr(app.audit, "emit", passes)
    monkeypatch.setattr("server.memory.app.update.revise_fetched_row", revise)
    waiting, _ = await _judged()
    assert (waiting, closes) == ([text, unpin], [])
    (card,), _ = await app._cards("o", "n")
    assert (card.head.namespace, card.head.version, card.head.value) == ("n", _VERSION, _HELD)
    said = await app.decide(_decide("accept"))
    assert (said.decided, said.state) == (True, "accepted")
    assert [(h.namespace, h.version) for h in revised] == [("n", _VERSION)]
    assert [r["state"] for r in put] == ["accepted"]


async def test_a_card_shows_the_newest_shared_head_its_caller_reads_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace and its derived shadow each hold a shared head of the memory, as a
    labelled write leaves them when retiring the other version fails, and the newer is in
    a set the caller does not read. Fails when the card is dropped or shown by the head the
    caller may not read, or when the head it shows, which carries a removal, is served
    without the request's audit rows noting it (`audit_label.note`)."""
    from server.core import request_work

    older = _head(reach_removed=(_REMOVAL,))
    newer = _head(namespace=shadow_of("n"), label_set_id=8, version=_VERSION + 1, value=_NEW)
    _stored_heads(monkeypatch, lambda: [older, newer])
    _reads_set(monkeypatch, 7)

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(_group(_MID, "f1", _AT, value_sha256=sha256_value("another text")))

    async def texts(_org: str, _ns: str, shown: Any, **_: Any) -> dict[Any, domain.Asked]:
        return {pair: _texts(json.dumps("another text")) for pair in shown}

    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(store, "texts", texts)
    monkeypatch.setattr(app, "_decides", lambda: False)
    with request_work.bind(request_work.RequestWork()):
        answer = await app.list_cards(ChangeRequestsInput(org="o", namespace="n"))
        stored = _stored("memory.change_requests", {"memory_id": _MID})
    assert [(c.memory_id, c.current.value) for c in answer.cards] == [(_MID, _HELD)]
    assert stored["row_labels"] == [_REMOVAL_LABEL], stored


async def test_a_change_stays_open_while_both_names_hold_a_shared_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace and its derived shadow each hold a shared head of the memory, as a
    labelled write leaves them when retiring the other version fails, and the newer holds
    the text the change asks for. Fails when that newer head settles the change for every
    caller: one that does not read it is still served the older head, of which the change
    may still be asked. Once one shared head is left, it settles the change."""
    older = _head()
    newer = _head(namespace=shadow_of("n"), label_set_id=8, version=_VERSION + 1, value=_NEW)
    heads = [older, newer]
    _stored_heads(monkeypatch, lambda: list(heads))
    change = _group(_MID, "f1", _AT, value_sha256=sha256_value(_NEW))
    put: list[dict[str, Any]] = []
    later: list[Any] = []

    async def page(*_: Any, **__: Any) -> store.Window:
        return _window(change)

    async def keep(rows: Any, **_: Any) -> None:
        put.extend(rows)

    monkeypatch.setattr(store, "open_changes", page)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(app, "create_deferred_task", lambda coro, name: later.append(coro))
    waiting, _ = await _judged()
    assert (waiting, later) == ([change], [])
    heads.remove(older)  # the retirement of the namespace's version landed
    waiting, _ = await _judged()
    assert waiting == []
    for close in later:
        await close
    assert [(r["fingerprint"], r["state"]) for r in put] == [("f1", "closed")]


def _stored(event: str, subject: dict[str, Any]) -> dict[str, Any]:
    """The subject an audit row of the namespace stores, through the funnel."""
    from server.observability.audit import audit_row

    return dict(json.loads(audit_row(event, "o", "n", "a", subject)["subject"]))


async def test_a_suggestion_names_a_memory_carrying_a_removal_only_to_its_readers(
    asked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.suggest_change` reads the head and writes only a change request: the store's
    head read notes it, so the transport's audit row of the call carries its label."""
    from server.core import request_work

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def keep(rows: Any, **_: Any) -> None:
        return None

    async def none_open(*_: Any, **__: Any) -> store.Window:
        return _window()

    _stored_heads(monkeypatch, lambda: [_head(reach_removed=(_REMOVAL,))])
    monkeypatch.setattr(store, "open_changes", none_open)
    monkeypatch.setattr(app, "require_fleet_cached", passes)
    monkeypatch.setattr(app.blacklist_guard, "enforce_on_insert", passes)
    monkeypatch.setattr(store, "put", keep)
    with request_work.bind(request_work.RequestWork()):
        asks = SuggestChangeInput(org="o", namespace="n", memory_id=_MID, action="text", value="x")
        assert (await app.suggest(asks)).recorded
        stored = _stored("memory.suggest_change", {"memory_id": _MID, "action": "text"})
    assert stored["row_labels"] == [_REMOVAL_LABEL], stored


async def test_a_rejected_change_names_a_memory_carrying_a_removal_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reject writes the decision alone: the store's head read notes the head, so the
    `memory.change_request` row and the transport's row of the call carry its label; a
    plain head's carry none."""
    from server.core import request_work

    async def ready(*_: Any) -> None:
        return None

    removed = [True]
    _stored_heads(monkeypatch, lambda: [_head(reach_removed=(_REMOVAL,) if removed[0] else ())])

    async def waiting(*_: Any, **__: Any) -> Any:
        return _group(_MID, "f" * 64, _AT)

    async def keep(rows: Any, **_: Any) -> None:
        return None

    emitted: list[dict[str, Any]] = []

    async def emit(event: str, **row: Any) -> None:
        emitted.append(_stored(event, row["subject"]))

    memory_claims(monkeypatch)
    monkeypatch.setattr(app, "_decides", lambda: True)
    monkeypatch.setattr(app, "require_fleet_cached", ready)
    monkeypatch.setattr(app, "_open_change", waiting)
    monkeypatch.setattr(store, "put", keep)
    monkeypatch.setattr(app.audit, "emit", emit)
    decision = ChangeRequestDecideInput(
        org="o",
        namespace="n",
        memory_id=_MID,
        fingerprint="f" * 64,
        decision="reject",
        if_version=_VERSION,
    )
    for labels in ([_REMOVAL_LABEL], None):
        removed[0] = labels is not None
        with request_work.bind(request_work.RequestWork()):
            assert (await app.decide(decision)).state == "rejected"
            transport = _stored("memory.change_request_decide", {"memory_id": _MID})
        assert emitted[-1].get("row_labels") == labels, emitted[-1]
        assert transport.get("row_labels") == labels, transport


async def test_a_read_of_open_changes_runs_under_a_memory_ceiling() -> None:
    """Fails when a statement of a read of the open changes, the queue's or the one a
    decision names, runs with no memory ceiling: its cut of the namespace, the judging of
    each range, the read of the changes kept. A statement that held more than its range
    would take the replica's memory instead of failing one request."""
    ceilings: list[Any] = []

    class Recording:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            ceilings.append(core_ch._ceilings_var.get())
            if " AS cuts" in sql:
                return [{"cuts": [(_MID, "f" * 16)]}]
            if "WITH argMaxIf" in sql:
                return []
            at = datetime(2026, 1, 1)
            return [{"memory_id": _MID, "fingerprint": "f" * 64, "last_asked": at, "keys": 1}]

    await store.open_changes("o", "n", label=LabelScope(("n",)), ch=Recording())
    await store.open_change("o", "n", _MID, "f" * 64, ch=Recording())
    assert ceilings == [{"max_memory_usage": store.OPEN_READ_MEMORY}] * 5


async def test_a_read_of_open_changes_past_its_memory_ceiling_is_refused_for_good() -> None:
    """Fails when a read of the open changes that meets its own memory ceiling answers a
    bare ClickHouse error, or a refusal an SDK resends: the same read holds as much again.
    It answers a 503 that names it, with no retry hint, `retryable` false and of the
    `configuration` category, which no SDK resends; any other error of the read is its
    own."""

    class Refusing:
        def __init__(self, text: str) -> None:
            self.text = text

        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            raise DatabaseError(self.text)

    over = Refusing(
        "Code: 241. DB::Exception: Query memory limit exceeded: would use 256.01 MiB,"
        " maximum: 256.00 MiB. (MEMORY_LIMIT_EXCEEDED)"
    )
    for read in (
        store.open_changes("o", "n", label=LabelScope(("n",)), ch=over),
        store.open_change("o", "n", _MID, "f" * 64, ch=over),
    ):
        with pytest.raises(BackendUnavailableError) as refused:
            await read
        assert refused.value.to_detail() == {
            "code": "BACKEND_UNAVAILABLE",
            "message": refused.value.message,
            "operation": "",
            "outcome_unknown": False,
            "reason": "open_changes_past_ceiling",
            "retryable": False,
            "category": "configuration",
        }
        assert isinstance(refused.value.__cause__, DatabaseError)
    timed = Refusing("Code: 159. DB::Exception: Timeout exceeded. (TIMEOUT_EXCEEDED)")
    with pytest.raises(DatabaseError, match="Code: 159"):
        await store.open_change("o", "n", _MID, "f" * 64, ch=timed)
