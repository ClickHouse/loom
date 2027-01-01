"""A pinned memory guards its key whatever identity writes it (`server.memory.app.pin_guard`):
what the refusal says, which writes pass beside a pin, and that both stores name one holder."""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import label_scope, naming, per_item_scope, request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, LabelTooWideError
from server.core.hashing import served_row_value, sha256_value
from server.core.label_scope import AdmitContext, ItemRef, LabelScope, RequestedRow
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    bind_request_read_filters,
)
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.api.models_crud import MemorySetInput, MemoryUpdateByIdInput
from server.memory.api.models_labels import Disclosure, DisclosurePreview
from server.memory.app import (
    blacklist_guard,
    bulk_labels,
    bulk_set,
    copy_ops,
    disclose_row,
    disclosure,
    labels,
    pin_guard,
    write,
)
from server.memory.app import handlers as mem
from server.memory.app import update as update_mod
from server.memory.app.bulk_rows import (
    _bulk_build_rows,
    _bulk_skip_gate,
    _BulkWriteState,
    _pinned_holder,
)
from server.memory.app.bulk_set import _apply_verdicts
from server.memory.app.get_output import set_input_from_row
from server.memory.app.write import _guard_existing_row
from server.memory.domain import fact_scope, review_policy
from server.memory.domain import labels as label_rules
from server.memory.domain.conflicts import ConflictResult, pinned_peer_text
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Pair,
    Resolved,
    RevisedRow,
    TargetFacts,
    compute,
)
from server.memory.domain.protection import PEOPLE, MemoryProtectedError
from server.memory.domain.review_policy import NamespaceRules
from server.memory.store import MemoryRow, conflict_candidates, pg_memory
from server.memory.store.conflict_candidates import (
    UNLABELLED,
    PinnedHolder,
    WrittenLabel,
    pinned_key_holders,
)
from server.memory.store.rows import (
    Identity,
    build_first_version_row,
    build_memory_version_row,
    identity_key,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_store import MemoryStore, wire_memory_store

_KEY = "release-cut"
_PINNED = "release branches are cut on Tuesdays"
_OTHER = "release branches are cut on Fridays"
_THIRD = "release branches are cut on Mondays"
_REMOVED = "finance#0:default_label"
_PAST = naive_utc_now() - timedelta(days=1)
_WRITER = Identity(org="o", namespace="n", agent="second", user_id="alice", session_id="s-2")


def _holder(**changes: Any) -> PinnedHolder:
    held = PinnedHolder("everywhere", "pin-1", "alice", "-", sha256_value(_PINNED), own=False)
    return held._replace(**changes)


def _set(value: str, **fields: Any) -> MemorySetInput:
    return MemorySetInput(**_WRITER.model_dump(), memory_key=_KEY, value=value, **fields)


def _head(value: str, **fields: Any) -> MemoryRow:
    now = naive_utc_now()
    return MemoryRow(
        **_WRITER.model_dump(),
        memory_id="own-1",
        memory_key=_KEY,
        memory_type="semantic",
        value=value,
        content_sha256=sha256_value(value),
        confidence=1.0,
        version=1,
        **{"pinned": False, "created_at": now, "expires_at": None, **fields},
    )


def _version(value: str, **fields: Any) -> dict[str, Any]:
    """The version row an update or a restore is about to write."""
    return build_memory_version_row(_head(value), **fields)


async def _refusal(existing: MemoryRow | None, write: MemorySetInput, holder: PinnedHolder) -> dict:
    with pytest.raises(HTTPException) as refused:
        await _guard_existing_row(existing, write, "", holder, label=None)
    assert refused.value.status_code == 409
    detail: dict[str, Any] = refused.value.detail
    return detail


async def _hiding(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """A label scope that leaves out the rows carrying `_REMOVED`."""
    return LabelScope(targets=targets, unheld={"n": (_REMOVED,)})


async def _not_held(_org: str, _entries: Sequence[str]) -> bool:
    """The gate's answer for an entry the label scope did not find held: not held now
    (`conflict_candidates.pinned_key_holders`'s `held_now`)."""
    return False


@pytest.fixture
def own_user() -> Iterator[None]:
    """The request's token reads alice's rows alone."""
    bind_request_read_filters(None, ReadFilters("own_user", "alice", None))
    yield
    bind_request_read_filters(None, WHOLE_NAMESPACE)


# ---- what the refusal says ----------------------------------------------------------


async def test_refusal_names_no_bypass() -> None:
    detail = await _refusal(None, _set(_OTHER), _holder())
    assert detail["pinned_blocker_id"] == "pin-1" and detail["peer_ids"] == ["pin-1"]
    _, dry = await _guard_existing_row(None, _set(_OTHER, dry_run=True), "", _holder(), label=None)
    assert dry is not None and (dry.conflict_verdict, dry.noop) == ("rejected", True)
    for text in (detail["message"], dry.next, pinned_peer_text(_KEY), pinned_peer_text("")):
        assert "Keep following it." in text and "tell the user" in text
        ways = ("memory.update", "memory.set", "unpin", "pinned=", "own key")
        assert not [way for way in ways if way in text], text


@pytest.mark.parametrize("holder", [_holder(user_id="-"), _holder(hidden=True)])
async def test_a_holder_the_writer_may_not_read_refuses_unnamed(
    own_user: None, holder: PinnedHolder
) -> None:
    # Its own text too: a pass would tell the writer what the hidden row says.
    for value in (_OTHER, _PINNED):
        detail = await _refusal(None, _set(value), holder)
        assert (detail["pinned_blocker_id"], detail["peer_ids"]) == ("", [])


# ---- what passes beside a pin -------------------------------------------------------


async def test_restated_value_passes() -> None:
    assert await _guard_existing_row(None, _set(_PINNED), "", _holder(), label=None) == (
        False,
        None,
    )
    assert await _guard_existing_row(_head(_OTHER), _set(_OTHER), "", _holder(), label=None) == (
        True,
        None,
    )


@pytest.mark.parametrize(
    "head",
    [_head(_OTHER, status="superseded"), _head(_OTHER, expires_at=_PAST)],
    ids=["retired", "expired"],
)
async def test_a_text_its_own_row_does_not_serve_is_no_restatement(head: MemoryRow) -> None:
    await _refusal(head, _set(_OTHER), _holder())


async def test_a_text_said_again_for_another_scope_meets_the_pin_there() -> None:
    write = _set(_OTHER, tags=["scope:session", "lineage:l1"])
    await _refusal(_head(_OTHER), write, _holder(scope_id="session|l1"))


async def test_a_create_over_the_writers_own_row_is_told_the_row_exists() -> None:
    write = _set(_PINNED + ".", if_match_sha256="absent")
    assert await _guard_existing_row(_head(_OTHER), write, "", _holder(), label=None) == (
        False,
        None,
    )
    await _refusal(None, write, _holder())


def test_a_copy_never_replaces_the_pinned_row_itself() -> None:
    assert not pin_guard.refuses(_holder(), sha256_value(_PINNED), valid_to=None)
    assert pin_guard.refuses(_holder(own=True), sha256_value(_PINNED), valid_to=None)


@pytest.mark.pinned_holders
async def test_a_text_past_its_own_end_is_refused_over_the_pinned_row_itself_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No search serves it beside the pin, but over the pin it would replace what one serves."""
    over, later = _set(_OTHER, valid_to=_PAST), _set(_OTHER, valid_to=_PAST + timedelta(days=2))
    held = _holder()

    async def holders(*_: Any, **__: Any) -> dict[tuple[str, str], PinnedHolder]:
        return {(_KEY, "everywhere"): held}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    assert await _guard_existing_row(None, over, "", held, label=None) == (False, None)
    await pin_guard.refuse_beside_pin(_version(_OTHER, valid_to=_PAST), ch=None)
    await _refusal(None, later, held)
    await _refusal(_head(_PINNED, pinned=True), over, held)
    held = _holder(own=True)
    with pytest.raises(HTTPException):
        await pin_guard.refuse_beside_pin(_version(_OTHER, valid_to=_PAST), ch=None)


@pytest.mark.pinned_holders
async def test_a_row_that_pins_or_is_not_served_asks_for_no_holder() -> None:
    # `ch` is None: a statement would raise.
    await pin_guard.refuse_beside_pin(_version(_OTHER, pinned=1), ch=None)
    await pin_guard.refuse_beside_pin(_version(_OTHER, status="proposed"), ch=None)
    await pin_guard.refuse_beside_pin(_version(_OTHER), ch=None, head=_head(_OTHER))


@pytest.mark.pinned_holders
@pytest.mark.parametrize("unserved", [{"valid_to": _PAST}, {"status": "duplicate"}])
async def test_a_change_of_tags_over_a_row_no_read_serves_passes(unserved: dict[str, Any]) -> None:
    head, row = _head(_OTHER, **unserved), _version(_OTHER, tags=["team:infra"], **unserved)
    await pin_guard.refuse_beside_pin(row, ch=None, head=head)  # a statement would raise


@pytest.mark.pinned_holders
@pytest.mark.parametrize(
    "held",
    [{"expires_at": _PAST}, {"status": "duplicate"}, {"tags": ["scope:session"]}],
    ids=["expired", "duplicate", "of-another-scope"],
)
async def test_a_version_that_brings_its_text_beside_the_pin_is_refused(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    async def holders(*_: Any, **__: Any) -> dict[tuple[str, str], PinnedHolder]:
        return {(_KEY, "everywhere"): _holder()}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    with pytest.raises(HTTPException) as refused:
        await pin_guard.refuse_beside_pin(_version(_OTHER), ch=None, head=_head(_OTHER, **held))
    assert refused.value.detail["pinned_blocker_id"] == "pin-1"


@pytest.mark.parametrize(
    ("held", "entry", "holder"),
    [
        ({"valid_to": _PAST}, {"ttl_seconds": 60}, _holder(memory_id="own-1", own=True)),
        ({}, {"tags": ["scope:session", "lineage:l1"]}, _holder(scope_id="session|l1")),
    ],
    ids=["ended", "under-another-scope"],
)
async def test_a_writers_own_pinned_text_again_passes_in_a_batch_as_in_a_set(
    held: dict[str, Any], entry: dict[str, Any], holder: PinnedHolder
) -> None:
    own = _head(_OTHER, pinned=True, **held)
    assert await _guard_existing_row(own, _set(_OTHER, **entry), "", holder, label=None) == (
        True,
        None,
    )
    state = _BulkWriteState(
        existing_rows={_KEY: own},
        existing_sha={_KEY: own.content_sha256},
        existing_pinned={_KEY: True},
    )
    item = _BulkSetEntry(memory_key=_KEY, value=_OTHER, **entry)
    assert not _bulk_skip_gate(item, own.content_sha256, state, None, holder)
    assert state.skipped_pinned == []


PEOPLE_ONLY = {("o", "n"): NamespaceRules("", PEOPLE)}


async def test_an_agents_new_pin_stands_beside_no_row_a_person_stands_behind() -> None:
    """Over which reads would rank it: a set, a dry run, and an entry of a batch."""
    persons, agents = _holder(held_by="pin", version=4), _holder()
    pin = _set(_OTHER, pinned=True)
    with review_policy.known(PEOPLE_ONLY):
        with pytest.raises(MemoryProtectedError) as refused:
            await _guard_existing_row(None, pin, "", persons, label=None)
        _, dry = await _guard_existing_row(
            None, _set(_OTHER, pinned=True, dry_run=True), "", persons, label=None
        )
        assert await _guard_existing_row(None, pin, "", agents, label=None) == (False, None)
        # The writer's own pinned row is judged by the commit, over its head.
        own = _head(_THIRD, pinned=True)
        assert await _guard_existing_row(own, pin, "", persons, label=None) == (False, None)
    named = {k: refused.value.extra[k] for k in ("memory_id", "version", "held_by")}
    assert named == {"memory_id": "pin-1", "version": 4, "held_by": "pin"}
    assert dry is not None and dry.memory_id == "pin-1"
    assert dry.next.endswith(refused.value.message)
    with review_policy.known({("o", "n"): NamespaceRules()}):
        assert await _guard_existing_row(None, pin, "", persons, label=None) == (False, None)
    for people_only, blocked in ((True, [_KEY]), (False, [])):
        state = _BulkWriteState(people_only=people_only)
        item = _BulkSetEntry(memory_key=_KEY, value=_OTHER, pinned=True)
        assert _bulk_skip_gate(item, sha256_value(_OTHER), state, None, persons) == people_only
        assert (state.skipped_protected, state.skipped_pinned) == (blocked, [])


async def test_an_entry_written_alone_meets_the_protection_of_the_row_it_would_replace() -> None:
    """An entry `memory.bulk_set` or `memory.import` writes alone meets the protection of
    the row it replaces before the pin: it is refused, and its dry run answers the refusal
    as a verdict that names the row and carries the refusal the batch's answer reads."""
    write, dry_run = _set(_OTHER), _set(_OTHER, dry_run=True)
    write._audited_as = dry_run._audited_as = "memory.bulk_set"
    head = _head(_PINNED, pinned=True)
    with review_policy.known(PEOPLE_ONLY):
        with pytest.raises(MemoryProtectedError) as refused:
            await _guard_existing_row(head, write, "", None, label=None)
        _, dry = await _guard_existing_row(head, dry_run, "", None, label=None)
    assert refused.value.extra["memory_id"] == "own-1"
    assert dry is not None and (dry.memory_id, dry.conflict_verdict) == ("own-1", "rejected")
    assert dry.next.endswith(refused.value.message)
    assert dry._refusal == refused.value.to_detail()


@pytest.mark.parametrize(
    ("sent", "fields", "own", "refused"),
    [
        (_OTHER, {"pinned": True}, {}, True),
        (_THIRD, {"pinned": True}, {}, False),
        (_THIRD, {}, {"tags": ["scope:session"]}, False),  # it keeps its own scope
        (_THIRD, {"tags": ["scope:session", "lineage:l1"]}, {}, True),
        (_THIRD, {"pinned": True, "ttl_seconds": 60}, {"expires_at": _PAST}, True),
        # Neither sends the pin it keeps, nor the second the scope.
        (_THIRD, {"ttl_seconds": 60}, {"valid_to": _PAST}, True),
        (_THIRD, {"ttl_seconds": 60}, {"tags": ["scope:session"], "expires_at": _PAST}, True),
        # A set leaves a head a person stands behind to its commit; a batch skips it.
        (_OTHER, {"pinned": True}, {"pinned_by": ""}, False),
    ],
    ids=[
        "new-text",
        "restated",
        "scope-kept",
        "new-scope",
        "expired",
        "ended",
        "expired-scope-kept",
        "a-persons-own",
    ],
)
@pytest.mark.pinned_holders
async def test_an_agents_own_pin_takes_no_new_text_or_scope_beside_a_persons_row(
    monkeypatch: pytest.MonkeyPatch,
    sent: str,
    fields: dict[str, Any],
    own: dict[str, Any],
    refused: bool,
) -> None:
    """A set and a batch entry over the agent's own pinned row are refused alike."""
    head = _head(_THIRD, **({"pinned": True, "pinned_by": "agent"} | own))
    held_scope = fact_scope.scope_id(head.tags, head.session_id)
    scope_id = "session|l1" if fields.get("tags") else held_scope
    persons = _holder(held_by="pin", scope_id=scope_id)

    async def holders(
        _ch: Any, _writer: Any, _keys: Any, scope_ids: Any, *, others: bool, **_: Any
    ) -> dict[tuple[str, str], PinnedHolder]:
        """The writer's own pinned row before the person's, but once it expired."""
        found = [persons]
        if not others and head.expires_at is None:
            found.append(_holder(own=True, scope_id=held_scope))
        return {(_KEY, h.scope_id): h for h in found if h.scope_id in scope_ids}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    monkeypatch.setattr(write, "get_client", lambda: None)
    again = _set(sent, **fields)
    with review_policy.known(PEOPLE_ONLY):
        holder = await write._key_holder(again, again.tags, None, label=None)
        if refused:
            with pytest.raises(MemoryProtectedError):
                await _guard_existing_row(head, again, "", holder, label=None)
        else:
            answer = await _guard_existing_row(head, again, "", holder, label=None)
            assert answer == (sent == _THIRD, None)
    state = await _batch(
        monkeypatch, {"value": sent, **fields}, stored=head, holder=persons, people_only=True
    )
    blocker = "pin-1" if refused else str(head.memory_id) if not head.pinned_by else ""
    assert (state.skipped_protected, state.skipped_pinned) == ([_KEY] * bool(blocker), [])
    assert {r.pinned_blocker_id for r in state.results} == {blocker}


@pytest.mark.pinned_holders
async def test_a_pinning_write_asks_for_another_identitys_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer's own pinned row would come first and hide it."""
    asked: list[bool] = []

    async def holders(*_: Any, others: bool, **__: Any) -> dict[tuple[str, str], PinnedHolder]:
        asked.append(others)
        return {}

    async def no_rows(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", no_rows)
    await write._key_holder(_set(_OTHER, pinned=True), [], None, label=None)
    await write._key_holder(_set(_OTHER), [], None, label=None)
    assert asked == [True, False]
    batch = MemoryBulkSetInput(
        **_WRITER.model_dump(), entries=[{"memory_key": _KEY, "value": _OTHER, "pinned": True}]
    )
    await bulk_set._bulk_existing_lookup(None, batch, _BulkWriteState())
    assert asked[2:] == [True, True]


@pytest.mark.pinned_holders
async def test_a_batch_over_a_private_note_asks_for_the_pins_of_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key's row keeps its team, so a pinned memory of no team is no pin of it."""
    note = _head(_THIRD, tags=["private-to:payments"])
    scope_id = fact_scope.scope_id(note.tags, note.session_id)
    pins = [_holder(), _holder(scope_id=scope_id)]

    async def holders(
        _ch: Any, _writer: Any, keys: Any, scope_ids: Any, **_: Any
    ) -> dict[tuple[str, str], PinnedHolder]:
        return {(k, h.scope_id): h for k in keys for h in pins if h.scope_id in scope_ids}

    async def stored(*_: Any, **__: Any) -> dict[Any, MemoryRow]:
        return {identity_key(note): note}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", stored)
    batch = MemoryBulkSetInput(
        **_WRITER.model_dump(), entries=[{"memory_key": _KEY, "value": _OTHER}]
    )
    for held in (pins[1], None):
        state = _BulkWriteState()
        await bulk_set._bulk_existing_lookup(None, batch, state)
        (entry,) = batch.entries
        assert _pinned_holder(state, entry, sha256_value(_OTHER), batch.session_id) == held
        pins = pins[:1]


async def test_under_postgres_the_policy_is_captured_before_the_guard_asks_for_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit takes the rule the guard read: one turned on after that read has to move a
    generation the commit holds."""
    order: list[str] = []

    async def generations(_org: str) -> dict[tuple[str, str], int]:
        order.append("policy")
        return {}

    async def fetched(*_: Any) -> tuple[None, None, None, Pair[Any], None, None]:
        return None, None, None, Pair(served=None, hidden=(), live=()), None, None

    async def guard(*_: Any, **__: Any) -> tuple[bool, None]:
        order.append("guard")
        raise LookupError

    monkeypatch.setattr(write.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "policy_generations", generations)
    monkeypatch.setattr(write, "_set_fetch_existing", fetched)
    monkeypatch.setattr(write, "_guard_existing_row", guard)
    monkeypatch.setattr(write, "get_client", lambda: None)
    with pytest.raises(LookupError):
        await write._memory_set_once(_set(_OTHER, pinned=True, dry_run=True))
    assert order == ["policy", "guard"]


@pytest.mark.pinned_holders
async def test_a_new_text_under_an_agents_own_pin_asks_who_else_holds_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[bool] = []

    async def holders(*_: Any, others: bool, **__: Any) -> dict[tuple[str, str], PinnedHolder]:
        asked.append(others)
        return {(_KEY, "everywhere"): _holder(held_by="pin")}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
    head = _head(_THIRD, pinned=True, pinned_by="agent")
    row = build_memory_version_row(head, value=_OTHER, content_sha256=sha256_value(_OTHER))
    with review_policy.known(PEOPLE_ONLY), pytest.raises(MemoryProtectedError):
        await pin_guard.refuse_beside_pin(row, ch=None, head=head)
    assert asked == [True]


def test_bulk_entry_beside_another_agents_pin_is_skipped() -> None:
    def skipped(value: str, **entry: Any) -> _BulkWriteState | None:
        state = _BulkWriteState()
        item = _BulkSetEntry(memory_key=_KEY, value=value, **entry)
        return state if _bulk_skip_gate(item, sha256_value(value), state, None, _holder()) else None

    state = skipped(_OTHER)
    assert state is not None and state.skipped_pinned == [_KEY]
    (result,) = state.results
    assert (result.version, result.conflict_verdict) == (0, "pinned")
    assert result.pinned_blocker_id == "pin-1"
    assert skipped(_PINNED) is None and skipped(_OTHER, pinned=True) is None
    assert skipped(_OTHER, valid_to=_PAST) is None


async def _batch(
    monkeypatch: pytest.MonkeyPatch,
    *entries: dict[str, Any],
    stored: MemoryRow | None = None,
    verdicts: dict[int, ConflictResult] | None = None,
    holder: PinnedHolder | None = None,
    people_only: bool = False,
) -> _BulkWriteState:
    """The settled state of a memory.bulk_set of `entries` for one key, beside `holder`
    (`_holder()`) and over the writer's own `stored` row."""

    async def no_match(**_: Any) -> None:
        return None

    monkeypatch.setattr(blacklist_guard, "find_match", no_match)
    batch = MemoryBulkSetInput(
        **_WRITER.model_dump(),
        entries=[{"memory_key": _KEY, "memory_type": "semantic", **e} for e in entries],
    )
    holder = holder or _holder()
    state = _BulkWriteState(
        pinned_holders={(_KEY, holder.scope_id): holder}, people_only=people_only
    )
    if stored is not None:
        state.existing_rows = {_KEY: stored}
        state.existing_ids = {_KEY: stored.memory_id}
        state.existing_sha = {_KEY: stored.content_sha256}
        state.existing_pinned = {_KEY: bool(stored.pinned)}
    await _bulk_build_rows(batch, state, {})
    await _apply_verdicts(batch, state, [], verdicts or {})
    return state


@pytest.mark.parametrize("stored", [None, _head(_THIRD, pinned=True)], ids=["new", "over-a-pin"])
async def test_a_text_an_earlier_entry_pinned_is_unchanged_in_a_later_one(
    monkeypatch: pytest.MonkeyPatch, stored: MemoryRow | None
) -> None:
    state = await _batch(
        monkeypatch, {"value": _OTHER, "pinned": True}, {"value": _OTHER}, stored=stored
    )
    assert (state.skipped_pinned, state.skipped_unchanged) == ([], 1)
    assert [row["pinned"] for row in state.memory_rows] == [1]


async def test_a_batch_entry_meets_the_pin_over_what_landed_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pinning entry is refused, so the same text after it has no pin of its own.
    rejected = ConflictResult(verdict="rejected", peers=[])
    kept_out = await _batch(
        monkeypatch,
        {"value": _OTHER, "pinned": True},
        {"value": _OTHER},
        {"value": _OTHER},
        verdicts={0: rejected},
    )
    # The row's own text stood beside the pin until the first entry replaced it.
    replaced = await _batch(
        monkeypatch, {"value": _PINNED}, {"value": _OTHER}, stored=_head(_OTHER)
    )
    for state, refused in ((kept_out, 2), (replaced, 1)):
        assert state.skipped_pinned == [_KEY] * refused
        assert {r.pinned_blocker_id for r in state.results[-refused:]} == {"pin-1"}
    assert kept_out.memory_rows == []
    assert [row["content_sha256"] for row in replaced.memory_rows] == [sha256_value(_PINNED)]


async def test_a_batch_entry_past_its_own_end_lands_beside_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = await _batch(monkeypatch, {"value": _OTHER, "valid_to": _PAST})
    assert (state.skipped_pinned, len(state.memory_rows)) == ([], 1)


@pytest.mark.parametrize(
    "first",
    [{"ttl_seconds": 3600}, {"valid_to": datetime.now(UTC) + timedelta(days=1)}],
    ids=["expires", "ends"],
)
async def test_a_later_entry_moves_the_expiry_of_a_text_the_batch_wrote_beside_the_pin(
    monkeypatch: pytest.MonkeyPatch, first: dict[str, Any]
) -> None:
    # The times of a row the batch built carry their zone, unlike a stored row's.
    state = await _batch(
        monkeypatch, {"value": _PINNED, **first}, {"value": _PINNED, "ttl_seconds": 7200}
    )
    assert state.skipped_pinned == []
    assert state.memory_rows[-1]["expires_at"] == state.now_utc + timedelta(seconds=7200)


# ---- the holder of a key and scope, in both stores -----------------------------------


def _rows() -> list[dict[str, Any]]:
    """Pinned rows of the key, and rows that hold it for no other writer."""
    now = naive_utc_now().replace(microsecond=0)
    shared = {"user_id": "-", "session_id": "-"}
    made: list[dict[str, Any]] = [
        {"agent": "first", "memory_id": 1, "version": 5, **shared},
        {"agent": "third", "memory_id": 2, "version": 7, "reach_removed": [_REMOVED]},
        {"agent": "first", "memory_id": 3, "version": 3, "tags": ["scope:session", "lineage:l1"]},
        {"agent": "a4", "memory_id": 4, "version": 9, "pinned": 0, **shared},
        {"agent": "a5", "memory_id": 5, "version": 9, "user_id": "bob"},
        {"agent": "a6", "memory_id": 6, "version": 9, "status": "superseded", **shared},
        {"agent": "a7", "memory_id": 7, "version": 9, "expires_at": now - timedelta(days=1)},
        {"agent": "a8", "memory_id": 8, "version": 9, "tombstoned_at": now, **shared},
        {"agent": "a9", "memory_id": 9, "version": 9, "memory_key": "another", **shared},
        {"agent": "ended", "memory_id": 10, "version": 9, "valid_to": now - timedelta(days=1)},
    ]
    return [
        build_first_version_row(
            {
                "org": "o",
                "namespace": "n",
                "user_id": "alice",
                "session_id": "s-1",
                "memory_key": _KEY,
                "memory_type": "semantic",
                "value": "v",
                "value_json": "{}",
                "content_sha256": sha256_value(row["agent"]),
                "actor": "",
                "source_class": "asserted",
                "confidence": 1.0,
                "pinned": 1,
                **row,
                "memory_id": f"00000000-0000-0000-0000-{row['memory_id']:012d}",
            },
            now=now,
        )
        for row in made
    ]


@pytest.fixture(params=["clickhouse", "postgres"])
def store(request: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A store holding `_rows`: the ClickHouse statement on clickhouse-local, or the filter
    over the Postgres heads."""
    if request.param == "postgres":

        async def heads(_org: str, label: LabelScope, keys: Any) -> list[Any]:
            return [
                r
                for r in _rows()
                if r["memory_key"] in keys
                and r["pinned"]
                and not r["tombstoned_at"]
                and label_scope.admits(r, label)
            ]

        monkeypatch.setattr(conflict_candidates.pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "pinned_key_heads", heads)
        return None
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    return KeptCH(tmp_path, ddl("memory"))


@pytest.mark.pinned_holders
async def test_other_scope_key_passes(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    if store is not None:
        await store.insert("loom.memory", _rows())
    held = await pinned_key_holders(
        store, _WRITER, [_KEY], ["everywhere", "session|l1"], held_now=_not_held
    )
    assert {scope: h.memory_id[-1] for (_, scope), h in held.items()} == {
        "everywhere": "2",  # the newest of the user's own and the shared
        "session|l1": "3",
    }
    assert (
        await pinned_key_holders(store, _WRITER, [_KEY], ["session|l2"], held_now=_not_held) == {}
    )
    # A shared write meets the shared pin alone, and the writer's own row comes first.
    shared = _WRITER.model_copy(update={"user_id": "-", "session_id": "-"})
    (holder,) = (
        await pinned_key_holders(store, shared, [_KEY], ["everywhere"], held_now=_not_held)
    ).values()
    assert (holder.memory_id[-1], holder.own) == ("1", False)
    own = _WRITER.model_copy(update={"agent": "first", "session_id": "-", "user_id": "-"})
    (holder,) = (
        await pinned_key_holders(store, own, [_KEY], ["everywhere"], held_now=_not_held)
    ).values()
    assert holder.own and holder.content_sha256 == sha256_value("first")
    # A row past its `valid_to` holds the key for its own writer alone.
    ended = _WRITER.model_copy(update={"agent": "ended", "session_id": "s-1"})
    (holder,) = (
        await pinned_key_holders(store, ended, [_KEY], ["everywhere"], held_now=_not_held)
    ).values()
    assert holder.own and holder.content_sha256 == sha256_value("ended")
    # What an agent's pinned text may not stand beside: another's row, never the writer's.
    held = await pinned_key_holders(
        store, own, [_KEY], ["everywhere"], others=True, held_now=_not_held
    )
    assert held == {}
    # A row the caller's label scope leaves out holds its key too.
    monkeypatch.setattr(label_scope, "_loader", _hiding)
    held = await pinned_key_holders(
        store, _WRITER, [_KEY], ["everywhere", "session|l1"], held_now=_not_held
    )
    assert {h.memory_id[-1]: h.hidden for h in held.values()} == {"2": True, "3": False}


@pytest.mark.pinned_holders
async def test_a_row_a_person_stands_behind_is_named_before_an_agents_newer_pin(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows()[:2]
    rows[1]["pinned_by"] = "agent"  # the newer one
    if store is None:

        async def heads(*_: Any, **__: Any) -> list[Any]:
            return rows

        monkeypatch.setattr(pg_memory, "pinned_key_heads", heads)
    else:
        await store.insert("loom.memory", rows)
    (holder,) = (
        await pinned_key_holders(store, _WRITER, [_KEY], ["everywhere"], held_now=_not_held)
    ).values()
    assert (holder.memory_id[-1], holder.held_by, holder.version) == ("1", "pin", 5)


# ---- a labelled row, stored in its target's derived shadow ----------------------------

_SHADOW = naming.shadow_of("n")
# Label sets of the shadow by the entries each names, with the id `label_identity` gives:
# one the caller reads, one it reads beside it, and one it does not read.
_HELD, _READ, _UNREAD = ("n2#0",), ("n3#0",), ("fin#0",)
_HELD_SET, _READ_SET, _UNREAD_SET = (
    label_scope.label_identity(entries, 0) for entries in (_HELD, _READ, _UNREAD)
)
_ITEMS = 77  # the item set a per-item label carries beside `_HELD`
_BOB = "user:bob"  # a person entry the caller does not read as
_PIN = "00000000-0000-0000-0000-000000000003"  # the pinned row `_pin_of` stores by default


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write has a caller, whose label scope its pin guard is judged by
    (`pin_guard.written_label`): a test binds no token, which reads as a worker's write."""
    monkeypatch.setattr(pin_guard, "current_auth", lambda: SimpleNamespace(subject="bot"))


async def _reads_held_set(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """The loader's scope: the caller reads the label set `_HELD_SET` of a target's shadow.
    Like the loader, it holds no set for a reserved name, a shadow named as a target too."""
    named = [t for t in targets or () if not naming.is_reserved_name(t)]
    return LabelScope(targets=targets, shadows={naming.shadow_of(t): (_HELD_SET,) for t in named})


def _pinned_in(namespace: str, n: int, **fields: Any) -> dict[str, Any]:
    """Another agent's shared pinned row of the key, stored under `namespace`."""
    now = naive_utc_now().replace(microsecond=0)
    return build_first_version_row(
        {
            "org": "o",
            "namespace": namespace,
            "agent": "first",
            "user_id": "-",
            "session_id": "-",
            "memory_key": _KEY,
            "memory_type": "semantic",
            "value": _PINNED,
            "value_json": "{}",
            "content_sha256": sha256_value(_PINNED),
            "actor": "",
            "source_class": "asserted",
            "confidence": 1.0,
            "pinned": 1,
            "version": 3,
            "memory_id": f"00000000-0000-0000-0000-{n:012d}",
            **fields,
        },
        now=now,
    )


def _pin_of(entries: tuple[str, ...], n: int = 3, *, items: int = 0) -> dict[str, Any]:
    """Another identity's pinned row of the key in the shadow, of the label set that names
    `entries` and carries the item set `items` (0: none): an agent of its own for each
    `n`, since one identity holds one row of a key under one name."""
    return _pinned_in(
        _SHADOW,
        n,
        agent=f"pinner-{n}",
        label_set_id=label_scope.label_identity(entries, items),
        input_namespaces=list(entries),
    )


def _of(
    entries: tuple[str, ...], items: int = 0, *, items_read: bool | None = None
) -> WrittenLabel:
    """A caller's write of the label set that names `entries` and carries `items`; with
    `items_read`, one whose label the request computed, its per-item reads finding every
    item admitting the caller or not (`pin_guard.written_label`); without, a revision's."""
    return WrittenLabel(label_scope.label_identity(entries, items), entries, items_read=items_read)


@pytest.fixture(params=["clickhouse", "postgres"])
def pins(request: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caller: None) -> Any:
    """Where the pinned rows are read: the ClickHouse statement on clickhouse-local (`ch`),
    or the Postgres heads of the names the guard's scope reads, over `rows`. The write has
    a caller."""
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(label_scope, "_loader", _reads_held_set)
    if request.param == "postgres":

        async def heads(org: str, label: LabelScope, keys: Any) -> list[Any]:
            return [
                r
                for r in rows
                if r["org"] == org
                and r["memory_key"] in keys
                and r["pinned"]
                and label_scope.admits(r, label)
            ]

        monkeypatch.setattr(conflict_candidates.pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "pinned_key_heads", heads)
        return SimpleNamespace(ch=None, rows=rows)
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    return SimpleNamespace(ch=KeptCH(tmp_path, ddl("memory")), rows=rows)


def _holding(pins: Any, *entries: str) -> dict[str, Any]:
    """What a scope says the request holds as the loader builds it, which judges only the
    namespaces the label sets it loaded name: `entries` of those, reading as no person.
    `held` on either backend; `admit` too for ClickHouse statements to judge sets by, and
    none under Postgres, where no statement reads the sets."""
    held = AdmitContext(allowed=frozenset(entries))
    return {
        "allowed": held.allowed,
        "held": held,
        "admit": None if pins.ch is None else held,
    }


async def _hold(pins: Any, *rows: dict[str, Any]) -> None:
    pins.rows.extend(rows)
    if pins.ch is not None:
        await pins.ch.insert("loom.memory", list(rows))


def _labelled_head(label_set_id: int = _HELD_SET, entries: tuple[str, ...] = _HELD) -> MemoryRow:
    """The caller's row of the key in the shadow, of a label set naming `entries`: by
    default `_HELD` with no items, the set it reads."""
    return _head(_THIRD).model_copy(
        update={"namespace": _SHADOW, "label_set_id": label_set_id, "input_namespaces": entries}
    )


async def _revise(head: MemoryRow, how: str, ch: Any) -> None:
    """An update of `head` to `_OTHER`, a restore of it, or a copy of its row under the
    caller's identity with its label, as each meets the pin guard."""
    if how == "update":
        await pin_guard.refuse_new_text(head, _OTHER, sha256_value(_OTHER), [], {}, ch=ch)
    elif how == "copy":
        row = build_memory_version_row(head, version=2)
        await copy_ops._refuse_held(row, Pair(None, (), ()), (), "memory.copy_to", ch=ch)
    else:
        await pin_guard.refuse_beside_pin(build_memory_version_row(head, version=2), ch=ch)


def _reading(*sets: int, unread: bool = False) -> Any:
    """A loader whose scope reads `sets` of a target's shadow; with `unread`, one whose
    label sets could not be read, as the loader answers then (`shadows_unread`)."""

    async def loader(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        named = [t for t in targets or () if not naming.is_reserved_name(t)]
        if unread:
            return LabelScope(targets=targets, shadows_unread=True)
        return LabelScope(targets=targets, shadows={naming.shadow_of(t): sets for t in named})

    return loader


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["update", "restore"])
async def test_a_labelled_row_meets_no_pin_of_a_label_set_its_caller_does_not_read(
    pins: Any, how: str
) -> None:
    """Fails when the guard reads the pins of the shadow a labelled row is stored in as a
    target of its own, whose scope holds none of the shadow's label sets: another set's
    pinned row refuses the write and the refusal names its id, both answers about a row the
    caller's labels hide. The write is judged as the caller's memory.set of it is."""
    await _hold(pins, _pin_of(_UNREAD, 1))
    await _revise(_labelled_head(), how, pins.ch)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["update", "restore"])
async def test_a_labelled_row_meets_the_pin_of_its_target_as_its_memory_set_does(
    pins: Any, how: str
) -> None:
    """Fails when the guard reads the shadow alone: another identity's pinned row of the
    target holds the key against a labelled write, as it does against the caller's
    memory.set of the same text."""
    await _hold(pins, _pinned_in("n", 2))
    with pytest.raises(HTTPException) as refused:
        await _revise(_labelled_head(), how, pins.ch)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == "00000000-0000-0000-0000-000000000002"


@pytest.mark.pinned_holders
async def test_a_labelled_write_is_held_by_the_pins_of_its_own_label_set_alone(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holders of a labelled write are read in its target alone: another
    identity's pinned row of the write's own label set, read by every reader of the write,
    lets a different text stand beside it; or when a row of another set, or a shadow row
    at all for an unlabelled write, holds the key, whose readers are not the write's."""
    monkeypatch.setattr(label_scope, "_loader", _reading(_HELD_SET, _READ_SET))
    await _hold(pins, _pin_of(_HELD), _pin_of(_READ, 4), _pin_of(_UNREAD, 5))

    async def held(written: WrittenLabel) -> dict[str, tuple[bool, bool]]:
        found = await pinned_key_holders(
            pins.ch, _WRITER, [_KEY], ["everywhere"], written=written, held_now=_not_held
        )
        return {h.memory_id[-1]: (h.own, h.hidden) for f in found.values() for h in f.each_name}

    assert await held(_of(_HELD)) == {"3": (False, False)}
    assert await held(_of(_READ)) == {"4": (False, False)}
    assert await held(UNLABELLED) == {}
    assert await held(_of(_UNREAD)) == {}
    # Of the target's pin and one of the write's set, each is judged, the newer first.
    await _hold(pins, _pinned_in("n", 6, version=9))
    assert await held(_of(_HELD)) == {"6": (False, False), "3": (False, False)}
    found = await pinned_key_holders(
        pins.ch, _WRITER, [_KEY], ["everywhere"], written=_of(_HELD), held_now=_not_held
    )
    assert [h.memory_id[-1] for h in found[(_KEY, "everywhere")].each_name] == ["6", "3"]


class _PastTheGuard(Exception):
    """Raised by the step a revision takes once both calls of its pin guard let it pass."""


def _updating(
    pins: Any,
    monkeypatch: pytest.MonkeyPatch,
    head: MemoryRow,
    read: LabelSet,
    **sent: Any,
) -> MemoryUpdateByIdInput:
    """memory.update_by_id of `head`, fetched by its id, to `_OTHER` (or with `sent` in
    place of a value) by a caller whose run's reads give the revision the label `read`
    (`update._label_revision`), which it stores joined with the head's
    (`write.revised_label`, over a head whose set carries no item): the call, unembedded,
    which raises `_PastTheGuard` once its new text (`pin_guard.refuse_new_text`) and the
    version row it builds (`pin_guard.refuse_beside_pin`) passed the guard."""
    import server.memory.store as memory_repo
    from server.memory.app import id_namespace

    async def namespace_for_id(*_: Any, **__: Any) -> str:
        return "n"

    async def get_by_id(*_: Any, **__: Any) -> MemoryRow:
        return head

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def reads(*_: Any, **__: Any) -> LabelSet:
        return read

    async def no_items(*_: Any) -> tuple[int, tuple[ItemRef, ...]]:
        return 0, ()

    async def level(row: MemoryRow, _value: str, tags: list[str], **_: Any) -> Any:
        return row.sensitivity, tags

    async def past(*_: Any, **__: Any) -> Any:
        raise _PastTheGuard

    monkeypatch.setattr(update_mod, "get_client", lambda: pins.ch)
    monkeypatch.setattr(update_mod, "gate_row", nothing)
    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(update_mod, "revision_label", reads)
    monkeypatch.setattr(labels, "items_of_set", no_items)
    monkeypatch.setattr(update_mod, "refuse_blacklisted", nothing)
    monkeypatch.setattr(update_mod, "update_sensitivity", level)
    monkeypatch.setattr(update_mod, "get_embedder", lambda: None)
    monkeypatch.setattr(update_mod, "unserved_over", past)
    return MemoryUpdateByIdInput(org="o", memory_id=head.memory_id, **(sent or {"value": _OTHER}))


@pytest.mark.pinned_holders
@pytest.mark.parametrize("read", [_READ, _HELD], ids=["joined", "head-label"])
async def test_an_updates_new_text_meets_the_pins_of_the_label_set_its_row_stores(
    pins: Any, monkeypatch: pytest.MonkeyPatch, read: tuple[str, ...]
) -> None:
    """Fails when memory.update_by_id's new text, whose row stores the label its writer's
    reads give it joined with the head's (`update._revision_label`), is judged beside the
    pinned rows of the head's set: another identity's pin of another text in the set the
    row stores refuses it 409, named, though no pin of the head's set holds the key. A
    revision whose reads add nothing to the head's label keeps the head's set, beside no
    pin."""
    joined = (*_HELD, *_READ)
    monkeypatch.setattr(
        label_scope, "_loader", _reading(_HELD_SET, label_scope.label_identity(joined, 0))
    )
    await _hold(pins, _pin_of(joined))
    call = _updating(pins, monkeypatch, _labelled_head(), _computed(read))
    if read == _HELD:
        with pytest.raises(_PastTheGuard):
            await update_mod.handle_memory_update_by_id(call)
        return
    with pytest.raises(HTTPException) as refused:
        await update_mod.handle_memory_update_by_id(call)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == _PIN


@pytest.mark.pinned_holders
@pytest.mark.parametrize(
    ("unchecked", "admits"),
    [
        ("none", True),
        ("past-bound", True),
        ("unverified", True),
        ("past-bound", False),
        ("unverified", False),
    ],
    ids=["none", "past-bound", "unverified", "past-bound-not-admitted", "unverified-not-admitted"],
)
async def test_an_updates_joined_label_of_items_meets_the_pins_its_writers_check_reads(
    pins: Any, monkeypatch: pytest.MonkeyPatch, unchecked: str, admits: bool
) -> None:
    """Fails when memory.update_by_id judges the label it stores, its writer's label of
    items joined with the head's, as a label no check of the request answers: the
    request's scope left that set out unchecked (a `none` ceiling, a check of item sets
    that stopped at a bound, or one that could not be verified), so only the writer's own
    settlement of its items reads the set's pins, as memory.set's does. Where every item
    admits the caller, another identity's pin of another text there refuses the update
    409, unnamed, and no 503 answers for the unverified check; where an item refuses the
    caller, no pin of that set is read and the update passes its guard, with no 503
    either."""
    per_item, fields = _UNCHECKED[unchecked]
    joined = (*_HELD, *_READ)

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = _holding(pins, *joined)
        return LabelScope(targets=targets, org=org, **held, **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    await _hold(pins, _pin_of(joined, items=_ITEMS))
    read = _computed(_READ, _ITEMS, names_items=admits)
    call = _updating(pins, monkeypatch, _labelled_head(), read)
    with per_item_scope.bound(per_item):
        if not admits:
            with pytest.raises(_PastTheGuard):
                await update_mod.handle_memory_update_by_id(call)
            return
        with pytest.raises(HTTPException) as refused:
            await update_mod.handle_memory_update_by_id(call)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == ""


@pytest.mark.pinned_holders
@pytest.mark.parametrize("admits", [True, False], ids=["admitted", "not-admitted"])
async def test_an_updates_scope_move_under_a_joined_label_of_items_meets_its_sets_pins(
    pins: Any, monkeypatch: pytest.MonkeyPatch, admits: bool
) -> None:
    """Fails when memory.update_by_id that keeps its row's text and moves it to another
    scope by its tags, under its writer's label of items joined with the head's, judges
    the version row it builds (`pin_guard.refuse_beside_pin`, after `refuse_new_text`
    passed a text it keeps) as a label no check of the request answers: past a bound the
    scope left the joined set out, and where every item admits the caller another
    identity's pin of another text there, in the scope the row moves to, refuses it 409,
    unnamed; where an item refuses the caller, the update passes its guard."""
    per_item, fields = _UNCHECKED["past-bound"]
    joined = (*_HELD, *_READ)
    moved = ["scope:session", "lineage:l1"]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *joined), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    pin = _pinned_in(_SHADOW, 3, agent="pinner-3", tags=moved, **_set_columns(joined, _ITEMS))
    await _hold(pins, pin)
    read = _computed(_READ, _ITEMS, names_items=admits)
    call = _updating(pins, monkeypatch, _labelled_head(), read, tags=moved)
    with per_item_scope.bound(per_item):
        if not admits:
            with pytest.raises(_PastTheGuard):
                await update_mod.handle_memory_update_by_id(call)
            return
        with pytest.raises(HTTPException) as refused:
            await update_mod.handle_memory_update_by_id(call)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == ""


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["memory.set", "update", "restore"])
async def test_a_write_that_restates_its_targets_pin_meets_another_text_pinned_in_its_set(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the guard keeps one pinned row of a key and scope across the names a
    labelled write is judged beside: the target's newer pin, whose text the write says
    again, would stand for both, and the write would land beside another identity's pin of
    its own set, which says another text to every reader of the write. The pin of each
    name is judged: the target's lets the restatement pass, and the set's refuses it,
    named, as the caller reads it."""

    async def no_offer(change: Any) -> tuple[str, dict[str, Any]]:
        return "", {}

    monkeypatch.setattr(pin_guard.change_requests, "offer", no_offer)
    label = _computed(_HELD)
    head = _labelled_head()

    async def writes() -> None:
        if how == "memory.set":
            body = _set(_PINNED)
            holder = await write._key_holder(body, [], pins.ch, label=label)
            await _guard_existing_row(None, body, "", holder, label=label)
        elif how == "update":
            await pin_guard.refuse_new_text(
                head, _PINNED, sha256_value(_PINNED), [], {}, ch=pins.ch
            )
        else:
            said = head.model_copy(
                update={"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
            )
            await pin_guard.refuse_beside_pin(build_memory_version_row(said, version=2), ch=pins.ch)

    await _hold(pins, _pinned_in("n", 2, version=9))
    await writes()  # the target's pin alone: its text, said again, passes
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    await _hold(pins, _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD), **other))
    with pytest.raises(HTTPException) as refused:
        await writes()
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == _PIN


def _set_columns(entries: tuple[str, ...], items: int = 0) -> dict[str, Any]:
    """The label columns of a row of the set that names `entries` and carries `items`."""
    return {
        "label_set_id": label_scope.label_identity(entries, items),
        "input_namespaces": list(entries),
    }


@pytest.mark.pinned_holders
@pytest.mark.parametrize("entries", [_HELD, _UNREAD], ids=["held", "declared"])
async def test_unread_label_state_refuses_a_labelled_write_whatever_its_set_holds(
    pins: Any, monkeypatch: pytest.MonkeyPatch, entries: tuple[str, ...]
) -> None:
    """Fails when label sets that could not be read let a labelled write stand beside a
    pinned row of its own set, or answer it by whether one is there: the scope can say
    neither whether the caller reads the set nor what it holds, so a caller that declares
    a namespace it does not read would learn whether another identity pinned the key among
    that namespace's rows. The write is refused, 503 `label_state_unavailable`, alike with
    and without a pin; an unlabelled write still reads no shadow row."""
    monkeypatch.setattr(label_scope, "_loader", _reading(unread=True))
    head = _labelled_head(label_scope.label_identity(entries, 0), entries)

    async def refusal() -> tuple[int, str, dict[str, Any]]:
        with pytest.raises(BackendUnavailableError) as refused:
            await _revise(head, "update", pins.ch)
        return refused.value.status_code, str(refused.value), refused.value.extra

    unpinned = await refusal()
    await _hold(pins, _pin_of(entries))
    assert await refusal() == unpinned
    assert unpinned[0] == 503 and unpinned[2]["reason"] == "label_state_unavailable"
    assert (
        await pinned_key_holders(pins.ch, _WRITER, [_KEY], ["everywhere"], held_now=_not_held) == {}
    )


@pytest.mark.pinned_holders
async def test_the_guard_notes_a_label_set_as_served_only_beside_a_pinned_row(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard notes the label sets its scope lets in as served where it finds
    no pinned row: a reply that noted no row falls back on every set the request's scopes
    let in (`run_reads._record_served`), so the guard's scope, which serves nothing, would
    widen the labels of the run's later writes. An unlabelled write takes no scope then,
    and a labelled one takes it apart from what the reply records; beside a pinned row
    either takes it as a read does."""
    taken: list[tuple[str, ...] | None] = []

    async def noting(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        taken.append(targets)
        found = await _reads_held_set(org, targets)
        request_work.note_admitted(found.readable_sets, {})  # as `_note_taken` notes it
        return found

    monkeypatch.setattr(label_scope, "_loader", noting)

    async def noted(written: WrittenLabel) -> dict[str, set[int]]:
        with request_work.collect_served() as served:
            await pinned_key_holders(
                pins.ch, _WRITER, [_KEY], ["everywhere"], written=written, held_now=_not_held
            )
        return served.admitted

    assert (await noted(UNLABELLED), taken) == ({}, [])
    assert await noted(_of(_HELD)) == {}
    await _hold(pins, _pin_of(_HELD))
    assert await noted(_of(_HELD)) == {_SHADOW: {_HELD_SET}}


@pytest.mark.pinned_holders
async def test_a_capped_shadow_reads_the_pins_of_a_set_its_caller_holds_alone(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard of a write into a capped shadow, whose sets the loader could not
    read whole, reads the write's own set whether or not the caller holds its entries: a
    caller that adds to its labels a namespace it does not read, or a person it does not
    read as, would learn, from an unnamed refusal, whether a pin holds a key it guessed.
    That set is not read on either backend, so the write answers alike with and without
    such a pin. Both judge the entries by what the loader found the request holds
    (`held`): ClickHouse names a pin of a set of held entries, as a read's term admits it;
    Postgres, whose statements judge no set, refuses beside it unnamed."""

    async def capped(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = _holding(pins, *_HELD)
        return LabelScope(targets=targets, org=org, capped=frozenset({_SHADOW}), **held)

    monkeypatch.setattr(label_scope, "_loader", capped)

    async def held(entries: tuple[str, ...]) -> dict[str, bool]:
        found = await pinned_key_holders(
            pins.ch, _WRITER, [_KEY], ["everywhere"], written=_of(entries), held_now=_not_held
        )
        return {h.memory_id[-1]: h.hidden for h in found.values()}

    bob = (*_HELD, _BOB)
    unpinned = (await held(_UNREAD), await held(bob))
    await _hold(pins, _pin_of(_HELD), _pin_of(_UNREAD, 4), _pin_of(bob, 5))
    assert (await held(_UNREAD), await held(bob)) == unpinned == ({}, {})
    assert await held(_HELD) == {"3": pins.ch is None}


@pytest.mark.pinned_holders
async def test_a_capped_shadow_reads_the_pins_of_a_set_past_its_cut_its_caller_holds_now(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard judges a write's own set in a capped shadow by what the loader
    found the request holds alone: it judges only the namespaces its loaded sets name, so
    a set past its cut that names a namespace no loaded set names reads as one the caller
    does not hold, and the write lands beside another identity's pin of it. The guard asks
    the gate now of such an entry alone (`held_now`); where the gate cannot answer, the
    write is refused 503 before any pin is read, alike with and without one."""
    past = (*_HELD, "far#0")
    asked: list[tuple[str, ...]] = []

    async def capped(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = _holding(pins, *_HELD)
        return LabelScope(targets=targets, org=org, capped=frozenset({_SHADOW}), **held)

    monkeypatch.setattr(label_scope, "_loader", capped)

    async def held(holds: bool | None) -> Any:
        async def held_now(org: str, entries: Sequence[str]) -> bool | None:
            asked.append((org, *entries))
            return holds

        try:
            found = await pinned_key_holders(
                pins.ch, _WRITER, [_KEY], ["everywhere"], written=_of(past), held_now=held_now
            )
        except BackendUnavailableError as refused:
            return refused.status_code, refused.extra["reason"]
        return {h.memory_id[-1]: h.hidden for h in found.values()}

    answers = (True, False, None)
    unpinned = [await held(a) for a in answers]
    await _hold(pins, _pin_of(past, 6))
    assert [await held(a) for a in answers] == [{"6": True}, *unpinned[1:]]
    assert unpinned == [{}, {}, (503, "label_state_unavailable")]
    assert set(asked) == {("o", "far#0")}


# What the gate answers of `far`, which no label set the loader loaded names, and the
# incarnation `far` is at: the real check (`namespace_labels.entries_held`) runs on them.
_GATE: dict[str, tuple[bool | None | Exception, int]] = {
    "held": (True, 0),
    # Erased and made again: a label naming `far#0` names the old namespace.
    "old incarnation": (True, 1),
    "revoked": (False, 0),
    "unverified": (None, 0),
    "raises": (ConnectionError("replica down"), 0),
}
# What the guard answers for each, beside another identity's pin of the write's set:
# whether it reads the set, or refuses the write 503 whatever the set holds.
_READS = {"held": True, "old incarnation": False, "revoked": False}


def _gate_answers(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """The gate answers `_GATE[how]` of `far` (`authz.row_reach`, the namespace's
    incarnation), and the request reads `far` as nobody else's."""
    reach, incarnation = _GATE[how]

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        assert (org, name) == ("o", "far")
        if isinstance(reach, Exception):
            raise reach
        return reach

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(incarnation=incarnation) for n in names}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "facts", facts)


async def _capped_by_held(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """A capped shadow whose loaded sets name `_HELD` alone, which the request holds."""
    held = AdmitContext(allowed=frozenset(_HELD))
    return LabelScope(
        targets=targets, org=org, capped=frozenset({_SHADOW}), allowed=held.allowed, held=held
    )


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", list(_GATE))
async def test_memory_set_past_a_capped_cut_is_judged_by_what_the_gate_answers_now(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the guard of memory.set into a capped shadow, whose own set past the cut
    names `far#0`, takes a gate answer it could not verify, or a gate check that raised, for
    a namespace the caller does not hold: the write would land beside another identity's
    pin of that set, and be refused once the grant reads again. It is refused 503
    `label_state_unavailable` then, alike with and without the pin; an entry of an old
    incarnation, or a grant revoked, leaves the set unread; one the gate holds now reads it."""
    _gate_answers(monkeypatch, how)
    monkeypatch.setattr(label_scope, "_loader", _capped_by_held)
    label = _computed((*_HELD, "far#0"))

    async def answer() -> Any:
        try:
            found = await write._key_holder(_set(_OTHER), [], pins.ch, label=label)
        except BackendUnavailableError as refused:
            return refused.status_code, refused.extra["reason"]
        return found and (found.memory_id[-1], found.hidden)

    unpinned = await answer()
    await _hold(pins, _pin_of(label.entries, 6))
    pinned = await answer()
    if how not in _READS:
        assert pinned == unpinned == (503, "label_state_unavailable")
    else:
        assert (unpinned, pinned) == (None, ("6", True) if _READS[how] else None)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["held", "old incarnation", "unverified"])
@pytest.mark.parametrize("revision", ["update", "restore", "copy"])
async def test_a_revision_past_a_capped_cut_is_judged_by_what_the_gate_answers_now(
    pins: Any, monkeypatch: pytest.MonkeyPatch, revision: str, how: str
) -> None:
    """Fails when the guard of an update, a restore or a copy of a row whose set sits past
    a capped shadow's cut does not ask the gate of the entry no loaded set names
    (`pin_guard.refuse_beside_pin`'s `held_now`): one the gate holds now is refused beside
    another identity's pin of that set, unnamed; one of an old incarnation lands; one the
    gate cannot answer is refused 503, alike with and without the pin."""
    _gate_answers(monkeypatch, how)
    monkeypatch.setattr(label_scope, "_loader", _capped_by_held)
    past = ("far#0", *_HELD)
    head = _labelled_head(label_scope.label_identity(past, 0), past)

    async def answer() -> Any:
        try:
            await _revise(head, revision, pins.ch)
        except BackendUnavailableError as refused:
            return refused.status_code, refused.extra["reason"]
        except HTTPException as refused:
            return refused.status_code, refused.detail["pinned_blocker_id"]
        return None

    unpinned = await answer()
    await _hold(pins, _pin_of(past, 6))
    pinned = await answer()
    if how == "unverified":
        assert pinned == unpinned == (503, "label_state_unavailable")
    else:
        assert (unpinned, pinned) == (None, (409, "") if _READS[how] else None)


# How the request serves rows whose label carries items, and the scope its loader builds
# for each over a set of `_HELD` and `_ITEMS` whose items' lists admit it.
_PER_ITEM = label_scope.label_identity(_HELD, _ITEMS)
_MODES: dict[str, tuple[PerItemScope, dict[str, Any]]] = {
    # `include_per_item: false`: no item is checked, so no such set is read.
    "none": (PerItemScope(Items.NONE, Rows.NONE), {}),
    # `include_per_item: "own"`: the set is read on the writer's own rows alone.
    "own": (
        PerItemScope(Items.NONE, Rows.OWN, own_actor="me"),
        {"own_only": {_SHADOW: frozenset({_PER_ITEM})}, "own_actor": "me"},
    ),
    # A client that sends no field: its own rows of the documents it is served.
    "unsent": (
        PerItemScope(Items.ADMITTED, Rows.OWN, own_actor="me"),
        {
            "shadows": {_SHADOW: (_PER_ITEM,)},
            "per_item": {_SHADOW: frozenset({_PER_ITEM})},
            "own_actor": "me",
        },
    ),
    "admitted": (
        PerItemScope(Items.ADMITTED, Rows.ADMITTED),
        {"shadows": {_SHADOW: (_PER_ITEM,)}, "per_item": {_SHADOW: frozenset({_PER_ITEM})}},
    ),
}


@pytest.mark.pinned_holders
@pytest.mark.parametrize("mode", ["own", "unsent", "admitted"])
async def test_a_per_item_row_meets_the_pin_of_its_own_set_whatever_rows_its_request_serves(
    pins: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when the guard of a row whose label carries items reads the pins of its own
    set only where the request's per-item mode serves them: a request that serves its own
    per-item rows alone, or, from a client that sends no `include_per_item`, its own of
    the documents it is served, lets the new text stand beside another identity's pinned
    row of a set whose items its scope checked. A row the mode leaves out refuses unnamed;
    one the request serves is named."""
    per_item, fields = _MODES[mode]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    await _hold(pins, _pin_of(_HELD, items=_ITEMS))
    with per_item_scope.bound(per_item), pytest.raises(HTTPException) as refused:
        await _revise(_labelled_head(_PER_ITEM), "update", pins.ch)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == (_PIN if mode == "admitted" else "")


def _reading_both(pins: Any, monkeypatch: pytest.MonkeyPatch) -> PerItemScope:
    """A loader whose scope reads `_HELD_SET` and `_PER_ITEM`, the latter's rows whose items
    it admits; the per-item mode a request reading so binds."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        named = [t for t in targets or () if not naming.is_reserved_name(t)]
        shadows = {naming.shadow_of(t): (_HELD_SET, _PER_ITEM) for t in named}
        return LabelScope(
            targets=targets,
            org=org,
            shadows=shadows,
            per_item={shadow: frozenset({_PER_ITEM}) for shadow in shadows},
            **_holding(pins, *_HELD),
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    return _MODES["admitted"][0]


# The version memory.set is served, as the label it stores over it (`_label_over`) holds
# it or not: the stored label holds its entries and items; a labelled revision of the
# writer's kept version drops its kept entry; a disclosure drops its items.
_SERVED: dict[str, tuple[int, tuple[str, ...], tuple[tuple[str, ...], int]]] = {
    "labelled": (_PER_ITEM, _HELD, (_HELD, _ITEMS)),
    "kept": (
        label_scope.label_identity((*_HELD, label_scope.kept_entry("alice")), _ITEMS),
        (*_HELD, label_scope.kept_entry("alice")),
        (_HELD, _ITEMS),
    ),
    "disclosed": (_PER_ITEM, _HELD, (_HELD, 0)),
}


@pytest.mark.pinned_holders
@pytest.mark.parametrize("pinning", [False, True], ids=["unpinned", "agents-pin"])
@pytest.mark.parametrize("served_as", list(_SERVED))
async def test_a_restatement_meets_its_sets_other_pin_where_it_reaches_new_readers(
    pins: Any, monkeypatch: pytest.MonkeyPatch, served_as: str, pinning: bool
) -> None:
    """Fails when memory.set lets a restatement of the text its served version holds pass
    a different text pinned in its own set where the row it stores reaches readers that
    version does not (a labelled revision of the writer's kept version, a disclosure): the
    text is new to them, so the pin refuses it 409, and a person's pin refuses an agent's
    restated pin 423, each named. Fails too when a restatement the stored label keeps to
    the version's readers is refused: they read that text already, as beside one name's
    pin. The target's pin of the text, an agent's, refuses nothing."""
    per_item = _reading_both(pins, monkeypatch)
    set_id, entries, (stored, items) = _SERVED[served_as]
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    pinned = {"pinned": True, "pinned_by": "agent"} if pinning else {}
    served = _labelled_head(set_id, entries).model_copy(update=said | pinned)
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    persons = _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(stored, items), **other)
    await _hold(pins, _pinned_in("n", 2, version=9, pinned_by="agent"), persons)
    label = _computed(stored, items)
    body = _set(_PINNED)
    rules = PEOPLE_ONLY if pinning else {("o", "n"): NamespaceRules()}
    with per_item_scope.bound(per_item), review_policy.known(rules):
        holder = await write._key_holder(body, [], pins.ch, label=label)
        assert holder is not None and [h.memory_id[-1] for h in holder.each_name] == ["3", "2"]
        if served_as == "labelled":
            assert await _guard_existing_row(served, body, "", holder, label=label) == (True, None)
            return
        refusal = MemoryProtectedError if pinning else HTTPException
        with pytest.raises(refusal) as refused:
            await _guard_existing_row(served, body, "", holder, label=label)
    if pinning:
        assert refused.value.extra["memory_id"] == _PIN
    else:
        assert refused.value.detail["pinned_blocker_id"] == _PIN


async def _per_item_write(how: str, value: str, ch: Any) -> None:
    """The caller's write of `value` under the per-item label of `_HELD` and `_ITEMS`: a
    memory.set that computed it, or an update of its row of `_THIRD`."""
    if how == "memory.set":
        label = _computed(_HELD, _ITEMS)
        body = _set(value)
        holder = await write._key_holder(body, [], ch, label=label)
        await _guard_existing_row(None, body, "", holder, label=label)
    else:
        head = _labelled_head(_PER_ITEM)
        await pin_guard.refuse_new_text(head, value, sha256_value(value), [], {}, ch=ch)


def _offers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The changes the refusals offer for review, kept in order; none is sent."""
    offered: list[Any] = []

    async def offer(change: Any) -> tuple[str, dict[str, Any]]:
        offered.append(change)
        return "", {}

    monkeypatch.setattr(pin_guard.change_requests, "offer", offer)
    return offered


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["memory.set", "update"])
async def test_a_refusal_names_the_readable_pin_where_a_hidden_one_outranks_it(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a refusal names the higher ranked of two pinned rows that refuse a write:
    the write's own set holds a newer pin the request's per-item mode leaves out, so the
    refusal would name no row, telling the caller that a hidden pin outranks the target's
    pin it reads, and a tie of `version` across names would name either. It names the
    target's pin and offers its change."""
    per_item, fields = _MODES["own"]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    offered = _offers(monkeypatch)
    await _hold(pins, _pinned_in("n", 2, version=1), _pin_of(_HELD, items=_ITEMS))
    with per_item_scope.bound(per_item), pytest.raises(HTTPException) as refused:
        await _per_item_write(how, _OTHER, pins.ch)
    target_pin = "00000000-0000-0000-0000-000000000002"
    assert refused.value.detail["pinned_blocker_id"] == target_pin
    assert [change.memory_id for change in offered] == [target_pin]


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["memory.set", "update"])
async def test_a_hidden_pin_beside_a_restated_target_pin_refuses_unnamed(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a hidden pin beside the holder is named, or lets the write pass: the
    target's newer pin, which the caller reads, says the write's text, and the write's own
    set holds another text in a pin the request's per-item mode leaves out. The write is
    refused 409 naming no row and offering no change."""
    per_item, fields = _MODES["own"]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    offered = _offers(monkeypatch)
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    hidden = _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD, _ITEMS), **other)
    await _hold(pins, _pinned_in("n", 2, version=9), hidden)
    with per_item_scope.bound(per_item), pytest.raises(HTTPException) as refused:
        await _per_item_write(how, _PINNED, pins.ch)
    detail = refused.value.detail
    assert (refused.value.status_code, detail["pinned_blocker_id"], detail["peer_ids"]) == (
        409,
        "",
        [],
    )
    assert set(detail) == {"code", "message", "pinned_blocker_id", "peer_ids", "memory_key"}
    assert offered == [None]


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["memory.set", "update"])
async def test_a_423_names_the_readable_persons_pin_where_a_hidden_one_outranks_it(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the 423 of an agent's pin names the higher ranked of two rows a person
    stands behind: the write's own set holds a newer one the request's per-item mode leaves
    out, so the refusal would name no row, no version and no change, telling the caller a
    hidden protected pin newer than the target's exists in its set. It names the target's,
    its version and its change, for memory.set's new pin and an update under an agent's
    own pin alike."""
    per_item, fields = _MODES["own"]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    hidden = _pinned_in(_SHADOW, 3, agent="pinner-3", version=7, **_set_columns(_HELD, _ITEMS))
    await _hold(pins, _pinned_in("n", 2, version=5), hidden)
    with per_item_scope.bound(per_item), review_policy.known(PEOPLE_ONLY):
        with pytest.raises(MemoryProtectedError) as refused:
            if how == "memory.set":
                label = _computed(_HELD, _ITEMS)
                body = _set(_OTHER, pinned=True)
                holder = await write._key_holder(body, [], pins.ch, label=label)
                assert holder is not None
                assert [h.memory_id[-1] for h in holder.each_name] == ["3", "2"]
                await _guard_existing_row(None, body, "", holder, label=label)
            else:
                pinned = {"pinned": True, "pinned_by": "agent"}
                head = _labelled_head(_PER_ITEM).model_copy(update=pinned)
                await pin_guard.refuse_new_text(
                    head, _OTHER, sha256_value(_OTHER), [], {}, ch=pins.ch
                )
    named = {k: refused.value.extra[k] for k in ("memory_id", "version", "held_by")}
    assert named == {
        "memory_id": "00000000-0000-0000-0000-000000000002",
        "version": 5,
        "held_by": "pin",
    }
    assert refused.value.change is not None and refused.value.change.memory_id == named["memory_id"]


@pytest.mark.pinned_holders
@pytest.mark.parametrize("where", ["own-set", "target"])
@pytest.mark.parametrize("shared", [True, False], ids=["share", "update"])
async def test_a_share_of_a_kept_row_meets_a_pin_of_another_text_its_new_readers_read(
    pins: Any, monkeypatch: pytest.MonkeyPatch, where: str, shared: bool
) -> None:
    """Fails when a share of the writer's kept row (`memory.update_by_id` with
    `per_item_outcome: labelled`), whose next version drops the kept entry
    (`share.prepare`'s columns), passes the revision guard over its unchanged text: its
    readers did not read the kept row, so another identity's pin of another text holds
    the key against it, in the set it moves to or in the target, as memory.set's
    labelled revision of that row is refused. A revision that keeps the kept label passes
    as before."""
    per_item = _reading_both(pins, monkeypatch)
    kept = (*_HELD, label_scope.kept_entry("alice"))
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    head = _labelled_head(label_scope.label_identity(kept, _ITEMS), kept).model_copy(update=said)
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    pin = (
        _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD, _ITEMS), **other)
        if where == "own-set"
        else _pinned_in("n", 3, **other)
    )
    await _hold(pins, pin)
    columns = {"input_namespaces": list(_HELD), "label_set_id": _PER_ITEM} if shared else {}
    row = build_memory_version_row(head, version=2, **columns)
    with per_item_scope.bound(per_item):
        if not shared:
            assert await pin_guard.refuse_beside_pin(row, ch=pins.ch, head=head) is None
            return
        with pytest.raises(HTTPException) as refused:
            await pin_guard.refuse_beside_pin(row, ch=pins.ch, head=head)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == _PIN


@pytest.mark.pinned_holders
@pytest.mark.parametrize("pinned_by", ["agent", "alice"], ids=["agent", "person"])
async def test_a_share_of_a_pinned_kept_row_meets_the_pins_as_memory_set_does(
    pins: Any, monkeypatch: pytest.MonkeyPatch, pinned_by: str
) -> None:
    """Fails when a share of the writer's pinned kept row (`pin_guard.refuse_relabelled`)
    answers otherwise than memory.set's restatement of that row under the label the share
    stores: a pinned version meets the pin rules, never the 409 of an unpinned text. An
    agent's pinned text is new to the share's readers (`reaches_past`), so a row a person
    pinned in the set it moves to refuses it 423, named; a person's pin stands beside
    other pins (`pin_guard.pin_stands`), so it lands."""
    per_item = _reading_both(pins, monkeypatch)
    kept = (*_HELD, label_scope.kept_entry("alice"))
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    pin = {"pinned": True, "pinned_by": pinned_by}
    head = _labelled_head(label_scope.label_identity(kept, _ITEMS), kept).model_copy(
        update=said | pin
    )
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    await _hold(
        pins, _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD, _ITEMS), **other)
    )
    label = _computed(_HELD, _ITEMS)
    columns = {"input_namespaces": list(_HELD), "label_set_id": _PER_ITEM}
    body = _set(_PINNED)

    async def answer(call: Callable[[], Awaitable[Any]]) -> str:
        try:
            await call()
        except MemoryProtectedError as refused:
            return str(refused.extra["memory_id"])
        return "landed"

    async def memory_set() -> Any:
        holder = await write._key_holder(body, [], pins.ch, label=label)
        return await _guard_existing_row(head, body, "", holder, label=label)

    with per_item_scope.bound(per_item), review_policy.known(PEOPLE_ONLY):
        shared = await answer(lambda: pin_guard.refuse_relabelled(head, columns, ch=pins.ch))
        restated = await answer(memory_set)
    assert shared == restated == (_PIN if pinned_by == "agent" else "landed")


@pytest.mark.pinned_holders
@pytest.mark.parametrize(
    ("where", "unchecked"),
    [("own-set", False), ("target", False), ("own-set", True)],
    ids=["own-set", "target", "own-set-past-bound"],
)
async def test_a_shares_dry_run_is_refused_beside_a_pin_its_share_is_refused_beside(
    pins: Any, monkeypatch: pytest.MonkeyPatch, where: str, unchecked: bool
) -> None:
    """Fails when a share's dry run (`memory.update_by_id` with `per_item_outcome:
    labelled` and `dry_run`) answers its count beside another identity's pin of another
    text, in the set the row moves to or in the target, that refuses its share 409. Where
    the request's scope left that set out past a bound, unchecked, the share's own
    settlement, every item admitting the caller, reads that set's pins: the pin refuses
    the dry run unnamed."""
    import server.memory.store as memory_repo
    from server.memory.app import id_namespace
    from server.memory.store import protection_gate

    if unchecked:

        async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            held = _holding(pins, *_HELD)
            return LabelScope(targets=targets, org=org, items_past_bound=True, **held)

        monkeypatch.setattr(label_scope, "_loader", loader)
        per_item = _MODES["admitted"][0]
    else:
        per_item = _reading_both(pins, monkeypatch)
    kept = (*_HELD, label_scope.kept_entry("alice"))
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    head = _labelled_head(label_scope.label_identity(kept, _ITEMS), kept).model_copy(update=said)
    other = {"value": _OTHER, "content_sha256": sha256_value(_OTHER)}
    pin = (
        _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD, _ITEMS), **other)
        if where == "own-set"
        else _pinned_in("n", 3, **other)
    )
    await _hold(pins, pin)
    revised = RevisedRow(
        items=(ItemRef("kb", "https://wiki.example.com/p"),), kept=True, person="alice", home="n"
    )

    async def namespace_for_id(*_: Any, **__: Any) -> str:
        return "n"

    async def get_by_id(*_: Any, **__: Any) -> MemoryRow:
        return head

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def revised_with_set(_org: str, _row: Any) -> tuple[RevisedRow, int]:
        return revised, _ITEMS

    async def serves(_org: str, _row: Any) -> bool:
        return True

    async def key_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(None, (), ())

    async def shared_outcome(_org: str, _home: str, items: Any, person: str) -> Resolved:
        return Resolved("labelled", tuple(items), person, "derived_from_mirror", names_items=True)

    monkeypatch.setattr(update_mod, "get_client", lambda: pins.ch)
    monkeypatch.setattr(update_mod, "gate_row", nothing)
    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(labels, "revised_with_set", revised_with_set)
    monkeypatch.setattr(labels, "serves", serves)
    monkeypatch.setattr(labels, "request_person", lambda: "alice")
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "shared_outcome", shared_outcome)
    monkeypatch.setattr(protection_gate, "refuse_early", nothing)
    call = MemoryUpdateByIdInput(
        org="o", memory_id=head.memory_id, per_item_outcome="labelled", dry_run=True
    )
    with per_item_scope.bound(per_item), pytest.raises(HTTPException) as refused:
        await update_mod.handle_memory_update_by_id(call)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == ("" if unchecked else _PIN)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("where", ["own-set", "target"])
@pytest.mark.parametrize(
    ("pinned_text", "dry_run"),
    [(_OTHER, False), (_OTHER, True), (_PINNED, False)],
    ids=["another-text", "another-text-preview", "its-text"],
)
async def test_a_labelled_rows_disclosure_meets_a_pin_of_another_text_its_new_readers_read(
    pins: Any, monkeypatch: pytest.MonkeyPatch, where: str, pinned_text: str, dry_run: bool
) -> None:
    """Fails when a labelled row's disclosure by id (`memory.update_by_id` with
    `disclosure`), which rewrites the row without its items (`declassify.drop_items`),
    meets no pinned row: its text reaches readers the items left out, so another
    identity's pin of another text, in the set the row moves to or in the target, refuses
    it 409 before anything is written, its preview too. A pin of its own text refuses
    nothing, and the row is rewritten."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    row = _labelled_head(_PER_ITEM).model_copy(update=said)
    await _hold(pins, _disclosure_pin(where, pinned_text))
    rewritten = _disclosing(pins, monkeypatch, row, kept=False)
    sent, call = _disclosure_call(row, dry_run=dry_run)
    with per_item_scope.bound(per_item):
        if pinned_text == _PINNED:
            out = await disclose_row.handle_disclosure_by_id(call, sent)
            assert out.updated and rewritten == [row.memory_id]
            return
        with pytest.raises(HTTPException) as refused:
            await disclose_row.handle_disclosure_by_id(call, sent)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == _PIN
    assert rewritten == []


# The kept row a disclosure copies: `_HELD` and the caller's kept entry, with items.
_KEPT = (*_HELD, label_scope.kept_entry("alice"))


@pytest.mark.pinned_holders
@pytest.mark.parametrize("where", ["own-set", "target"])
@pytest.mark.parametrize("pinned_text", [_OTHER, _PINNED], ids=["another-text", "its-text"])
async def test_a_kept_rows_disclosure_preview_meets_the_pin_its_copy_meets(
    pins: Any, monkeypatch: pytest.MonkeyPatch, where: str, pinned_text: str
) -> None:
    """Fails when the preview of a person's disclosure of their kept row by id meets no
    pinned row: the copy its confirm writes on memory.set's path, without the items or the
    kept entry, reaches readers the kept row does not, so another identity's pin of another
    text, in the set the copy is stored with or in the target, refuses that confirm 409,
    and the preview answers as memory.set's checks of the copy over the kept row, the
    version it is served, do. A pin of its own text refuses neither."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    row = _labelled_head(label_scope.label_identity(_KEPT, _ITEMS), _KEPT).model_copy(update=said)
    await _hold(pins, _disclosure_pin(where, pinned_text))
    _disclosing(pins, monkeypatch, row, kept=True)
    sent, call = _disclosure_call(row, dry_run=True)
    with per_item_scope.bound(per_item):
        # memory.set's split of the key serves the kept row to its person.
        assert _served_to(row, "alice", row) == row
        previewed = await _answer(disclose_row.handle_disclosure_by_id(call, sent))
        confirmed = await _answer(_copy_confirm(row, row, pins.ch))
    assert previewed == confirmed == ("landed" if pinned_text == _PINNED else f"409 {_PIN}")


@pytest.mark.pinned_holders
@pytest.mark.parametrize("pinned_by", ["agent", "alice"], ids=["agent", "person"])
async def test_a_pinned_kept_rows_disclosure_preview_meets_the_pins_as_its_confirm_does(
    pins: Any, monkeypatch: pytest.MonkeyPatch, pinned_by: str
) -> None:
    """Fails when the preview of a person's disclosure of their pinned kept row answers
    otherwise than memory.set's checks of the copy its confirm writes over that row, the
    version it is served: a pinned version meets the pin rules, never the 409 of an
    unpinned text. An agent's pinned text is new to the copy's readers, so a row a person
    pinned in the set the copy is stored with refuses it 423, named; a person's pin stands
    beside other pins, so it lands."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    pin = {"pinned": True, "pinned_by": pinned_by}
    row = _labelled_head(label_scope.label_identity(_KEPT, _ITEMS), _KEPT)
    row = row.model_copy(update=said | pin)
    await _hold(pins, _disclosure_pin("own-set", _OTHER))
    _disclosing(pins, monkeypatch, row, kept=True)
    sent, call = _disclosure_call(row, dry_run=True)
    with per_item_scope.bound(per_item), review_policy.known(PEOPLE_ONLY):
        assert _served_to(row, "alice", row) == row
        previewed = await _answer(disclose_row.handle_disclosure_by_id(call, sent))
        confirmed = await _answer(_copy_confirm(row, row, pins.ch))
    assert previewed == confirmed == (f"423 {_PIN}" if pinned_by == "agent" else "landed")


@pytest.mark.pinned_holders
async def test_a_kept_rows_preview_is_not_judged_over_a_newer_version_its_confirm_is_served(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the preview of a person's disclosure of their agent-pinned kept row to
    its own target is judged over the kept row while memory.set's split of the key serves
    the person a newer version of the same identity: a row of the target under another id,
    written by the person's agent while not served the kept row. The confirm writes the
    copy unpinned over that version, and a pin a person holds of the row's own text, which
    refuses the kept row's agent pin 423, lets it land, so the preview lands too."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    pin = {"pinned": True, "pinned_by": "agent"}
    row = _labelled_head(label_scope.label_identity(_KEPT, _ITEMS), _KEPT)
    row = row.model_copy(update=said | pin)
    served = _head(_THIRD).model_copy(update={"memory_id": "own-2", "version": row.version + 1})
    await _hold(pins, _disclosure_pin("own-set", _PINNED))
    _disclosing(pins, monkeypatch, row, kept=True, heads=(row, served))
    sent, call = _disclosure_call(row, dry_run=True)
    with per_item_scope.bound(per_item), review_policy.known(PEOPLE_ONLY):
        assert _served_to(row, "alice", row, served) == served
        previewed = await _answer(disclose_row.handle_disclosure_by_id(call, sent))
        over_kept = await _answer(_copy_confirm(row, row, pins.ch))
        confirmed = await _answer(_copy_confirm(row, served, pins.ch))
    assert (previewed, confirmed) == ("landed", "landed")
    assert over_kept == f"423 {_PIN}"


@pytest.mark.pinned_holders
@pytest.mark.parametrize("pinned_text", [_PINNED, _OTHER], ids=["its-text", "another-text"])
async def test_a_holders_kept_row_preview_never_refuses_where_its_confirm_lands(
    pins: Any, monkeypatch: pytest.MonkeyPatch, pinned_text: str
) -> None:
    """Fails when the preview of a holder's disclosure of another person's agent-pinned
    kept row, which a publication request lets the holder read, is judged as that person's
    preview is, over the kept row: memory.set's split of the key serves another person's
    kept version to that person alone, so the holder's confirm writes the copy unpinned
    over the version it is served, here none, and a pin a person holds of the row's own
    text, which refuses the kept row's agent pin 423, lets the copy land. The preview
    passes; beside a pin of another text the confirm is refused 409, which the preview
    does not predict."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED)}
    pin = {"pinned": True, "pinned_by": "agent"}
    row = _labelled_head(label_scope.label_identity(_KEPT, _ITEMS), _KEPT)
    row = row.model_copy(update=said | pin)
    request = RequestedRow(*label_scope.row_version(row), target="n")
    requested = LabelScope(
        targets=("n",), requested={_SHADOW: (request,)}, kept={_SHADOW: (row.label_set_id,)}
    )
    # The request lets the holder read the kept version; memory.set's split of the key
    # serves it to its person alone.
    assert label_scope.admits(row, requested, table="loom.memory")
    assert label_rules.pair_of([row], requested, table="loom.memory", person="bob").served is None
    await _hold(pins, _disclosure_pin("own-set", pinned_text))
    _disclosing(pins, monkeypatch, row, kept=True, holder=True)
    sent, call = _disclosure_call(row, dry_run=True)
    with per_item_scope.bound(per_item), review_policy.known(PEOPLE_ONLY):
        previewed = await _answer(disclose_row.handle_disclosure_by_id(call, sent))
        confirmed = await _answer(_copy_confirm(row, None, pins.ch))
    assert previewed == "landed"
    assert confirmed == ("landed" if pinned_text == _PINNED else f"409 {_PIN}")


async def _answer(call: Awaitable[Any]) -> str:
    """How the checks of a write answer: "landed", or the status and the row a refusal
    names."""
    try:
        await call
    except MemoryProtectedError as refused:
        return f"423 {refused.extra['memory_id']}"
    except HTTPException as refused:
        return f"{refused.status_code} {refused.detail['pinned_blocker_id']}"
    return "landed"


def _kept_scope(row: MemoryRow) -> LabelScope:
    """The label scope of `n` of the person whose kept row `row` is: it reads the kept set
    and its items, and the set `_HELD` a disclosure's copy of the row is stored with."""
    kept = row.label_set_id
    return LabelScope(
        targets=("n",),
        shadows={_SHADOW: (_HELD_SET, kept)},
        per_item={_SHADOW: frozenset({kept})},
        kept={_SHADOW: (kept,)},
    )


def _served_to(row: MemoryRow, person: str, *heads: MemoryRow) -> MemoryRow | None:
    """The version of the key among `heads` memory.set's split serves `person` under the
    scope of the kept row `row`'s person (`label_rules.pair_of`, as `labels.key_pair`)."""
    return label_rules.pair_of(
        list(heads), _kept_scope(row), table="loom.memory", person=person
    ).served


async def _copy_confirm(row: MemoryRow, served: MemoryRow | None, ch: Any) -> None:
    """memory.set's checks of the copy a kept row's disclosure confirm writes into `n`
    (`disclose_row._publish_copy`): unpinned, under the label without the items or the kept
    entry (`disclosure.copy_label`), over `served`, the version the write is served."""
    body = set_input_from_row(row, namespace="n")
    label = disclosure.copy_label(*label_rules.row_label(row))
    holder = await write._key_holder(body, [], ch, label=label)
    await _guard_existing_row(served, body, "", holder, label=label)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("dry_run", [False, True], ids=["confirm", "preview"])
@pytest.mark.parametrize("kept", [False, True], ids=["labelled", "kept"])
async def test_a_kind_rows_disclosure_beside_a_pin_is_refused_as_a_kind_row(
    pins: Any, monkeypatch: pytest.MonkeyPatch, kept: bool, dry_run: bool
) -> None:
    """Fails when a disclosure by id of a decision's row, whose disclosed label still names
    `_HELD` and so stores it apart, beside another identity's pin of another text in the
    target answers the pin's 409, not the kind row's 422 `label_too_wide`, cause `record`:
    the kind refusal, judged on the row alone, runs before the pins are read, and nothing
    is written."""
    per_item = _reading_both(pins, monkeypatch)
    said = {"value": _PINNED, "content_sha256": sha256_value(_PINNED), "memory_type": "decision"}
    entries = _KEPT if kept else _HELD
    row = _labelled_head(label_scope.label_identity(entries, _ITEMS), entries)
    row = row.model_copy(update=said)
    await _hold(pins, _disclosure_pin("target", _OTHER))
    written = _disclosing(pins, monkeypatch, row, kept=kept)
    sent, call = _disclosure_call(row, dry_run=dry_run)
    with per_item_scope.bound(per_item), pytest.raises(LabelTooWideError) as refused:
        await disclose_row.handle_disclosure_by_id(call, sent)
    assert (refused.value.extra["cause"], refused.value.extra["namespaces"]) == ("record", ["n2"])
    assert written == []


def _disclosure_pin(where: str, text: str) -> dict[str, Any]:
    """Another identity's pinned row of the key with the text `text`: in the shadow's set
    of `_HELD`, the one a disclosed row is stored with (`own-set`), or in the target."""
    said = {"value": text, "content_sha256": sha256_value(text)}
    if where == "own-set":
        return _pinned_in(_SHADOW, 3, agent="pinner-3", **_set_columns(_HELD), **said)
    return _pinned_in("n", 3, **said)


def _disclosing(
    pins: Any,
    monkeypatch: pytest.MonkeyPatch,
    row: MemoryRow,
    *,
    kept: bool,
    holder: bool = False,
    heads: tuple[MemoryRow, ...] = (),
) -> list[str]:
    """A disclosure by id of `row` to `n`, which the caller reads and may disclose, a `kept`
    row or a labelled one with one item, by the row's person, or by a `holder` of a
    publication request to `n`, who reads the kept row through it alone: the ids of the
    rows its confirm rewrote in place or copied. The key's live versions are `heads`, by
    default `row` alone, split for the caller as memory.set splits them (`_served_to`)."""
    written: list[str] = []
    caller = "bob" if holder else "alice"

    async def read_row(_input: Any) -> Any:
        return disclose_row._Read(row, "", ("n",)) if holder else disclose_row._Read(row, "n", ())

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def revised(_org: str, _row: Any) -> RevisedRow:
        item = ItemRef("kb", "https://wiki.example.com/p")
        return RevisedRow(items=(item,), kept=kept, person="alice" if kept else "", home="n")

    async def decide(_subject: Any, _sent: Any, *, dry_run: bool, preview_sha256: Any) -> Any:
        return DisclosurePreview(item_count=1, preview_sha256="0" * 64) if dry_run else None

    async def stored(subject: Any) -> Any:
        return subject

    async def drop_items(_org: str, target: str, disclosed: Any) -> LabelSet:
        written.append(str(disclosed.memory_id))
        return LabelSet(entries=_HELD, reach_removed=(), writer_rule="person", writer_kind="person")

    async def publish_copy(copied: Any, target: str, items: Any) -> dict[str, Any]:
        written.append(str(copied.memory_id))
        return {"memory_id": str(copied.memory_id), "namespace": target}

    async def key_pair(writer: Any, key: str, *, scope: Any) -> Pair[Any]:
        assert (writer.namespace, key) == ("n", row.memory_key)
        rows = list(heads or (row,))
        return label_rules.pair_of(rows, _kept_scope(row), table="loom.memory", person=caller)

    monkeypatch.setattr(disclose_row, "get_client", lambda: pins.ch, raising=False)
    monkeypatch.setattr(disclose_row, "_read_row", read_row)
    monkeypatch.setattr(disclose_row, "gate_row", nothing)
    monkeypatch.setattr(disclose_row.labels, "revised_row", revised)
    monkeypatch.setattr(disclose_row.disclosure, "decide", decide)
    monkeypatch.setattr(disclose_row.disclosure, "with_item_set", stored)
    monkeypatch.setattr(disclose_row.disclosure, "record", nothing)
    monkeypatch.setattr(disclose_row.declassify, "drop_items", drop_items)
    monkeypatch.setattr(disclose_row, "_publish_copy", publish_copy)
    monkeypatch.setattr(disclose_row.publish_requests, "close_on_disclosure", nothing)
    if kept:
        monkeypatch.setattr(disclose_row.labels, "key_pair", key_pair)
    return written


def _disclosure_call(row: MemoryRow, *, dry_run: bool) -> tuple[Disclosure, MemoryUpdateByIdInput]:
    """The disclosure of `row`'s one item to `n`, and its call: a preview, or its confirm."""
    sent = Disclosure(target="n", disclose_items=["p"])
    asked = {"dry_run": True} if dry_run else {"preview_sha256": "0" * 64}
    return sent, MemoryUpdateByIdInput(org="o", memory_id=row.memory_id, disclosure=sent, **asked)


# Scopes that leave out a set of `_HELD` and `_ITEMS` with no check of its items: a mode
# that checks none, and an `admitted` one where a bound or an unverified check refused
# such a set unchecked.
_UNCHECKED: dict[str, tuple[PerItemScope, dict[str, Any]]] = {
    "none": _MODES["none"],
    "past-bound": (_MODES["admitted"][0], {"items_past_bound": True}),
    "unverified": (_MODES["admitted"][0], {"items_unchecked": True}),
}


@pytest.mark.pinned_holders
@pytest.mark.parametrize("unchecked", list(_UNCHECKED))
async def test_a_computed_per_item_write_meets_the_pin_of_its_set_its_scope_did_not_check(
    pins: Any, monkeypatch: pytest.MonkeyPatch, unchecked: str
) -> None:
    """Fails when the guard of a write whose own per-item reads settled its label reads
    the pins of its set only where the request's scope reads it: under a mode that checks
    no item, or where the scope refused the set past a bound or with a check it could not
    verify, the write would stand beside another identity's pin of the set it read. The
    pin refuses unnamed. A set naming a namespace the caller does not hold is not read,
    pinned or not."""
    per_item, fields = _UNCHECKED[unchecked]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def held(written: WrittenLabel) -> dict[str, bool]:
        with per_item_scope.bound(per_item):
            found = await pinned_key_holders(
                pins.ch, _WRITER, [_KEY], ["everywhere"], written=written, held_now=_not_held
            )
        return {h.memory_id[-1]: h.hidden for h in found.values()}

    declared = _of(_UNREAD, _ITEMS, items_read=True)
    unpinned = await held(declared)
    await _hold(pins, _pin_of(_HELD, items=_ITEMS), _pin_of(_UNREAD, 4, items=_ITEMS))
    assert await held(_of(_HELD, _ITEMS, items_read=True)) == {"3": True}
    assert await held(declared) == unpinned == {}


@pytest.mark.pinned_holders
@pytest.mark.parametrize("unchecked", list(_UNCHECKED))
async def test_a_revision_answers_alike_beside_a_pin_of_its_rows_item_set_no_check_judged(
    pins: Any, monkeypatch: pytest.MonkeyPatch, unchecked: str
) -> None:
    """Fails when the guard of an update of a row whose label carries items reads its set
    where the request's scope checked none of its items, or answers by whether a pin of it
    is there: the row keeps a label this request did not compute, so a caller whose access
    to an item of it was revoked would learn, from an unnamed refusal, whether another
    identity pinned the key among rows it no longer reads. Where the scope's check of item
    sets could not be verified, whether the caller reads the set is unknown, and the update
    is refused, 503 `label_state_unavailable`, with and without the pin; under a mode that
    checks no item, or a bound, it meets no pin of the set."""
    per_item, fields = _UNCHECKED[unchecked]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def answer() -> tuple[int, str] | None:
        try:
            await _revise(_labelled_head(_PER_ITEM), "update", pins.ch)
        except BackendUnavailableError as refused:
            return refused.status_code, refused.extra["reason"]
        return None

    with per_item_scope.bound(per_item):
        unpinned = await answer()
        await _hold(pins, _pin_of(_HELD, items=_ITEMS))
        assert await answer() == unpinned
    assert unpinned == ((503, "label_state_unavailable") if unchecked == "unverified" else None)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("unchecked", ["past-bound", "unverified"])
async def test_a_per_item_write_meets_no_pin_of_its_set_its_scope_checked_and_refused(
    pins: Any, monkeypatch: pytest.MonkeyPatch, unchecked: str
) -> None:
    """Fails when the guard takes a bound another set hit, or another set's check that
    could not be verified, for a check of the write's own set: the loader checked every
    item of that set and refused it (`items_judged`), so the guard reads none of its pins,
    and a write that computed its label answers alike with and without one. A revision of
    a row of that set lacks no check either, so it is not refused 503."""
    per_item, fields = _UNCHECKED[unchecked]
    judged = {_SHADOW: frozenset({_PER_ITEM})}

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = _holding(pins, *_HELD)
        return LabelScope(targets=targets, org=org, items_judged=judged, **held, **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)
    computed = _of(_HELD, _ITEMS, items_read=True)

    async def held() -> dict[str, bool]:
        found = await pinned_key_holders(
            pins.ch, _WRITER, [_KEY], ["everywhere"], written=computed, held_now=_not_held
        )
        return {h.memory_id[-1]: h.hidden for h in found.values()}

    with per_item_scope.bound(per_item):
        unpinned = await held()
        await _hold(pins, _pin_of(_HELD, items=_ITEMS))
        assert await held() == unpinned == {}
        await _revise(_labelled_head(_PER_ITEM), "update", pins.ch)


# Scopes that leave a write's own label set out with no check of whether its caller reads
# it: a capped shadow, for a set of no items, and each of `_UNCHECKED`, for one of items.
_LEFT_OUT: dict[str, tuple[PerItemScope, dict[str, Any], int]] = {
    "capped": (_MODES["admitted"][0], {"capped": frozenset({_SHADOW})}, 0),
    **{name: (*left_out, _ITEMS) for name, left_out in _UNCHECKED.items()},
}


def _computed(entries: tuple[str, ...], items: int = 0, *, names_items: bool = True) -> LabelSet:
    """The label memory.set computes from runs that read `entries`; with `items`, carrying
    that item set, as its own per-item reads settled it, finding every item's list admits
    the caller or not (`names_items`)."""
    label = compute(
        Evidence(run=entries, run_recorded=True, run_present=True),
        TargetFacts("n"),
        "bot",
        "agent",
        max_namespaces=16,
        family="sa:x",
    )
    assert isinstance(label, LabelSet)
    if not items:
        return label
    settled = Resolved("labelled", names_items=names_items)
    return dataclasses.replace(label, item_set_id=items, resolved=settled)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("left_out", list(_LEFT_OUT))
async def test_memory_set_meets_no_pin_of_its_own_set_naming_a_namespace_its_writer_lost(
    pins: Any, monkeypatch: pytest.MonkeyPatch, left_out: str
) -> None:
    """Fails when the guard of memory.set, whose scope leaves its own label set out unjudged,
    holds a namespace its writer's runs read to be one the writer holds: a grant revoked
    since leaves the caller without it, so another identity's pin of the set would refuse
    the write unnamed, telling a caller that no longer reads the namespace whether a pin
    holds the key among its rows. The write answers alike with and without that pin, and
    meets it once the gate finds the namespace held."""
    per_item, fields, items = _LEFT_OUT[left_out]
    gate = {"holds": False}

    async def entries_held(org: str, entries: Sequence[str]) -> bool:
        assert (org, tuple(entries)) == ("o", ("far#0",))
        return gate["holds"]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(namespace_labels, "entries_held", entries_held)
    monkeypatch.setattr(label_scope, "_loader", loader)
    label = _computed((*_HELD, "far#0"), items)

    async def holder() -> tuple[str, bool] | None:
        with per_item_scope.bound(per_item):
            found = await write._key_holder(_set(_OTHER), [], pins.ch, label=label)
        return found and (found.memory_id[-1], found.hidden)

    unpinned = await holder()
    await _hold(pins, _pin_of(label.entries, items=items))
    assert await holder() == unpinned is None
    gate["holds"] = True
    assert await holder() == ("3", True)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("unchecked", list(_UNCHECKED))
async def test_memory_set_meets_no_pin_of_its_item_set_whose_items_leave_its_caller_out(
    pins: Any, monkeypatch: pytest.MonkeyPatch, unchecked: str
) -> None:
    """Fails when the guard of memory.set holds every item of the label its own per-item
    reads settled to admit the caller: a write may be stored under items some of whose
    lists leave the caller out (`Resolved.names_items`), so where no check of the scope
    judged that set, another identity's pin of it would refuse the write unnamed, telling
    the caller whether a pin holds the key among rows it does not read. The write answers
    alike with and without that pin; one whose every item admits the caller meets it."""
    per_item, fields = _UNCHECKED[unchecked]

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=org, **_holding(pins, *_HELD), **fields)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def holder(names_items: bool) -> tuple[str, bool] | None:
        label = _computed(_HELD, _ITEMS, names_items=names_items)
        with per_item_scope.bound(per_item):
            found = await write._key_holder(_set(_OTHER), [], pins.ch, label=label)
        return found and (found.memory_id[-1], found.hidden)

    unpinned = await holder(False)
    await _hold(pins, _pin_of(_HELD, items=_ITEMS))
    assert await holder(False) == unpinned is None
    assert await holder(True) == ("3", True)


@pytest.mark.pinned_holders
async def test_a_row_of_a_label_of_items_alone_offers_no_change_request(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard takes a row whose label names no namespace for one stored in
    its target: a label of items alone is stored in the shadow too, so the text refused
    beside a pin is a labelled one, asked of nobody (`RefusedChange.apart`)."""
    offered: list[Any] = []

    async def offer(change: Any) -> tuple[str, dict[str, Any]]:
        offered.append(change)
        return "", {}

    monkeypatch.setattr(pin_guard.change_requests, "offer", offer)
    await _hold(pins, _pinned_in("n", 2))
    head = _labelled_head(label_scope.label_identity((), _ITEMS), ())
    with pytest.raises(HTTPException) as refused:
        await _revise(head, "update", pins.ch)
    target_pin = "00000000-0000-0000-0000-000000000002"
    assert refused.value.detail["pinned_blocker_id"] == target_pin
    (change,) = offered
    assert (change.memory_id, change.apart) == (target_pin, True)


@pytest.mark.pinned_holders
async def test_a_write_with_no_caller_meets_the_pin_of_its_own_label_set(
    pins: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard of a write with no caller, such as a pipeline's revision of a
    labelled row (`update.revise_as_pipeline`), reads the pins of its target alone: its
    request scope reads no shadow, so another identity's pinned row of the row's own set
    would let the new text stand beside it. No reader is there to hide that row from, so
    the refusal names it; a pin of another set refuses nothing."""

    async def no_caller(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)  # as `request_scope` answers with no caller

    monkeypatch.setattr(pin_guard, "current_auth", lambda: None)
    monkeypatch.setattr(label_scope, "_loader", no_caller)
    await _hold(pins, _pin_of(_READ, 4))
    await _revise(_labelled_head(), "update", pins.ch)
    await _hold(pins, _pin_of(_HELD))
    with pytest.raises(HTTPException) as refused:
        await _revise(_labelled_head(), "update", pins.ch)
    assert refused.value.detail["pinned_blocker_id"] == _PIN


@pytest.mark.pinned_holders
@pytest.mark.parametrize("how", ["update", "restore"])
async def test_a_labelled_row_meets_the_pin_of_its_own_label_set(
    pins: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the guard of an update or a restore of a labelled row reads its target
    alone: another identity's pinned row of the row's own label set lets the new text
    stand beside it. The caller reads that row, so the refusal names it, as it names a
    pinned row of the target; a pin of another set the caller reads refuses nothing."""
    monkeypatch.setattr(label_scope, "_loader", _reading(_HELD_SET, _READ_SET))
    await _hold(pins, _pin_of(_READ, 4))
    await _revise(_labelled_head(), how, pins.ch)
    await _hold(pins, _pin_of(_HELD))
    with pytest.raises(HTTPException) as refused:
        await _revise(_labelled_head(), how, pins.ch)
    assert refused.value.status_code == 409
    detail = refused.value.detail
    assert (detail["pinned_blocker_id"], detail["peer_ids"]) == (_PIN, [_PIN])


# ---- memory.set, its revisions and a bulk entry, beside a pin of a label set ----------

_S = LabelSet(("r1#0",), (), "bot", "agent")
_T = LabelSet(("r2#0",), (), "bot", "agent")


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caller: None) -> SimpleNamespace:
    """memory.set and its revisions, by a caller, over the in-process loom.memory
    (`tests.unit.memory_store`), under a label scope that reads the shadow's sets `_S` and
    `_T`, the pinned rows that hold a key read by the server's statement on clickhouse-local
    (`pins`), where another identity's pins are held. The change each refusal offers is
    kept in `offered`; `alone` runs writes over a loom.memory of their own, beside no
    pin, and answers the rows of the key they stored."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    offered: list[Any] = []

    async def stored(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    async def offer(change: Any) -> tuple[str, dict[str, Any]]:
        offered.append(change)
        return "", {}

    monkeypatch.setattr(write.labels, "record_write", stored)
    monkeypatch.setattr(write.labels, "items_of_set", no_items)
    monkeypatch.setattr(pin_guard.change_requests, "offer", offer)
    monkeypatch.setattr(label_scope, "_loader", _reading(_S.label_set_id, _T.label_set_id))
    kept = KeptCH(tmp_path, ddl("memory"))

    async def holders(_ch: Any, *args: Any, **kwargs: Any) -> Any:
        return await pinned_key_holders(kept, *args, **kwargs)

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)

    async def no_pins(*_a: Any, **_kw: Any) -> dict[str, PinnedHolder]:
        return {}

    async def alone(writes: Callable[[], Awaitable[Any]]) -> list[dict[str, Any]]:
        apart = MemoryStore()
        wire_memory_store(monkeypatch, apart)
        monkeypatch.setattr(conflict_candidates, "pinned_key_holders", no_pins)
        try:
            await writes()
        finally:
            wire_memory_store(monkeypatch, store)
            monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)
        return _key_rows(apart)

    return SimpleNamespace(store=store, pins=kept, offered=offered, alone=alone)


def _labelled_set(value: str, label: LabelSet | None) -> MemorySetInput:
    """The caller's memory.set of `value` under `label` (None: a write that computed none)."""
    body = _set(value, classify=False)
    body._label = label
    return body


async def _pin_held(written: SimpleNamespace, label: LabelSet) -> None:
    """Another identity pins the key with `_PINNED` under `label`."""
    await written.pins.insert("loom.memory", [_pin_of(label.entries)])


# What each write draws for itself: two writes of one body differ in these alone.
_DRAWN = frozenset({"memory_id", "version", "created_at", "updated_at", "last_reinforced_at"})


def _key_rows(store: MemoryStore) -> list[dict[str, Any]]:
    """Each live row of the key the caller's writes stored, every column of it."""
    return [
        dict(r)
        for r in store.final().values()
        if r["memory_key"] == _KEY and r["tombstoned_at"] is None
    ]


def _stored(row: dict[str, Any]) -> tuple[str, int, Any]:
    """Where a row is stored and what it says: its name, label set and value."""
    return row["namespace"], row["label_set_id"], served_row_value(row)


def _as_alone(row: dict[str, Any], control: dict[str, Any]) -> None:
    """`row` holds what `control`, the same writes' row beside no pin, holds in every
    column but the ones each write draws."""
    assert {k: v for k, v in row.items() if k not in _DRAWN} == {
        k: v for k, v in control.items() if k not in _DRAWN
    }
    assert row["memory_id"] and row["version"] > 0


@pytest.mark.pinned_holders
@pytest.mark.parametrize(
    ("label", "landed"),
    [(None, ("n", 0)), (_T, (_SHADOW, _T.label_set_id)), (_S, None)],
    ids=["unlabelled", "another-set", "own-set"],
)
async def test_memory_set_meets_the_pin_of_its_own_label_set_alone(
    written: SimpleNamespace, label: LabelSet | None, landed: tuple[str, int] | None
) -> None:
    """Fails when memory.set reads the pins of its target alone: another identity's pinned
    row of the write's own label set lets a different text stand beside it, where every
    reader of the write reads the pin; or when that row refuses an unlabelled write, or
    one of another set the caller reads, whose readers are not the pin's."""
    await _pin_held(written, _S)

    async def writes() -> None:
        await mem.handle_memory_set(_labelled_set(_OTHER, label))

    if landed is not None:
        await writes()
        (row,) = _key_rows(written.store)
        assert _stored(row) == (*landed, _OTHER)
        _as_alone(row, *await written.alone(writes))
        return
    with pytest.raises(HTTPException) as refused:
        await writes()
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == _PIN
    assert written.store.versions == []


@pytest.mark.pinned_holders
async def test_a_write_that_keeps_the_label_it_replaces_meets_the_pin_of_that_set(
    written: SimpleNamespace,
) -> None:
    """Fails when the guard reads the pins of the label the write computed rather than
    the one its row stores: a write that computed none over the caller's labelled row
    stores that row's label, so the pins of that set hold its key too. Its text would be
    stored labelled, so the refusal offers no change request for it, which would name the
    labelled pin under its target, where no request finds it."""
    await mem.handle_memory_set(_labelled_set(_THIRD, _S))
    await _pin_held(written, _S)
    kept = copy.deepcopy(written.store.versions)
    with pytest.raises(HTTPException) as refused:
        await mem.handle_memory_set(_labelled_set(_OTHER, None))
    assert refused.value.detail["pinned_blocker_id"] == _PIN
    assert written.store.versions == kept
    assert [_stored(r) for r in _key_rows(written.store)] == [(_SHADOW, _S.label_set_id, _THIRD)]
    (change,) = written.offered
    assert (change.memory_id, change.apart) == (_PIN, True)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("held", [_T, _S], ids=["another-set", "own-set"])
async def test_update_by_id_meets_the_pin_of_its_rows_label_set_alone(
    written: SimpleNamespace, held: LabelSet
) -> None:
    """Fails when memory.update_by_id of a labelled row reads the pins of its target alone,
    or reads one of another set the caller reads."""

    async def update(memory_id: str) -> None:
        body = MemoryUpdateByIdInput(org="o", memory_id=memory_id, value=_OTHER)
        assert (await update_mod.handle_memory_update_by_id(body)).updated

    async def writes() -> None:
        await update((await mem.handle_memory_set(_labelled_set(_THIRD, _S))).memory_id)

    out = await mem.handle_memory_set(_labelled_set(_THIRD, _S))
    await _pin_held(written, held)
    if held is _T:
        await update(out.memory_id)
        (row,) = _key_rows(written.store)
        assert _stored(row) == (_SHADOW, _S.label_set_id, _OTHER)
        assert row["memory_id"] == out.memory_id
        _as_alone(row, *await written.alone(writes))
        return
    kept = copy.deepcopy(written.store.versions)
    with pytest.raises(HTTPException) as refused:
        await update(out.memory_id)
    assert refused.value.detail["pinned_blocker_id"] == _PIN
    assert written.store.versions == kept


@pytest.mark.pinned_holders
@pytest.mark.parametrize(
    ("conditional", "pinned"),
    [(False, True), (True, True), (False, False)],
    ids=["plain", "if-match", "unpinned"],
)
async def test_a_share_meets_the_pin_of_the_set_its_scope_left_out_past_a_bound(
    written: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, conditional: bool, pinned: bool
) -> None:
    """Fails when a share's write (`memory.update_by_id` with `per_item_outcome:
    labelled`) judges its row beside the pinned rows without the share's own settlement
    of its items: the request's scope left the set the row moves to out past a bound,
    unchecked, so only that settlement, every item admitting the caller, reads the set's
    pins, and another identity's pin of another text there refuses the share 409,
    unnamed, with no version stored and no label set either: the write stores the set
    right before the row, after the pin check. Under `if_match_sha256` the share is
    written from the head read again under the key's lock. With no pin the share lands,
    its next version stored under the new set without the kept entry, after its set."""
    from server.memory.store import protection_gate

    kept = (*_S.entries, label_scope.kept_entry("alice"))
    kept_set = label_scope.label_identity(kept, _ITEMS)
    held = AdmitContext(allowed=frozenset(_S.entries))

    async def past_bound(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        named = [t for t in targets or () if not naming.is_reserved_name(t)]
        shadows = {naming.shadow_of(t): (kept_set,) for t in named}
        return LabelScope(
            targets=targets,
            org=org,
            shadows=shadows,
            per_item={shadow: frozenset({kept_set}) for shadow in shadows},
            items_past_bound=True,
            allowed=held.allowed,
            held=held,
            admit=held,
        )

    revised = RevisedRow(
        items=(ItemRef("kb", "https://wiki.example.com/p"),), kept=True, person="alice", home="n"
    )
    recorded: list[tuple[str, LabelSet]] = []
    # The versions of the key stored when each set is: the kept row's alone, for a set
    # stored before the share's version.
    beside: list[list[int]] = []

    async def revised_with_set(_org: str, _row: Any) -> tuple[RevisedRow, int]:
        return revised, _ITEMS

    async def serves(_org: str, _row: Any) -> bool:
        return True

    async def key_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(None, (), ())

    async def shared_outcome(_org: str, _home: str, items: Any, person: str) -> Resolved:
        return Resolved("labelled", tuple(items), person, "derived_from_mirror", names_items=True)

    async def record_write(_org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append((target, label))
        beside.append([r["version"] for r in _key_rows(written.store)])

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(label_scope, "_loader", past_bound)
    monkeypatch.setattr(labels, "revised_with_set", revised_with_set)
    monkeypatch.setattr(labels, "serves", serves)
    monkeypatch.setattr(labels, "request_person", lambda: "alice")
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "shared_outcome", shared_outcome)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(protection_gate, "refuse_early", nothing)
    identity = {k: v for k, v in _WRITER.model_dump().items() if k != "namespace"}
    row = _pinned_in(
        _SHADOW,
        9,
        **identity,
        pinned=0,
        value=_THIRD,
        content_sha256=sha256_value(_THIRD),
        label_set_id=kept_set,
        input_namespaces=list(kept),
    )
    written.store.insert("loom.memory", [row])
    if pinned:
        await written.pins.insert("loom.memory", [_pin_of(_S.entries, items=_ITEMS)])
    stored = copy.deepcopy(written.store.versions)
    sent = {"if_match_sha256": sha256_value(_THIRD)} if conditional else {}
    body = MemoryUpdateByIdInput(
        org="o", memory_id=row["memory_id"], per_item_outcome="labelled", **sent
    )
    with per_item_scope.bound(_MODES["admitted"][0]):
        if not pinned:
            assert (await update_mod.handle_memory_update_by_id(body)).updated
            (shared,) = _key_rows(written.store)
            assert _stored(shared) == (
                _SHADOW,
                label_scope.label_identity(_S.entries, _ITEMS),
                _THIRD,
            )
            assert (shared["memory_id"], shared["input_namespaces"]) == (row["memory_id"], ["r1#0"])
            assert shared["version"] > row["version"]
            # The set is stored at the row's target, which its shadow serves.
            assert [(t, label.entries, label.item_set_id) for t, label in recorded] == [
                ("n", _S.entries, _ITEMS)
            ]
            assert beside == [[row["version"]]]
            return
        with pytest.raises(HTTPException) as refused:
            await update_mod.handle_memory_update_by_id(body)
    assert refused.value.status_code == 409
    assert refused.value.detail["pinned_blocker_id"] == ""
    assert written.store.versions == stored
    assert recorded == []


@pytest.mark.pinned_holders
async def test_a_bulk_entry_meets_the_pin_of_its_own_label_set_alone(
    written: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled entry of memory.bulk_set, written alone as memory.set writes
    it, stands beside another identity's pinned row of its own label set, or is refused
    by one of another set."""

    async def no_versions(*_: Any) -> dict[str, Pair[Any]]:
        return {}

    async def entry_label(_ctx: Any, declared: labels.Declared, **_: Any) -> LabelSet:
        return {("r1",): _S, ("r2",): _T}[tuple(declared.labels or ())]

    async def no_person(*_: Any) -> str:
        return ""

    monkeypatch.setattr(labels, "key_pairs", no_versions)
    monkeypatch.setattr(labels, "entry_label", entry_label)
    monkeypatch.setattr(labels, "person_user", no_person)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: None))
    await _pin_held(written, _S)
    entries = [
        {"memory_key": _KEY, "value": _OTHER, "labels": ["r1"]},
        {"memory_key": _KEY, "value": _THIRD, "labels": ["r2"]},
    ]

    async def writes(*entries: dict[str, Any]) -> Any:
        batch = MemoryBulkSetInput(**_WRITER.model_dump(), entries=list(entries))
        return (await bulk_labels.write_labelled(batch, op="memory.bulk_set"))[0]

    out = await writes(*entries)
    refused, landed = out.written
    assert (refused.conflict_verdict, refused.pinned_blocker_id) == ("pinned", _PIN)
    assert out.skipped_pinned == [_KEY]
    assert landed.version > 0
    (row,) = _key_rows(written.store)
    assert _stored(row) == (_SHADOW, _T.label_set_id, _THIRD)
    assert row["memory_id"] == landed.memory_id
    # The refused entry stored nothing, so the other lands as it lands in a batch alone.
    _as_alone(row, *await written.alone(lambda: writes(entries[1])))


async def test_a_batch_takes_the_label_scope_of_its_target_beside_its_pin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.bulk_set takes the label scope of its target only to read the pins
    that hold its keys: each scope a request takes notes the shadow sets it lets in, which
    the run's record of a reply that noted no row falls back on (`run_reads._record_served`),
    so the guard's scope would widen what the batch's run records. The batch's lookup takes
    that scope itself to judge the heads it read, whatever its pin guard reads."""
    asked: list[tuple[str, tuple[str, ...] | None]] = []

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return LabelScope(targets=targets)

    async def no_rows(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", no_rows)
    batch = MemoryBulkSetInput(
        **_WRITER.model_dump(), entries=[{"memory_key": _KEY, "value": _OTHER}]
    )
    # The pin guard is the unit fake (`_no_pinned_holders`), which takes no scope.
    await bulk_set._bulk_existing_lookup(None, batch, _BulkWriteState())
    assert asked and set(asked) == {("o", ("n",))}
