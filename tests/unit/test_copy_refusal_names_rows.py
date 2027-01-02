"""A namespace restore or rollback refused for the text of its rows names them: the 422
of a blacklist pattern and the 422 of a previous deletion each list the refused rows by
key, agent, user and session, the first 50 in the order of the payload or the plan, each
once, and count them all. No value and no second pattern is served, a single write's
refusal keeps its fields, no memory row is written, and each refused row counts one hit
of its pattern."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.core import label_scope, pg, pg_registry
from server.core.errors import ValidationError
from server.core.naming import shadow_of
from server.identity.api.models import NamespaceRestoreInput, NamespaceSnapshotOutput
from server.identity.app import namespace_snapshot as namespaces
from server.memory import store
from server.memory.app import blacklist_guard, namespace_rollback, snapshot_rows
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
from server.memory.domain.refused_rows import RefusedRows
from server.memory.domain.rollback import RollbackAction, RollbackPlan
from server.memory.store import pg_memory, refusals
from server.observability import audit
from server.settings import settings
from tests.unit.test_blacklist_restore_paths import guarded as guarded  # the fixture
from tests.unit.test_blacklist_restore_paths import row
from tests.unit.test_memory_refusals import _Policy

# The `guarded` pattern is the substring "blocked" in namespace `n` of org `o`.
BLOCKED = "the blocked secret"
# What the target's writers deleted, and a text that holds it.
DELETED, HOLDS_DELETED = "copper lark", "A copper lark sings at dawn"
NOW = datetime.now(UTC).replace(tzinfo=None)


SNAPSHOT_ID = "22222222-2222-2222-2222-222222222222"


def keyed(key: str, value: str, agent: str = "a", **identity: str) -> store.MemoryRow:
    """A row under `key` and `agent`; `identity` names its `user_id` and `session_id`."""
    return row(value).model_copy(update={"memory_key": key, "agent": agent, **identity})


def version_rows(*pairs: tuple[str, str]) -> list[dict[str, Any]]:
    return [store.build_memory_version_row(keyed(key, value)) for key, value in pairs]


def named(
    *keys: str, agent: str = "a", user: str = "-", session: str = "-"
) -> list[dict[str, str]]:
    """The entries of `keys` under one agent, user and session."""
    identity = {"agent": agent, "user_id": user, "session_id": session}
    return [{"memory_key": key, **identity} for key in keys]


@asynccontextmanager
async def _held(*_a: Any) -> AsyncIterator[None]:
    yield


def _restore_of(rows: list[dict[str, Any]], **fields: Any) -> NamespaceRestoreInput:
    """A restore into `o/n` of a snapshot that holds `rows`."""
    payload = NamespaceSnapshotOutput(
        snapshot_id=SNAPSHOT_ID,
        org="o",
        source_namespace="source",
        created_at=datetime.now(UTC),
        memory_count=len(rows),
        type_count=0,
        grant_count=0,
        audit_tail_count=0,
        include_embeddings=False,
        memories=[namespaces.snapshot_memory_row(r) for r in rows],
        types=[],
        grants=[],
        audit_tail=[],
    )
    return NamespaceRestoreInput(org="o", target_namespace="n", payload=payload, **fields)


def _snapshot(*pairs: tuple[str, str]) -> NamespaceRestoreInput:
    return _restore_of(version_rows(*pairs))


def _fresh_target(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, AsyncMock]:
    """A restore into a namespace that does not exist: the client its handler reads and
    writes through, and the write of the caller's admin grant."""
    ch = SimpleNamespace(query_one=AsyncMock(return_value=None), insert=AsyncMock())
    grant = AsyncMock()
    monkeypatch.setattr(namespaces, "account_change", _held)
    monkeypatch.setattr(namespaces, "get_client", lambda: ch)
    monkeypatch.setattr(namespaces._registry, "resolve_subject", lambda _org: "owner")
    monkeypatch.setattr(namespaces._registry, "insert_admin_grant", grant)
    monkeypatch.setattr(
        namespaces._registry.registration, "refused_as_in_use", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(pg_registry, "row", AsyncMock(return_value=None))  # no such namespace
    monkeypatch.setattr(pg_memory, "erased_ids", AsyncMock(return_value=set()))
    # No stored version matches a payload row: each is written as the caller's content.
    monkeypatch.setattr(store, "find_history_targets", AsyncMock(return_value=[]))
    return ch, grant


def _read_through(monkeypatch: pytest.MonkeyPatch, ledger: _Policy) -> _Policy:
    """`ledger` as the authority in force reads it: the ClickHouse client, or the
    connection of a Postgres transaction whose locks are not taken."""

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_Policy]:
        yield ledger

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "lock_postgres", AsyncMock())
    return ledger


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch, guarded: Any) -> _Policy:
    """The refusal ledger of a target whose writers deleted DELETED, in the namespace's
    own scope, which reaches every user."""
    return _read_through(monkeypatch, _Policy(DELETED))


