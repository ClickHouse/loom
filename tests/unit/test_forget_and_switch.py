"""A correction keeps the new truth.

"Forget X, it's Y now" must keep Y: the write step must not drop every fact
whose key a forget request named or whose words its clause matched, since the
extractor's own shapes put Y exactly there. Each end-to-end case below is an
extractor output observed on a real model (bench/forget_switch_eval.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.app.handlers as memory_handlers
import server.memory.app.pipeline as mp
import server.memory.store as memory_store
from server.auth import single_user
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.code.app import member_writes
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.core.logging_config import request_id_var
from server.memory.api.models_crud import MemoryDeleteOutput
from server.memory.app import bulk_set as bulk_set_mod
from server.memory.app import pipeline_state as pipeline_state
from server.memory.app import private_echo
from server.memory.domain import extracted_facts as extracted
from server.memory.domain import forget_requests as forget
from server.memory.domain import lock
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import refusals as stored_refusals
from server.observability import audit
from server.operations.base import Role

# The identity of the row each delete here answers that it tombstoned.
_REMOVED = {"removed_agent": "other", "removed_session_id": "s0"}


def _answer(tombstoned: bool = True) -> MemoryDeleteOutput:
    """A delete's answer: the tombstone it wrote, or none for a key with no live row."""
    return MemoryDeleteOutput(
        tombstoned=tombstoned, version=7, found=tombstoned, **(_REMOVED if tombstoned else {})
    )


def _audit_rows(monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]]) -> None:
    """Every `audit.emit_many` call lands in `audited`, and none reaches a store."""

    async def emit_many(event_type: str, **row: Any) -> None:
        audited.append({"event_type": event_type, **row})

    monkeypatch.setattr(audit, "emit_many", emit_many)