async def test_a_restore_names_every_row_a_pattern_refuses(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when the 422 of a restore names no row: it carries the pattern of the first
    refused value alone, and the caller cannot tell which rows of the payload to take
    out. Nothing of the namespace is written."""
    ch, grant = _fresh_target(monkeypatch)
    restore = _snapshot(("k1", "fine"), ("k2", BLOCKED), ("k3", "fine"), ("k4", BLOCKED))
    with pytest.raises(HTTPException) as error:
        await namespaces.handle_namespace_restore(restore)
    detail = error.value.detail
    assert error.value.status_code == 422 and detail["code"] == "BLACKLISTED"
    assert detail["refused_rows"] == named("k2", "k4")
    assert detail["refused_rows_total"] == 2
    # The pattern, scope and reason are the first row's, as a single write names them.
    assert detail["pattern_id"] == "p" and detail["scope"] == "namespace"
    assert detail["message"] == (
        "'k2' (agent 'a'): value matches blacklist pattern 'p' "
        "(scope=namespace, reason=''); 1 more row is refused"
    )
    assert "secret" not in json.dumps(detail)
    ch.insert.assert_not_awaited()
    grant.assert_not_awaited()


@pytest.mark.deleted_value_check
async def test_an_entry_names_a_row_by_its_whole_identity(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when an entry holds the key and the agent alone: a deletion refuses a text
    for the user who deleted it, so under one key and agent the entry would also name
    the rows of the users the target does not refuse, and the caller would take those
    out of the payload too. The message names a user and a session that are not `-`."""
    ledger = _read_through(monkeypatch, _Policy().holding("identity", "u1", DELETED))
    of = (("-", "-"), ("u1", "s1"), ("u2", "-"), ("u1", "s2"))
    rows = [
        store.build_memory_version_row(keyed("k", HOLDS_DELETED, user_id=u, session_id=s))
        for u, s in of
    ]
    with pytest.raises(ValidationError) as error:
        await snapshot_rows.refuse_forgotten(rows, ch=ledger)
    detail = error.value.to_detail()
    assert detail["refused_rows"] == [
        *named("k", user="u1", session="s1"),
        *named("k", user="u1", session="s2"),
    ]
    assert detail["refused_rows_total"] == 2
    assert detail["message"] == (
        "'k' (agent 'a', user 'u1', session 's1'): "
        "the value is refused by a previous deletion; 1 more row is refused"
    )


async def test_a_row_is_listed_once_under_the_agent_the_restore_writes_it_under(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a payload that holds a refused row twice lists it twice, which spends
    the 50 entries on one row, or when `rebind_agent` leaves the entry under the
    payload's agent, which is not the row the target refused. Each refused row of the
    payload is counted."""
    _fresh_target(monkeypatch)
    rows = [
        store.build_memory_version_row(keyed(key, value, agent))
        for key, value, agent in (
            ("k1", BLOCKED, "a"),
            ("k2", "fine", "a"),
            ("k1", f"{BLOCKED} again", "b"),
            ("k3", BLOCKED, "b"),
        )
    ]
    with pytest.raises(HTTPException) as error:
        await namespaces.handle_namespace_restore(_restore_of(rows, rebind_agent="c"))
    detail = error.value.detail
    assert detail["refused_rows"] == named("k1", "k3", agent="c")
    assert detail["refused_rows_total"] == 3
    assert detail["message"].startswith("'k1' (agent 'c'): ")
    assert detail["message"].endswith("; 2 more rows are refused")


async def test_each_refused_row_of_a_copy_counts_one_hit_of_its_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refused copy counts one hit of the pattern however many of its rows
    the pattern refuses, or none: `memory.bulk_set` counts one for each entry it
    refuses, and `blacklist.list` serves the same counter. The counter itself runs: the
    first hit is written at once and the others at the flush."""
    pattern = blacklist_guard.BlacklistPattern(
        "p", "o", "n", "blocked", "substring", "namespace", ""
    )
    written: list[tuple[str, int]] = []

    async def write(pattern_id: str, n: int) -> None:
        written.append((pattern_id, n))

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(blacklist_guard, "_ensure_loaded", AsyncMock())
    monkeypatch.setattr(blacklist_guard, "_cache", blacklist_guard._by_org([pattern]))
    monkeypatch.setattr(blacklist_guard, "_pending_hits", {})
    monkeypatch.setattr(blacklist_guard, "_write_hits", write)
    blacklist_guard._hits_written.clear()
    rows = version_rows(("k1", BLOCKED), ("k2", "fine"), ("k3", BLOCKED), ("k4", BLOCKED))
    with pytest.raises(HTTPException) as error:
        await snapshot_rows.insert_version_rows(rows, ch=object())
    assert error.value.detail["refused_rows_total"] == 3
    await blacklist_guard.flush_hits()
    assert {pattern_id for pattern_id, _ in written} == {"p"}
    assert sum(n for _, n in written) == 3


async def test_a_refusal_lists_fifty_rows_and_counts_them_all(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a payload of many refused rows answers with one of them, or with a
    list as long as the payload: the detail holds the first 50 in payload order and the
    count of all."""
    written = AsyncMock()
    monkeypatch.setattr(store, "insert_memory_versions", written)
    rows = version_rows(("kept", "fine"), *((f"k{i}", BLOCKED) for i in range(53)))
    with pytest.raises(HTTPException) as error:
        await snapshot_rows.insert_version_rows(rows, ch=object())
    detail = error.value.detail
    assert detail["refused_rows"] == named(*(f"k{i}" for i in range(50)))
    assert detail["refused_rows_total"] == 53
    assert detail["message"].endswith("; 52 more rows are refused")
    written.assert_not_awaited()


async def test_a_check_the_work_budget_cuts_short_names_no_row(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a check that a value too long to check ends answers for the rows
    before it: no row past it was checked, so a pattern, a list and a count would not be
    of the whole payload. The refusal is that value's, as a single write gets it."""
    over = blacklist_guard._over_budget("o", "n", "namespace", 9, 9, alone=False)
    found = iter([blacklist_guard._entry("o").patterns[0], over])
    monkeypatch.setattr(
        blacklist_guard, "find_match", AsyncMock(side_effect=lambda **_: next(found))
    )
    rows = version_rows(("k1", BLOCKED), ("k2", "long"), ("k3", BLOCKED))
    with pytest.raises(HTTPException) as error:
        await snapshot_rows.insert_version_rows(rows, ch=object())
    detail = error.value.detail
    assert detail["pattern_id"] == "" and "too long to check" in detail["message"]
    assert "refused_rows" not in detail and "refused_rows_total" not in detail


async def test_a_copy_of_one_value_keeps_the_single_write_refusal(guarded: Any) -> None:
    """An undo and a merge's summary check one value under no key: their 422 is a
    single write's, with no row list."""
    with pytest.raises(HTTPException) as error:
        await blacklist_guard.enforce_rows([{"org": "o", "namespace": "n", "value": BLOCKED}])
    assert error.value.detail == {
        "code": "BLACKLISTED",
        "message": "value matches blacklist pattern 'p' (scope=namespace, reason='')",
        "scope": "namespace",
        "pattern_id": "p",
        "reason": "",
    }


def _plan(*keys: str) -> RollbackPlan:
    return RollbackPlan(
        reinstate=[
            RollbackAction(
                agent="a",
                user_id="-",
                session_id="-",
                memory_key=key,
                action="reinstate",
                version_from=2,
                version_to=1,
            )
            for key in keys
        ],
        remove=[],
    )


async def _roll_back(values: dict[str, str], ch: Any) -> None:
    """A rollback of `n` that reinstates each key of `values`, checked and then applied as
    the handler runs them."""
    plan = _plan(*values)
    checked = await namespace_rollback.refuse_before_writes(
        "o", [("n", plan)], applied_at=NOW, ch=ch
    )
    await namespace_rollback.apply_rollback(
        "o", "n", plan, applied_at=NOW, ch=ch, applied=namespace_rollback.Applied(), checked=checked
    )


def _rollback_of(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, str], *, backwards: bool = False
) -> AsyncMock:
    """A rollback whose plan reinstates `values` by key, a slice of two keys at a time;
    returns its apply pass, which a refused rollback must not reach. With `backwards`
    the version read answers each slice last key first: it promises no order."""

    async def reinstated(org: str, namespace: str, actions: Any, **_: Any) -> list[Any]:
        return [
            (keyed(a.memory_key, values[a.memory_key]), keyed(a.memory_key, "head"))
            for a in (reversed(actions) if backwards else actions)
        ]

    batches = AsyncMock()
    monkeypatch.setattr(namespace_rollback, "_INSERT_BATCH", 2)
    monkeypatch.setattr(namespace_rollback, "_reinstated", reinstated)
    # No `anonymize` expiry covers a key: its read is stood in for, as the heads' is.
    monkeypatch.setattr(namespace_rollback, "_covered_since", AsyncMock(return_value=set()))
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(namespace_rollback.protection_gate, "rejudged", batches)
    return batches


async def test_a_rollback_names_the_rows_a_pattern_refuses_in_every_slice(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a rollback stops at the first refused value of its first slice and
    names no row: the rows of the later slices are refused too, and the administrator
    learns of them one rollback at a time."""
    values = {"k0": "fine", "k1": BLOCKED, "k2": BLOCKED, "k3": "fine", "k4": BLOCKED}
    batches = _rollback_of(monkeypatch, values)
    with pytest.raises(HTTPException) as error:
        await _roll_back(values, object())
    detail = error.value.detail
    assert detail["code"] == "BLACKLISTED" and detail["pattern_id"] == "p"
    assert detail["refused_rows"] == named("k1", "k2", "k4")
    assert detail["refused_rows_total"] == 3
    assert "secret" not in json.dumps(detail)
    batches.assert_not_awaited()


@pytest.mark.deleted_value_check
@pytest.mark.parametrize("refused", [BLOCKED, DELETED], ids=["pattern", "deletion"])
async def test_a_rollback_lists_its_refused_rows_in_plan_order(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy, refused: str
) -> None:
    """Fails when a refused rollback lists its rows in the order the read of their
    versions answered, which promises none: the list is in the order of the plan, as the
    dry run's `held` is, and the message names the plan's first refused row."""
    values = {"k0": refused, "k1": "fine", "k2": refused, "k3": refused, "k4": refused}
    batches = _rollback_of(monkeypatch, values, backwards=True)
    with pytest.raises((HTTPException, ValidationError)) as error:
        await _roll_back(values, deleted)
    e = error.value
    detail = e.to_detail() if isinstance(e, ValidationError) else e.detail
    assert detail["refused_rows"] == named("k0", "k2", "k3", "k4")
    assert detail["message"].startswith("'k0' (agent 'a'): ")
    batches.assert_not_awaited()


@pytest.mark.deleted_value_check
async def test_a_rollback_names_the_rows_a_previous_deletion_refuses(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy
) -> None:
    """Fails when a rollback that would reinstate a deleted text is refused only by the
    write of the batch that holds it: that refusal names no row, and the batches before
    it are already written."""
    values = {"k0": "fine", "k1": "fine", "k2": HOLDS_DELETED, "k3": "fine", "k4": DELETED}
    batches = _rollback_of(monkeypatch, values)
    with pytest.raises(ValidationError) as error:
        await _roll_back(values, deleted)
    detail = error.value.to_detail()
    assert detail == {
        "code": "VALIDATION_FAILED",
        "message": (
            "'k2' (agent 'a'): the value is refused by a previous deletion; 1 more row is refused"
        ),
        "reason": "forgotten",
        "refused_rows": named("k2", "k4"),
        "refused_rows_total": 2,
    }
    batches.assert_not_awaited()


# The derived shadow of `n`, and the label sets of its rows the caller reads (`mine`, its
# own kept rows) and does not (`theirs`, another person's).
SHADOW, MINE, THEIRS = shadow_of("n"), 7, 8
# A text of the shadow's unread rows, refused by a pattern of its own.
HIDDEN = "the hidden secret"


def _hidden_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard holds, beside the `guarded` pattern, an org pattern `q` that refuses
    `HIDDEN`."""
    patterns = [
        *blacklist_guard._entry("o").patterns,
        blacklist_guard.BlacklistPattern("q", "o", "n", "hidden", "substring", "org", "private"),
    ]
    monkeypatch.setattr(blacklist_guard, "_cache", blacklist_guard._by_org(patterns))


def _shadow_rollback(
    monkeypatch: pytest.MonkeyPatch, plans: dict[str, dict[str, str]], **head: Any
) -> None:
    """A rollback whose plan reinstates, by name, the value of each key: in the shadow, a
    key starting `mine` is the caller's kept row and any other key another person's. Each
    key's head now is the one the plan read (`_plan`'s `version_from`), holding the text
    "head" and the columns of `head`."""

    def version(name: str, key: str, value: str) -> store.MemoryRow:
        found = keyed(key, value)
        if name != SHADOW:
            return found
        mine = key.startswith("mine")
        person, label_set_id = ("owner", MINE) if mine else ("p", THEIRS)
        return found.model_copy(
            update={
                "namespace": SHADOW,
                "label_set_id": label_set_id,
                "input_namespaces": (f"user:{person}#kept",),
            }
        )

    async def reinstated(org: str, namespace: str, actions: Any, **_: Any) -> list[Any]:
        found = [version(namespace, a.memory_key, plans[namespace][a.memory_key]) for a in actions]
        # At the version the plan read, or the rollback leaves a shadow's key.
        now = {"value": "head", "version": 2, **head}
        return [(r, r.model_copy(update=now)) for r in found]

    readable = label_scope.LabelScope(targets=("n",), shadows={SHADOW: (MINE,)})
    monkeypatch.setattr(namespace_rollback, "_reinstated", reinstated)
    # No `anonymize` expiry covers a key: its read is stood in for, as the heads' is.
    monkeypatch.setattr(namespace_rollback, "_covered_since", AsyncMock(return_value=set()))
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=readable))


async def _refused_in_shadow(
    monkeypatch: pytest.MonkeyPatch, plans: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """The detail of the refusal of `_shadow_rollback`'s check before the first write, with
    `HIDDEN` refused by an org pattern `q` of its own."""
    _hidden_refused(monkeypatch)
    _shadow_rollback(monkeypatch, plans)
    with pytest.raises(HTTPException) as error:
        await namespace_rollback.refuse_before_writes(
            "o",
            [(name, _plan(*values)) for name, values in plans.items()],
            applied_at=NOW,
            ch=object(),
        )
    return error.value.detail


async def test_a_rollback_counts_a_refused_shadow_row_its_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when a refused rollback names a row of the namespace's derived shadow that the
    caller's label scope leaves out (another person's kept row), whose key no read serves
    the caller, or leaves it out of the count. A refused shadow row the caller reads is
    named, and the namespace and its shadow are refused by one check."""
    plans = {"n": {"k0": BLOCKED}, SHADOW: {"theirs": BLOCKED, "mine": BLOCKED}}
    detail = await _refused_in_shadow(monkeypatch, plans)
    assert detail["refused_rows"] == named("k0", "mine")
    assert detail["refused_rows_total"] == 3
    assert "theirs" not in json.dumps(detail)


@pytest.mark.parametrize(
    ("shadow", "refusal"),
    [
        (
            {"theirs": HIDDEN},
            {
                "code": "BLACKLISTED",
                "message": "1 row is refused: the value matches a blacklist pattern",
                "refused_rows": [],
                "refused_rows_total": 1,
            },
        ),
        (
            {"theirs": HIDDEN, "mine": BLOCKED},
            {
                "code": "BLACKLISTED",
                "message": (
                    "'mine' (agent 'a'): value matches blacklist pattern 'p' "
                    "(scope=namespace, reason=''); 1 more row is refused"
                ),
                "scope": "namespace",
                "pattern_id": "p",
                "reason": "",
                "refused_rows": named("mine"),
                "refused_rows_total": 2,
            },
        ),
    ],
    ids=["only-an-unread-row", "an-unread-row-first"],
)
async def test_a_rollback_names_no_pattern_of_a_shadow_row_its_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
    guarded: Any,
    shadow: dict[str, str],
    refusal: dict[str, Any],
) -> None:
    """Fails when the refusal of a rollback names the pattern, scope or reason that refuse a
    shadow row its caller does not read, which tells what that row's text holds: with no
    refused row the caller reads, the refusal counts the rows and names no pattern, and
    with one, it names that row's pattern, not the pattern of an unread row before it."""
    assert await _refused_in_shadow(monkeypatch, {SHADOW: shadow}) == refusal


async def test_a_swept_shadow_row_its_caller_does_not_read_is_counted_at_the_apply(
    monkeypatch: pytest.MonkeyPatch, guarded: Any
) -> None:
    """Fails when the apply's second check of a row whose head a blacklist sweep deleted
    names a shadow row its caller does not read, or the pattern that refuses it: that
    pattern was swept for on another replica, so the check before the first write did not
    hold it. The row is counted, and nothing of the rollback is written."""
    plans = {SHADOW: {"theirs": HIDDEN}}
    swept = {"tombstoned_at": NOW, "expire_reason": f"{SWEEP_REASON_PREFIX}q"}
    _shadow_rollback(monkeypatch, plans, **swept)
    plan = _plan("theirs")
    checked = await namespace_rollback.refuse_before_writes(
        "o", [(SHADOW, plan)], applied_at=NOW, ch=object()
    )

    async def unjudged(write: Any, *_a: Any, **_k: Any) -> Any:
        return await write(lambda _head: False)

    written = AsyncMock()
    monkeypatch.setattr(namespace_rollback, "_write", written)
    monkeypatch.setattr(namespace_rollback.protection_gate, "rejudged_apart", unjudged)
    monkeypatch.setattr(
        namespace_rollback.protection_gate, "skipper", AsyncMock(return_value=lambda _h: False)
    )
    monkeypatch.setattr(store, "conflict_marks", AsyncMock(return_value={}))
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="fake"))
    # `read_again` stamps the guard's next read; the stamp goes with the test.
    monkeypatch.setattr(blacklist_guard, "_read_again_at", blacklist_guard._read_again_at)
    _hidden_refused(monkeypatch)
    with pytest.raises(HTTPException) as error:
        await namespace_rollback.apply_rollback(
            "o",
            SHADOW,
            plan,
            applied_at=NOW,
            ch=object(),
            applied=namespace_rollback.Applied(),
            checked=checked,
        )
    assert error.value.detail == {
        "code": "BLACKLISTED",
        "message": "1 row is refused: the value matches a blacklist pattern",
        "refused_rows": [],
        "refused_rows_total": 1,
    }
    written.assert_not_awaited()