async def _write(
    monkeypatch: pytest.MonkeyPatch,
    user_turns: list[tuple[str, str]],
    existing: list[dict[str, str]],
    extracted: list[dict[str, Any]],
    fetched: list[list[str]] | None = None,
    states: list[Any] | None = None,
    source_class: str | None = None,
    session_id: str = "-",
    store: dict[str, Any] | None = None,
    agent: str = "a",
    revised: bool = False,
    audited: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """One window's write. `store` holds the rows a window wrote by key (their
    identity, class and version), read back by key under an exact identity, or under
    any with agent `*`, and removed by a delete, so a later window sees what an
    earlier one stored. A delete at a version other than the stored one is refused
    with 409, as the store refuses it; `revised` moves a row's version right after it
    is read. `audited` receives the audit rows the window writes."""
    written: dict[str, str] = {}
    deleted: list[str] = []
    rows = store if store is not None else {}
    _audit_rows(monkeypatch, [] if audited is None else audited)

    async def _bulk(inp: Any, **_kw: Any) -> Any:
        for e in inp.entries:
            written[e.memory_key] = e.value
            rows[e.memory_key] = SimpleNamespace(
                agent=inp.agent,
                session_id=inp.session_id,
                source_class=e.source_class or "extracted",
                version=len(rows) + 1,
            )
        return type("O", (), {"written": [], "skipped_blacklisted": [], "stage_ms": {}})()

    async def _delete(inp: Any, *, expected_version: int | None = None) -> Any:
        row = rows.get(inp.memory_key)
        if expected_version is not None:
            # A delete at a version reads the key under the call's exact identity.
            exact = row is not None and (row.agent, row.session_id) == (inp.agent, inp.session_id)
            assert row is not None and (inp.agent == "*" or exact)
            if row.version != expected_version:
                raise PreconditionFailedError("the row changed since it was read")
        deleted.append(inp.memory_key)
        rows.pop(inp.memory_key, None)
        return _answer()

    async def _get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        row = rows.get(key)
        held = identity.agent == "*" or (
            row is not None and (row.agent, row.session_id) == (identity.agent, identity.session_id)
        )
        if row is None or not held:
            return None
        read = SimpleNamespace(**vars(row))
        if revised:
            row.version += 1
        return read

    async def _fetch(state: Any, requests: Any, *, limit: int = 10) -> list:
        if fetched is not None:
            fetched.append([r["value"] for r in requests])
        return []

    monkeypatch.setattr(bulk_set_mod, "handle_memory_bulk_set", _bulk)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", _delete)
    monkeypatch.setattr(memory_store, "get_by_key", _get_by_key)
    monkeypatch.setattr(mp, "_fetch_for_forget_requests", _fetch)
    state = pipeline_state.WorkflowState(
        org="dev",
        namespace="ns",
        agent=agent,
        session_id=session_id,
        messages=[{"role": r, "content": t} for r, t in user_turns],
        existing_memories=existing,
        extracted_facts=extracted,
        source_class=source_class,
    )
    await mp._step_bulk_write(state, {})
    if states is not None:
        states.append(state)
    return written, sorted(deleted)


COFFEE = {"memory_key": "user_coffee_preference", "value": "User prefers dark roast coffee."}
EDITOR = {"memory_key": "user_editor", "value": "User prefers Neovim."}
RETRIES = {
    "memory_key": "user_retries_backoff",
    "value": "User decided retries back off exponentially, capped at 30 seconds.",
}
SALARY = {"memory_key": "user_salary", "value": "User earns $120k a year."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_correct_replacement_under_the_forgotten_key_is_written(monkeypatch) -> None:
    """The extractor is right (one fact, the forgotten key, linked) and the
    request read from the sentence ("the dark roast thing — I drink light
    roast now") matches it: the write keeps it, so the user loses neither."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "Forget the dark roast thing — I drink light roast now.")],
        [COFFEE],
        [
            {
                "key": "user_coffee_preference",
                "value": "User drinks light roast coffee now.",
                "linked_keys": ["user_coffee_preference"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {"user_coffee_preference": "User drinks light roast coffee now."}
    assert deleted == ["user_coffee_preference"]  # the old version retired, the new one live


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_forget_entry_carrying_the_replacement_is_split(monkeypatch) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "forget that I prefer Neovim, I switched to VS Code")],
        [EDITOR],
        [
            {
                "key": "user_ide",
                "value": "User switched to VS Code from Neovim.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "tags": ["preference", "forget"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {"user_ide": "User switched to VS Code from Neovim."}
    assert "user_editor" in deleted


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_linked_replacement_retires_the_row_the_request_names(monkeypatch) -> None:
    """No forget entry at all: one fact linked to the 30s row."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "forget the 30s cap, retries now cap at 60s")],
        [RETRIES],
        [
            {
                "key": "user_retries_cap",
                "linked_keys": ["user_retries_backoff"],
                "value": "User decided retries now cap at 60 seconds (was 30 seconds).",
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {
        "user_retries_cap": "User decided retries now cap at 60 seconds (was 30 seconds)."
    }
    assert deleted == ["user_retries_backoff"]


@pytest.mark.asyncio
async def test_a_pure_request_is_never_turned_into_a_fact(monkeypatch) -> None:
    """No replacement clause → nothing to keep, whatever the entry says."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "please forget my salary")],
        [SALARY],
        [
            {
                "key": "user_salary",
                "value": "User no longer wants their salary stored.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {}
    assert deleted == ["user_salary"]


FORGET_SALARY = {
    "key": "user_salary",
    "value": "User no longer wants their salary stored.",
    "forget": True,
    "linked_keys": ["user_salary"],
    "source_message_indices": [0],
}
SAID_SALARY = {
    "key": "user_salary",
    "value": "User earns $120k a year.",
    "source_message_indices": [0],
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_an_imported_request_to_forget_retires_what_its_session_stored(monkeypatch) -> None:
    """Fails when a request to forget in an imported window leaves live the fact an
    earlier window of the same session stored: the queue replays one session's windows
    in order, so the fact was said before the request. The request is not written."""
    store: dict[str, Any] = {}
    said = [("user", "I earn $120k a year")]
    first = await _write(
        monkeypatch, said, [], [SAID_SALARY], source_class="imported", session_id="s1", store=store
    )
    assert first == ({"user_salary": "User earns $120k a year."}, [])
    turns = [("user", "please forget my salary")]
    states: list[Any] = []
    second = await _write(
        monkeypatch,
        turns,
        [SALARY],
        [dict(FORGET_SALARY)],
        states=states,
        source_class="imported",
        session_id="s1",
        store=store,
    )
    assert second == ({}, ["user_salary"]) and store == {}
    assert (states[0].forgotten, states[0].forgotten_keys) == (1, ["user_salary"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_an_imported_request_to_forget_leaves_a_row_revised_since_its_read(
    monkeypatch,
) -> None:
    """Fails when the 409 of a delete at a version that moved since the read escapes
    and fails the extraction, or the key is counted as forgotten or leaves an audit
    row: the row no longer holds what the session stored before the request."""
    store: dict[str, Any] = {}
    said = [("user", "I earn $120k a year")]
    await _write(
        monkeypatch, said, [], [SAID_SALARY], source_class="imported", session_id="s1", store=store
    )
    states: list[Any] = []
    audited: list[dict[str, Any]] = []
    second = await _write(
        monkeypatch,
        [("user", "please forget my salary")],
        [SALARY],
        [dict(FORGET_SALARY)],
        states=states,
        source_class="imported",
        session_id="s1",
        store=store,
        revised=True,
        audited=audited,
    )
    assert second == ({}, []) and set(store) == {"user_salary"}
    assert (states[0].forgotten, states[0].forgotten_keys) == (0, [])
    assert audited == []  # the 409 refused the delete: no key was removed, so none is audited


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_an_imported_request_to_forget_leaves_other_sessions_rows(monkeypatch) -> None:
    """Fails when a request to forget in an imported window tombstones a row another
    session stored, or one its own session stored under another class: the import
    queues months-old turns, and that row may hold what the user said after the
    request. The request itself is still not written."""
    turns = [("user", "please forget my salary")]
    for session_id, source_class in (("s0", "imported"), ("s1", None)):
        store: dict[str, Any] = {}
        said = [("user", "I earn $120k a year")]
        await _write(
            monkeypatch,
            said,
            [],
            [SAID_SALARY],
            source_class=source_class,
            session_id=session_id,
            store=store,
        )
        imported = await _write(
            monkeypatch,
            turns,
            [SALARY],
            [dict(FORGET_SALARY)],
            source_class="imported",
            session_id="s1",
            store=store,
        )
        assert imported == ({}, []) and set(store) == {"user_salary"}
    assert await _write(monkeypatch, turns, [SALARY], [dict(FORGET_SALARY)]) == (
        {},
        ["user_salary"],
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_an_imported_request_to_forget_without_one_agent_retires_nothing(
    monkeypatch,
) -> None:
    """Fails when a declared request sent under agent `*` or `-` retires a row: `*`
    reads the newest row of the key under any agent and session, which may hold what
    the user said after the request, and `-` names no writer."""
    turns = [("user", "please forget my salary")]
    for writer, agent in (("b", "*"), ("-", "-")):
        store: dict[str, Any] = {}
        said = [("user", "I earn $120k a year")]
        await _write(
            monkeypatch,
            said,
            [],
            [SAID_SALARY],
            source_class="imported",
            session_id="s1",
            store=store,
            agent=writer,
        )
        imported = await _write(
            monkeypatch,
            turns,
            [SALARY],
            [dict(FORGET_SALARY)],
            source_class="imported",
            session_id="s1",
            store=store,
            agent=agent,
        )
        assert imported == ({}, []) and set(store) == {"user_salary"}


def _subject(key: str, *, agent: str = "*", session_id: str = "-", **marks: Any) -> dict[str, Any]:
    """The audit subject of the delete of `key` a `dev/ns` request to forget sent, with the
    `marks` its row holds beside the op that asked. It names the tombstone the delete
    answered it wrote, by which a restore's record proves the removal
    (`restore_carry._called`); one that raised answered none."""
    answered = {"tombstoned": True, "version": "7", **_REMOVED}
    return {
        "org": "dev",
        "namespace": "ns",
        "agent": agent,
        "user_id": "-",
        "session_id": session_id,
        "run_id": "-",
        "memory_key": key,
        "via": "memory.set_from_messages",
        **({} if "outcome" in marks else answered),
        **marks,
    }


def _forgotten(actor: str, *subjects: dict[str, Any], request_id: str = "") -> dict[str, Any]:
    """The one `audit.emit_many` call of a `dev/ns` window whose request to forget sent
    the deletes of `subjects`."""
    return {
        "event_type": "memory.delete",
        "org": "dev",
        "namespace": "ns",
        "actor": actor,
        "subjects": list(subjects),
        "request_id": request_id,
    }


@pytest.mark.asyncio
async def test_a_request_to_forget_leaves_an_audit_row_of_who_asked_and_the_key(
    monkeypatch,
) -> None:
    """Fails when a request to forget tombstones a key and no `memory.delete` audit row
    names the caller and the key: the tombstone stores the removed version's `actor`,
    `memory.set_from_messages` is not audited and its bulk write's row names the keys
    written, so nothing would say who removed the memory. The actor is the token's
    subject, as on the row the transport writes for a `memory.delete` call: one exact
    `audit.list` filter on that actor finds both."""
    audited: list[dict[str, Any]] = []

    async def no_home(*_a: Any, **_kw: Any) -> None:
        return None

    # The caller keeps no private notes, so the window's text is read beside none.
    monkeypatch.setattr(private_echo.private_notes, "home_of", no_home)
    caller = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("ns",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    bound = current_auth_var.set(caller)
    try:
        window = await _write(
            monkeypatch,
            [("user", "please forget my salary")],
            [SALARY],
            [dict(FORGET_SALARY)],
            audited=audited,
        )
    finally:
        current_auth_var.reset(bound)
    assert window == ({}, ["user_salary"])
    assert audited == [_forgotten("alice", _subject("user_salary"))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_an_imported_request_to_forget_is_audited_under_the_identity_it_deleted(
    monkeypatch,
) -> None:
    """Fails when the audit row of a declared request's delete is missing, or names
    another identity than the exact one the delete was sent under."""
    store: dict[str, Any] = {}
    await _write(
        monkeypatch,
        [("user", "I earn $120k a year")],
        [],
        [SAID_SALARY],
        source_class="imported",
        session_id="s1",
        store=store,
    )
    audited: list[dict[str, Any]] = []
    await _write(
        monkeypatch,
        [("user", "please forget my salary")],
        [SALARY],
        [dict(FORGET_SALARY)],
        source_class="imported",
        session_id="s1",
        store=store,
        audited=audited,
    )
    # No principal stands behind this call, made outside a request: the row names Loom's
    # own process, as the store names such a write.
    assert audited == [
        _forgotten("process:loom", _subject("user_salary", agent="a", session_id="s1"))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True], ids=["any-session", "own-session"])
@pytest.mark.parametrize(
    "failure",
    [
        partial(BackendUnavailableError, "the store did not answer"),
        asyncio.CancelledError,
        partial(HTTPException, status_code=503, detail="the store did not answer"),
    ],
    ids=["error", "cancel", "http-503"],
)
async def test_a_delete_that_raises_is_audited_as_unconfirmed(
    monkeypatch, failure: Callable[[], BaseException], declared: bool
) -> None:
    """Fails when a delete that fails or is cancelled leaves no audit row for its key, or
    drops the row of a key removed before it. Such a delete can raise once its tombstone
    is in, as the fake's does, and the window's retry then finds no live row and audits
    nothing: the row says `outcome: unconfirmed`. A key with no live row is not audited,
    and the failure propagates. Both forms of the request are checked: the one that
    deletes under any session, and a declared window's, which deletes its own session's
    rows."""
    live = {"b_removed", "c_fails"}

    async def get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        return SimpleNamespace(source_class="imported", version=1) if key in live else None

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        tombstoned = inp.memory_key in live
        live.discard(inp.memory_key)
        if inp.memory_key == "c_fails":
            raise failure()
        return _answer(tombstoned)

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(memory_store, "get_by_key", get_by_key)
    where = {"agent": "a", "session_id": "s1"} if declared else {}
    state = pipeline_state.WorkflowState(
        org="dev", namespace="ns", **where, source_class="imported" if declared else None
    )
    retire = mp._retire_own_session_rows if declared else mp._retire_forgotten
    with pytest.raises(type(failure())):
        await retire(state, {"a_gone", "b_removed", "c_fails"})
    assert live == set()  # the failing delete's tombstone is in
    assert audited == [
        _forgotten(
            "process:loom",
            _subject("b_removed", **where),
            _subject("c_fails", **where, outcome="unconfirmed"),
        )
    ]


def _locked(mode: str) -> Callable[[str], None]:
    """Raises the 423 the delete handler raises for a key under a lock of `mode`."""

    def refuse(key: str) -> None:
        row = SimpleNamespace(memory_key=key, lock_mode=mode)
        lock.assert_unlocked(row, "delete", op="memory.delete")

    return refuse


def _another_members(key: str) -> None:
    """Raises the 403 the delete handler raises for a call the member rule admitted, on a
    row another principal wrote."""
    admitted = member_writes._member_write.set(True)
    try:
        row = SimpleNamespace(memory_key=key, namespace="ns", actor="human:bob")
        member_writes.assert_own_row(row, op="memory.delete")
    finally:
        member_writes._member_write.reset(admitted)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True], ids=["any-session", "own-session"])
@pytest.mark.parametrize(
    ("refuse", "status"),
    [(_locked("read_only"), 423), (_locked("no_delete"), 423), (_another_members, 403)],
    ids=["read-only-lock", "no-delete-lock", "member-rule"],
)
async def test_a_delete_refused_before_its_write_leaves_no_audit_row(
    monkeypatch, refuse: Callable[[str], None], status: int, declared: bool
) -> None:
    """Fails when a delete the handler refuses leaves an audit row: the 423 of a lock and
    the 403 of the member rule are raised before the tombstone is written, so the key is
    still live, and a row with `outcome: unconfirmed` would say it may be gone. The
    refusal propagates, and the key removed before it keeps its row. Both forms of the
    request are checked."""
    live = {"b_removed", "c_refused"}

    async def get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        return SimpleNamespace(source_class="imported", version=1) if key in live else None

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        if inp.memory_key == "c_refused":
            refuse(inp.memory_key)
        tombstoned = inp.memory_key in live
        live.discard(inp.memory_key)
        return _answer(tombstoned)

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(memory_store, "get_by_key", get_by_key)
    where = {"agent": "a", "session_id": "s1"} if declared else {}
    state = pipeline_state.WorkflowState(
        org="dev", namespace="ns", **where, source_class="imported" if declared else None
    )
    retire = mp._retire_own_session_rows if declared else mp._retire_forgotten
    with pytest.raises(HTTPException) as refused:
        await retire(state, {"a_gone", "b_removed", "c_refused"})
    assert refused.value.status_code == status
    assert live == {"c_refused"}  # the refused delete wrote nothing
    assert audited == [_forgotten("process:loom", _subject("b_removed", **where))]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "declared"),
    [
        # The write's own refusal check, which runs before the tombstone is sent.
        (stored_refusals._refused, False),
        (stored_refusals._refused, True),
        # A 409 where no version was named: the step that names one reads it as a row
        # revised since its read, and goes on.
        (partial(PreconditionFailedError, "the row changed since it was read"), False),
    ],
    ids=["422-any-session", "422-own-session", "409-any-session"],
)
async def test_a_refusal_raised_as_one_of_looms_errors_leaves_no_audit_row(
    monkeypatch, refusal: Callable[[], Exception], declared: bool
) -> None:
    """Fails when only a fastapi refusal is read as one: a delete refused with one of
    Loom's own errors of a 4xx status wrote no tombstone either, so it leaves no row,
    and the refusal propagates."""

    async def get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        return SimpleNamespace(source_class="imported", version=1)

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        raise refusal()

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(memory_store, "get_by_key", get_by_key)
    where = {"agent": "a", "session_id": "s1"} if declared else {}
    state = pipeline_state.WorkflowState(
        org="dev", namespace="ns", **where, source_class="imported" if declared else None
    )
    retire = mp._retire_own_session_rows if declared else mp._retire_forgotten
    with pytest.raises(type(refusal())) as refused:
        await retire(state, {"user_salary"})
    assert 400 <= refused.value.status_code < 500
    assert audited == []


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True], ids=["any-session", "own-session"])
async def test_a_protected_key_leaves_no_audit_row_and_the_window_goes_on(
    monkeypatch, declared: bool
) -> None:
    """Fails when a key only a person may delete leaves an audit row, stops the window,
    or is missing from `skipped_protected`: its delete was refused and nothing was
    removed, and the key after it is removed and audited."""
    live = {"a_protected", "b_removed"}

    async def get_by_key(identity: Any, key: str, **_kw: Any) -> Any:
        return SimpleNamespace(source_class="imported", version=1) if key in live else None

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        if inp.memory_key == "a_protected":
            raise MemoryProtectedError(inp.memory_key, "pin", "delete", memory_id="m1", version=1)
        live.discard(inp.memory_key)
        return _answer()

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(memory_store, "get_by_key", get_by_key)
    where = {"agent": "a", "session_id": "s1"} if declared else {}
    state = pipeline_state.WorkflowState(
        org="dev", namespace="ns", **where, source_class="imported" if declared else None
    )
    retire = mp._retire_own_session_rows if declared else mp._retire_forgotten
    removed = await retire(state, {"a_protected", "b_removed"})
    assert removed == ({"b_removed"} if declared else 1)
    assert live == {"a_protected"} and state.skipped_protected == ["a_protected"]
    assert audited == [_forgotten("process:loom", _subject("b_removed", **where))]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["human:bob", "process:extraction-worker"])
@pytest.mark.parametrize("queued", [False, True], ids=["in-a-call", "queued"])
async def test_a_token_outranks_the_stage_on_the_row_of_a_request_to_forget(
    monkeypatch, stage: str, queued: bool
) -> None:
    """Fails when a window sent under a token while a pipeline stage is bound names the
    stage's principal, or the stage itself: the token's subject is who asked, as on the
    row the transport writes for that caller's own `memory.delete` call."""

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        return _answer()

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    state = pipeline_state.WorkflowState(org="dev", namespace="ns", agent="a", queued=queued)
    caller = AuthInfo(
        subject="alice",
        org="dev",
        namespaces=("ns",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    bound = current_auth_var.set(caller)
    try:
        with pipeline_actor(stage):
            assert await mp._retire_forgotten(state, {"user_salary"}) == 1
    finally:
        current_auth_var.reset(bound)
    marks = {"queued": True} if queued else {}
    assert audited == [_forgotten("alice", _subject("user_salary", **marks))]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "queued", "request_id", "single_user_subject", "actor"),
    [
        # A queued window names its enqueuer, a person or a service account, by the bare
        # subject the transport names on that principal's own `memory.delete` call.
        ("human:alice", True, "", "", "alice"),
        ("process:sa:ci", True, "", "", "sa:ci"),
        # A token queued the window: its subject outranks a single-user server's user.
        ("human:alice", True, "", "you", "alice"),
        # A queue item with no enqueuer: the queue's own worker, on a single-user server
        # too, where the address the window's request arrived on is no longer known.
        ("process:extraction-worker", True, "", "you", "process:extraction-worker"),
        ("process:extraction-worker", True, "", "", "process:extraction-worker"),
        # A worker's own replay of a session, under no stage: Loom's own process, on a
        # single-user server too, where no request stands behind it.
        ("", False, "", "", "process:loom"),
        ("", False, "", "you", "process:loom"),
        # One of Loom's own stages outside a request and the queue: the stage.
        ("process:consolidation", False, "", "you", "process:consolidation"),
        # A request with no token: the single user, else the transport's `anonymous`.
        ("", False, "r-1", "you", "you"),
        ("", False, "r-1", "", "anonymous"),
        # A stage's principal outranks the single user inside a request too.
        ("human:alice", False, "r-1", "you", "alice"),
    ],
)
async def test_a_request_to_forget_with_no_token_names_who_stands_behind_the_window(
    monkeypatch,
    stage: str,
    queued: bool,
    request_id: str,
    single_user_subject: str,
    actor: str,
) -> None:
    """Fails when the row of a request to forget in a window with no token names another
    actor than the transport's `memory.delete` row has for the same principal, names
    `anonymous` outside a request, where no unauthenticated caller exists, names a
    single-user server's user outside a request, where the address the call arrived on
    is not known and the transport may have named it `anonymous`, or leaves out `queued`
    on a row a queued window's replay writes: that row has the replay's time and no
    request id, and without the mark it reads as its actor's act at that time."""

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        return _answer()

    audited: list[dict[str, Any]] = []
    _audit_rows(monkeypatch, audited)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(single_user, "single_user_subject", lambda: single_user_subject)
    state = pipeline_state.WorkflowState(org="dev", namespace="ns", agent="a", queued=queued)
    bound = request_id_var.set(request_id or None)
    try:
        with pipeline_actor(stage):
            assert await mp._retire_forgotten(state, {"user_salary"}) == 1
    finally:
        request_id_var.reset(bound)
    marks = {"queued": True} if queued else {}
    assert audited == [_forgotten(actor, _subject("user_salary", **marks), request_id=request_id)]


@pytest.mark.asyncio
async def test_a_cancel_during_the_audit_insert_keeps_the_rows(monkeypatch) -> None:
    """Fails when a cancel that arrives while the audit rows are being inserted drops
    them: `audit.emit_many` counts an insert that fails, not one that is cancelled, so the
    rows of the keys already tombstoned would be lost with no count."""
    inserting, finish, inserted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    audited: list[dict[str, Any]] = []

    async def emit_many(event_type: str, **row: Any) -> None:
        inserting.set()
        await finish.wait()
        audited.append({"event_type": event_type, **row})
        inserted.set()

    async def delete(inp: Any, *, expected_version: int | None = None) -> Any:
        return _answer()

    monkeypatch.setattr(audit, "emit_many", emit_many)
    monkeypatch.setattr(memory_handlers, "handle_memory_delete", delete)
    state = pipeline_state.WorkflowState(org="dev", namespace="ns", agent="a")
    window = asyncio.create_task(mp._retire_forgotten(state, {"user_salary"}))
    async with asyncio.timeout(5):  # a window that audits nothing fails here
        await inserting.wait()
    window.cancel()
    with pytest.raises(asyncio.CancelledError):
        await window
    finish.set()
    async with asyncio.timeout(5):
        await inserted.wait()
    assert audited == [_forgotten("process:loom", _subject("user_salary"))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_restating_the_forgotten_value_in_the_same_turn_is_not_a_replacement(
    monkeypatch,
) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "please forget that I earn $120k, it's private")],
        [SALARY],
        [
            {
                "key": "user_salary",
                "value": "User earns $120k a year.",
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            },
            {
                "key": "user_salary_forget",
                "value": "User asked to forget their salary.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            },
        ],
    )
    assert "user_salary" not in written
    assert "user_salary" in deleted


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_link_to_an_unrelated_row_retires_nothing(monkeypatch) -> None:
    """ "forget that, I prefer coffee" after "I prefer tea": the extractor
    folded the coffee into a forget entry linked to the dark-roast row."""
    written, deleted = await _write(
        monkeypatch,
        [
            ("user", "I prefer tea in the morning"),
            ("assistant", "Noted."),
            ("user", "forget that, I prefer coffee in the morning"),
        ],
        [COFFEE],
        [
            {
                "key": "user_morning_preference",
                "value": "User prefers coffee in the morning.",
                "forget": True,
                "linked_keys": ["user_coffee_preference"],
                "source_message_indices": [2],
            }
        ],
    )
    assert written == {"user_morning_preference": "User prefers coffee in the morning."}
    assert "user_coffee_preference" not in deleted


@pytest.mark.asyncio
async def test_a_mislinked_request_does_not_retire_an_unrelated_row(monkeypatch) -> None:
    written, deleted = await _write(
        monkeypatch,
        [("user", "stop using emojis in your replies")],
        [EDITOR],
        [
            {
                "key": "user_emoji_forget",
                "value": "User asked the assistant to stop using emojis.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            }
        ],
    )
    assert "user_editor" not in deleted


def test_a_forget_entry_never_supersedes_the_fact_it_follows() -> None:
    facts = [
        {"key": "user_morning_drink", "value": "User prefers coffee in the morning."},
        {"key": "user_morning_drink", "value": "User asked to forget tea.", "forget": True},
    ]
    kept, dropped = extracted.keep_latest_per_key(facts)
    assert kept == facts and dropped == []
    two = [{"key": "k", "value": "a"}, {"key": "k", "value": "b"}]
    assert extracted.keep_latest_per_key(two) == ([two[1]], ["k"])


@pytest.mark.parametrize(
    "clause, head, rest",
    [
        (
            "that I prefer Neovim, I switched to VS Code",
            "that I prefer Neovim",
            "I switched to VS Code",
        ),
        (
            "the dark roast thing — I drink light roast now",
            "the dark roast thing",
            "I drink light roast now",
        ),
        ("Rust; I'm on Haskell", "Rust", "I'm on Haskell"),
        ("that I like red, green and blue", "that I like red, green and blue", ""),
        ("my salary earlier", "my salary earlier", ""),
    ],
)
def test_the_request_clause_ends_where_the_replacement_starts(clause, head, rest) -> None:
    assert forget.split_replacement(clause) == (head, rest)


def test_forget_sentences_mark_the_message_and_what_it_says_instead() -> None:
    msgs = [
        {"role": "user", "content": "I prefer tea."},
        {"role": "assistant", "content": "Please forget that I like jazz."},
        {"role": "user", "content": "forget that, I prefer coffee in the morning"},
        {"role": "user", "content": "please forget my salary"},
        {"role": "user", "content": "if I forget my charger, remind me"},
    ]
    assert forget.forget_sentences(msgs) == {2: "I prefer coffee in the morning", 3: ""}
    # the request list itself is unchanged: a pronoun names nothing to resolve
    assert [r["value"] for r in forget.forget_requests_from_messages(msgs)] == ["my salary"]


def test_a_message_with_two_forget_requests_keeps_its_other_sentences_once() -> None:
    # each request's replacement, then the sentences that are not requests, once
    msgs = [
        {
            "role": "user",
            "content": "forget that I like jazz. I play the drums now. "
            "forget my old address, it's 12 Elm Street now.",
        }
    ]
    assert forget.forget_sentences(msgs) == {0: "it's 12 Elm Street now. I play the drums now."}
    assert forget.forget_sentences(msgs, same_sentence=True) == {0: "it's 12 Elm Street now."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_request_that_names_the_replacement_keeps_the_users_words(monkeypatch) -> None:
    """Observed: one request-shaped entry holding the replacement and no
    other fact — the new truth is kept in the user's own words."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_preference_neovim",
                "forget": True,
                "linked_keys": ["user_editor"],
                "tags": ["preference", "forget"],
                "source_message_indices": [0],
                "value": "User asked the assistant not to keep their preference for Neovim, "
                "as they are now on Emacs",
            }
        ],
    )
    assert list(written.values()) == ['User said: "I\'m on Emacs"']
    assert "user_editor" in deleted


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_no_verbatim_copy_when_a_fact_already_carries_the_replacement(monkeypatch) -> None:
    written, _ = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_preference_neovim",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
                "value": "User asked the assistant not to keep their Neovim preference, now on Emacs",
            },
            {
                "key": "user_editor",
                "value": "User uses Emacs.",
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            },
        ],
    )
    assert written == {"user_editor": "User uses Emacs."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_replacement_the_extractor_dropped_is_kept_in_the_users_words(monkeypatch) -> None:
    """Observed (1 run in 3): only a pure request came back — no Emacs anywhere."""
    written, deleted = await _write(
        monkeypatch,
        [("user", "don't keep the Neovim preference, I'm on Emacs")],
        [EDITOR],
        [
            {
                "key": "user_neovim_preference",
                "forget": True,
                "linked_keys": ["user_editor"],
                "value": "User asked the assistant to forget their preference for Neovim.",
                "source_message_indices": [0],
            }
        ],
    )
    assert list(written.values()) == ['User said: "I\'m on Emacs"']
    assert "user_editor" in deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn",
    [
        "forget it, let's move on",
        "please forget my salary",
        "forget my salary. Also I got a cat named Miso",
    ],
)
async def test_no_rescue_without_a_first_person_replacement_in_the_sentence(
    monkeypatch, turn
) -> None:
    written, _ = await _write(
        monkeypatch,
        [("user", turn)],
        [SALARY],
        [
            {
                "key": "user_salary_forget",
                "value": "User asked to forget their salary.",
                "forget": True,
                "linked_keys": ["user_salary"],
                "source_message_indices": [0],
            }
        ],
    )
    assert written == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_replacement_key_no_row_holds_is_not_reported_forgotten(monkeypatch) -> None:
    _, deleted = await _write(
        monkeypatch,
        [("user", "forget that I prefer Neovim, I switched to VS Code")],
        [EDITOR],
        [
            {
                "key": "user_ide",
                "value": "User switched to VS Code from Neovim.",
                "forget": True,
                "linked_keys": ["user_editor"],
                "source_message_indices": [0],
            }
        ],
    )
    assert deleted == ["user_editor"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_key_versions")
async def test_a_correction_past_the_forget_cap_keeps_its_replacement(monkeypatch) -> None:
    """Past the requests resolved by content, the extractor's own forget entry
    still retires the old row, and the message's replacement is still written."""
    cap = forget.MAX_FORGET_REQUESTS
    turns = [("user", "forget that I use Vim, I switched to Emacs.")]
    turns += [("user", f"forget jazz{i}.") for i in range(cap)]
    fetched: list[list[str]] = []
    states: list[Any] = []
    written, deleted = await _write(
        monkeypatch,
        turns,
        [{"memory_key": "user_editor", "value": "User uses Vim."}],
        [
            {
                "key": "user_editor_forget",
                "value": "User asked to forget that they use Vim.",
                "forget": True,
                "source_message_indices": [0],
            },
            {"key": "user_editor", "value": "User uses Emacs.", "source_message_indices": [0]},
            # restates only the older request's words: no replacement, so it goes
            {"key": "user_vim_forget", "forget": True, "source_message_indices": [0]},
            {"key": "user_vim", "value": "use Vim", "source_message_indices": [0]},
        ],
        fetched,
        states,
    )
    assert "user_vim" not in written
    assert written.get("user_editor") == "User uses Emacs."
    assert "user_editor" in deleted
    # the per-request candidate reads stop at the cap, on the latest requests
    assert len(fetched[0]) == cap and "I use Vim" not in fetched[0]
    assert states[0].forget_requests == cap  # the result counts the resolved ones


@pytest.mark.asyncio
async def test_a_repeated_forget_request_is_resolved_at_its_latest_mention(monkeypatch) -> None:
    cap = forget.MAX_FORGET_REQUESTS
    turns = ["forget my salary."] + [f"forget jazz{i}." for i in range(cap)] + ["forget my salary."]
    fetched: list[list[str]] = []
    await _write(monkeypatch, [("user", t) for t in turns], [SALARY], [], fetched)
    assert len(fetched[0]) == cap and "my salary" in fetched[0]