def _planned(rows: list[dict[str, Any]]) -> Any:
    """`_restore_payload`'s answer for `rows`, each written as its payload names it."""
    planned = [snapshot_rows.RestoredRow(r, snapshot_rows.version_label(r)) for r in rows]
    return namespaces._Restored(rows, planned, 0, 0, snapshot_rows.RestoreCounts())


def _restoring(monkeypatch: pytest.MonkeyPatch, ledger: _Policy) -> SimpleNamespace:
    """A restore into a target with no namespace row, read through `ledger`, two rows a
    batch. Returns its writes: `payload`, whose answer is the rows it restores, the
    namespace row, the admin grant, the memory rows, the types and the audit row, and
    `heads_read`, the memory key of every head read under the target's shadow."""

    async def recorded(*_a: Any, **_k: Any) -> dict[str, str] | None:
        """The replay check's read: the audit row of the snapshot, once one is written."""
        if not writes.audit.await_count:
            return None
        return {"subject": json.dumps(writes.audit.await_args.kwargs["subject"])}

    ledger_reads = ledger.query_all
    shadow = shadow_of("n")

    async def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The ledger's reads, and the head of each restored key under the target's
        derived shadow, which holds no memory. A read of another name's heads fails."""
        if "FROM loom.memory FINAL" not in sql:
            return await ledger_reads(sql, params)
        assert {key[1] for key in params["keys"]} == {shadow}, params["keys"]
        writes.heads_read.extend(key[5] for key in params["keys"])
        return []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        """The same heads, as the Postgres authority is asked for them."""
        assert sql.startswith(pg_memory._HEADS_BY_KEYS), sql
        assert set(args[1]) == {shadow}, args[1]
        writes.heads_read.extend(args[5])
        return []

    ledger.query_one = recorded
    ledger.query_all = read
    monkeypatch.setattr(pg, "fetch", fetch)
    writes = SimpleNamespace(
        payload=AsyncMock(),
        namespace_row=AsyncMock(),
        grant=AsyncMock(),
        memory=AsyncMock(return_value=(False, [])),
        types=AsyncMock(),
        audit=AsyncMock(),
        heads_read=[],
    )
    monkeypatch.setattr(settings, "ch_restore_batch_rows", 2)
    monkeypatch.setattr(settings, "pg_restore_batch_rows", 2)
    monkeypatch.setattr(namespaces, "account_change", _held)
    monkeypatch.setattr(namespaces, "get_client", lambda: ledger)
    monkeypatch.setattr(namespaces.namespaces_repo, "fetch_row", AsyncMock(return_value=None))
    monkeypatch.setattr(namespaces._registry, "resolve_subject", lambda _org: "owner")
    monkeypatch.setattr(namespaces._registry, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(namespaces._registry, "insert_admin_grant", writes.grant)
    monkeypatch.setattr(namespaces, "_restore_payload", writes.payload)
    monkeypatch.setattr(namespaces, "_write_target_row", writes.namespace_row)
    monkeypatch.setattr(namespaces.memory_snapshot, "insert_version_rows", writes.memory)
    monkeypatch.setattr(namespaces, "_restore_types", writes.types)
    monkeypatch.setattr(audit, "emit_strict", writes.audit)
    return writes


def test_a_row_with_a_name_too_long_to_list_is_counted_and_not_listed() -> None:
    """Fails when a refusal repeats a name of any length for each listed row: fifty rows
    under one long agent name would answer many times the size of the request."""
    long = "a" * 5000
    refused = RefusedRows()
    refused.add({"memory_key": "k1", "agent": long})
    assert refused.detail() == {"refused_rows": [], "refused_rows_total": 1}
    assert refused.message("why") == "1 row is refused: why"
    refused.add({"memory_key": "k2", "agent": "a", "session_id": long})
    refused.add({"memory_key": "k3", "agent": "a"})
    assert refused.detail() == {"refused_rows": named("k3"), "refused_rows_total": 3}
    assert refused.message("why") == "'k3' (agent 'a'): why; 2 more rows are refused"
    assert long not in json.dumps(refused.forgotten().to_detail())


@pytest.mark.deleted_value_check
async def test_a_restore_names_the_rows_a_previous_deletion_refuses(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy
) -> None:
    """Fails when a restore whose payload holds a deleted text is refused only by the
    write of the batch that holds it: that refusal names no row, and the batches before
    it are already written. The rows are read a batch at a time."""
    rows = version_rows(
        ("k1", "fine"), ("k2", HOLDS_DELETED), ("k3", "fine"), ("k4", "fine"), ("k5", DELETED)
    )
    writes = _restoring(monkeypatch, deleted)
    writes.payload.return_value = _planned(rows)
    with pytest.raises(ValidationError) as error:
        await namespaces.handle_namespace_restore(_snapshot(("k1", "fine")))
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED" and detail["reason"] == "forgotten"
    assert detail["refused_rows"] == named("k2", "k5")
    assert detail["refused_rows_total"] == 2
    assert "lark" not in json.dumps(detail)
    writes.memory.assert_not_awaited()


@pytest.mark.deleted_value_check
async def test_a_restore_refused_for_a_deleted_text_keeps_its_target_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch, deleted: _Policy
) -> None:
    """Fails when a restore refused for a deleted text leaves no namespace row or no
    admin grant for its caller, writes a memory row, a type or the audit row that
    records the snapshot as restored, or reads a head under the target's shadow; when
    the same snapshot is not restored once the refused rows are out of its payload; or
    when that restore and its replay read a kept key's head other than once."""
    rows = version_rows(("k1", "fine"), ("k2", HOLDS_DELETED), ("k3", "fine"))
    writes = _restoring(monkeypatch, deleted)
    writes.payload.return_value = _planned(rows)
    with pytest.raises(ValidationError):
        await namespaces.handle_namespace_restore(_snapshot(("k1", "fine")))
    # The deleted texts are read after the namespace row and the grant are written.
    writes.namespace_row.assert_awaited_once()
    writes.grant.assert_awaited_once()
    assert writes.grant.await_args.args[1:] == ("o", "n", "owner")
    writes.memory.assert_not_awaited()
    writes.types.assert_not_awaited()
    writes.audit.assert_not_awaited()
    # The refusal comes before the restore reads, to supersede, a head under another name.
    assert writes.heads_read == []

    kept = [r for r in rows if r["memory_key"] != "k2"]
    writes.payload.return_value = _planned(kept)
    out = await namespaces.handle_namespace_restore(_snapshot(("k1", "fine")))
    assert (out.restored, out.snapshot_id) == (True, SNAPSHOT_ID)
    writes.memory.assert_awaited_once()
    assert writes.memory.await_args.args[0] == kept
    writes.audit.assert_awaited_once()
    assert writes.audit.await_args.kwargs["subject"]["snapshot_id"] == SNAPSHOT_ID
    assert sorted(writes.heads_read) == ["k1", "k3"]
    # The audit row is what a later restore of the snapshot is answered from.
    again = await namespaces.handle_namespace_restore(_snapshot(("k1", "fine")))
    assert again.restored is False
    writes.memory.assert_awaited_once()
    assert sorted(writes.heads_read) == ["k1", "k3"]
