"""Which writes are held, and what a held write answers (server/memory/app/held_writes.py).

The hold's storage, replay, bounds, erasure and redaction run against Postgres in
tests/integration/test_pg_held_writes.py; these pin the choice of what is held, the
answer's shape and the reads' authorization, without a database.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import types
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, get_args
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import HTTPException

import server.memory.app.write as write_mod
import server.memory.store as memory_repo
from server.auth import reach
from server.auth.context import current_auth_var, set_current_auth
from server.auth.jwt import AuthInfo, SigningAuthority
from server.cli import journal_replay
from server.cli.journal_replay import parse_points
from server.code.app import member_writes
from server.core import (
    content_keys,
    governance_journal,
    idempotency,
    instances,
    naming,
    pg,
    pg_lease,
    request_work,
)
from server.core.errors import (
    PreconditionFailedError,
    ProviderUnavailableError,
    RetryBudgetExhaustedError,
    ValidationError,
)
from server.core.hashing import sha256_value
from server.core.pg import PostgresUnavailableError
from server.core.secrets_at_rest import unseal
from server.erasure.api.erasure import ErasureExportInput, ScopeType
from server.erasure.app import handlers as erasure_handlers
from server.erasure.store import exports as erasure_exports
from server.erasure.store import steps_pg
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_autoregister, namespace_snapshot
from server.identity.app import namespace_rollback as rollback_handler
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemoryClearInput,
    MemoryDeleteInput,
    MemoryGetInput,
    MemoryGetOutput,
    MemoryHeldStatusInput,
    MemoryHeldStatusOutput,
    MemorySetInput,
    MemorySetOutput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
)
from server.memory.api.ops_crud import memory_set, memory_update_by_id
from server.memory.app import (
    amend,
    bulk_set,
    copy_ops,
    copy_rules,
    handlers,
    held_writes,
    id_namespace,
    namespace_rollback,
    past_time,
    pg_admission,
    private_notes,
    provenance,
    scan_ceiling,
    set_commit,
    snapshot_rows,
    update,
    verify,
)
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.domain import held_admission as held_domain
from server.memory.domain import request_repo, review_policy
from server.memory.domain.copy_rules import CopyRuleConditions
from server.memory.domain.labels import LabelSet, Pair, label_json
from server.memory.domain.redaction_lineage import Version
from server.memory.domain.value_shape import value_shape_advisories
from server.memory.store import (
    MemoryRow,
    lifecycle,
    pg_held,
    pg_held_admission,
    pg_memory,
    pg_publish,
    protection_gate,
    refusals,
    review_gate,
)
from server.memory.store.pg_held import HeldForget, HeldKey
from server.memory.store.pg_memory import (
    AdmissionContendedError,
    AdmissionDeadlineError,
    ContendedBeforeCommitError,
)
from server.memory.store.rows import IDENTITY_COLUMNS, identity_key
from server.observability import invocation, metrics, run_context
from server.observability.budget_shape import budget_shape_var, note_budget_shape
from server.operations.base import Role
from server.settings import Settings, settings
from server.settings._live import coerce
from server.workers import registry
from tests.unit.memory_rows import CONTENT_KEY, memory_head, projection_row, sealed
from tests.unit.memory_store import MemoryStore, wire_memory_store


def _input(**extra: Any) -> MemorySetInput:
    return MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value="the dog is Biscuit", **extra
    )


# When a pass or an update the tests do not run judged its head live.
_JUDGED_AT = datetime(2026, 9, 24, 12)


def _head(**fields: Any) -> MemoryRow:
    """A head of the key `_input` writes, `fields` laid over it."""
    row: dict[str, Any] = {
        "memory_id": "m",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "v",
        "confidence": 1.0,
        "version": 3,
        "pinned": False,
        "created_at": datetime(2026, 9, 24, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**(row | fields))


def _served(by_key: Any) -> Any:
    """A `labels.key_pair` that serves the head `by_key` reads for an identity, hiding no
    version, as a delete reads the key."""

    async def key_pair(identity: Any, key: str, **kw: Any) -> Pair[Any]:
        head = await by_key(identity, key, **kw)
        return Pair(served=head, hidden=(), live=() if head is None else (head,))

    return key_pair


async def _hold_set(input: MemorySetInput, error: Exception) -> MemorySetOutput:
    """`held_writes.hold_set` inside an op's commit watch, as the op calls it, of a write
    whose pass read no head and failed with `error`."""
    with pg_publish.watching(), held_writes.noting() as passes:
        held_writes.note_pass([], input._label, _JUDGED_AT)
        return await held_writes.hold_set(input, error, passes)


async def _hold_update_by_id(
    input: MemoryUpdateByIdInput, head: MemoryRow, error: Exception
) -> MemoryUpdateByIdOutput:
    """`held_writes.hold_update_by_id` inside an op's commit watch, as the op calls it."""
    with pg_publish.watching():
        return await held_writes.hold_update_by_id(input, head, error, _JUDGED_AT)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    monkeypatch.setattr(metrics, "record_memory_write", lambda *, outcome: calls.append(outcome))
    return calls


@pytest.fixture
def holds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[pg_held.HeldWrite, dict[str, Any]]]:
    """The Postgres authority on, `pg_held.hold` recording what it was asked to store."""
    stored: list[tuple[pg_held.HeldWrite, dict[str, Any]]] = []

    async def _hold(write: pg_held.HeldWrite, answer: dict[str, Any]) -> str | None:
        stored.append((write, dict(answer)))
        return "11111111-1111-1111-1111-111111111111"

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 10)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 100)
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    monkeypatch.setattr(pg_held, "hold", _hold)
    return stored


def _fleet_at_admission(migration: int) -> bool:
    """Every live replica runs the admission's migration, and no later one."""
    return migration <= held_writes.ADMISSION_MIGRATION


def _failing(error: Exception) -> Any:
    """A set path whose pass read no head and failed with `error`, which keeps what the
    pass knew as `write._set_decided_or_note` does."""

    async def _raise(input: MemorySetInput, **_: Any) -> MemorySetOutput:
        held_writes.note_pass([], input._label, _JUDGED_AT)
        raise error

    return _raise


def _pass_fails_on_its_embedder(
    monkeypatch: pytest.MonkeyPatch, *, review: str = "", stored: LabelSet | None = None
) -> list[datetime]:
    """memory.set's pass reads no head, resolves the type `semantic`, would store a row of
    `stored` and fails on its embedder after its review rule's outcome (`review`, the rule
    that makes it a proposal). The list gets each time a pass judged its head's expiry at."""
    judged: list[datetime] = []

    async def _semantic(write_in: MemorySetInput) -> tuple[MemorySetInput, str, str]:
        return write_in.model_copy(update={"memory_type": "semantic"}), "semantic", ""

    async def _none(*_a: Any, **_k: Any) -> Any:
        return None

    async def _no_head(_input: MemorySetInput, _ch: Any) -> Any:
        no_versions = Pair(served=None, hidden=(), live=())
        return write_mod._KeyReads(None, None, None, no_versions, stored, None)

    async def _no_generations(_org: str) -> dict[Any, int]:
        return {}

    async def _expiry(*args: Any, **_k: Any) -> None:
        judged.append(args[4])

    async def _review(*_a: Any) -> str:
        return review

    async def _embedder_down(*_a: Any, **_k: Any) -> MemorySetOutput:
        raise ProviderUnavailableError("down")

    monkeypatch.setattr(write_mod, "_set_resolve_type", _semantic)
    monkeypatch.setattr(write_mod, "_set_fetch_existing", _no_head)
    monkeypatch.setattr(write_mod.org_quota, "refuse", _none)
    monkeypatch.setattr(write_mod, "_set_expiry", _expiry)
    monkeypatch.setattr(pg_memory, "policy_generations", _no_generations)
    monkeypatch.setattr(write_mod, "_review_outcome", _review)
    monkeypatch.setattr(write_mod, "_set_decided", _embedder_down)
    monkeypatch.setattr(
        write_mod, "get_embedder", lambda: types.SimpleNamespace(model_name="m", dim=4)
    )
    return judged


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (AdmissionDeadlineError("busy"), "deadline"),
        (pg_admission.AdmissionBehindError("n"), "deadline"),
        (ProviderUnavailableError("down"), "embedder_unreachable"),
        (RetryBudgetExhaustedError("embedder", retry_after_s=30), "embedder_unreachable"),
    ],
)
async def test_the_op_holds_a_write_that_failed_on_its_deadline_or_its_embedder(
    monkeypatch: pytest.MonkeyPatch,
    holds: list[Any],
    counted: list[str],
    error: Exception,
    reason: str,
) -> None:
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(error))
    out = await memory_set.handler(_input(user_id="u7", session_id="s9"))
    assert (out.admission, out.held_id, out.version) == (
        "held",
        "11111111-1111-1111-1111-111111111111",
        0,
    )
    [(write, answer)] = holds
    assert write.key == ("o", "n", "a", "u7", "s9", "k")
    assert (write.operation, write.reason) == ("memory.set", reason)
    assert write.request["value"] == "the dog is Biscuit"
    assert write.content_sha256 == out.content_sha256 != ""
    # The answer stored for a replay is the one given, its id included by the store.
    assert answer["admission"] == "held" and answer["memory_key"] == "k"
    assert counted == ["held"]


async def test_writes_failing_with_one_error_are_each_held_on_their_own_pass(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """The embedder's cache raises one error to every write waiting on the same text: each
    write's hold reads what its own pass knew, though the other's pass noted since."""
    error = ProviderUnavailableError()
    noted = asyncio.Barrier(2)

    async def _raise(input: MemorySetInput, **_: Any) -> MemorySetOutput:
        held_writes.note_pass([f"advice for {input.user_id}"], None, _JUDGED_AT)
        await noted.wait()  # both passes noted before either fails
        raise error

    monkeypatch.setattr(write_mod, "_handle_memory_set", _raise)
    outs = await asyncio.gather(*(memory_set.handler(_input(user_id=u)) for u in ("u1", "u2")))
    assert [out.advisories[0] for out in outs] == ["advice for u1", "advice for u2"]


@pytest.mark.parametrize(
    ("only_for", "branch", "line"),
    [
        ("branch", "feat/x", ["scope:branch", "branch:feat/x", "repo:0123456789"]),
        ("branch", "", ["scope:session", "lineage:l-1"]),
        ("session", "feat/x", ["scope:session", "lineage:l-1"]),
    ],
)
async def test_a_held_write_keeps_the_line_its_request_named(
    monkeypatch: pytest.MonkeyPatch,
    holds: list[Any],
    only_for: str,
    branch: str,
    line: list[str],
) -> None:
    """The line `only_for` names here comes from the request's headers, which a replay has
    not: the hold stores it in the tags, beside the `only_for` that named it (a save for a
    branch the call names none of is kept for its session)."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    tokens = [
        request_repo.set_request_branch(branch),
        request_repo.set_request_repo("repo:0123456789"),
        request_repo.set_request_lineage("l-1"),
    ]
    try:
        out = await memory_set.handler(_input(only_for=only_for, stage="undecided", tags=["t"]))
    finally:
        for token in reversed(tokens):
            token.var.reset(token)
    assert out.admission == "held"
    [(write, _answer)] = holds
    request = MemorySetInput.model_validate(write.request)
    assert (request.only_for, request.stage) == (only_for, "undecided")
    assert set(line) < set(request.tags)


def test_an_answer_that_holds_nothing_leaves_admission_and_held_id_out() -> None:
    """Only a held answer names `admission` and `held_id`: a write or a revision that
    committed answers without them."""
    for out in (MemorySetOutput(version=3), MemoryUpdateByIdOutput(updated=True)):
        assert not {"admission", "held_id"} & out.model_dump(mode="json").keys()
    held = MemorySetOutput(version=0, admission="held", held_id="h").model_dump(mode="json")
    assert (held["admission"], held["held_id"]) == ("held", "h")


async def test_a_held_write_keeps_the_run_its_ledger_row_names(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """The admission's ledger row names the run the request's own row named: its
    `run_id`, else the run its transport bound."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    run = run_context.set_ledger_run("r-bound")
    try:
        await memory_set.handler(_input(run_id="r-own"))
        await memory_set.handler(_input())
    finally:
        run_context.reset_ledger_run(run)
    assert [write.run_id for write, _ in holds] == ["r-own", "r-bound"]


async def test_a_held_write_keeps_the_transport_its_request_came_over(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """Its replay runs under it, so a person's own call is judged as one
    (`reviewers.own_call`); none for a call outside a transport."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    with invocation.bind({"transport": "http"}):
        await memory_set.handler(_input())
    await memory_set.handler(_input())
    assert [write.transport for write, _ in holds] == ["http", ""]


@pytest.mark.parametrize("review", ["", review_policy.INDEPENDENT, review_policy.WRITER_PROPOSALS])
async def test_a_held_answer_carries_the_advisories_its_pass_earned(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], review: str
) -> None:
    """A held write is advised as a committed one is: that it waits for review, when the
    namespace's review rule covers it, and by the type the classify hook resolved, here
    `semantic` for an `episodic` write whose value is over the size a searchable type is
    embedded whole at. Its hold judges the head's expiry at the time its pass did."""
    value = "the dog is Biscuit. " * (settings.memory_value_advisory_chars // 20 + 1)
    judged = _pass_fails_on_its_embedder(monkeypatch, review=review)
    input = MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value=value, memory_type="episodic"
    )
    out = await write_mod.handle_memory_set_op(input)
    assert out.admission == "held"
    shape = value_shape_advisories(value, "semantic")
    assert shape != [] and value_shape_advisories(value, "episodic") == []
    assert out.advisories == ([review_policy.set_advisory(review)] if review else []) + shape
    # The answer the hold stores for a retry carries them too, once.
    assert holds[0][1]["advisories"] == out.advisories
    assert [w.as_of for w, _ in holds] == judged


async def test_a_held_first_write_says_it_registered_its_namespace_with_no_owner(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """Told once, as a committed first write is: a later write finds the namespace
    registered, so the held answer and its replay must carry it."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError("down")))
    token = namespace_autoregister._ownerless.set(("o", "n"))
    try:
        advisory = namespace_autoregister.ownerless_advisory("o", "n")
        out = await memory_set.handler(_input())
    finally:
        namespace_autoregister._ownerless.reset(token)
    assert advisory is not None
    assert out.admission == "held"
    assert out.advisories == holds[0][1]["advisories"] == [advisory]


async def test_a_held_answer_says_whether_its_op_computed_the_label(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """The op computes the write's label before the write fails, so the held answer, and
    the one the hold stores for a retry, say what a stored write's answer would, but name
    no namespace: a held write stores no row. The hold keeps the label, which its replay
    stores the row with (`held_admission._request`)."""
    label = LabelSet((), (), "bot", "agent", checked=False)

    async def _label(*_a: Any) -> Any:
        return label

    monkeypatch.setattr(write_mod, "_write_label", _label)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError("down")))
    out = await write_mod.handle_memory_set_op(_input())
    assert out.admission == "held"
    assert out.label_checked is False
    assert out.input_namespaces == []
    stored = holds[0][1]
    assert stored["label_checked"] is False
    assert stored["input_namespaces"] == []
    assert holds[0][0].label == label_json(label)


async def test_the_label_names_its_person_on_the_callers_own_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The op labels the write on the caller's input before `as_said` copies it, so what
    reads that input once the op answers (a check's read receipts, the MCP span) names the
    person the label makes the row's, as the write does."""
    label = LabelSet(("p#0",), (), "bot", "agent")

    async def _label_for_write(*_a: Any) -> LabelSet:
        return label

    async def _person_user(*_a: Any) -> str:
        return "Lee"

    handled: list[MemorySetInput] = []

    async def _handle(input: MemorySetInput, **_kw: Any) -> Any:
        handled.append(input)
        raise RuntimeError("stop")

    monkeypatch.setattr(write_mod.labels, "label_for_write", _label_for_write)
    monkeypatch.setattr(write_mod.labels, "person_user", _person_user)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _handle)
    input = _input(stage="undecided")
    with pytest.raises(RuntimeError, match="stop"):
        await write_mod.handle_memory_set_op(input)
    [said] = handled
    assert said is not input and said.tags != input.tags  # `as_said` ran
    assert (input.user_id, input._label) == (said.user_id, said._label) == ("Lee", label)


@pytest.mark.parametrize(
    ("stored", "held"),
    [
        (LabelSet(("a",), (), "bot", "agent"), False),
        (LabelSet((), ("handbook#1:everyone",), "bot", "agent"), False),
        (LabelSet((), (), "bot", "agent", item_set_id=5), False),
        (LabelSet((), (), "bot", "agent"), True),
        (None, True),
    ],
)
async def test_a_set_is_held_by_the_label_its_row_would_store(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], stored: LabelSet | None, held: bool
) -> None:
    """The row's label adds the served head's to the write's own (`labels.stored_label`):
    a write that computed no label over a head in the derived shadow, or one that carries
    removals, is not held, as one whose own label names a namespace or carries items from
    per-item reads is not."""

    async def _no_label(*_a: Any) -> LabelSet:
        return LabelSet((), (), "bot", "agent")

    monkeypatch.setattr(write_mod, "_write_label", _no_label)
    _pass_fails_on_its_embedder(monkeypatch, stored=stored)
    if held:
        assert (await write_mod.handle_memory_set_op(_input())).admission == "held"
    else:
        with pytest.raises(ProviderUnavailableError):
            await write_mod.handle_memory_set_op(_input())
    assert len(holds) == int(held)


async def test_a_set_that_failed_before_it_read_its_key_is_not_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """Where its row would go is not known."""

    async def _down(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        raise ProviderUnavailableError("down")

    monkeypatch.setattr(write_mod, "_handle_memory_set", _down)
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []


@pytest.mark.parametrize(
    ("refusal", "outcome"),
    [
        (HTTPException(422, {"code": "VALIDATION_FAILED"}), "rejected"),
        (ValidationError("a value its writer deleted"), "rejected"),
        (PostgresUnavailableError("Postgres did not answer"), "error"),
        (RuntimeError("driver"), "error"),
    ],
)
async def test_a_hold_that_fails_counts_as_its_own_failure(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], refusal: Exception, outcome: str
) -> None:
    """Counted as the write path counts the same failure of its commit."""

    async def _hold(*_: Any) -> None:
        raise refusal

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 10)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 100)
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    monkeypatch.setattr(pg_held, "hold", _hold)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    with pytest.raises(type(refusal)):
        await write_mod.handle_memory_set_op(_input())
    assert counted == [outcome]


@pytest.mark.parametrize(
    ("failure", "live"),
    [
        (pg_held_admission.HeldNotAdmitted("superseded"), None),
        (pg_held_admission.HeldLost(), None),
        (ProviderUnavailableError("down"), "error"),
        (HTTPException(422, {"code": "VALIDATION_FAILED"}), "rejected"),
        (RuntimeError("driver"), "error"),
    ],
    ids=["superseded", "lost", "embedder down", "refused", "driver"],
)
async def test_a_replay_that_fails_counts_no_write_outcome(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], failure: Exception, live: str | None
) -> None:
    """The replay of a held write raises what fails it for the admission to record as its
    verdict, or none when its lease was lost, and the write was counted `held` when it was
    held: it counts nothing more. The same failure of a live write counts as its own."""

    async def _failing(*_: Any, **__: Any) -> MemorySetOutput:
        raise failure

    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing)
    ticket = _ticket("k")
    with pg_held_admission.admitting(ticket):
        assert held_writes.replayed_ticket(_input()) is ticket
        with pytest.raises(type(failure)):
            await write_mod.handle_memory_set(_input())
    assert counted == []
    if live is not None:
        with pytest.raises(type(failure)):
            await write_mod.handle_memory_set(_input())
        assert counted == [live]


@pytest.mark.parametrize("memory_type", ["semantic", "episodic"])
@pytest.mark.parametrize("replayed", [True, False], ids=["replay", "live"])
async def test_a_replay_that_lands_counts_no_write_outcome(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], replayed: bool, memory_type: str
) -> None:
    """A replay that writes its row counts nothing either, embedded or not: the write was
    counted `held`, and `memory.held_status` answers what its admission did. The same write
    sent live counts `created`. The verdict is recorded once the row lands, as the replay's
    Postgres commit records it, after which `held_writes.replayed_ticket` answers None: the
    write reads whether it replays before it commits (`_SetWrite.replay`)."""

    async def recorded(_w: Any) -> None:
        pg_held_admission.mark_recorded()

    wire_memory_store(monkeypatch, MemoryStore())
    monkeypatch.setattr(pg_held_admission, "kept_expiry_of", AsyncMock(return_value=None))
    monkeypatch.setattr(set_commit, "_announce_set", recorded)
    replay = pg_held_admission.admitting(_ticket("k")) if replayed else contextlib.nullcontext()
    with replay:
        await write_mod.handle_memory_set(
            _input(memory_type=memory_type, classify=False, wait_for_verdict=True)
        )
    assert counted == ([] if replayed else ["created"])


@pytest.mark.parametrize(
    ("declared", "trace", "stamped"),
    [(None, "", "asserted"), ("external", "", "external"), (None, "conversation:c1", "extracted")],
)
async def test_a_held_write_keeps_the_provenance_its_commit_would_stamp(
    monkeypatch: pytest.MonkeyPatch,
    holds: list[tuple[pg_held.HeldWrite, dict[str, Any]]],
    declared: str | None,
    trace: str,
    stamped: str,
) -> None:
    """The class from the op, a declared downgrade and the server's own trace, as
    `provenance.set_source_class` gives the commit; the actor and the claims from the
    token."""
    auth = AuthInfo(
        subject="writer-1",
        org="o",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
        token_id="jti-1",
        signing_authority=SigningAuthority("issuer", "kid", "HS256", "sha256-of-the-signing-key"),
    )
    input = _input(source_class=declared)
    input._trace = trace

    async def _no_label(*_a: Any) -> None:
        return None  # the label reads the run's reads, which this test has not

    monkeypatch.setattr(write_mod, "_write_label", _no_label)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    token = current_auth_var.set(auth)
    try:
        await write_mod.handle_memory_set_op(input)
        actor = provenance.writer_actor()
    finally:
        current_auth_var.reset(token)
    [(write, _answer)] = holds
    assert write.source_class == provenance.set_source_class(input) == stamped
    assert write.actor == actor != ""

    sealed = write.principal.pop("signing_authority")
    assert write.principal == {
        k: v for k, v in dataclasses.asdict(auth).items() if k != "signing_authority"
    }
    # The key's identity is kept sealed, never as its fingerprint in the clear.
    assert "sha256-of-the-signing-key" not in sealed
    assert json.loads(unseal(pg_held.SIGNING_PURPOSE, sealed)) == {
        "issuer": "issuer",
        "kid": "kid",
        "algorithm": "HS256",
        "fingerprint": "sha256-of-the-signing-key",
    }
    assert write.principal["token_id"] == "jti-1"


async def test_an_in_process_caller_a_dry_run_and_a_conditional_set_are_never_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], counted: list[str]
) -> None:
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(AdmissionDeadlineError("busy")))
    # An in-process caller needs its commit, even inside an op's commit watch.
    with pg_publish.watching(), pytest.raises(AdmissionDeadlineError):
        await write_mod.handle_memory_set(_input())
    with pytest.raises(AdmissionDeadlineError):
        await write_mod.handle_memory_set_op(_input(dry_run=True))
    for condition in ("absent", "0" * 64):
        with pytest.raises(AdmissionDeadlineError):
            await write_mod.handle_memory_set_op(_input(if_match_sha256=condition))
    assert holds == []
    assert counted == ["error"] * 3  # a dry run counts no outcome


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("clickhouse"),
        # A head or a policy that moved, or rounds spent: another contention than the
        # deadline, which a later admission would meet again.
        AdmissionContendedError("kept changing"),
        ContendedBeforeCommitError("kept changing"),
    ],
)
async def test_any_other_failure_answers_its_own_error(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], error: Exception
) -> None:
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(error))
    with pytest.raises(type(error)):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []


@pytest.mark.parametrize("unset", ["pg_held_writes_per_namespace", "pg_held_writes_per_org"])
async def test_with_a_bound_of_0_the_write_answers_its_own_error_and_nothing_is_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], unset: str
) -> None:
    """Either bound at 0 holds nothing: a set and a revision answer the error they failed
    with."""
    monkeypatch.setattr(settings, unset, 0)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input())
    head = _head()
    error = ProviderUnavailableError()
    with pytest.raises(ProviderUnavailableError) as raised:
        await _hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), head, error
        )
    assert raised.value is error
    assert holds == []


@pytest.mark.parametrize("value", [{"x": float("nan")}, [float("inf")], float("-inf")])
async def test_a_value_its_json_would_not_keep_is_not_held(holds: list[Any], value: Any) -> None:
    """A NaN or an infinity reads back as null: the held request would not be the write
    its hash names, so the write answers its own error."""
    error = ProviderUnavailableError()
    with pytest.raises(ProviderUnavailableError) as raised:
        await _hold_set(_input().model_copy(update={"value": value}), error)
    assert raised.value is error
    head = _head()
    with pytest.raises(ProviderUnavailableError):
        await _hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value=value), head, error
        )
    assert holds == []


async def test_a_request_with_a_nan_in_another_field_is_not_held(holds: list[Any]) -> None:
    error = ProviderUnavailableError()
    with pytest.raises(ProviderUnavailableError):
        await _hold_set(_input().model_copy(update={"confidence": float("nan")}), error)
    assert holds == []


async def test_an_end_users_call_on_behalf_of_another_subject_is_not_held(
    holds: list[Any],
) -> None:
    """The call keeps no record of the issuer that signed the end user's token, which the
    admission would check again. A service token's call on behalf of a subject and an end
    user's own call, whose token names its issuer, are held."""
    error = ProviderUnavailableError()
    caller = AuthInfo(
        subject="alice",
        org="o",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
        impersonated_by="user:u1",
    )
    token = current_auth_var.set(caller)
    try:
        with pytest.raises(ProviderUnavailableError) as raised:
            await _hold_set(_input(), error)
        assert raised.value is error
        with pytest.raises(ProviderUnavailableError):
            await _hold_update_by_id(
                MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), _head(), error
            )
        assert holds == []
        current_auth_var.set(dataclasses.replace(caller, impersonated_by="sa:gateway"))
        await _hold_set(_input(), error)
        end_user = dataclasses.replace(
            caller, subject="user:u1", impersonated_by="https://issuer.example"
        )
        current_auth_var.set(end_user)
        await _hold_set(_input(), error)
    finally:
        current_auth_var.reset(token)
    assert len(holds) == 2


async def test_a_request_with_validity_dates_is_held_as_json_text(holds: list[Any]) -> None:
    """`valid_at` and `valid_to`, which JSON has no type for, are stored as text that reads
    back as the same dates."""
    write_in = _input(
        valid_at=datetime(2030, 1, 1, tzinfo=UTC), valid_to=datetime(2031, 1, 1, tzinfo=UTC)
    )
    await _hold_set(write_in, ProviderUnavailableError())
    [(write, _answer)] = holds
    assert json.loads(json.dumps(write.request)) == write.request
    assert MemorySetInput.model_validate(write.request) == write_in


@pytest.mark.parametrize(
    "error", [ProviderUnavailableError("down"), AdmissionDeadlineError("busy")]
)
async def test_a_write_the_store_does_not_hold_answers_its_own_error(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], counted: list[str], error: Exception
) -> None:
    """Past a bound, or over a head that moved, `pg_held.hold` stores nothing."""

    async def _full(_write: Any, _answer: Any) -> None:
        return None

    monkeypatch.setattr(pg_held, "hold", _full)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(error))
    with pytest.raises(type(error)) as raised:
        await write_mod.handle_memory_set_op(_input())
    assert raised.value is error
    assert counted == ["error"]


class _DownEmbedder:
    model_name = "down"
    dim = 4

    async def embed_many(self, _texts: list[str]) -> list[list[float]]:
        raise ProviderUnavailableError("did not answer", provider="openai", model="down")


@pytest.mark.parametrize("key_text", ["", "the key"])
async def test_an_update_whose_embedder_is_down_raises_its_error(key_text: str) -> None:
    with pytest.raises(ProviderUnavailableError):
        await update._embed_value_and_key(_DownEmbedder(), "the value", key_text)


@pytest.mark.parametrize("memory_key", ["k", "a key with words"])
async def test_a_set_whose_embedder_is_down_raises_its_error(memory_key: str) -> None:
    w = types.SimpleNamespace(input=_input().model_copy(update={"memory_key": memory_key}))
    w.serialized_value = "the dog is Biscuit"
    w.existing = None  # a new key: the embed request carries no replaced text
    with pytest.raises(ProviderUnavailableError):
        await set_commit._set_embed(w, _DownEmbedder())  # type: ignore[arg-type]


async def test_only_the_update_by_id_op_holds_a_revision(
    monkeypatch: pytest.MonkeyPatch, holds: list[tuple[pg_held.HeldWrite, dict[str, Any]]]
) -> None:
    """The op holds an unconditional update of the value; an in-process caller (the
    decision pass), a conditional update, one sending no value and one of a head that
    carries removals or is in the derived shadow get the error."""
    head = _head(
        user_id="u",
        session_id="-",
        actor="",
        source_class="asserted",
        version=7,
    )

    async def _namespace(*_a: Any, **_k: Any) -> str:
        return "n"

    async def _by_id(*_a: Any, **_k: Any) -> Any:
        return head

    now = [_JUDGED_AT]

    async def _down(*_a: Any, **_k: Any) -> Any:
        now[0] += timedelta(minutes=5)  # the embedder's retries
        raise ProviderUnavailableError("down")

    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(memory_repo, "get_by_id", _by_id)
    monkeypatch.setattr(update, "_update_live_row", _down)
    monkeypatch.setattr(update, "naive_utc_now", lambda: now[0])
    input = MemoryUpdateByIdInput(org="o", memory_id="m", value="new")
    with pg_publish.watching(), pytest.raises(ProviderUnavailableError):
        await update.handle_memory_update_by_id(input)  # in-process, inside an op's watch
    assert holds == []
    now[0] = _JUDGED_AT
    run = run_context.set_ledger_run("r-bound")  # the only run the op can name
    try:
        with invocation.bind({"transport": "mcp"}):
            out = await memory_update_by_id.handler(input)
    finally:
        run_context.reset_ledger_run(run)
    assert (out.admission, out.updated) == ("held", False)
    # Held over the head it read, judged live before the update ran, under its run and
    # transport.
    assert [(w.over_head, w.as_of, w.run_id, w.transport) for w, _ in holds] == [
        (("m", 7), _JUDGED_AT, "r-bound", "mcp")
    ]
    for unheld in ({"if_match_sha256": "x"}, {"value": None, "tags": ["t"]}):
        with pytest.raises(ProviderUnavailableError):
            await memory_update_by_id.handler(input.model_copy(update=unheld))
    shadow = naming.shadow_of("n")
    for unheld_head in ({"reach_removed": ["handbook#1:everyone"]}, {"namespace": shadow}):
        head = head.model_copy(update=unheld_head)
        with pytest.raises(ProviderUnavailableError):
            await memory_update_by_id.handler(input)
        head = head.model_copy(update={"reach_removed": [], "namespace": "n"})
    assert len(holds) == 1

    # An update whose op committed a revision before it failed is not held either.
    async def _committed_then_down(*_a: Any, **_k: Any) -> Any:
        pg_publish._watch.get().committed = True  # type: ignore[union-attr]
        raise ProviderUnavailableError("down")

    monkeypatch.setattr(update, "_update_live_row", _committed_then_down)
    with pytest.raises(ProviderUnavailableError):
        await memory_update_by_id.handler(input)
    assert len(holds) == 1


async def test_an_embedder_outage_answers_503_provider_unavailable_with_nothing_held(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    with pytest.raises(ProviderUnavailableError) as raised:
        await memory_set.handler(_input())
    assert (raised.value.status_code, raised.value.code) == (503, "PROVIDER_UNAVAILABLE")
    assert counted == ["error"]


@pytest.mark.parametrize(
    ("refuse_values", "forgets"),
    [(True, False), (True, True), (False, True)],
    ids=["a delete with nothing held", "a delete of held writes", "a tombstone refusing nothing"],
)
async def test_a_commit_of_a_shadow_row_takes_the_user_s_lock_and_tries_its_target_s_when_it_forgets_held_writes(
    monkeypatch: pytest.MonkeyPatch, refuse_values: bool, forgets: bool
) -> None:
    """A commit that refuses its values or forgets held writes takes the user's lock
    exclusively, as a forget does, so no write of the user is held while it runs, and
    supersedes the held writes after its write, refusing their text only when it refuses its
    own rows' values (`speaker.added`'s refuses neither). The writes it forgets are named
    under the target (`_held_forget`), which a user erasure page whose cut holds the target
    and not the shadow erases: the commit tries the target's lock too, so the page refuses
    it or waits for it rather than both locking held writes in their own orders. A commit
    that forgets none, a delete when no write is held to its key included, tries its rows'
    own locks alone, which such a page does not hold."""
    shadow = naming.shadow_of("n")
    row = {"org": "o", "namespace": shadow, "agent": "a", "user_id": "u", "session_id": "-"}
    row |= {"memory_key": "k", "memory_id": "00000000-0000-0000-0000-000000000002", "version": 2}
    sent: list[str] = []
    tried: list[list[str]] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append(sql)

        async def executemany(self, sql: str, rows: Any) -> None:
            sent.append(sql)  # the refusal rows of a value-refusing commit

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append(sql)
            if sql == content_keys._READ_KEYS:
                return _content_keys(args)
            if sql == pg_memory._JUDGE:
                return [{"generations": [5], "row": None}]
            if sql == pg_memory._WRITE:
                return [{"written": True, "idempotency_held": False, "org": None}]
            return []

        async def fetchval(self, sql: str, *args: Any) -> bool:
            sent.append(sql)
            if sql == refusals._TRY_SHARED:
                tried.append(args[0])
            return "pg_try_advisory" in sql

    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        yield _Conn()

    monkeypatch.setattr(pg, "transaction", _transaction)
    refused_held: list[Any] = []

    def held_text_rows(rows: Any) -> list[Any]:
        refused_held.append(rows)
        return []

    monkeypatch.setattr(refusals, "held_text_rows", held_text_rows)
    forget = pg_held.HeldForget(head=("o", "n", "a", "u", "-", "k")) if forgets else None
    await pg_memory.commit_versions(
        [row],
        [{}],
        writer="human:test",
        rules={},
        protection=frozenset(),
        refuse_values=refuse_values,
        forget_held=forget,
    )
    [names] = tried
    assert refusals._scope("namespace", "o", shadow) in names
    assert (refusals._scope("namespace", "o", "n") in names) is forgets
    assert "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))" in sent
    assert (pg_held.SUPERSEDE_HELD in sent) is forgets
    assert bool(refused_held) is (forgets and refuse_values)
    if forgets:
        assert sent.index(pg_memory._WRITE) < sent.index(pg_held.SUPERSEDE_HELD)


async def test_a_key_postgres_cannot_store_reads_and_forgets_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NUL in the org or key names no held write: forget, status and the newest held
    write answer without a statement."""

    def _no_statement(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no statement for a key Postgres cannot store")

    monkeypatch.setattr(pg, "transaction", _no_statement)
    monkeypatch.setattr(pg, "fetchrow", _no_statement)
    monkeypatch.setattr(pg, "fetch", _no_statement)
    monkeypatch.setattr(pg, "fetchval", _no_statement)
    assert await pg_held.forget(HeldKey("o", "n", "k\x00", "-", None)) == 0
    assert await pg_held.status("o\x00", "11111111-1111-1111-1111-111111111111") is None
    assert await pg_held.newest_held(HeldKey("o", "n", "k\x00", "-", "-")) is None


@pytest.mark.parametrize("op", ["forget", "clear"])
async def test_a_forget_and_a_clear_wait_for_their_locks_no_longer_than_a_commit(
    op: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's lock and the held writes they decide wait no longer than
    `pg_commit_lock_timeout_ms`, which `refusals.lock_postgres` sets before it takes the
    user's lock: a wait past it answers a retryable 503."""
    sent: list[str] = []

    class Conn:
        async def fetchval(self, sql: str, *_args: Any) -> bool:
            return True  # the writer locks tried and taken: no erasure holds the scope

        async def execute(self, sql: str, *_args: Any) -> None:
            sent.append(sql)

        async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
            sent.append(sql)
            return [{"user_id": "u"}] if sql == pg_held._CLEARED_USERS else []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def any_held(*_args: Any) -> bool:
        return True

    async def record(_conn: Any, _rows: Any) -> None:
        return None

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "fetchval", any_held)
    monkeypatch.setattr(refusals, "record_postgres", record)
    monkeypatch.setattr(settings, "pg_commit_lock_timeout_ms", 1500)
    # The clear's bound is read in a transaction of its own, which bounds its wait the same
    # way: only the clear's own transaction is checked here.
    monkeypatch.setattr(pg_held, "_holds_ended", _pg_now)
    if op == "forget":
        await pg_held.forget(HeldKey("o", "n", "k", "u", None))
    else:
        await pg_held.clear("o", "n", None, None, rule=frozenset())
    bound = sent.index("SET LOCAL lock_timeout = 1500")
    user_lock = sent.index("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))")
    decided = sent.index(pg_held.FORGET_HELD if op == "forget" else pg_held._CLEAR_HELD)
    assert bound < user_lock < decided


async def test_the_newest_held_write_is_the_last_the_admission_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two writes held at one instant: the newest is the one with the greater `held_id` (the
    table's uuid, not the text the statement selects), the one the admission commits last.
    A session is a condition of the statement, never a parameter that may be NULL."""
    seen: list[tuple[str, tuple[Any, ...]]] = []

    async def _fetchrow(sql: str, *args: Any) -> None:
        seen.append((sql, args))

    monkeypatch.setattr(pg, "fetchrow", _fetchrow)
    any_session = HeldKey("o", "n", "k", "u", None)
    one_session = HeldKey("o", "n", "k", "u", "s")
    assert await pg_held.newest_held(any_session) is None
    assert await pg_held.newest_held(one_session) is None
    [(every, args), (own, own_args)] = seen
    for sql in (every, own):
        assert sql.endswith("ORDER BY h.held_at DESC, h.held_id DESC LIMIT 1")
        assert "IS NULL" not in sql
    assert "session_id" not in every and args == ("o", "n", "k", "u")
    assert "AND h.session_id = $5 " in own and own_args == tuple(one_session)


async def test_a_pin_is_never_held(monkeypatch: pytest.MonkeyPatch, holds: list[Any]) -> None:
    """Neither `memory.pin` nor a `memory.set` that pins, which is the same write."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    with pytest.raises(ProviderUnavailableError):
        await handlers.handle_memory_pin(_input())
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input(pinned=True))
    assert holds == []


async def test_a_set_under_a_narrowed_audience_is_never_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """Its replay would bind no audience: it answers its own error. An audience of the
    caller alone does not narrow, and that write is held."""
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    group = reach.Reach(org="o", audience=reach.Audience("group", name="g", sent="group:g"))
    with reach.bound(group), pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []
    with reach.bound(reach.Reach(org="o")):
        await write_mod.handle_memory_set_op(_input())
    assert len(holds) == 1


async def test_a_private_note_is_never_held_and_says_its_tags_in_its_save(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """A held write's tags are said before it runs, so its replay stores no reserved tag
    the caller sent. A private note's save says them from the call's address
    (`private_notes.as_note`), which its replay has not: it answers its own error."""
    seen: list[MemorySetInput] = []
    fail = _failing(ProviderUnavailableError())

    async def _run(input: MemorySetInput, **kw: Any) -> MemorySetOutput:
        seen.append(input)
        return await fail(input, **kw)

    monkeypatch.setattr(write_mod, "_handle_memory_set", _run)
    reserved = private_notes.tag("team")
    out = await write_mod.handle_memory_set_op(_input(tags=["t", reserved]))
    assert out.admission == "held" and seen[0].tags == ["t"]
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input(private=True, tags=["t", reserved]))
    assert seen[1].tags == ["t", reserved] and len(holds) == 1


_ROW = {
    "held_id": "h",
    "namespace": "n",
    "user_id": "u",
    "session_id": "-",
    "memory_key": "k",
    "operation": "memory.set",
    "content_sha256": "s",
    "reason": "deadline",
    "held_at": datetime(2026, 1, 1, tzinfo=UTC),
    "verdict": "held",
    "verdict_at": None,
    "revision": None,
    "detail": "",
}


@pytest.mark.parametrize(
    ("in_namespace", "in_read_scope", "found"),
    [(True, True, True), (False, True, False), (True, False, False), (False, False, False)],
)
async def test_held_status_answers_a_write_outside_the_callers_reach_as_none(
    monkeypatch: pytest.MonkeyPatch,
    in_namespace: bool,
    in_read_scope: bool,
    found: bool,
) -> None:
    async def _row(_org: str, _held_id: str) -> dict[str, Any]:
        return _ROW

    asked: list[tuple[Any, ...]] = []

    async def _reach(*args: Any, **kwargs: Any) -> bool:
        asked.append((*args, kwargs))
        return in_namespace

    def _read_scope(*args: Any) -> bool:
        asked.append(args)
        return in_read_scope

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "status", _row)
    monkeypatch.setattr(held_writes, "row_in_scope", _reach)
    monkeypatch.setattr(held_writes, "request_scope", lambda: "the scope")
    monkeypatch.setattr(held_writes, "row_in_read_scope", _read_scope)
    out = await held_writes.handle_memory_held_status(MemoryHeldStatusInput(org="o", held_id="h"))
    assert out.found is found
    # The reader's scope over its user and session, then viewer of the row's namespace,
    # whose check files the call's ledger row there.
    expected = [("the scope", "u", "-"), ("o", "n", Role.VIEWER, {"files_row": True})]
    assert asked == expected[: 1 if not in_read_scope else 2]
    if found:
        assert (out.status, out.memory_key, out.version) == ("held", "k", 0)
    else:
        assert out.model_dump() == MemoryHeldStatusOutput(found=False).model_dump()


async def test_held_status_names_the_revision_a_write_was_admitted_as(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And reads nothing without the Postgres authority."""
    admitted = {**_ROW, "verdict": "admitted", "revision": {"memory_id": "m1", "version": 7}}

    async def _row(_org: str, _held_id: str) -> dict[str, Any]:
        return admitted

    async def _reach(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(pg_held, "status", _row)
    monkeypatch.setattr(held_writes, "row_in_scope", _reach)
    monkeypatch.setattr(held_writes, "request_scope", lambda: None)
    monkeypatch.setattr(held_writes, "row_in_read_scope", lambda *_a: True)
    input = MemoryHeldStatusInput(org="o", held_id="h")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await held_writes.handle_memory_held_status(input)
    assert (out.status, out.memory_id, out.version) == ("admitted", "m1", 7)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert (await held_writes.handle_memory_held_status(input)).found is False


async def test_a_held_revision_names_the_head_it_read(
    holds: list[tuple[pg_held.HeldWrite, dict[str, Any]]],
) -> None:
    """Held under the head's key, id and version, with the head's writer as its actor (no
    token here) and the head's class, as the revision's commit would stamp them. The id is
    the head's as stored, however the caller spelled it."""
    mid = str(uuid.UUID(int=42))
    head = _head(
        memory_id=mid,
        user_id="u",
        session_id="s1",
        actor="service:w",
        source_class="derived",
        version=42,
    )
    out = await _hold_update_by_id(
        MemoryUpdateByIdInput(org="o", memory_id=mid.upper(), value="new"),
        head,
        ProviderUnavailableError(),
    )
    [(write, _answer)] = holds
    assert (write.key, write.over_head, write.operation) == (
        ("o", "n", "a", "u", "s1", "k"),
        (mid, 42),
        "memory.update_by_id",
    )
    assert (write.actor, write.source_class) == ("service:w", "derived")
    assert write.content_sha256 == out.content_sha256 == sha256_value("new")
    assert (out.admission, out.updated) == ("held", False)

    # Under a token the actor is the reviser's, and the class stays the head's.
    reviser = AuthInfo(
        subject="reviser",
        org="o",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
        token_id="tok-r",
    )
    set_current_auth(reviser)
    try:
        await _hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id=mid, value="newer"),
            head,
            ProviderUnavailableError(),
        )
    finally:
        set_current_auth(None)
    revised = holds[1][0]
    assert revised.actor == "process:reviser"
    assert revised.source_class == "derived"
    # The reviser's claims, which the admission checks again.
    assert (revised.principal["subject"], revised.principal["token_id"]) == ("reviser", "tok-r")
    # A token of the signing root names no signing key, so none is sealed.
    assert revised.principal["signing_authority"] is None


@pytest.mark.parametrize(
    ("bound", "default"),
    [("pg_held_writes_per_namespace", 1000), ("pg_held_writes_per_org", 10000)],
)
def test_holding_is_on_by_default_and_a_bound_of_0_or_an_older_replica_turns_it_off(
    monkeypatch: pytest.MonkeyPatch, bound: str, default: int
) -> None:
    assert Settings.model_fields[bound].default == default
    for name in ("pg_held_writes_per_namespace", "pg_held_writes_per_org"):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    assert held_writes.holding()
    # A live replica one migration below, or a fleet not read: nothing is held.
    admission = held_writes.ADMISSION_MIGRATION
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: m < admission)
    assert not held_writes.holding()
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: False)
    assert not held_writes.holding()
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    monkeypatch.setattr(settings, bound, coerce(Settings, bound, 0))
    assert not held_writes.holding()


async def test_a_verdict_still_stale_at_the_deadline_raises_the_holdable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `memory.set` that waits for its verdict, whose verdict commits in its namespace keep
    making stale, takes it again before its deadline, and once the deadline has come answers
    AdmissionDeadlineError, a contention a write is held on (`held_writes.HOLDABLE`). An
    ordinary new memory answers before its verdict, and reaches no deadline."""
    rounds: list[int] = []
    # The deadline is drawn at 0; the first stale verdict comes before it, the second after.
    clock = iter([0.0, 1.0, 5.0])

    async def _nothing(*_a: object, **_k: object) -> None:
        return None

    async def _generations(_w: object, _deadline: float) -> dict[tuple[str, str], int]:
        return {("o", "n"): 1}

    async def _verdict(*_a: object) -> tuple[None, Any, list[Any], None]:
        return None, types.SimpleNamespace(verdict="clear"), [], None

    async def _stale(*_a: object) -> Any:
        rounds.append(1)
        raise set_commit.VerdictStale()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "pg_admission_deadline_ms", 3000)
    monkeypatch.setattr(write_mod, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    for name in ("_set_prepare_value", "_set_check_if_match", "_set_read_notes", "_set_embed"):
        monkeypatch.setattr(write_mod, name, _nothing)
    monkeypatch.setattr(write_mod, "_set_build_memory_row", lambda _w: None)
    monkeypatch.setattr(write_mod.codes_state, "refuse_width", _nothing)
    monkeypatch.setattr(write_mod, "get_embedder", lambda: types.SimpleNamespace(dim=2))
    monkeypatch.setattr(write_mod, "_verdict_generations", _generations)
    monkeypatch.setattr(write_mod, "_set_conflict_verdict", _verdict)
    monkeypatch.setattr(write_mod, "_set_dual_write", _stale)
    w = set_commit._SetWrite(
        input=MemorySetInput(
            org="o", namespace="n", agent="a", memory_key="k", value="v", wait_for_verdict=True
        ),
        version=8,
        retyped_from="",
        existing=None,
        expires_at=None,
    )
    with pytest.raises(AdmissionDeadlineError) as raised:
        await write_mod._set_decided(w, None, None, None, review="")
    assert len(rounds) == 2
    # Held writes off, the caller retries it as a contended write.
    assert (raised.value.status_code, raised.value.code) == (503, "ADMISSION_CONTENDED")


@pytest.mark.parametrize(
    ("key", "fields", "authority", "reads"),
    [
        ("k", None, True, 1),
        ("k", ["value"], True, 0),
        ("k", ["value", "held_version"], True, 1),
        ("chunk:k:0", None, True, 0),
        # Without the Postgres authority there is no held table.
        ("k", None, False, 0),
    ],
)
async def test_memory_get_reads_the_held_table_only_for_an_answer_that_shows_it(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    fields: list[str] | None,
    authority: bool,
    reads: int,
) -> None:
    asked: list[HeldKey] = []

    async def _newest(held: HeldKey) -> dict[str, Any]:
        asked.append(held)
        return {
            "held_id": "h",
            "held_at": datetime(2026, 1, 1, tzinfo=UTC),
            "content_sha256": "s",
            "operation": "memory.set",
        }

    async def _get(_input: Any, **_: Any) -> MemoryGetOutput:
        note_budget_shape("audited")
        return MemoryGetOutput(found=False)

    monkeypatch.setattr(pg, "enabled", lambda: authority)
    monkeypatch.setattr(pg_held, "newest_held", _newest)
    monkeypatch.setattr(handlers, "_handle_memory_get", _get)
    body: dict[str, Any] = {"org": "o", "namespace": "n", "agent": "a", "memory_key": key}
    if fields is not None:
        body["fields"] = fields
    budget_shape_var.set("")
    out = await handlers.handle_memory_get_op(MemoryGetInput(**body))
    assert asked == [HeldKey("o", "n", key, "-", None)] * reads
    # The read runs in the request's context: the budget shape it notes is the request's.
    assert budget_shape_var.get() == "audited"
    held = out.model_dump().get("held_version")
    assert (held or {}).get("held_id") == ("h" if reads else None)
    # An in-process reader (a profile, a procedure) never reads the held table.
    await handlers.handle_memory_get(MemoryGetInput(**body))
    assert len(asked) == reads


@pytest.mark.parametrize(
    ("scope", "agent", "session_id", "sessions"),
    [
        ("namespace", "a", "s1", None),
        ("own_user", "a", "s1", None),
        ("own_session", "a", "s1", "s1"),
        ("namespace", "*", "s1", "s1"),
        ("namespace", "*", "-", None),
        ("namespace", "*", "*", None),
        ("own_session", "*", "s2", "s1"),
    ],
)
async def test_held_version_reads_the_sessions_a_delete_of_the_key_forgets(
    monkeypatch: pytest.MonkeyPatch, scope: str, agent: str, session_id: str, sessions: str | None
) -> None:
    """Every session, as the get reads the user's head in any, or only its own for a token
    that reads its own session, else the one a read as agent `*` names: the sessions
    `memory.delete` forgets the key's writes in."""
    asked: list[str | None] = []

    async def _newest(key: HeldKey) -> None:
        asked.append(key.session_id)

    async def _get(_input: Any, **_: Any) -> MemoryGetOutput:
        return MemoryGetOutput(found=False)

    filters = ReadFilters(scope=scope, user_id="-", session_id="s1")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "newest_held", _newest)
    monkeypatch.setattr(handlers, "_handle_memory_get", _get)
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = {"org": "o", "namespace": "n", "agent": agent, "session_id": session_id}
    await handlers.handle_memory_get_op(MemoryGetInput(**body, memory_key="k"))
    assert asked == [sessions]
    deleted = handlers._held_key(MemoryDeleteInput(**body, memory_key="k"))
    assert deleted == HeldKey("o", "n", "k", "-", sessions)


@pytest.mark.parametrize("instant", [{"version": 3}, {"as_of": "2026-01-01T00:00:00Z"}])
async def test_a_get_for_another_time_reads_no_held_write(
    monkeypatch: pytest.MonkeyPatch, instant: dict[str, Any]
) -> None:
    """A held write is of now: a read for another time shows none and reads nothing more."""

    async def _newest(_key: HeldKey) -> dict[str, Any]:
        raise AssertionError("no held lookup")

    async def _at(_input: Any, _instants: Any) -> MemoryGetOutput:
        return MemoryGetOutput(found=False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "newest_held", _newest)
    monkeypatch.setattr(handlers, "_memory_get_at", _at)
    body = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", **instant}
    out = await handlers.handle_memory_get_op(MemoryGetInput(**body))
    assert out.model_dump().get("held_version") is None


async def test_a_failed_held_lookup_fails_the_get_and_the_lookup_follows_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lookup reads the same Postgres as the head: its failure fails the get. It runs
    after the read, so a get holds one pooled connection at a time, and a read that fails
    runs no lookup."""
    body = MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    reading = False

    async def _down(_key: HeldKey) -> None:
        assert not reading
        raise PostgresUnavailableError("down")

    async def _found(_input: Any, **_: Any) -> MemoryGetOutput:
        nonlocal reading
        reading = True
        await asyncio.sleep(0)
        reading = False
        return MemoryGetOutput(found=False)

    monkeypatch.setattr(pg_held, "newest_held", _down)
    monkeypatch.setattr(handlers, "_handle_memory_get", _found)
    with pytest.raises(PostgresUnavailableError):
        await handlers.handle_memory_get_op(body)

    lookups: list[HeldKey] = []

    async def _lookup(key: HeldKey) -> None:
        lookups.append(key)

    async def _failing(_input: Any, **_: Any) -> MemoryGetOutput:
        raise PostgresUnavailableError("down")

    monkeypatch.setattr(pg_held, "newest_held", _lookup)
    monkeypatch.setattr(handlers, "_handle_memory_get", _failing)
    with pytest.raises(PostgresUnavailableError):
        await handlers.handle_memory_get_op(body)
    assert lookups == []


async def test_a_delete_of_a_key_nothing_is_held_to_takes_no_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _none(*_a: Any) -> bool:
        return False

    def _no_transaction() -> Any:
        raise AssertionError("no transaction when nothing is held to the key")

    monkeypatch.setattr(pg, "fetchval", _none)
    monkeypatch.setattr(pg, "transaction", _no_transaction)
    assert await pg_held.forget(HeldKey("o", "n", "k", "-", None)) == 0


@pytest.mark.parametrize(
    ("memory_key", "value", "subject", "actor"),
    [
        ("k\x00", "v", "s", ""),
        ("k", "a NUL \x00 in the value", "s", ""),
        ("k", "\ud800", "s", ""),
        ("k", "v", "a NUL \x00 in a claim", ""),
        ("k", "v", "s", "a NUL \x00 in the actor"),
    ],
)
async def test_text_postgres_cannot_store_is_never_held(
    monkeypatch: pytest.MonkeyPatch,
    memory_key: str,
    value: str,
    subject: str,
    actor: str,
) -> None:
    """Refused before any statement: the write answers its own error, as its commit
    would refuse the text."""

    def _no_transaction() -> Any:
        raise AssertionError("no statement runs")

    monkeypatch.setattr(pg, "transaction", _no_transaction)
    write = pg_held.HeldWrite(
        key=("o", "n", "a", "-", "-", memory_key),
        operation="memory.set",
        request={"value": value},
        principal={"subject": subject},
        actor=actor,
        source_class="asserted",
        content_sha256="s",
        reason="deadline",
    )
    assert await pg_held.hold(write, {}) is None


@pytest.mark.parametrize(("extra", "held"), [(0, True), (1, False)])
async def test_a_key_too_long_for_the_heads_index_is_never_held(
    monkeypatch: pytest.MonkeyPatch, extra: int, held: bool
) -> None:
    """A key over `pg.KEY_MAX_BYTES` in all its columns, the agent's too, is never held: the
    heads' key index, which takes them all, could not store its commit, and every admission
    would fail. The held writes' key index takes fewer of them."""

    class _Reached(Exception):
        pass

    def _transaction() -> Any:
        raise _Reached

    monkeypatch.setattr(pg, "transaction", _transaction)
    write = pg_held.HeldWrite(
        # With "o", "n", "an agent" and the two "-", the key holds KEY_MAX_BYTES + extra.
        key=("o", "n", "an agent", "-", "-", "k" * (pg.KEY_MAX_BYTES - 12 + extra)),
        operation="memory.set",
        request={"value": "v"},
        principal={"subject": "s"},
        actor="",
        source_class="asserted",
        content_sha256="s",
        reason="deadline",
    )
    if held:
        with pytest.raises(_Reached):
            await pg_held.hold(write, {})
    else:
        assert await pg_held.hold(write, {}) is None


@pytest.mark.parametrize("namespace", ["*", ""])
async def test_a_write_to_the_orgs_policy_scope_is_never_held(
    monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """`*` and `''` name no memory namespace: the write answers its own error, as its
    commit would refuse the name."""

    def _no_transaction() -> Any:
        raise AssertionError("no statement runs")

    monkeypatch.setattr(pg, "transaction", _no_transaction)
    write = pg_held.HeldWrite(
        key=("o", namespace, "a", "-", "-", "k"),
        operation="memory.set",
        request={"value": "v"},
        principal={},
        actor="",
        source_class="asserted",
        content_sha256="s",
        reason="embedder_unreachable",
    )
    assert await pg_held.hold(write, {}) is None


def _hold_world(
    monkeypatch: pytest.MonkeyPatch,
    counts: dict[str, int],
    refused: Exception | None = None,
    *,
    no_turn: Exception | None = None,
    head: dict[str, Any] | None = None,
    raised: tuple[str, int] | None = None,
) -> list[str]:
    """A transaction that records what a hold does, in order, under `counts` held writes
    and the key's `head`; `no_turn` is what the wait for the org's turn raises, and
    `raised` the bound a live override sets, and to what, while the hold counts."""
    steps: list[str] = []

    class Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            if sql == f"SELECT pg_advisory_xact_lock({pg_held._HOLD_LOCK})":
                assert args == ("o",)  # the org's turn
                if no_turn is not None:
                    raise no_turn
                steps.append("turn")
            elif "INSERT INTO loom.memory_held_writes" in sql:
                # The head's live expiry, the request's run, its transport and its label.
                assert args[-4:] == (
                    (head or {}).get("kept_expiry"),
                    "r1",
                    "http",
                    {"entries": [], "reach_removed": [], "derived_from_run": "r1"},
                )
                steps.append("stored")
            elif "FOR SHARE" in sql:
                steps.append("generation")

        async def fetchval(self, sql: str, *args: Any) -> Any:
            assert "UPDATE loom.idempotency" in sql
            assert args[3][0] == "sealed"  # the answer as `sealed_answer` returned it
            steps.append(f"answer recording {args[4]}")  # the namespace it records
            steps.append(f"touched labelled {args[5]}")
            return 1

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            if "count(*)" in sql:
                steps.append("bounds")
                if raised is not None:
                    monkeypatch.setattr(settings, *raised)
                # Each count stops at its LIMIT, as Postgres's does.
                return {"ns": min(counts["ns"], args[2]), "org": min(counts["org"], args[3])}
            if "memory_current" in sql:
                return head
            return None

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def bound(_conn: Any) -> None:
        return None

    async def lock(_conn: Any, rows: Any, **kw: Any) -> None:
        # The write's own scope: its namespace and its user, shared as a commit takes it, so
        # a hold in flight stops none of the user's commits in the org.
        assert rows == [{"org": "o", "namespace": "n", "user_id": "u"}]
        assert kw == {}
        steps.append("scope locks")

    async def sealed_answer(_conn: Any, org: str, key: str, body: Any) -> Any:
        assert (org, key) == ("o", "key")  # the request's claim
        return ("sealed", body)

    async def check(_conn: Any, rows: Any, **_kw: Any) -> None:
        # The write's own key and text.
        assert [(r["user_id"], r["memory_key"], r["value"]) for r in rows] == [("u", "k", '"v"')]
        steps.append("refusals")
        if refused is not None:
            raise refused

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "bound_lock_waits", bound)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "check_postgres", check)
    monkeypatch.setattr(idempotency, "bound_key", lambda: None)
    monkeypatch.setattr(idempotency, "sealed_answer", sealed_answer)
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 2)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 3)
    return steps


_HELD = pg_held.HeldWrite(
    key=("o", "n", "a", "u", "-", "k"),
    operation="memory.set",
    request={"value": "v"},
    principal={},
    actor="",
    source_class="asserted",
    content_sha256="s",
    reason="embedder_unreachable",
    run_id="r1",
    transport="http",
    label={"entries": [], "reach_removed": [], "derived_from_run": "r1"},
)


@pytest.mark.parametrize(
    ("operation", "recorded"), [("memory.set", None), ("memory.update_by_id", "n")]
)
async def test_a_held_answer_records_the_namespace_of_an_update_by_id_s_row(
    monkeypatch: pytest.MonkeyPatch, operation: str, recorded: str | None
) -> None:
    """The answer a hold stores under its request's claim records the namespace that holds
    the row of a memory.update_by_id, an op addressed by a row's id, as the transport's
    store does, so a retry is served on that namespace's role; a memory.set's records
    none."""
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0})
    monkeypatch.setattr(idempotency, "bound_key", lambda: ("o", "key", 3))
    write = dataclasses.replace(_HELD, operation=operation)
    assert await pg_held.hold(write, {"admission": "held"}) is not None
    assert steps[-2:] == [f"answer recording {recorded}", "touched labelled None"]


@pytest.mark.parametrize("labelled", [False, True])
async def test_a_held_answer_records_whether_its_request_touched_a_labelled_row(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """A replay of the held answer runs no handler: the answer records whether the request
    touched a labelled row (`request_work.touched_labelled`), as the transport's store does,
    so the replay's ledger row keeps no argument of a request that touched one."""
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0})
    monkeypatch.setattr(idempotency, "bound_key", lambda: ("o", "key", 3))
    with request_work.bind(request_work.RequestWork()):
        if labelled:
            request_work.note_labelled_row()
        assert await pg_held.hold(_HELD, {"admission": "held"}) is not None
    assert steps[-1] == f"touched labelled {True if labelled else None}"


async def test_a_hold_whose_claim_is_gone_stores_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim whose row is gone has no answer key to seal the answer under: the hold is
    refused as for a claim a retry took over."""
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0})
    monkeypatch.setattr(idempotency, "bound_key", lambda: ("o", "key", 3))

    async def gone(*_args: Any) -> None:
        return None

    monkeypatch.setattr(idempotency, "sealed_answer", gone)
    with pytest.raises(pg_memory.IdempotencyFenced):
        await pg_held.hold(_HELD, {"admission": "held"})
    assert not [s for s in steps if s.startswith("answer")]


async def test_a_hold_takes_its_turn_the_scope_locks_and_the_refusal_check_before_storing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's turn, then the scope's admission locks (an erasure's), then the refusal
    check and the bounds, then the namespace's generation, then the row."""
    steps = _hold_world(monkeypatch, {"ns": 1, "org": 2})
    assert await pg_held.hold(_HELD, {}) is not None
    assert steps == ["turn", "scope locks", "refusals", "bounds", "generation", "stored"]


async def test_text_an_erasure_refused_refuses_the_hold_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, refused=ValidationError("refused"))
    with pytest.raises(ValidationError):
        await pg_held.hold(_HELD, {})
    assert "stored" not in steps


@pytest.mark.parametrize("counts", [{"ns": 2, "org": 2}, {"ns": 0, "org": 3}])
async def test_a_hold_at_either_bound_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int]
) -> None:
    steps = _hold_world(monkeypatch, counts)
    assert await pg_held.hold(_HELD, {}) is None
    assert "stored" not in steps


@pytest.mark.parametrize(
    ("counts", "bound"),
    [
        ({"ns": 20, "org": 0}, "pg_held_writes_per_namespace"),
        ({"ns": 0, "org": 30}, "pg_held_writes_per_org"),
    ],
)
async def test_a_bound_raised_while_a_hold_counts_judges_it_by_the_bound_it_counted_to(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], bound: str
) -> None:
    """A namespace or an org already past its bound (2 and 3): the hold counts to the bound,
    and the bound raised to 10 meanwhile does not let it store another write."""
    steps = _hold_world(monkeypatch, counts, raised=(bound, 10))
    assert await pg_held.hold(_HELD, {}) is None
    assert "stored" not in steps


@pytest.mark.parametrize("error", [asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError])
async def test_a_hold_whose_turn_does_not_come_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, no_turn=error("lock timeout"))
    assert await pg_held.hold(_HELD, {}) is None
    assert steps == []


@pytest.mark.parametrize(
    "head",
    [
        None,
        {"seq": 1, "memory_id": "m", "version": 4, "kept_expiry": None},
        # Another memory at the key, at the version read: only its id tells them apart.
        {"seq": 1, "memory_id": "m2", "version": 3, "kept_expiry": None},
    ],
)
async def test_a_held_revision_over_a_head_that_moved_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, head: dict[str, Any] | None
) -> None:
    """Held over version 3 of memory "m": a key with no head, or a head at another version
    or of another memory, stores nothing, so the revision never overwrites a commit it did
    not read."""
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, head=head)
    assert await pg_held.hold(dataclasses.replace(_HELD, over_head=("m", 3)), {}) is None
    assert "stored" not in steps
    kept = {"expires_at": "2030-01-01T00:00:00", "on_expire": "", "expire_reason": ""}
    head = {"seq": 1, "memory_id": "m", "version": 3, "kept_expiry": kept}
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, head=head)
    assert await pg_held.hold(dataclasses.replace(_HELD, over_head=("m", 3)), {}) is not None
    assert steps[-1] == "stored"


async def test_a_held_set_does_not_flag_the_scan_ceiling(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """A held write adds no vector row, so it starts no count of the namespace's rows."""
    flagged: list[tuple[str, str]] = []
    monkeypatch.setattr(scan_ceiling, "flag_write", lambda org, ns: flagged.append((org, ns)))
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError("down")))
    out = await write_mod.handle_memory_set_op(_input())
    assert out.admission == "held"
    assert flagged == []


async def test_a_held_id_that_is_not_a_uuid_names_no_held_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_read(*_: Any) -> None:
        raise AssertionError("an id that is not a uuid reaches Postgres")

    monkeypatch.setattr(pg, "fetchrow", _no_read)
    assert await pg_held.status("o", "not-a-uuid") is None


async def test_a_set_that_committed_before_it_failed_is_not_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], counted: list[str]
) -> None:
    """A holdable failure after the op committed a revision (a step after the commit)
    answers its own error: holding it would store a committed write a second time."""

    async def _commit_versions(*_: Any, **__: Any) -> Any:
        return types.SimpleNamespace(admitted_held=False)

    monkeypatch.setattr(pg_memory, "commit_versions", _commit_versions)
    monkeypatch.setattr(pg_publish, "_writer", lambda: "service:w")

    async def _commits_then_fails(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        await pg_publish.commit([])
        error = ProviderUnavailableError("down after the commit")
        held_writes.note_pass([], None, _JUDGED_AT)
        raise error

    monkeypatch.setattr(write_mod, "_handle_memory_set", _commits_then_fails)
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []

    # A commit made in a task the op started is the op's too.
    async def _commits_in_a_task_then_fails(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        await asyncio.create_task(pg_publish.commit([]))
        error = ProviderUnavailableError("down after the commit")
        held_writes.note_pass([], None, _JUDGED_AT)
        raise error

    monkeypatch.setattr(write_mod, "_handle_memory_set", _commits_in_a_task_then_fails)
    with pytest.raises(ProviderUnavailableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []
    assert counted == ["error", "error"]
    # The watch ends with the op: a later op's holdable failure is held.
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(ProviderUnavailableError()))
    assert (await write_mod.handle_memory_set_op(_input())).admission == "held"
    # A hold outside any op's watch could not see a commit, so it holds nothing.
    error = ProviderUnavailableError()
    with held_writes.noting() as passes:
        held_writes.note_pass([], None, _JUDGED_AT)
    with pytest.raises(ProviderUnavailableError) as raised:
        await held_writes.hold_set(_input(), error, passes)
    assert raised.value is error
    with pytest.raises(ProviderUnavailableError):
        await held_writes.hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), _head(), error, _JUDGED_AT
        )
    assert len(holds) == 1


@pytest.mark.parametrize(("member", "actor"), [(True, "member-a"), (False, None)])
async def test_a_code_members_delete_names_its_actor_to_the_held_writes_it_supersedes(
    monkeypatch: pytest.MonkeyPatch, member: bool, actor: str | None
) -> None:
    asked: list[Any] = []

    async def _forget(_key: HeldKey, *, actor: str | None) -> int:
        asked.append(actor)
        return 0

    async def _no_head(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "forget", _forget)
    monkeypatch.setattr(handlers.labels, "key_pair", _served(_no_head))
    monkeypatch.setattr("server.memory.store.get_by_key", _no_head)  # the user it is live under
    monkeypatch.setattr(handlers, "writer_actor", lambda: "member-a")
    token = member_writes._member_write.set(member)
    try:
        body = MemoryDeleteInput(org="o", namespace="code-n", agent="a", memory_key="k")
        await handlers.handle_memory_delete(body)
        assert handlers._member_actor() == actor
    finally:
        member_writes._member_write.reset(token)
    assert asked == [actor]


@pytest.mark.parametrize(("expected_version", "forgets"), [(None, True), (7, False)])
async def test_a_delete_that_finds_no_head_withdraws_the_held_writes_only_without_a_version(
    monkeypatch: pytest.MonkeyPatch, expected_version: int | None, forgets: bool
) -> None:
    """memory.apply deletes the row it resolved, at its version; once that row is gone, the
    key's held writes are not what it named. A delete that names no version withdraws them
    and says how many in `next`."""
    asked: list[Any] = []

    async def _forget(key: HeldKey, **_: Any) -> int:
        asked.append(key)
        return 2

    async def _no_head(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "forget", _forget)
    monkeypatch.setattr(handlers.labels, "key_pair", _served(_no_head))
    monkeypatch.setattr("server.memory.store.get_by_key", _no_head)  # the user it is live under
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    out = await handlers.handle_memory_delete(body, expected_version=expected_version)
    assert not out.found
    assert asked == ([HeldKey("o", "n", "k", "-", None)] if forgets else [])
    assert (
        "withdrew the writes held to this key without a user_id (2)" in (out.next or "")
    ) == forgets


@pytest.mark.parametrize(
    ("agent", "scope", "session_id", "sessions"),
    [
        ("*", "namespace", "s1", "s1"),
        ("*", "namespace", "-", None),
        ("*", "namespace", "*", None),
        ("a", "own_session", "s1", "s1"),
    ],
)
async def test_a_delete_that_finds_no_head_withdraws_in_the_sessions_its_lookups_read(
    monkeypatch: pytest.MonkeyPatch, agent: str, scope: str, session_id: str, sessions: str | None
) -> None:
    """A delete as agent `*` that names a session looks for the key's head in that session
    alone, as a token that reads only its own session does in its own: finding none, it
    withdraws only the writes held there, and its answer names that session."""
    asked: list[Any] = []

    async def _forget(key: HeldKey, **_: Any) -> int:
        asked.append(key)
        return 1

    async def _no_head(*_: Any, **__: Any) -> None:
        return None

    filters = ReadFilters(scope=scope, user_id="u1", session_id="s1")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "forget", _forget)
    monkeypatch.setattr(handlers.labels, "key_pair", _served(_no_head))
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = MemoryDeleteInput(
        org="o", namespace="n", agent=agent, user_id="u1", session_id=session_id, memory_key="k"
    )
    out = await handlers.handle_memory_delete(body)
    assert asked == [HeldKey("o", "n", "k", "u1", sessions)]
    where = f"for user_id 'u1' in session_id {sessions!r}" if sessions else "for user_id 'u1'"
    assert f"withdrew the writes held to this key {where} (1)" in (out.next or "")


async def test_a_delete_whose_lookup_fails_leaves_the_held_writes_to_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The withdrawal commits, so the read of which user the key is live under, which can
    fail, comes first: the retry finds the held writes and says how many it withdrew."""
    asked: list[Any] = []

    async def _forget(key: HeldKey, **_: Any) -> int:
        asked.append(key)
        return 1

    async def _no_head(*_: Any, **__: Any) -> None:
        return None

    async def _unreachable(*_: Any, **__: Any) -> str:
        raise PostgresUnavailableError("down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "forget", _forget)
    monkeypatch.setattr(handlers.labels, "key_pair", _served(_no_head))
    monkeypatch.setattr(handlers, "_held_by_another_user", _unreachable)
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    with pytest.raises(PostgresUnavailableError):
        await handlers.handle_memory_delete(body)
    assert asked == []


def test_a_no_head_deletes_answer_names_whose_held_writes_it_withdrew() -> None:
    mine = handlers._nothing_deleted("u1", withdrawn=3).next
    assert "withdrew the writes held to this key for user_id 'u1' (3)" in mine
    one_session = handlers._nothing_deleted("u1", session="s1", withdrawn=1).next
    assert "withdrew the writes held to this key for user_id 'u1' in session_id 's1' (1)" in (
        one_session
    )
    # A caller that named no user withdrew its own writes, not those of the user it names.
    elsewhere = handlers._nothing_deleted("-", "u2", withdrawn=1).next
    assert elsewhere.endswith(
        "it is live under user_id 'u2'. This delete withdrew the writes held to this key "
        "without a user_id (1), which will not land."
    )


async def test_a_versioned_delete_of_the_version_it_finds_supersedes_no_held_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.apply's delete of the head at the version it resolved tombstones that row
    alone: its commit carries no `HeldForget`, so the key's held writes stay held."""
    head = _head(version=7)
    forgets: list[HeldForget | None] = []

    async def by_key(*_: Any, **__: Any) -> MemoryRow:
        return head

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    monkeypatch.setattr(handlers.labels, "key_pair", _served(by_key))
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body, expected_version=7)
    assert forgets == [None]


async def test_a_delete_of_a_row_that_reads_for_nobody_supersedes_no_held_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.delete_unreadable tombstones the one row it names, on memory.delete's path
    (`delete_unread_row`): its commit carries no `HeldForget`, so the key's held writes stay
    held for the admission to judge."""
    forgets: list[HeldForget | None] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    monkeypatch.setattr(handlers.protection_gate, "refuse_early", nothing)
    monkeypatch.setattr(handlers, "_removal", lambda *_: contextlib.nullcontext())
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    with pytest.raises(_Stop):
        await handlers.delete_unread_row(_head(version=7))
    assert forgets == [None]


async def test_a_delete_of_its_own_agents_head_supersedes_only_the_writes_held_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head found under the deleter's own agent is the row it named, not the key: its
    commit supersedes the writes held to that head, not every agent's writes to the key."""
    forgets: list[HeldForget | None] = []

    async def by_key(*_: Any, **__: Any) -> MemoryRow:
        return _head()

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    monkeypatch.setattr(handlers.labels, "key_pair", _served(by_key))
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body)
    assert forgets == [HeldForget(head=("o", "n", "a", "-", "-", "k"), key=None, actor=None)]


@pytest.mark.parametrize(("agent", "key"), [("a", None), ("*", HeldKey("o", "n", "k", "-", None))])
async def test_a_delete_of_a_shadow_row_supersedes_the_writes_held_to_its_target_key(
    monkeypatch: pytest.MonkeyPatch, agent: str, key: HeldKey | None
) -> None:
    """The version a delete is served may be the key's row in the target's derived shadow,
    the key's one current version under either name, but no write is held to the shadow:
    its commit names the head's key under the target, where the writes are held to it,
    whether it deletes that head or the key as such."""
    forgets: list[HeldForget | None] = []

    async def by_key(*_: Any, **__: Any) -> MemoryRow:
        return _head(namespace=naming.shadow_of("n"))

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    filters = ReadFilters(scope="namespace", user_id="-", session_id="-")
    monkeypatch.setattr(handlers.labels, "key_pair", _served(by_key))
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = MemoryDeleteInput(org="o", namespace="n", agent=agent, memory_key="k")
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body)
    assert forgets == [HeldForget(head=("o", "n", "a", "-", "-", "k"), key=key, actor=None)]


@pytest.mark.parametrize("agent", ["a", "*"])
async def test_a_delete_served_a_kept_version_supersedes_only_the_writes_held_to_it(
    monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    """A delete served a person's kept version removes that version alone, even as agent
    `*`: its commit supersedes the writes held to that version's own identity, named under
    the target, but those held over the shared version (`HeldForget.kept`), and not the
    writes held to the key, which stay with the shared version for every other reader."""
    shared = _head()
    kept = _head(namespace=naming.shadow_of("n"), user_id="p1")
    pair = Pair(
        served=kept, hidden=(), live=(shared, kept), kept=kept, shared=shared, kept_side=(kept,)
    )
    forgets: list[HeldForget | None] = []

    async def key_pair(*_: Any, **__: Any) -> Pair[Any]:
        return pair

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    filters = ReadFilters(scope="namespace", user_id="-", session_id="-")
    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = MemoryDeleteInput(org="o", namespace="n", agent=agent, memory_key="k")
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body)
    assert forgets == [HeldForget(head=("o", "n", "a", "p1", "-", "k"), kept=True)]


_OWN_KEPT_FORGET = HeldForget(head=("o", "n", "a", "p1", "-", "k"), kept=True)


@pytest.mark.parametrize(
    ("users_row", "forgets"),
    [
        (
            _head(),
            [
                ("-", HeldForget(head=("o", "n", "a", "-", "-", "k"), key=None, actor=None)),
                ("p1", _OWN_KEPT_FORGET),
            ],
        ),
        (None, [("p1", _OWN_KEPT_FORGET)]),
    ],
)
async def test_a_delete_of_the_callers_own_kept_row_supersedes_the_writes_held_to_it(
    monkeypatch: pytest.MonkeyPatch,
    users_row: MemoryRow | None,
    forgets: list[tuple[str, HeldForget]],
) -> None:
    """memory.delete also removes the caller's own row of the key that a write kept for its
    person, filed under the person's user: a kept version, whose commit supersedes the
    writes held to that row's own identity, named under the target. Beside the named user's
    row, whose commit supersedes what a delete of that row does, that is all, and so it is
    when the user holds no row of the key: the delete withdraws the writes held to the
    user's key before, as a delete of a missing key does."""
    kept = _head(namespace=naming.shadow_of("n"), user_id="p1")
    sent: list[tuple[str, HeldForget | None]] = []

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        row = users_row if identity.agent != "*" else None
        return Pair(served=row, hidden=(), live=() if row is None else (row,))

    async def own_kept_row(*_: Any, **__: Any) -> MemoryRow:
        return kept

    async def removable(*_: Any, **__: Any) -> list[Any]:
        return []

    async def tombstone_key(
        existing: Any, *_: Any, held: HeldKey | None, deletes_key: bool, kept: bool, **__: Any
    ) -> tuple[int, int, int]:
        # The writes its commit supersedes, as `_tombstone_key` names them.
        forget = (
            None if held is None else handlers._held_forget(existing, held, deletes_key, kept=kept)
        )
        sent.append((existing.user_id, forget))
        return (4, 0, 0)

    filters = ReadFilters(scope="namespace", user_id="-", session_id="-")
    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    monkeypatch.setattr(handlers, "caller_own_kept", lambda *_: object())
    monkeypatch.setattr(handlers, "writer_actor", lambda: "human:p1")
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    assert (await handlers.handle_memory_delete_op(body)).tombstoned is True
    assert sent == forgets


@pytest.mark.parametrize(
    ("agent", "scope", "sessions"),
    [("a", "namespace", None), ("a", "own_session", "s1"), ("*", "namespace", "s1")],
)
async def test_a_head_the_any_agent_lookup_finds_goes_with_the_keys_held_writes(
    monkeypatch: pytest.MonkeyPatch, agent: str, scope: str, sessions: str | None
) -> None:
    """A delete names a key: when the head it deletes is another agent's, found by the
    any-agent lookup, its commit also supersedes every agent's writes held to the key, in
    the sessions the lookup reads (only its own for a token bound to its session, the one a
    delete as agent `*` names)."""
    head = _head(agent="b", session_id="s1")
    forgets: list[HeldForget | None] = []

    async def by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return head if identity.agent == "*" else None

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    filters = ReadFilters(scope=scope, user_id="-", session_id="s1")
    monkeypatch.setattr(handlers.labels, "key_pair", _served(by_key))
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(handlers, "request_scope", lambda: filters)
    body = MemoryDeleteInput(org="o", namespace="n", agent=agent, session_id="s1", memory_key="k")
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body)
    key = HeldKey("o", "n", "k", "-", sessions)
    assert forgets == [HeldForget(head=("o", "n", "b", "-", "s1", "k"), key=key, actor=None)]


@pytest.mark.parametrize(
    ("agent", "reads", "sessions"),
    [
        ("a", [("a", "s1"), ("*", "*"), ("a", "s1"), ("*", "*"), ("b", "s1")], None),
        ("*", [("*", "s1"), ("*", "s1"), ("b", "s1")], "s1"),
    ],
)
async def test_a_delete_deletes_the_head_an_admission_committed_during_its_forget(
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    reads: list[tuple[str, str]],
    sessions: str | None,
) -> None:
    """Both lookups miss, then an admission commits a write held to the key before the
    forget takes the user's lock: the delete reads the key again after the forget, as its
    lookup did (as agent `*`, in the session it names), then under the head's identity, and
    tombstones the head that admission wrote, rather than answering that nothing was
    found."""
    admitted = _head(agent="b", user_id="u1", session_id="s1")
    heads: list[MemoryRow | None] = [None]
    forgets: list[HeldForget | None] = []
    asked: list[tuple[str, str]] = []

    async def by_key(identity: Any, *_: Any, **__: Any) -> MemoryRow | None:
        asked.append((identity.agent, identity.session_id))
        head = heads[-1]
        if head is None or identity.agent not in ("*", head.agent):
            return None
        return head if identity.session_id in ("*", head.session_id) else None

    async def forget_held(*_: Any, **__: Any) -> int:
        heads.append(admitted)  # the admission's commit, which the forget's lock waited for
        return 0

    async def tombstone(existing: Any, *, forget_held: HeldForget | None = None, **_: Any) -> None:
        forgets.append(forget_held)
        raise _Stop

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handlers.labels, "key_pair", _served(by_key))
    monkeypatch.setattr(pg_held, "forget", forget_held)
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    body = MemoryDeleteInput(
        org="o", namespace="n", agent=agent, user_id="u1", session_id="s1", memory_key="k"
    )
    with pytest.raises(_Stop):
        await handlers.handle_memory_delete(body)
    assert asked == reads
    key = HeldKey("o", "n", "k", "u1", sessions)
    assert forgets == [HeldForget(head=("o", "n", "b", "u1", "s1", "k"), key=key, actor=None)]


@pytest.mark.parametrize("admitted", [None, _head()], ids=["nothing admitted", "admitted"])
async def test_a_delete_of_the_callers_kept_row_alone_withdraws_and_reads_the_key_again(
    monkeypatch: pytest.MonkeyPatch, admitted: MemoryRow | None
) -> None:
    """When the user holds no row of the key but the caller's own kept row, memory.delete
    raises that row's refusals first, then deletes the versions of the user's key it is not
    served, withdraws the writes held to the key and reads it again, as a delete of a
    missing key does, and removes the kept row, whose commit supersedes the writes held to
    its own identity. A head an admission committed meanwhile goes first, checked before
    either tombstone, and its removal judges the summaries the unserved versions left."""
    kept = _head(namespace=naming.shadow_of("n"), user_id="p1")
    hidden = _head(agent="b", version=2)
    heads: list[MemoryRow | None] = [None]
    asked: list[tuple[str, str]] = []
    steps: list[Any] = []

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        asked.append((identity.agent, identity.session_id))
        head = heads[-1] if identity.agent == "a" else None
        if head is not None:
            return Pair(served=head, hidden=(), live=(head,))
        unserved = (hidden,) if len(heads) == 1 else ()
        return Pair(served=None, hidden=unserved, live=unserved)

    async def own_kept_row(*_: Any, **__: Any) -> MemoryRow:
        return kept

    async def removable(existing: Any, *_: Any, **__: Any) -> list[Any]:
        steps.append(("check", existing.user_id))
        return []

    async def delete_unserved(rows: Any, _asked: Any, *, judge: bool = True) -> bool:
        steps.append(("unserved", [r.agent for r in rows], judge))
        return True

    async def forget_held(*_: Any, **__: Any) -> int:
        steps.append("forget")
        heads.append(admitted)  # an admission's commit, which the forget's lock waited for
        return 1

    async def tombstone_key(
        existing: Any,
        *_: Any,
        unserved_gone: bool,
        held: HeldKey | None,
        deletes_key: bool,
        kept: bool,
        **__: Any,
    ) -> tuple[int, int, int]:
        # The writes its commit supersedes, as `_tombstone_key` names them.
        forget = (
            None if held is None else handlers._held_forget(existing, held, deletes_key, kept=kept)
        )
        steps.append(("tombstone", existing.user_id, forget, unserved_gone))
        return (4, 0, 0)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_delete_unserved", delete_unserved)
    monkeypatch.setattr(pg_held, "forget", forget_held)
    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    monkeypatch.setattr(handlers, "caller_own_kept", lambda *_: object())
    monkeypatch.setattr(handlers, "writer_actor", lambda: "human:p1")
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    assert (await handlers.handle_memory_delete_op(body)).tombstoned is True
    # The second read finds the admitted head under the caller's own agent.
    assert asked == [
        ("a", "-"),
        ("*", "*"),
        ("a", "-"),
        *([("*", "*")] if admitted is None else []),
    ]
    key = HeldKey("o", "n", "k", "-", None)
    head_of = HeldForget(head=("o", "n", "a", "p1", "-", "k"), kept=True)
    # The versions it is not served go unjudged: a removal after them judges the summaries.
    withdrawn = [("check", "p1"), ("unserved", ["b"], False), "forget"]
    if admitted is None:
        # The kept row's removal judges the summaries the unserved versions left to it.
        assert steps == [*withdrawn, ("tombstone", "p1", head_of, True)]
    else:
        # The delete named the key: the user's row's commit supersedes its held writes, and
        # its removal, the first, judges the summaries the unserved versions left.
        users = HeldForget(head=("o", "n", "a", "-", "-", "k"), key=key, actor=None)
        assert steps == [
            *withdrawn,
            ("check", "-"),
            ("tombstone", "-", users, True),
            ("tombstone", "p1", head_of, False),
        ]


@pytest.mark.parametrize(
    ("fails", "unserved", "judged"),
    [
        ("forget", True, True),
        ("lookup", True, True),
        ("check", True, True),
        ("forget", False, False),
    ],
)
async def test_a_delete_that_fails_before_a_removal_judges_the_summaries_left_unjudged(
    monkeypatch: pytest.MonkeyPatch, fails: str, unserved: bool, judged: bool
) -> None:
    """The versions of the user's key the caller is not served went unjudged, for a removal
    to judge the summaries they left: when the withdraw, the second read or the refusals of
    a head an admission committed meanwhile fail before one, the delete judges them, as a
    retry finds no unserved version. With none gone it judges nothing."""
    kept = _head(namespace=naming.shadow_of("n"), user_id="p1")
    hidden = (_head(agent="b", version=2),) if unserved else ()
    steps: list[Any] = []

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        if "forget" not in steps:
            return Pair(served=None, hidden=hidden, live=hidden)
        if fails == "lookup":
            raise RuntimeError("the second read failed")
        admitted = _head() if identity.agent == "a" else None
        return Pair(served=admitted, hidden=(), live=() if admitted is None else (admitted,))

    async def own_kept_row(*_: Any, **__: Any) -> MemoryRow:
        return kept

    async def removable(existing: Any, *_: Any, **__: Any) -> list[Any]:
        if existing.user_id == "-" and fails == "check":
            raise HTTPException(status_code=423, detail="locked")
        return []

    async def delete_unserved(rows: Any, _asked: Any, *, judge: bool = True) -> bool:
        return bool(rows)

    async def forget_held(*_: Any, **__: Any) -> int:
        steps.append("forget")
        if fails == "forget":
            raise RuntimeError("the withdraw failed")
        return 0

    async def judge(row: Any) -> None:
        steps.append(("judge", row.user_id))

    async def tombstone_key(*_: Any, **__: Any) -> tuple[int, int, int]:
        steps.append("tombstone")
        return (4, 0, 0)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_delete_unserved", delete_unserved)
    monkeypatch.setattr(pg_held, "forget", forget_held)
    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judge)
    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    monkeypatch.setattr(handlers, "caller_own_kept", lambda *_: object())
    monkeypatch.setattr(handlers, "writer_actor", lambda: "human:p1")
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    with pytest.raises((RuntimeError, HTTPException)):
        await handlers.handle_memory_delete_op(body)
    assert steps == ["forget", *([("judge", "p1")] if judged else [])]


async def test_a_refused_kept_row_removes_nothing_and_withdraws_no_held_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal of the caller's own kept row, which a delete of a key the user holds no row
    of raises first, leaves the versions it is not served and the writes held to the key."""
    hidden = _head(agent="b", version=2)
    steps: list[str] = []

    async def key_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(hidden,), live=(hidden,))

    async def own_kept_row(*_: Any, **__: Any) -> MemoryRow:
        return _head(namespace=naming.shadow_of("n"), user_id="p1")

    async def removable(*_: Any, **__: Any) -> list[Any]:
        raise HTTPException(status_code=423, detail="locked")

    def step(name: str) -> Any:
        async def record(*_: Any, **__: Any) -> None:
            steps.append(name)

        return record

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_delete_unserved", step("unserved"))
    monkeypatch.setattr(pg_held, "forget", step("forget"))
    monkeypatch.setattr(handlers, "_tombstone_key", step("tombstone"))
    monkeypatch.setattr(handlers, "caller_own_kept", lambda *_: object())
    monkeypatch.setattr(handlers, "writer_actor", lambda: "human:p1")
    body = MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k")
    with pytest.raises(HTTPException) as refused:
        await handlers.handle_memory_delete_op(body)
    assert refused.value.status_code == 423
    assert steps == []


class _Stop(Exception):
    pass


class _Row(dict[str, Any]):
    """A head read by column, as a driver record, and by attribute, as a MemoryRow."""

    def __getattr__(self, name: str) -> Any:
        return self[name]


async def test_a_code_members_delete_of_its_head_names_its_actor_in_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tombstone's commit supersedes only the member's own held writes: the
    `HeldForget` it carries names the deleter's actor."""
    seen: list[Any] = []
    auth = AuthInfo(
        subject="sa:member-a",
        org="o",
        namespaces=("code-n",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    token = current_auth_var.set(auth)
    member = member_writes._member_write.set(True)
    try:
        head = _Row(
            org="o",
            namespace="code-n",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key="k",
            memory_id="m",
            actor=provenance.writer_actor(),
            version=1,
        )

        async def _by_key(*_a: Any, **_k: Any) -> Any:
            return head

        async def _tombstone(_row: Any, **kw: Any) -> None:
            seen.append(kw["forget_held"])
            raise _Stop

        monkeypatch.setattr(handlers.labels, "key_pair", _served(_by_key))
        monkeypatch.setattr(handlers._lock, "assert_unlocked", lambda *_a, **_k: None)
        monkeypatch.setattr(handlers, "version_over", lambda _row: 2)
        monkeypatch.setattr(handlers, "_write_tombstone_row", _tombstone)
        body = MemoryDeleteInput(org="o", namespace="code-n", agent="*", memory_key="k")
        with pytest.raises(_Stop):
            await handlers.handle_memory_delete(body)
    finally:
        member_writes._member_write.reset(member)
        current_auth_var.reset(token)
    [forget] = seen
    assert forget.actor == head.actor != ""
    assert forget.key == ("o", "code-n", "k", "-", None)


@pytest.mark.parametrize(("dry_run", "count"), [(True, 2), (False, 1)])
async def test_a_reseal_counts_only_the_rows_it_wrote(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, count: int
) -> None:
    """A row that changed between the reseal's read and its write is not written, so not
    counted; a dry run counts every row it would write. One no root opens is named. The
    rows are read a page at a time in key order, each page after the last row of the one
    before, and a short page is the last."""
    rows = [
        {"org": "o", "held_id": "a", "sealed": "old-a"},
        {"org": "o", "held_id": "b", "sealed": "old-b"},
        {"org": "o", "held_id": "c", "sealed": "lost"},
        {"org": "o", "held_id": "d", "sealed": "current"},
    ]
    written: list[str] = []
    cursors: list[tuple[str, Any]] = []

    async def _fetch(sql: str, org: str, held_id: Any, limit: int) -> list[dict[str, Any]]:
        # The cursor skips no row only while the rows are read in its own order.
        assert "WHERE (org, held_id) > ($1, $2)" in sql
        assert sql.endswith("ORDER BY org, held_id LIMIT $3")
        cursors.append((org, held_id))
        return [r for r in rows if (r["org"], r["held_id"]) > (org, str(held_id))][:limit]

    async def _execute(sql: str, *args: Any) -> str:
        written.append(args[1])
        return "UPDATE 1" if args[1] == "a" else "UPDATE 0"

    monkeypatch.setattr(pg, "fetch", _fetch)
    monkeypatch.setattr(pg, "execute_in_transaction", _execute)
    # "current" already opens with the current root: nothing to write, and not lost.
    monkeypatch.setattr(
        pg_held, "resealed", lambda purpose, v: None if v in ("lost", "current") else f"new-{v}"
    )
    monkeypatch.setattr(
        pg_held, "unseal", lambda purpose, v, *, warn: v if v == "current" else None
    )

    assert await pg_held.reseal_signing(dry_run=dry_run, page=3) == (count, ["o/c"])
    assert written == ([] if dry_run else ["a", "b"])
    assert cursors == [("", uuid.UUID(int=0)), ("o", "c")]


async def test_the_held_signings_are_read_a_page_at_a_time_up_to_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each page after the last row of the one before, the last cut to what is left of the
    limit; a short page ends the read, and a limit of 0 reads nothing."""
    rows = [{"org": "o", "held_id": h, "sealed": f"s-{h}"} for h in "abcde"]
    asked: list[tuple[tuple[str, Any], int]] = []

    async def _fetch(sql: str, org: str, held_id: Any, size: int) -> list[dict[str, Any]]:
        asked.append(((org, held_id), size))
        return [r for r in rows if (r["org"], r["held_id"]) > (org, str(held_id))][:size]

    async def _read(limit: int | None) -> list[str]:
        return [r["held_id"] async for r in pg_held.sealed_signings(2, limit)]

    monkeypatch.setattr(pg, "fetch", _fetch)
    start = ("", uuid.UUID(int=0))
    assert await _read(3) == ["a", "b", "c"]
    assert asked == [(start, 2), (("o", "b"), 1)]
    asked.clear()
    assert await _read(None) == ["a", "b", "c", "d", "e"]
    assert asked == [(start, 2), (("o", "b"), 2), (("o", "d"), 2)]
    asked.clear()
    assert await _read(0) == [] and asked == []


async def test_a_revision_the_store_does_not_hold_answers_its_own_error(
    holds: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past a bound, or over a head that moved since its read, `pg_held.hold` stores
    nothing, and the update answers the error it failed with, not a held answer."""

    async def _full(_write: Any, _answer: Any) -> None:
        return None

    monkeypatch.setattr(pg_held, "hold", _full)
    head = _head(
        user_id="u",
        session_id="-",
        actor="service:w",
        source_class="derived",
        version=42,
    )
    error = ProviderUnavailableError()
    with pytest.raises(ProviderUnavailableError) as raised:
        await _hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), head, error
        )
    assert raised.value is error


def _content_keys(args: tuple[Any, ...]) -> list[dict[str, Any]]:
    """What `content_keys.stored_keys` reads back after a commit made the keys: one per ref."""
    return [
        {"org": o, "namespace": n, "key_id": k, "key": bytes(32)}
        for o, n, k in zip(*args, strict=True)
    ]


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("actor", [None, "member-a"])
async def test_a_deletes_commit_supersedes_only_the_actors_held_writes(
    monkeypatch: pytest.MonkeyPatch, actor: str | None, held: bool
) -> None:
    """The tombstone's commit, from `_write_tombstone_row` through `pg_publish.commit` to
    `commit_versions`: a read before the transaction says whether a write is held to the
    key, and only when one is does the commit, which takes the user's lock exclusively,
    supersede, after its write, holding the generation row as a redaction and an erasure
    page do when they reach held writes. The tombstone first carries the base of the writes
    held over the head, so those it does not supersede stay held. The deleter's actor is in
    the read and both statements, so a code namespace's member supersedes only the writes
    it held; any other delete names no actor."""
    # Naive UTC, as a head reads back from the store.
    head = _head(memory_id="00000000-0000-0000-0000-000000000001", created_at=datetime(2026, 9, 24))
    stored = pg_memory.encode_row(head.model_dump())
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _Committed(Exception):
        """The commit's transaction ended."""

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> str:
            calls.append((sql, args))
            return ""

        async def executemany(self, sql: str, args: Any) -> None:
            calls.append((sql, ()))

        async def fetchval(self, sql: str, *args: Any) -> bool:
            calls.append((sql, args))
            return "pg_try_advisory" in sql  # the try-locks taken, nothing erased

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            calls.append((sql, args))
            if sql == content_keys._READ_KEYS:
                return _content_keys(args)
            if sql == pg_memory._JUDGE:
                read = {**stored, "content_sha256": "", "row": sealed(stored)}
                return [{**read, "content_key": CONTENT_KEY, "seq": 5, "generations": [5]}]
            if sql == pg_memory._LOCK_GENERATIONS:  # the generations the commit judged
                return [{"org": o, "scope": s, "generation": 5} for o, s in zip(*args, strict=True)]
            if sql == pg_memory._WRITE:
                return [{"written": True, "idempotency_held": False, "org": None}]
            return []

    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        calls.append(("BEGIN", ()))
        yield _Conn()
        raise _Committed

    async def _no_rules(*_: Any, **__: Any) -> review_gate.CommitRules:
        return review_gate.CommitRules({}, frozenset())

    async def _any_held(sql: str, *args: Any) -> bool:
        calls.append((sql, args))
        return held

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", _transaction)
    monkeypatch.setattr(pg, "fetchval", _any_held)
    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(pg_publish, "_writer", lambda: "service:w")
    monkeypatch.setattr(review_gate, "orgs_asked", lambda *_a, **_k: [])
    monkeypatch.setattr(review_gate, "rules_for", _no_rules)
    forget = pg_held.HeldForget(
        head=("o", "n", "a", "-", "-", "k"),
        key=pg_held.HeldKey("o", "n", "k", "-", None),
        actor=actor,
    )
    with pytest.raises(_Committed):
        await handlers._write_tombstone_row(head, version=4, refuse_value=True, forget_held=forget)
    sqls = [sql for sql, _ in calls]
    exclusive = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"
    assert exclusive in sqls  # the user's lock, as a commit that forgets held writes takes it
    assert [a for sql, a in calls if sql == pg_held.ANY_HELD] == [("o", "n", "k", "-", None, actor)]
    assert sqls.index(pg_held.ANY_HELD) < sqls.index("BEGIN") < sqls.index(exclusive)
    lock, carry, write = (
        next(i for i, sql in enumerate(sqls) if sql.startswith(prefix))
        for prefix in (pg_memory._LOCK_GENERATIONS, _CARRY, pg_memory._WRITE)
    )
    assert lock < carry < write  # the tombstone carries the writes held over the head
    statements = [
        (sql, a) for sql, a in calls if sql in (pg_held.SUPERSEDE_HELD, pg_held.FORGET_HELD)
    ]
    if not held:
        assert statements == []
        return
    assert statements == [
        (pg_held.SUPERSEDE_HELD, ("o", "n", "a", "-", "-", "k", actor, False)),
        (pg_held.FORGET_HELD, ("o", "n", "k", "-", None, actor)),
    ]
    assert sqls.index(pg_memory._WRITE) < sqls.index(pg_held.SUPERSEDE_HELD)


async def test_a_kept_versions_commit_sends_its_flag_to_the_statement_over_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept version's commit (`HeldForget.kept`) names its identity with the flag that
    leaves a write held over the identity's live head, the shared version's, and reads no
    key's held writes."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append((sql, args))
            return []

    async def record(_conn: Any, _rows: Any) -> None:
        return None

    monkeypatch.setattr(refusals, "record_postgres", record)
    head = ("o", "n", "a", "p1", "-", "k")
    await pg_held.forget_in_commit(Conn(), HeldForget(head=head, kept=True), refuse=True)
    assert sent == [(pg_held.SUPERSEDE_HELD, (*head, None, True))]
    assert f"NOT ($8::boolean AND {pg_held._OVER_LIVE_HEAD})" in pg_held.SUPERSEDE_HELD


async def test_a_delete_of_the_key_reads_the_writes_held_to_the_key_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete of the key as such reads the writes held to the key the call names, in the
    sessions its lookup reads, and keeps its forget; a delete of a head alone reads the
    head's key, and with none held there takes no held write."""
    reads: list[tuple[Any, ...]] = []

    async def _any_held(sql: str, *args: Any) -> bool:
        assert sql == pg_held.ANY_HELD
        reads.append(args)
        return len(reads) == 1

    monkeypatch.setattr(pg, "fetchval", _any_held)
    of_key = pg_held.HeldForget(
        head=("o", "n", "b", "-", "s1", "k"), key=pg_held.HeldKey("o", "n", "k", "-", "s1")
    )
    assert await pg_held.held_to_forget(of_key) is of_key
    assert await pg_held.held_to_forget(pg_held.HeldForget(head=of_key.head)) is None
    assert reads == [("o", "n", "k", "-", "s1", None), ("o", "n", "k", "-", None, None)]


_COMMIT_ROW = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
_COMMIT_ROW |= {"memory_key": "k", "version": 2}
_COMMIT_ROW["memory_id"] = "00000000-0000-0000-0000-000000000003"
# carry_base's statement, which moves the base of the writes held to a key.
_CARRY = "UPDATE loom.memory_held_writes h SET base_seq"


class _OverHead:
    """A commit's connection over a head of `_COMMIT_ROW`'s key at version 1 and seq 5 in
    each of `namespaces`, whose value hashes to `head_sha`, live unless `tombstoned` and
    pinned by a person when `pinned`. Each
    judgement reads the next of `judged` as every namespace's generation; the generation
    rows hold `now`, which a lock of them reads and a write needs. Every statement is kept
    with its arguments, in the order sent."""

    def __init__(
        self,
        head_sha: str,
        judged: list[int],
        now: int,
        *,
        tombstoned: bool = False,
        pinned: bool = False,
        namespaces: Sequence[str] = ("n",),
    ) -> None:
        head = {**_COMMIT_ROW, "version": 1, "content_sha256": head_sha, "pinned": int(pinned)}
        if tombstoned:
            head["tombstoned_at"] = datetime(2026, 1, 1, tzinfo=UTC)
        self.heads = [{**head, "namespace": ns} for ns in namespaces]
        self.namespaces = list(namespaces)
        self.judged, self.now = iter(judged), now
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return ""

    async def fetchval(self, sql: str, *args: Any) -> bool:
        self.sent.append((sql, args))
        return "pg_try_advisory" in sql

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        if sql == content_keys._READ_KEYS:
            return _content_keys(args)
        if sql in (pg_memory._JUDGE, pg_memory._JUDGE_NOWAIT):
            generations = [next(self.judged)] * len(self.namespaces)
            stored = [pg_memory.encode_row(head) for head in self.heads]
            read = [{**h, "row": sealed(h), "content_key": CONTENT_KEY} for h in stored]
            return [{**h, "seq": 5, "generations": generations} for h in read]
        if sql == pg_memory._LOCK_GENERATIONS:
            assert args == (["o"] * len(self.namespaces), self.namespaces)
            return [{"org": "o", "scope": ns, "generation": self.now} for ns in self.namespaces]
        if sql == pg_memory._WRITE:
            written = args[2] == [self.now] * len(self.namespaces)
            return [{"written": written, "idempotency_held": False, "org": None}]
        return []

    def index(self, prefix: str) -> int:
        """Where the first statement starting with `prefix` was sent."""
        return next(i for i, (sql, _) in enumerate(self.sent) if sql.startswith(prefix))


def _committing(monkeypatch: pytest.MonkeyPatch, conn: _OverHead) -> None:
    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        yield conn

    monkeypatch.setattr(pg, "transaction", _transaction)


def _recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """`record_in_commit` sends a mark with the row's version and the seq it was given."""

    async def _record(c: Any, ticket: Any, row: Any, seq: int) -> None:
        c.sent.append(("record_in_commit", (int(row["version"]), seq)))

    monkeypatch.setattr(pg_held_admission, "record_in_commit", _record)


def _ticket(
    key: str, operation: str = "memory.set", memory_id: str | None = None
) -> pg_held_admission.Ticket:
    """An admission's ticket for the held write of `key`, in `_COMMIT_ROW`'s scope, held
    over memory `memory_id`, as the lease reads it from the held row."""
    return pg_held_admission._ticket(
        {
            "org": "o",
            "held_id": str(uuid.uuid4()),
            "namespace": "n",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "operation": operation,
            "request": {},
            "principal": {},
            "run_id": "",
            "transport": "",
            "label": None,
            "memory_id": memory_id,
            "held_at": datetime(2030, 1, 1, tzinfo=UTC),
            "lease_token": 1,
        }
    )


def test_a_commit_locks_its_generation_rows_for_update_in_its_writes_order() -> None:
    """The lock a try takes before held writes is the one a hold's share lock waits for,
    taken in the order its write statement takes the rows, so two commits of several
    namespaces cannot deadlock on them."""
    order = "ORDER BY g.org, g.scope FOR UPDATE OF g"
    assert " ".join(pg_memory._LOCK_GENERATIONS.split()).endswith(order)
    assert order in " ".join(pg_memory._WRITE.split())


@pytest.mark.parametrize(
    ("head_sha", "commit", "carries"),
    [
        ("aa", {}, True),  # the head's value again: an unpin, a lock, a peer's conflict mark
        ("aa", {"copy": True}, False),  # another memory at the head's value: a copy's
        ("bb", {}, False),  # a new value supersedes the held writes
        ("aa", {"supersedes_held": [("o", "n", "a", "-", "-", "k")]}, False),  # a caller's set
        # A person's own set over a memory a person pinned supersedes; an agent's, which the
        # rule judges, carries: the held write may be a person's, judged at its admission.
        ("aa", {"supersedes_held": [("o", "n", "a", "-", "-", "k")], "pinned": True}, False),
        (
            "aa",
            {"supersedes_held": [("o", "n", "a", "-", "-", "k")], "pinned": True, "judged": True},
            True,
        ),
        # Whatever it writes there: another memory at the value, an agent's restore of one.
        (
            "aa",
            {
                "supersedes_held": [("o", "n", "a", "-", "-", "k")],
                "pinned": True,
                "judged": True,
                "copy": True,
            },
            True,
        ),
        ("aa", {"supersedes_held": [("o", "n", "a", "-", "-", "k")], "judged": True}, False),
        ("bb", {"carry_held": True}, True),  # a revision without a value, or a pipeline's
        ("aa", {"tombstoned": True}, False),  # a restore of the deleted value brings it back
        ("aa", {"tombstone": True}, True),  # a tombstone: a sweep's, a cascade's, a move's
        ("aa", {"tombstoned": True, "tombstone": True}, True),  # one over a deleted head
    ],
)
async def test_a_commit_takes_the_generation_row_before_the_held_writes_whose_base_it_moves(
    monkeypatch: pytest.MonkeyPatch, head_sha: str, commit: dict[str, Any], carries: bool
) -> None:
    """A commit that moves the base of its key's held writes to the head it writes takes the
    namespace's generation row first, as a hold takes it, so no write is held between the
    base it moves and that head, and moves the base to the seq it writes. A commit that
    moves none takes that row only in its write statement."""
    flags = dict(commit)
    pinned = flags.pop("pinned", False)
    conn = _OverHead(
        head_sha, judged=[5], now=5, tombstoned=flags.pop("tombstoned", False), pinned=pinned
    )
    _committing(monkeypatch, conn)
    row = {**_COMMIT_ROW, "content_sha256": "aa", "pinned": int(pinned)}
    if flags.pop("copy", False):
        row["memory_id"] = "00000000-0000-0000-0000-000000000004"
    if flags.pop("tombstone", False):
        row["tombstoned_at"] = datetime(2026, 1, 1, tzinfo=UTC)
    protection = frozenset({("o", "n")}) if flags.pop("judged", False) else frozenset()
    await pg_memory.commit_versions(
        [row], [{}], writer="human:test", rules={}, protection=protection, **flags
    )
    carried = [args for sql, args in conn.sent if sql.startswith(_CARRY)]
    if not carries:
        assert carried == []
        assert pg_memory._LOCK_GENERATIONS not in [sql for sql, _ in conn.sent]
        return
    assert carried == [
        (["o"], ["n"], ["a"], ["-"], ["-"], ["k"], [6], [2], None, None, None, [None])
        + ([row["memory_id"]],)
    ]
    lock = conn.index(pg_memory._LOCK_GENERATIONS)
    assert lock < conn.index(_CARRY) < conn.index(pg_memory._WRITE)


@pytest.mark.parametrize(
    ("tombstone", "expiring", "kept"),
    [
        (False, False, {"expires_at": "2030-01-01T00:00:00", "on_expire": "demote"}),
        (True, False, None),
        (False, True, {"expires_at": "2030-01-01T00:00:00", "on_expire": "demote"}),
    ],
    ids=["a head with an expiry", "a tombstone", "the expiry pass's head"],
)
async def test_a_commit_carries_the_expiry_of_its_head_unless_the_expiry_pass_writes_it(
    monkeypatch: pytest.MonkeyPatch, tombstone: bool, expiring: bool, kept: Any
) -> None:
    """The writes it carries are given its head's expiry, which a write that sends none
    keeps, and which the statement keeps when they keep it already or it is later than
    their hold (`test_pg_held_admission.py` runs it); the expiry pass's commit leaves them
    the one they kept, which has passed."""
    conn = _OverHead("aa", judged=[5], now=5)
    _committing(monkeypatch, conn)
    row = {**_COMMIT_ROW, "content_sha256": "aa", "on_expire": "demote"}
    row["expires_at"] = datetime(2030, 1, 1, tzinfo=UTC)
    if tombstone:
        row["tombstoned_at"] = datetime(2026, 1, 1, tzinfo=UTC)
    with pg_held_admission.applying_expiry() if expiring else contextlib.nullcontext():
        await pg_memory.commit_versions(
            [row], [{}], writer="human:test", rules={}, protection=frozenset()
        )
    (carried,) = [args for sql, args in conn.sent if sql.startswith(_CARRY)]
    stored = {**kept, "expire_reason": ""} if kept else None
    expiry = ("" if expiring else None, [json.dumps(stored) if stored else None])
    assert carried[-3:] == (*expiry, [row["memory_id"]])


async def test_a_commit_of_two_namespaces_locks_both_generation_rows_before_it_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit across namespaces that carries in one of them, as an expiry pass does,
    locks every namespace's generation row it judged, so its write is the one it judged."""
    conn = _OverHead("aa", judged=[5], now=5, namespaces=["n", "n2"])
    _committing(monkeypatch, conn)
    kept = {**_COMMIT_ROW, "content_sha256": "aa"}
    changed = {**_COMMIT_ROW, "namespace": "n2", "content_sha256": "cc"}
    await pg_memory.commit_versions(
        [kept, changed], [{}, {}], writer="human:test", rules={}, protection=frozenset()
    )
    carried = [args for sql, args in conn.sent if sql.startswith(_CARRY)]
    assert carried == [
        (["o"], ["n"], ["a"], ["-"], ["-"], ["k"], [6], [2], None, None, None, [None])
        + ([kept["memory_id"]],)
    ]
    assert conn.index(pg_memory._LOCK_GENERATIONS) < conn.index(_CARRY)


async def test_a_commit_whose_generation_moved_since_its_judgement_carries_on_its_next_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit that lands in the namespace between a try's judgement and its lock of the
    generation row leaves that try's seqs stale: it moves no base and its write misses. The
    next try judges again holding the row, as a commit of one namespace does after a miss,
    and moves the base to the seq it then writes."""
    conn = _OverHead("aa", judged=[5, 6], now=6)
    _committing(monkeypatch, conn)
    row = {**_COMMIT_ROW, "content_sha256": "aa"}
    await pg_memory.commit_versions(
        [row], [{}], writer="human:test", rules={}, protection=frozenset()
    )
    assert [args[6] for sql, args in conn.sent if sql.startswith(_CARRY)] == [[7]]
    assert [args[2] for sql, args in conn.sent if sql == pg_memory._WRITE] == [[5], [6]]
    assert pg_memory._RETRY not in [sql for sql, _ in conn.sent]


@pytest.mark.parametrize(
    ("head_sha", "flags"),
    [("bb", {}), ("bb", {"carry_held": True}), ("aa", {})],
    ids=["a new value", "a proposal", "the head's value again"],
)
async def test_an_admissions_commit_records_its_verdict_after_the_generation_row(
    monkeypatch: pytest.MonkeyPatch, head_sha: str, flags: dict[str, Any]
) -> None:
    """The commit that admits a held write records its verdict holding the namespace's
    generation row, as `settle` records one, and before its write; it answers that it did.
    It carries no base of the admitted key, which would move the admitted write's own and
    judge it superseded: the record carries that key's newer writes."""
    conn = _OverHead(head_sha, judged=[5], now=5)
    _committing(monkeypatch, conn)
    _recording(monkeypatch)
    row = {**_COMMIT_ROW, "content_sha256": "aa"}
    done = await pg_memory.commit_versions(
        [row],
        [{}],
        writer="human:test",
        rules={},
        protection=frozenset(),
        admitting=_ticket("k"),
        **flags,
    )
    assert done.admitted_held
    assert not any(sql.startswith(_CARRY) for sql, _ in conn.sent)
    lock = conn.index(pg_memory._LOCK_GENERATIONS)
    assert lock < conn.index("record_in_commit") < conn.index(pg_memory._WRITE)
    assert [a for sql, a in conn.sent if sql == "record_in_commit"] == [(2, 6)]


@pytest.mark.parametrize("newest_first", [True, False])
async def test_an_admissions_commit_of_two_rows_of_the_key_records_its_newest(
    monkeypatch: pytest.MonkeyPatch, newest_first: bool
) -> None:
    """A commit may write an older version of the key beside its head, before or after
    it: the verdict names the newest row, at the seq the commit writes it."""
    conn = _OverHead("bb", judged=[5], now=5)
    _committing(monkeypatch, conn)
    _recording(monkeypatch)
    older = {**_COMMIT_ROW, "content_sha256": "aa"}
    newest = {**older, "version": 3, "memory_id": "00000000-0000-0000-0000-000000000004"}
    rows = [newest, older] if newest_first else [older, newest]
    await pg_memory.commit_versions(
        rows,
        [{}, {}],
        writer="human:test",
        rules={},
        protection=frozenset(),
        admitting=_ticket("k"),
    )
    seq = 6 if newest_first else 7
    assert [a for sql, a in conn.sent if sql == "record_in_commit"] == [(3, seq)]


async def test_an_admission_whose_generation_moved_records_its_verdict_on_its_next_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A try whose generation moved since its judgement records no verdict, as it moves no
    base: its write misses, and the next try records the verdict with the seq it writes."""
    conn = _OverHead("bb", judged=[5, 6], now=6)
    _committing(monkeypatch, conn)
    _recording(monkeypatch)
    row = {**_COMMIT_ROW, "content_sha256": "aa"}
    done = await pg_memory.commit_versions(
        [row], [{}], writer="human:test", rules={}, protection=frozenset(), admitting=_ticket("k")
    )
    assert done.admitted_held
    assert [a for sql, a in conn.sent if sql == "record_in_commit"] == [(2, 7)]
    assert [args[2] for sql, args in conn.sent if sql == pg_memory._WRITE] == [[5], [6]]


@pytest.mark.parametrize("operation", ["memory.set", "memory.update_by_id"])
async def test_a_replays_commit_to_another_key_takes_the_generation_row_only_in_its_write(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A commit the replay of a held write makes to other keys, of another memory than an
    update's, records nothing, so it takes the generation row as any commit that moves no
    base does."""
    conn = _OverHead("bb", judged=[5], now=5)
    _committing(monkeypatch, conn)
    _recording(monkeypatch)
    row = {**_COMMIT_ROW, "content_sha256": "aa"}
    held = _ticket("other", operation, "00000000-0000-0000-0000-000000000009")
    done = await pg_memory.commit_versions(
        [row], [{}], writer="human:test", rules={}, protection=frozenset(), admitting=held
    )
    assert not done.admitted_held
    assert pg_memory._LOCK_GENERATIONS not in [sql for sql, _ in conn.sent]


async def test_a_held_updates_replay_that_revises_its_memory_under_another_key_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held `memory.update_by_id` revises its key's head. A replay that finds its memory
    heading another key (an id a restore left under two keys) would revise that key: its
    commit writes nothing and the write is superseded. A held `memory.set`'s commit of the
    same memory to another key records nothing: its memory is not one it revises."""
    conn = _OverHead("bb", judged=[5], now=5)
    _committing(monkeypatch, conn)
    _recording(monkeypatch)
    row = {**_COMMIT_ROW, "content_sha256": "aa"}
    held = _ticket("other", "memory.update_by_id", _COMMIT_ROW["memory_id"])
    with pytest.raises(pg_held_admission.HeldNotAdmitted) as raised:
        await pg_memory.commit_versions(
            [row], [{}], writer="human:test", rules={}, protection=frozenset(), admitting=held
        )
    assert raised.value.outcome == "superseded"
    assert pg_memory._WRITE not in [sql for sql, _ in conn.sent]
    conn = _OverHead("bb", judged=[5], now=5)
    _committing(monkeypatch, conn)
    held = _ticket("other", "memory.set", _COMMIT_ROW["memory_id"])
    done = await pg_memory.commit_versions(
        [row], [{}], writer="human:test", rules={}, protection=frozenset(), admitting=held
    )
    assert not done.admitted_held
    assert pg_memory._WRITE in [sql for sql, _ in conn.sent]


@pytest.mark.parametrize("overwrites_held", [True, False])
async def test_a_revision_that_overwrites_held_writes_supersedes_them(
    monkeypatch: pytest.MonkeyPatch, overwrites_held: bool
) -> None:
    """A revision that overwrites held writes (a caller's that sends a value with no
    condition) supersedes the writes held to its key. Any other carries them over its head
    without comparing hashes, since a redacted head's stored hash is not its value's."""
    sent: list[dict[str, Any]] = []

    async def _commit(_rows: Any, **kw: Any) -> Any:
        sent.append({k: kw[k] for k in ("carry_held", "supersedes_held")})

    monkeypatch.setattr(pg_publish, "commit", _commit)
    row = {**_COMMIT_ROW, "content_sha256": "bb"}
    await update._commit_revision(
        types.SimpleNamespace(), row, [], None, overwrites_held=overwrites_held, own=True
    )
    key = ("o", "n", "a", "-", "-", "k")
    assert sent == [
        {"carry_held": not overwrites_held, "supersedes_held": [key] if overwrites_held else []}
    ]


class _Stopped(Exception):
    """Raised by a fake at the step a test reads, so nothing after it runs."""


@pytest.mark.parametrize("overwrites_held", [True, False])
async def test_a_revision_under_postgres_hands_its_commit_overwrites_held(
    monkeypatch: pytest.MonkeyPatch, overwrites_held: bool
) -> None:
    """`_land_revision` passes `overwrites_held` down to `_commit_revision`, which carries
    or supersedes the writes held to the key by it."""
    seen: list[bool] = []

    async def _commit(*_: Any, overwrites_held: bool, **__: Any) -> Any:
        seen.append(overwrites_held)
        raise _Stopped

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(update, "_commit_revision", _commit)
    with pytest.raises(_Stopped):
        await update._land_revision(
            _head(),
            {},
            [],
            None,
            None,
            searchable=False,
            high=False,
            overwrites_held=overwrites_held,
            record=AsyncMock(),
            op="memory.update_by_id",
            own=True,
        )
    assert seen == [overwrites_held]


async def test_a_clears_tombstones_carry_no_held_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each page of `memory.clear` names the keys it tombstones in `supersedes_held`, so a
    write held to one is superseded rather than carried over the tombstone and admitted
    after the clear, as when a lock lifted after the clear started. A locked head it leaves
    keeps the writes held to it."""

    def head(key: str) -> dict[str, Any]:
        identity = dict(zip(IDENTITY_COLUMNS, ("o", "n", "a", "-", "-", key), strict=True))
        return {
            **identity,
            "memory_id": f"m-{key}",
            "memory_type": "semantic",
            "tags": [],
            "status": "active",
            "tombstoned_at": None,
            "version": 1,
        }

    sent: list[Any] = []

    async def _page(*_: Any, after: Any = None, **__: Any) -> list[dict[str, Any]]:
        return [] if after else [head("j"), head("k")]

    async def _commit(rows: Any, **kw: Any) -> Any:
        sent.append(kw["supersedes_held"])
        return types.SimpleNamespace(rows=rows)

    async def _nothing(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(pg_memory, "live_heads_in", _page)
    monkeypatch.setattr(lifecycle, "_hydrate", lambda h: types.SimpleNamespace(**h))
    monkeypatch.setattr(lifecycle, "build_memory_version_row", lambda h, **kw: {**vars(h), **kw})
    monkeypatch.setattr(lifecycle, "version_over", lambda _h: 2)
    monkeypatch.setattr(
        "server.memory.domain.lock.effective_mode",
        lambda h, now=None: "no_delete" if h.memory_key == "j" else "",
    )
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _nothing)
    monkeypatch.setattr(lifecycle, "retire_vectors_for_keys", _nothing)
    total, _, locked, protected = await lifecycle._tombstone_heads(
        "o", "n", None, None, datetime.now(UTC), None, ch=None
    )
    assert (total, locked, protected) == (1, 1, 0)
    assert sent == [[("o", "n", "a", "-", "-", "k")]]


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_clear_leaves_the_writes_held_to_the_memories_it_leaves(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Under Postgres a clear supersedes the writes held in its scope but those held to a
    memory the rule keeps from the call, which its tombstones leave too: it hands the
    held-write step the namespace's rule, and its record names the bound that step returns,
    Postgres's time, which `loom reconcile` clears the held writes again with, and, as the
    clear's own time, the one that step weighed their locks at, which the replay weighs them
    at. Under ClickHouse it runs no such step and its record names no such bound."""
    rule = frozenset({("o", "n")})
    cleared: list[Any] = []
    recorded: list[Any] = []
    held_before = datetime(2026, 3, 1, 10, 0, 59, 500000, tzinfo=UTC)
    locks_at = datetime(2026, 3, 1, 10, 0, 59, 400000)

    async def _of(*args: Any, **_kw: Any) -> frozenset[tuple[str, str]]:
        assert args == ("o", "n")
        return rule

    async def _clear(*args: Any, **kw: Any) -> tuple[datetime, datetime]:
        cleared.append((args, kw))
        return held_before, locks_at

    async def tombstones(**_kwargs: Any) -> dict[str, int]:
        return {}

    async def no_subscribers(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: enabled)
    monkeypatch.setattr(protection_gate, "of", _of)
    monkeypatch.setattr(pg_held, "clear", _clear)
    monkeypatch.setattr(memory_repo, "bulk_tombstone_scope", tombstones)
    monkeypatch.setattr(handlers.webhooks, "subscribers", no_subscribers)

    @contextlib.asynccontextmanager
    async def _removal(*_args: Any, body: dict[str, Any], **_kw: Any) -> Any:
        recorded.append(body)
        yield []

    monkeypatch.setattr(handlers.governance_journal, "removal", _removal)
    await handlers.handle_memory_clear(
        MemoryClearInput(org="o", namespace="n", user_id="u", confirm_subject="u")
    )
    [body] = recorded
    assert body["before"]
    if not enabled:
        assert (cleared, "held_before" in body) == ([], False)
        return
    assert cleared == [(("o", "n", "u", None), {"rule": rule})]
    assert (body["before"], body["held_before"]) == (locks_at.isoformat(), held_before.isoformat())


@pytest.mark.parametrize(
    "flags", [{"carry_held": True}, {"supersedes_held": [("o", "n", "a", "-", "-", "k")]}]
)
async def test_a_publish_hands_the_commit_what_becomes_of_the_held_writes(
    monkeypatch: pytest.MonkeyPatch, flags: dict[str, Any]
) -> None:
    """`pg_publish.commit` passes on whether the commit carries the held writes or
    supersedes those of the keys it names."""
    sent: list[dict[str, Any]] = []

    async def _commit_versions(*_: Any, **kw: Any) -> Any:
        sent.append({k: kw[k] for k in ("carry_held", "supersedes_held")})
        return types.SimpleNamespace(admitted_held=False)

    monkeypatch.setattr(pg_memory, "commit_versions", _commit_versions)
    monkeypatch.setattr(pg_publish, "_writer", lambda: "service:w")
    await pg_publish.commit([], **flags)
    assert sent == [{"carry_held": False, "supersedes_held": (), **flags}]


async def test_a_sets_and_a_bulk_sets_commits_supersede_or_carry_the_held_writes_of_their_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's memory.set and memory.bulk_set name every key they write, so a commit of
    the value already stored supersedes the writes held to it too. A conditional memory.set
    carries them instead: its check refused the writes held before it, and one held since
    commits over it. A proposal and a batch of proposals carry them too, so a held write
    commits over the proposal as one sent after it would."""
    sent: list[Any] = []

    async def _commit(_rows: Any, **kw: Any) -> Any:
        sent.append((kw.get("carry_held", False), kw["supersedes_held"]))
        return types.SimpleNamespace()

    async def _no_reach(_state: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(bulk_set, "_reach_of", _no_reach)
    row = {**_COMMIT_ROW, "content_sha256": "aa", "pinned": 0}
    w = set_commit._SetWrite(
        input=_input(),
        version=2,
        retyped_from="",
        existing=None,
        expires_at=None,
        head=None,
        memory_row=row,
        restated=False,
    )
    await set_commit.commit_set_rows(w, [row], 0)
    w.input = _input(if_match_sha256="absent")
    await set_commit.commit_set_rows(w, [row], 0)
    w.input = _input(proposed=True)
    await set_commit.commit_set_rows(w, [row], 0)
    other = {**row, "memory_key": "k2"}
    state = types.SimpleNamespace(
        strict_append=False,
        review=False,
        memory_rows=[row, other],
        embedding_rows=[],
        existing_rows={},
        existing_sha={},
        deleted_heads={},
        generations={},
        retry=types.SimpleNamespace(start=lambda: None),
    )
    await bulk_set._commit_batch(state, {}, [])
    state.review = True
    await bulk_set._commit_batch(state, {}, [])
    key = ("o", "n", "a", "-", "-", "k")
    assert sent == [
        (False, [key]),
        (True, []),
        (True, []),
        (False, [key, (*key[:5], "k2")]),
        (True, []),
    ]


async def test_a_restores_commits_supersede_the_held_writes_of_their_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace.restore writes each snapshot row as its caller's write: a row that
    restates its key's head under the head's own memory id supersedes the writes held to
    that key, as a memory.set of that value does. A batch after one whose publication is
    left pending is only committed, and supersedes too."""
    sent: list[Any] = []

    async def _commit(_rows: Any, **kw: Any) -> Any:
        sent.append(kw["supersedes_held"])
        return types.SimpleNamespace()

    async def _pending(_committed: Any) -> None:
        raise pg_lease.PublicationPending()

    async def _nothing(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "pg_restore_batch_rows", 1)
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _pending)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_rows", _nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", _nothing)
    monkeypatch.setattr(snapshot_rows, "hear_new_rows", _nothing)
    rows = [memory_repo.build_memory_version_row(_head(memory_key=k)) for k in ("k", "k2")]
    assert await snapshot_rows.insert_version_rows(rows, ch=None) == (True, [])
    key = ("o", "n", "a", "-", "-", "k")
    assert sent == [[key], [(*key[:5], "k2")]]


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_restore_refuses_a_row_it_stores_in_the_shadow_while_a_write_is_held_to_its_key(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A restored row whose label stores it in the derived shadow supersedes no write held to
    the target's key, so the restore answers 409 `held_write`, as a labelled memory.set does,
    before it records a label set or writes a row. It reads the writes held to those keys in
    the target once. A row stored in the target, which supersedes them, and a shadow row under
    another user than the held write's pass; on ClickHouse nothing is read."""
    asked: list[Any] = []

    async def _held(org: str, namespace: str, keys: Sequence[str]) -> list[dict[str, Any]]:
        asked.append((org, namespace, list(keys)))
        return [{"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k"}]

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_held, "writes_held_to", _held)
    shadow = naming.shadow_of("n")
    plain, labelled, someone_else = (
        memory_repo.build_memory_version_row(_head(**fields))
        for fields in ({}, {"namespace": shadow}, {"namespace": shadow, "user_id": "u"})
    )
    await snapshot_rows.refuse_held_writes("o", "n", [plain, someone_else])
    if not postgres:
        await snapshot_rows.refuse_held_writes("o", "n", [labelled])
        assert asked == []
        return
    assert asked == [("o", "n", ["k"])]

    labels_recorded = AsyncMock()
    snapshot = namespace_snapshot.memory_snapshot
    monkeypatch.setattr(snapshot, "without_erased", AsyncMock(return_value=([], 0)))
    planned = [snapshot.RestoredRow(r, snapshot.version_label(r)) for r in (plain, labelled)]
    monkeypatch.setattr(
        snapshot, "restore_plan", AsyncMock(return_value=(planned, snapshot.RestoreCounts()))
    )
    monkeypatch.setattr(snapshot, "restore_rows", lambda *a, **k: [plain, labelled])
    monkeypatch.setattr(snapshot, "checked_rows", lambda rows: rows)
    monkeypatch.setattr(
        snapshot, "without_protected", AsyncMock(return_value=([plain, labelled], 0))
    )
    monkeypatch.setattr(snapshot, "refuse_held", AsyncMock())
    monkeypatch.setattr(snapshot, "record_labels", labels_recorded)
    monkeypatch.setattr(namespace_snapshot.blacklist_guard, "enforce_named", AsyncMock())
    monkeypatch.setattr(namespace_snapshot.org_quota, "refuse", AsyncMock())
    monkeypatch.setattr(namespace_snapshot, "writer_actor", lambda *a: "human:x")
    payload = types.SimpleNamespace(
        org="o", source_namespace="s", snapshot_id="x", memories=[], labelled_memories=[]
    )
    restore: Any = types.SimpleNamespace(
        org="o", target_namespace="n", rebind_agent=None, payload=payload
    )
    with pytest.raises(PreconditionFailedError) as refused:
        await namespace_snapshot._restore_payload(restore, 0)
    assert refused.value.extra["reason"] == "held_write"
    labels_recorded.assert_not_awaited()


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_copy_stored_in_the_shadow_is_refused_while_a_write_is_held_to_its_key(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A `memory.copy_to` or `memory.cross_promote` whose label stores the copy in the derived
    shadow supersedes no write held to the target's key, so it answers 409 `held_write`, as a
    labelled memory.set does, before it records its label's entries. The held writes are
    read under the target, at the copy's identity. A copy stored in the target, which
    supersedes them, reads none; on ClickHouse nothing is read."""
    asked: list[Any] = []

    async def _held_keys(identity: Any, keys: Sequence[str]) -> set[str]:
        asked.append((identity, list(keys)))
        return set(keys)

    recorded = AsyncMock()
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_held, "held_keys", _held_keys)
    monkeypatch.setattr(
        copy_ops.labels, "key_pair", AsyncMock(return_value=Pair(served=None, hidden=(), live=()))
    )
    monkeypatch.setattr(copy_ops.labels, "record_write", recorded)
    monkeypatch.setattr(copy_ops, "_refuse_locked_or_pinned", AsyncMock())
    monkeypatch.setattr(copy_ops, "request_scope", lambda: None)

    async def copy(label: LabelSet | None) -> dict[str, Any]:
        row, _ = await copy_ops._shared_row(
            _head(namespace="src"),
            label,
            "-",
            org="o",
            namespace="n",
            agent="a",
            memory_key="k",
            memory_id=str(uuid.uuid4()),
            version=1,
            value='"v"',
            from_memory_id=None,
            from_namespace="src",
            actor="human:x",
            op="memory.copy_to",
            ch=None,
        )
        return row

    assert (await copy(None))["namespace"] == "n"
    assert asked == []
    labelled = LabelSet(("p#0",), (), "bot", "agent")
    if not postgres:
        assert (await copy(labelled))["namespace"] == naming.shadow_of("n")
        assert asked == []
        recorded.assert_awaited_once()
        return
    with pytest.raises(PreconditionFailedError) as refused:
        await copy(labelled)
    assert refused.value.extra["reason"] == "held_write"
    assert asked == [(("o", "n", "a", "-", "-"), ["k"])]
    recorded.assert_not_awaited()


async def test_rows_written_over_their_heads_pass_carry_held_to_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`insert_versions_over_heads` passes `carry_held` on to the commit, off by default."""
    sent: list[bool] = []

    async def _commit(rows: Any, **kw: Any) -> Any:
        sent.append(kw["carry_held"])
        return types.SimpleNamespace(rows=rows)

    async def _publish(*_: Any, **__: Any) -> None:
        raise pg_lease.PublicationPending()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _publish)
    row = memory_repo.build_memory_version_row(_head())
    await lifecycle.insert_versions_over_heads([row], [_head()], ch=None, carry_held=True)
    await lifecycle.insert_versions_over_heads([row], [_head()], ch=None)
    assert sent == [True, False]


async def test_an_attestation_carries_the_held_writes_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attestation keeps the head's value, whatever hash the head stored, so the writes
    held over the head keep their base."""
    seen: dict[str, Any] = {}

    async def _insert(rows: Any, heads: Any, **kw: Any) -> None:
        seen.update(kw)

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", _insert)
    monkeypatch.setattr(verify, "get_client", lambda: None)
    monkeypatch.setattr(verify, "_schedule_mirror", lambda *_, **__: None)
    await verify.write_attestation(_head(), actor="human:a", verified_at=None, sha="0" * 64, via="")
    assert seen["carry_held"] is True


@pytest.mark.parametrize("entries", [(), ("p#0",)], ids=["plain", "labelled"])
async def test_a_copy_rule_leaves_a_key_a_write_is_held_to(
    monkeypatch: pytest.MonkeyPatch, entries: tuple[str, ...]
) -> None:
    """A copy is refused while a live row holds its key, and so while a write is held to
    it: the held write counts as written. The writes are read as held under the target,
    where every write is held, also for a labelled copy, which goes to its derived shadow."""
    src = _head(namespace="src", agent="-")
    asked: list[Any] = []
    inserted: list[Any] = []

    async def _source(*_: Any, **__: Any) -> MemoryRow:
        return src

    async def _label(*_: Any, **__: Any) -> LabelSet:
        return LabelSet(entries, (), "person", "person")

    async def _no_head(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def _held(identity: Any, keys: Sequence[str]) -> set[str]:
        asked.append((identity, list(keys)))
        return set(keys)

    async def _insert(rows: Any, *_: Any, **__: Any) -> int:
        inserted.extend(rows)
        return len(rows)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(memory_repo, "get_by_key", _source)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", _no_head)
    monkeypatch.setattr(pg_held, "held_keys", _held)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", _insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", _no_head)
    monkeypatch.setattr("server.memory.app.labels.label_for_copy", _label)
    out = await copy_ops.copy_one(
        src,
        namespace="n",
        origin="copy_rule:r@1",
        selects=lambda _: True,
        scope=WHOLE_NAMESPACE,
        actor="human:alice",
        audit_actor="human:alice",
        trigger="request",
        now=datetime(2026, 9, 24),
        ch=None,
    )
    assert (out.status, out.reason) == ("refused", "collision")
    assert asked == [(("o", "n", "-", "-", "-"), ["k"])] and inserted == []


async def test_a_copy_rule_collides_at_a_key_a_write_is_held_to_under_any_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview and a run share the evaluation: a write held to a key under another
    identity than the copy's takes the key, as a live row there does, and the other key is
    still written."""
    sources = [_head(memory_id=f"m-{k}", memory_key=k) for k in ("k", "j")]
    asked: list[Any] = []

    @contextlib.asynccontextmanager
    async def _published(*_: Any) -> Any:
        yield

    async def _candidates(*_: Any, **__: Any) -> list[MemoryRow]:
        return sources

    async def _current(read: list[MemoryRow], _still: Any) -> list[MemoryRow]:
        return read

    async def _no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    async def _copies(*_: Any, **__: Any) -> dict[str, Any]:
        return {"pending": 0, "stopped": 0, "stopped_rows": []}

    async def _held(org: str, namespace: str, keys: list[str]) -> list[dict[str, str]]:
        asked.append((org, namespace, keys))
        return [{"agent": "ops", "user_id": "u1", "session_id": "-", "memory_key": "k"}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", _published)
    monkeypatch.setattr(copy_rules.repo, "candidates", _candidates)
    monkeypatch.setattr(copy_rules.repo, "copies", _copies)
    monkeypatch.setattr(memory_repo, "current_heads", _current)
    monkeypatch.setattr(memory_repo, "rows_at_keys", _no_rows)
    monkeypatch.setattr(pg_held, "writes_held_to", _held)
    judged = await copy_rules._evaluate(
        "o",
        "dest",
        "r",
        "n",
        CopyRuleConditions.model_validate({"tags_all": ["runbook"]}),
        dry_run=True,
        scope=WHOLE_NAMESPACE,
        now=datetime(2026, 9, 24),
        ch=None,
    )
    assert [(o.status, o.reason) for o in judged.outcomes] == [
        ("refused", "collision"),
        ("would_apply", ""),
    ]
    assert asked == [("o", "dest", ["k", "j"])]


@pytest.mark.parametrize(
    ("postgres", "stored_apart", "replay"),
    [(True, True, False), (True, True, True), (True, False, False), (False, True, False)],
    ids=["shadow", "replay", "target", "clickhouse"],
)
async def test_a_set_stored_in_the_shadow_answers_409_while_a_write_is_held_to_its_key(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, stored_apart: bool, replay: bool
) -> None:
    """A labelled memory.set is stored in the derived shadow, as the key's version under
    either name: a write held to the target's key, sent before it, would commit over it
    once admitted, so it answers 409 `held_write`, as a conditional write does. The replay
    of a held set, held only as its row stayed in the target (`hold_set`), meets its own
    hold there and answers the same, which its admission records as `refused`: no later
    write need have put the version it is now served in the shadow. A set stored in the
    target supersedes that write in its commit, and reads nothing; on ClickHouse nothing is
    read."""
    asked: list[Any] = []

    async def _held(identity: Any, keys: Sequence[str]) -> set[str]:
        asked.append((identity, list(keys)))
        return set(keys)

    async def _prepared(_w: Any) -> None:
        return None

    def _past_the_refusals(*_: Any) -> bool:
        raise _Stop

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_held, "held_keys", _held)
    monkeypatch.setattr(write_mod, "_set_prepare_value", _prepared)
    monkeypatch.setattr(write_mod, "is_embedded", _past_the_refusals)
    label = LabelSet(("r1#0",), (), "bot", "agent") if stored_apart else None
    body = _input()
    body._label = label
    ticket = types.SimpleNamespace(operation="memory.set", key=identity_key(body))
    monkeypatch.setattr(pg_held_admission, "unrecorded_ticket", lambda: ticket if replay else None)
    w = set_commit._SetWrite(
        input=body,
        version=1,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value='"the dog is Biscuit"',
        label=label,
    )
    if postgres and stored_apart:
        with pytest.raises(PreconditionFailedError) as refused:
            await write_mod._set_decided(w, None, None, None, review="")
        assert refused.value.extra["reason"] == "held_write"
        assert w.stored_in == naming.shadow_of("n")
        assert asked == [(("o", "n", "a", "-", "-"), ["k"])]  # the writes held to the target
    else:
        with pytest.raises(_Stop):
            await write_mod._set_decided(w, None, None, None, review="")
        assert asked == []


async def test_an_amendment_reads_no_held_write_in_the_shadow_or_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no condition, an amendment's commit carries the writes held to its key in the
    target (its top row is the head's memory at its value), so one held there commits over
    it once admitted; in the shadow too, so it reads no held write in either."""
    asked: list[Any] = []
    head = _head(namespace=naming.shadow_of("n"))

    async def _held(identity: Any, keys: Sequence[str]) -> set[str]:
        asked.append((identity, list(keys)))
        return set(keys)

    async def _one(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"memory_id": str(head.memory_id)}]

    async def _by_id(*_a: Any, **_k: Any) -> MemoryRow:
        return head

    def _past_the_refusals(*_a: Any) -> Any:
        raise _Stop

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "held_keys", _held)
    monkeypatch.setattr(amend, "get_client", lambda: None)
    monkeypatch.setattr(amend, "live_rows_for_key", _one)
    monkeypatch.setattr(memory_repo, "get_by_id", _by_id)
    monkeypatch.setattr(amend, "_span", _past_the_refusals)
    body = MemoryAmendInput(
        org="o",
        namespace="n",
        memory_key="k",
        value="v",
        valid_from=datetime(2026, 1, 1),
        valid_to=datetime(2026, 2, 1),
    )
    with pytest.raises(_Stop):
        await amend.handle_memory_amend(body)
    head = _head()
    with pytest.raises(_Stop):
        await amend.handle_memory_amend(body)
    assert asked == []


async def test_a_conditional_write_answers_409_while_a_write_is_held_to_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committed first, a held write could fail an `if_match_sha256`, which cannot be
    judged before its verdict: a conditional memory.set, and a conditional revision
    (memory.update_by_id, memory.amend), answers 409 `held_write` while a write is held to
    its key under its identity. Without a condition, or on ClickHouse, nothing is read."""
    asked: list[Any] = []
    held = {"k"}

    async def _held(identity: Any, keys: Sequence[str]) -> set[str]:
        asked.append((identity, list(keys)))
        return held & set(keys)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "held_keys", _held)
    w = set_commit._SetWrite(
        input=_input(if_match_sha256="absent"),
        version=1,
        retyped_from="",
        existing=None,
        expires_at=None,
        head=None,
        memory_row={},
        restated=False,
    )
    head = _head(user_id="u1")
    matching = types.SimpleNamespace(if_match_sha256=update.served_content_sha256(head.value))
    with pytest.raises(PreconditionFailedError) as refused:
        await write_mod._set_check_if_match(w)
    assert refused.value.extra["reason"] == "held_write"
    with pytest.raises(PreconditionFailedError) as refused:
        await update.check_update_precondition(matching, head)
    assert refused.value.extra["reason"] == "held_write"
    assert asked == [(("o", "n", "a", "-", "-"), ["k"]), (("o", "n", "a", "u1", "-"), ["k"])]
    held.clear()  # nothing held: the condition alone decides
    await write_mod._set_check_if_match(w)
    await update.check_update_precondition(matching, head)
    asked.clear()
    held.add("k")
    w.input = _input()
    await write_mod._set_check_if_match(w)
    await update.check_update_precondition(types.SimpleNamespace(if_match_sha256=None), head)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    w.input = _input(if_match_sha256="absent")
    await write_mod._set_check_if_match(w)
    assert asked == []


async def test_a_revisions_first_checks_refuse_a_condition_over_held_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checks a revision runs first, which a share's dry run runs alone
    (`update._refuse_unrevisable`), refuse a conditional revision while a write is held to
    its key, as its write would; a pipeline's revision carries the held writes instead."""

    async def _held(identity: Any, keys: Sequence[str]) -> set[str]:
        return set(keys)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "held_keys", _held)
    head = _head(user_id="u1")
    matching = types.SimpleNamespace(if_match_sha256=update.served_content_sha256(head.value))
    with pytest.raises(PreconditionFailedError) as refused:
        await update._refuse_unrevisable(matching, head, op="memory.update_by_id")
    assert refused.value.extra["reason"] == "held_write"
    await update._refuse_unrevisable(matching, head, op="memory.update_by_id", pipeline=True)


@pytest.mark.parametrize("held", [True, False], ids=["held", "decided since"])
async def test_a_person_erasure_s_delete_of_held_writes_takes_their_users_locks_first(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """The delete takes the admission locks of each user whose writes it deletes, as a
    forget takes them, before it locks a held write: a commit that admits or carries one
    holds its user's lock until it ends and locks the key's held writes in its own order,
    so the two never wait on each other's held writes. When the read finds none still held
    (they were decided since), nothing is locked: the read's `verdict = 'held'` is pinned
    by the integration test of `erase`."""
    sent: list[str] = []
    scopes = [{"org": "o", "namespace": "n", "user_id": "u"}]
    scopes.append({"org": "o", "namespace": "m", "user_id": "v"})
    locked: list[tuple[Any, bool]] = []

    async def _scopes(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append("scopes")
        return scopes if held else []

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append("delete" if sql == pg_held._ERASE_HELD else sql)
            return [{"held_id": args[1][0]}]

    async def _lock(conn: Any, rows: Any, *, forgetting: bool = False, **_: Any) -> None:
        sent.append("lock")
        locked.append((rows, forgetting))

    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        yield _Conn()

    monkeypatch.setattr(pg, "fetch", _scopes)
    monkeypatch.setattr(pg, "transaction", _transaction)
    monkeypatch.setattr(refusals, "lock_postgres", _lock)
    assert await pg_held.erase("o", [str(uuid.uuid4()), str(uuid.uuid4())]) == int(held)
    assert sent == (["scopes", "lock", "delete"] if held else ["scopes"])
    assert locked == ([(scopes, True)] if held else [])


def test_the_statements_that_lock_several_held_writes_take_them_in_one_order() -> None:
    """A redaction shares no earlier lock with a forget or a clear: each locks the held
    writes it changes in `(org, held_id)` order, so they cannot deadlock on two writes of one
    key."""
    statements = (
        pg_held.SUPERSEDE_HELD,
        pg_held.FORGET_HELD,
        pg_held.REFUSE_REDACTED_HELD,
        pg_held._CLEAR_HELD,
    )
    for sql in statements:
        assert "ORDER BY h.org, h.held_id FOR UPDATE OF h" in " ".join(sql.split())


def test_a_verdict_takes_the_time_it_is_decided() -> None:
    """A delete, a clear or a redaction that waited on a lock decides writes held while it
    waited: stamped with its transaction's start, `now()`, their verdict would come before
    their hold. No statement of the stores that decide held writes stamps `now()`."""
    for sql in (pg_held.SUPERSEDE_HELD, pg_held.FORGET_HELD, pg_held.REFUSE_REDACTED_HELD):
        assert "verdict_at = clock_timestamp()" in sql
    assert "verdict_at = clock_timestamp()" in pg_held._CLEAR_HELD
    for module in (pg_memory, pg_held, pg_held_admission):
        assert "verdict_at = now()" not in inspect.getsource(module)


def test_a_verdict_clears_the_writer_with_the_request() -> None:
    """A user erasure leaves a write the user held to another user's key, and its verdict
    row outlives the hold, so a verdict clears the writer with the request, the claims and
    the label."""
    statements = (
        pg_held.SUPERSEDE_HELD,
        pg_held.FORGET_HELD,
        pg_held.REFUSE_REDACTED_HELD,
        pg_held._CLEAR_HELD,
    )
    for sql in statements:
        assert "request = '{}', principal = '{}', actor = '', label = NULL" in sql


def test_a_redaction_compares_the_key_in_the_order_it_passes_it() -> None:
    """`redact` passes the redacted version's key as an `IdentityKey`, so the statement that
    refuses its held writes compares the columns in that order: two of them swapped would
    miss the key's writes of the redacted text."""
    columns = ", ".join(f"h.{c}" for c in IDENTITY_COLUMNS)
    sql = " ".join(pg_held.REFUSE_REDACTED_HELD.split())
    assert f"WHERE ({columns}) = ($1, $2, $3, $4, $5, $6)" in sql


_REDACTED_ID = "00000000-0000-0000-0000-000000000001"


async def _held_refusals_redacting_v3(
    monkeypatch: pytest.MonkeyPatch, delivered: list[Version], live: Version | None = None
) -> list[tuple[Any, ...]]:
    """The hashes `pg_memory.redact` refuses the key's held writes by when it redacts
    version 3 of `_head`'s key, which the journal does not hold: ClickHouse holds
    `delivered`, and the key's live head is version `live` of the memory, or there is none."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    heads: list[dict[str, Any]] = []
    if live:
        head = _head(memory_id=_REDACTED_ID, version=live.version)
        stored = pg_memory.encode_row(head.model_dump())
        sealed_head = {**stored, "row": sealed(stored), "content_key": CONTENT_KEY}
        heads.append({**sealed_head, "content_sha256": live.content_sha256})

    class _Conn:
        async def fetch(self, sql: str, *_args: Any) -> list[Any]:
            if sql.endswith("FOR UPDATE OF c"):
                return heads
            return []  # no journal row, no delivery

        async def execute(self, sql: str, *args: Any) -> str:
            sent.append((sql, args))
            return "OK"

    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        yield _Conn()

    async def _no_jobs(*_a: Any) -> list[float]:
        return []

    monkeypatch.setattr(pg, "transaction", _transaction)
    monkeypatch.setattr(pg_memory.jobs, "scrub_memory", _no_jobs)
    await pg_memory.redact(
        ("o", "n", "a", "-", "-", "k"),
        _REDACTED_ID,
        3,
        when=datetime(2030, 1, 1, tzinfo=UTC),
        reason_blob="r",
        head=(_REDACTED_ID, live.version) if live else None,
        delivered=delivered,
        profiles=[],
    )
    return [args[6:] for sql, args in sent if sql == pg_held.REFUSE_REDACTED_HELD]


@pytest.mark.parametrize(
    ("delivered", "refused"),
    [([Version(3, "c3")], [("c3",)]), ([Version(4, "c4")], [])],
)
async def test_a_redaction_past_the_journal_refuses_by_the_hash_clickhouse_holds(
    monkeypatch: pytest.MonkeyPatch, delivered: list[Version], refused: list[tuple[str]]
) -> None:
    """A redacted version past the journal's horizon has no journal row: the key's held
    writes are refused by the hash of ClickHouse's copy (`delivered`), and nothing is
    refused when neither holds the version."""
    assert await _held_refusals_redacting_v3(monkeypatch, delivered) == refused


@pytest.mark.parametrize(("live", "refused"), [("c3", []), ("c5", [("c3",)])])
async def test_a_redaction_refuses_no_held_write_of_text_the_live_head_still_holds(
    monkeypatch: pytest.MonkeyPatch, live: str, refused: list[tuple[str]]
) -> None:
    """A later version that restates the redacted text, not as a copy, keeps it live: a held
    write of it stands, as the text's shared copies do (`pg_memory._redact_shared`)."""
    delivered = [Version(3, "c3"), Version(4, "c4"), Version(5, live)]
    head = Version(5, live)
    assert await _held_refusals_redacting_v3(monkeypatch, delivered, head) == refused


def test_a_redaction_and_an_erasure_page_take_the_held_writes_after_the_shared_heads() -> None:
    redact = inspect.getsource(pg_memory.redact)
    page = inspect.getsource(steps_pg._erase_page)
    assert redact.index("_redact_shared(") < redact.index("REFUSE_REDACTED_HELD")
    assert page.index("_erase_shared(") < page.index("_erase_page_held_writes(")


# Postgres's time, as a clear's connection reads it, and this replica's, behind it.
_PG_NOW = datetime(2026, 3, 1, 10, 2, 30, 123456, tzinfo=UTC)
_REPLICA_NOW = datetime(2026, 3, 1, 10, 2, 29, 400000)


async def _pg_now(*_args: Any) -> datetime:
    """`pg_held._holds_ended`, with no hold in flight: Postgres's time."""
    return _PG_NOW


async def test_a_clear_reads_its_bound_once_the_holds_in_flight_have_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear's bound is Postgres's time, read in a transaction of its own once it holds
    the namespace's generation row alone (made at 0, as a hold makes it), which a hold
    shares until it ends: every write held before the bound is committed when the clear
    reads. That transaction ends before the clear's, whose users' locks a hold takes before
    the row. Its replay reads no time: its bound is the one the record names."""
    transactions: list[list[Any]] = []
    monkeypatch.setattr(pg_held, "naive_utc_now", lambda: _REPLICA_NOW)

    class Conn:
        def __init__(self) -> None:
            transactions.append([])

        async def execute(self, sql: str, *args: Any) -> None:
            transactions[-1].append((sql, *args))

        async def fetchval(self, sql: str) -> datetime:
            transactions[-1].append(sql)
            return _PG_NOW

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            transactions[-1].append((sql, args[4]))
            return []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(settings, "pg_commit_lock_timeout_ms", 1500)
    assert await pg_held.clear("o", "n", "u", None, rule=frozenset()) == (_PG_NOW, _REPLICA_NOW)
    generation = "FROM loom.scope_generations WHERE org = $1 AND scope = $2"
    assert transactions == [
        [
            ("SET LOCAL lock_timeout = 1500",),
            (
                "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 0) "
                "ON CONFLICT (org, scope) DO NOTHING",
                "o",
                "n",
            ),
            (f"SELECT 1 {generation} FOR UPDATE", "o", "n"),
            "SELECT clock_timestamp()",
        ],
        [(pg_held._CLEARED_USERS, _PG_NOW)],
    ]
    transactions.clear()
    before = datetime(2026, 3, 1, 10, 1, tzinfo=UTC)
    cleared = await pg_held.clear("o", "n", "u", None, before, rule=frozenset())
    assert cleared == (before, _REPLICA_NOW)
    assert transactions == [[(pg_held._CLEARED_USERS, before)]]


async def test_a_clear_takes_each_users_lock_alone_before_it_supersedes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a forget does: a write of that user checking the refusals waits for the clear's,
    so it never commits text the clear refuses. It reads the time it weighs locks at once
    it holds them. Both its statements read undecided writes only: a clear never decides a
    write again."""
    steps: list[Any] = []
    sent: list[str] = []

    def replica_now() -> datetime:
        steps.append("now")
        return _REPLICA_NOW

    class Conn:
        async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
            sent.append(sql)
            if sql == pg_held._CLEAR_HELD:
                steps.append("supersede")
                return []
            return [{"user_id": "u"}, {"user_id": "v"}]

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def lock(_conn: Any, rows: Any, **kw: Any) -> None:
        steps.append(([r["user_id"] for r in rows], kw))

    async def record(_conn: Any, _rows: Any) -> None:
        return None

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_held, "_holds_ended", _pg_now)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "record_postgres", record)
    monkeypatch.setattr(pg_held, "naive_utc_now", replica_now)
    await pg_held.clear("o", "n", None, None, rule=frozenset())
    assert steps == [(["u", "v"], {"forgetting": True}), "now", "supersede"]
    assert sent == [pg_held._CLEARED_USERS, pg_held._CLEAR_HELD]
    assert all("h.verdict = 'held' AND" in sql for sql in sent)


async def test_a_clear_that_finds_nothing_held_still_answers_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No user with a write held before the bound: the clear takes no lock and supersedes
    nothing, yet still returns Postgres's time and this replica's for `memory.clear` to
    record."""
    sent: list[str] = []

    class Conn:
        async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
            sent.append(sql)
            return []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def unreachable(*_args: Any, **_kw: Any) -> None:
        raise AssertionError("a clear with no held user took a lock or recorded a refusal")

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_held, "_holds_ended", _pg_now)
    monkeypatch.setattr(refusals, "lock_postgres", unreachable)
    monkeypatch.setattr(refusals, "record_postgres", unreachable)
    monkeypatch.setattr(pg_held, "naive_utc_now", lambda: _REPLICA_NOW)
    assert await pg_held.clear("o", "n", "u", None, rule=frozenset()) == (_PG_NOW, _REPLICA_NOW)
    assert sent == [pg_held._CLEARED_USERS]


@pytest.mark.parametrize(
    ("before", "locks_at", "bound", "weighed", "locks_second"),
    [
        # This replica's clock behind Postgres's: a lock is weighed by its own.
        (None, None, _PG_NOW, _REPLICA_NOW, datetime(2026, 3, 1, 10, 2, 29)),
        (
            datetime(2026, 3, 1, 10, 1),
            datetime(2026, 3, 1, 10, 0, 59, 500000),
            datetime(2026, 3, 1, 10, 1, tzinfo=UTC),
            datetime(2026, 3, 1, 10, 0, 59, 500000),
            datetime(2026, 3, 1, 10, 0, 59),
        ),
    ],
    ids=["a clear", "its replay"],
)
async def test_a_clear_supersedes_the_writes_held_before_its_bound(
    before: datetime | None,
    locks_at: datetime | None,
    bound: datetime,
    weighed: datetime,
    locks_second: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear supersedes the writes held before Postgres's time, which stamps `held_at`,
    read once the holds in flight have ended (`_holds_ended`), and returns it for its
    record; its replay (`loom reconcile`) those held before the time the record names, a
    naive one taken as UTC (asyncpg would take it as local time). A head's lock is weighed
    at this replica's second once the clear holds its users' locks, a time it returns for
    its record to name and no later than its tombstones weigh theirs, or at the second the
    replay names, at which the replay's tombstones weigh theirs
    (`lifecycle.bulk_tombstone_scope`)."""
    bound_to: list[Any] = []
    locks: list[Any] = []

    async def holds_ended(*args: Any) -> datetime:
        assert (args, before) == (("o", "n"), None)
        return _PG_NOW

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            bound_to.append(args[4])
            if sql == pg_held._CLEAR_HELD:
                locks.append(args[9])
                return []
            return [{"user_id": "u"}]

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def nothing(*_args: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_held, "_holds_ended", holds_ended)
    monkeypatch.setattr(refusals, "lock_postgres", nothing)
    monkeypatch.setattr(refusals, "record_postgres", nothing)
    monkeypatch.setattr(pg_held, "naive_utc_now", lambda: _REPLICA_NOW)
    cleared = await pg_held.clear("o", "n", None, None, before, rule=frozenset(), locks_at=locks_at)
    assert cleared == (bound, weighed)
    assert bound_to == [bound, bound]
    assert locks == [locks_second]
    assert "h.held_at < $5::timestamptz" in pg_held._CLEARED
    assert "(c.row->>'lock_until')::timestamp > $10::timestamp)" in pg_held._LOCKED_HEAD


async def test_a_clear_leaves_out_the_writes_held_to_the_memories_the_rule_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the namespace's rule judges the call, a clear reads, after its users' locks, the
    live heads of the keys its writes are held to, and leaves the writes held to a protected
    one: their keys reach its statement as four columns (agent, user, session, memory key).
    Under no rule it reads no head and sends four empty ones."""
    steps: list[Any] = []
    sent: dict[str, Any] = {}
    heads = [
        projection_row(org="o", namespace="n", agent="a", user_id="u", memory_key="k", pinned=1),
        projection_row(org="o", namespace="n", agent="b", user_id="u", memory_key="j"),
        projection_row(
            org="o", namespace="n", agent="b", user_id="u", session_id="s", memory_key="i", pinned=1
        ),
    ]

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            if pg_held._HELD_HEAD in sql:
                steps.append(("heads", args))
                return heads
            sent[sql] = args
            return [] if sql == pg_held._CLEAR_HELD else [{"user_id": "u"}]

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def lock(*_args: Any, **_kw: Any) -> None:
        steps.append("locked")

    async def nothing(*_args: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_held, "_holds_ended", _pg_now)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "record_postgres", nothing)
    monkeypatch.setattr(pg_memory, "decode_head", lambda record: record)
    await pg_held.clear("o", "n", "u", None, rule=frozenset({("o", "n")}))
    assert steps == ["locked", ("heads", ("o", "n", ["u"], None, _PG_NOW))]
    # The heads read are the live ones of the keys the writes it supersedes are held to.
    assert pg_held._HELD_HEAD.startswith("c.row->>'tombstoned_at' IS NULL AND ")
    held_keys = (
        "(c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key) IN (SELECT "
        "h.org, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key FROM "
        f"loom.memory_held_writes h WHERE {pg_held._CLEARED} AND h.user_id = ANY($3::text[]))"
    )
    assert " ".join(pg_held._HELD_HEAD.split()).endswith(held_keys)
    assert sent[pg_held._CLEAR_HELD][5:9] == (["a", "b"], ["u", "u"], ["-", "s"], ["k", "i"])
    steps.clear()
    await pg_held.clear("o", "n", "u", None, rule=frozenset())
    assert steps == ["locked"]
    assert sent[pg_held._CLEAR_HELD][5:9] == ([], [], [], [])
    assert "(h.agent, h.user_id, h.session_id, h.memory_key) NOT IN (" in pg_held._CLEAR_HELD


@pytest.mark.parametrize("user_id", ["u", None])
async def test_the_sweeps_try_locks_are_the_ones_an_erasure_page_holds_alone(
    user_id: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`try_lock_unerased` tries the names a writer tries (`lock_postgres`), which an
    erasure page takes exclusively: a user erasure's `user_erasure` lock, a namespace
    erasure's namespace lock. Another user's writes in another namespace stay sweepable."""
    held: list[str] = []
    tried: list[list[str]] = []
    steps: list[str] = []

    async def _advisory(conn: Any, name: str, *, exclusive: bool) -> None:
        if exclusive:
            held.append(name)

    class Savepoint:
        async def start(self) -> None:
            steps.append("start")

        async def commit(self) -> None:
            steps.append("kept")

        async def rollback(self) -> None:
            steps.append("given back")

    class Conn:
        def transaction(self) -> Savepoint:
            return Savepoint()

        async def fetchval(self, sql: str, names: list[str]) -> bool:
            tried.append(names)
            steps.append("try")
            return not set(names) & set(held)

    monkeypatch.setattr(refusals, "_advisory_lock", _advisory)
    await refusals.lock_erasure(Conn(), "o", user_id)
    if user_id is None:
        await refusals.lock_namespaces(Conn(), "o", ["n"])
    assert await refusals.try_lock_unerased(Conn(), "o", "n", "u") is False
    assert await refusals.try_lock_unerased(Conn(), "o", "n2", "u2") is True
    # Each try runs in a savepoint: a miss rolls it back, giving back the lock it may have got.
    assert steps == ["start", "try", "given back", "start", "try", "kept"]
    writer: list[list[str]] = []

    class Writer:
        async def fetchval(self, sql: str, names: list[str]) -> bool:
            writer.append(names)
            return True

        async def execute(self, sql: str, *args: Any) -> None:
            return None

    await refusals.lock_postgres(Writer(), [{"org": "o", "namespace": "n", "user_id": "u"}])
    assert writer == [tried[0]]


async def test_the_erasure_sweep_locks_the_scopes_first_and_leaves_an_erased_users_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep takes the writer locks of the scopes it read before it locks a held write,
    as a commit does, skipping the rows another statement holds; the writes of a scope an
    erasure page holds (`try_lock_unerased`: its namespace's or its user's lock) are left,
    and the others are swept. A user erasure's page holds its cut's namespaces too, so
    another user's writes there are swept once that page ends."""
    steps: list[Any] = []
    swept = {"org": "o", "namespace": "n", "user_id": "u1", "held_id": uuid.uuid4()}
    erased = {"org": "o", "namespace": "n", "user_id": "u2", "held_id": uuid.uuid4()}

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            if "FOR UPDATE" not in sql:
                steps.append("read")
                return [swept, erased]
            assert "FOR UPDATE OF h SKIP LOCKED" in sql
            steps.append(("lock rows", args[-1]))
            return []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def unerased(conn: Any, org: str, namespace: str, user_id: str) -> bool:
        return user_id != "u2"

    async def lock(conn: Any, rows: Any, **kw: Any) -> None:
        steps.append(("lock scopes", list(rows)))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "try_lock_unerased", unerased)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    assert await pg_held_admission.sweep_erased(10) == (0, "")
    assert steps == ["read", ("lock scopes", [swept]), ("lock rows", [swept["held_id"]])]


def test_the_ledger_reads_leave_out_exactly_the_erasures_that_reach_no_held_write() -> None:
    """The admission's read of the erasure ledger and the sweep's pairs skip the session
    erasures, whose scopes reach no held write, and the speaker erasures, whose step judges
    the writes held to the keys it erases (a speaker's stored scope can be large), and read
    every other kind."""
    skipped = "scope_type NOT IN ('session', 'speaker')"
    assert skipped in pg_held_admission._ERASURES_SINCE
    assert skipped in pg_held_admission._PAIRS
    for scope_type in get_args(ScopeType):
        erasure = held_domain.Erasure(scope_type, "n", None)
        reaches = held_domain.covers(erasure, namespace="n", user_id="n")
        assert reaches is (scope_type not in ("session", "speaker")), scope_type


async def test_a_full_sweep_page_moves_the_cursor_past_its_last_pair_and_reads_every_pair(
    monkeypatch: pytest.MonkeyPatch, pooled_guard: Callable[[Any], Any]
) -> None:
    """A full page answers a cursor past its last pair (when it was held, the write, the
    erasure), and the writes it deletes have their text refused under every erasure that
    covers them, those whose pairs fall past the page included, in Postgres and in the
    refusal twin before the delete and the commit, which runs on the erasure fence's path.
    A pair `covers` rejects (a list that leaves the namespace out, which the SQL keeps when
    Postgres cannot read it) deletes and refuses nothing."""
    held_at = datetime(2030, 1, 1, tzinfo=UTC)
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    by_namespace, by_user, by_list = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def pair(held_id: uuid.UUID, erasure: uuid.UUID, scope_type: str, value: str) -> Any:
        return {
            "org": "o",
            "namespace": "n",
            "user_id": "u",
            "held_id": held_id,
            "held_at": held_at,
            "erasure_id": erasure,
            "scope_type": scope_type,
            "scope_value": value,
        }

    page = [
        pair(first, by_namespace, "namespace", "n"),
        pair(second, by_namespace, "namespace", "n"),
    ]
    every = [
        *page,
        pair(second, by_user, "user_id", "u"),
        pair(third, by_list, "namespace_list", '["other"]'),
    ]

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            if "FOR UPDATE" in sql:
                return every
            return page

        async def execute(self, sql: str, *args: Any) -> None:
            if sql.startswith("DELETE"):
                events.append(("delete", args[1]))
                scopes.append(governance_journal.scope_tables())
            elif sql.startswith("SET LOCAL idle_in_transaction_session_timeout"):
                events.append(sql)

    events: list[Any] = []
    scopes: list[frozenset[str]] = []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield pooled_guard(Conn())
        events.append("commit")

    async def unerased(conn: Any, org: str, namespace: str, user_id: str) -> bool:
        return True

    async def lock(conn: Any, rows: Any, **kw: Any) -> None:
        return None

    recorded: list[Any] = []

    async def record(conn: Any, texts: Any, *, scope_kind: str, scope_value: Any) -> Any:
        recorded.append((scope_kind, scope_value, texts))
        return [(scope_kind, text) for text in texts]

    async def twin(_ch: Any, rows: Any) -> None:
        events.append(rows)

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "try_lock_unerased", unerased)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "held_text_rows", lambda rs: [r["held_id"] for r in rs])
    monkeypatch.setattr(refusals, "record_postgres", record)
    monkeypatch.setattr(refusals, "insert_clickhouse", twin)
    monkeypatch.setattr(pg_held_admission, "get_client", lambda: None)
    erased, cursor = await pg_held_admission.sweep_erased(2)
    assert erased == 2
    assert cursor == f"{held_at.isoformat()}|{second}|{by_namespace}"
    assert recorded == [("namespace", None, [first, second]), ("user_id", "u", [second])]
    idle = f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_ms(writes=1)}"
    assert events == [
        idle,
        [("namespace", first), ("namespace", second)],
        idle,
        [("user_id", second)],
        ("delete", [first, second]),
        "commit",
    ]
    assert scopes == [governance_journal.REMOVAL_PATHS["erasure.fence"].tables]
    assert governance_journal.bypasses() == []


async def test_an_admissions_drop_refuses_its_text_in_postgres_and_the_twin_before_it_commits(
    monkeypatch: pytest.MonkeyPatch, pooled_guard: Callable[[Any], Any]
) -> None:
    """A write an erasure drops at its admission is deleted, on the drop's own path, and its
    text refused under the erasure, in Postgres and then in the refusal twin, before the
    transaction commits, which may idle while the twin insert runs."""
    ticket = pg_held_admission.Ticket(
        org="o",
        held_id=str(uuid.uuid4()),
        key=("o", "n", "a", "u", "-", "k"),
        operation="memory.set",
        request={"value": "v"},
        principal={},
        run_id="",
        transport="",
        label=None,
        revises=None,
        held_at=datetime(2030, 1, 1, tzinfo=UTC),
        lease_token=1,
    )
    erasure = held_domain.Erasure("user_id", "u", datetime(2030, 1, 2, tzinfo=UTC))
    events: list[Any] = []

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            assert sql.startswith("DELETE"), sql
            events.append("delete")
            scopes.append(governance_journal.scope_tables())
            return [{"org": "o", "namespace": "n", "user_id": "u", "v": "v"}]

        async def execute(self, sql: str, *args: Any) -> None:
            if sql.startswith("SET LOCAL idle_in_transaction_session_timeout"):
                events.append(sql)

    scopes: list[frozenset[str]] = []

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield pooled_guard(Conn())
        events.append("commit")

    async def locks_held(*_: Any) -> bool:
        return True

    async def base(*_: Any) -> int:
        return 7

    async def judgement(*_: Any) -> Any:
        return "drop", [erasure]

    async def record(conn: Any, texts: Any, *, scope_kind: str, scope_value: Any) -> Any:
        events.append((scope_kind, scope_value, texts))
        return [(scope_kind, text) for text in texts]

    async def twin(_ch: Any, rows: Any) -> None:
        events.append(("twin", rows))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_held_admission, "_hold_locks", locks_held)
    monkeypatch.setattr(pg_held_admission, "_locked", base)
    monkeypatch.setattr(pg_held_admission, "_judgement", judgement)
    monkeypatch.setattr(refusals, "held_text_rows", lambda rs: [r["v"] for r in rs])
    monkeypatch.setattr(refusals, "record_postgres", record)
    monkeypatch.setattr(refusals, "insert_clickhouse", twin)
    monkeypatch.setattr(pg_held_admission, "get_client", lambda: None)
    assert await pg_held_admission.settle(ticket, "drop") == "dropped"
    assert events == [
        "delete",
        f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_ms(writes=1)}",
        ("user_id", "u", ["v"]),
        ("twin", [("user_id", "v")]),
        "commit",
    ]
    assert scopes == [governance_journal.REMOVAL_PATHS["held_admission.drop"].tables]
    assert governance_journal.bypasses() == []


async def test_the_verdict_sweep_deletes_on_the_retention_sweeps_path(
    monkeypatch: pytest.MonkeyPatch, pooled_guard: Callable[[Any], Any]
) -> None:
    """Verdicts past their keep window are deleted on the retention sweep's path."""
    scopes: list[frozenset[str]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        assert sql == pg_held_admission.SWEEP_VERDICTS
        scopes.append(governance_journal.scope_tables())
        return 3

    monkeypatch.setattr(pg, "fetchval", pooled_guard(fetchval))
    assert await pg_held_admission.sweep_verdicts(24, 100) == 3
    assert scopes == [governance_journal.REMOVAL_PATHS["pg.retention_sweep"].tables]


@pytest.mark.parametrize(
    ("sql", "write"),
    [
        (pg_held_admission._LEASE, "UPDATE loom.memory_held_writes"),
        (pg_held_admission.SWEEP_VERDICTS, "DELETE FROM loom.memory_held_writes"),
    ],
    ids=["lease", "verdict_sweep"],
)
def test_a_pass_picks_its_rows_once_and_writes_no_more_than_its_limit(sql: str, write: str) -> None:
    """Fails when the lease's or the verdict sweep's pick (a `LIMIT` locked `FOR UPDATE SKIP
    LOCKED`) is a subquery of its write instead of a materialized CTE. A plan that joins
    such a subquery as the inner side runs it again for each outer row, each run past the
    rows the statement already wrote: on Postgres 16, with a key's older write's row after
    its newer one's, a lease of 1 leased both."""
    pick = sql.index("AS MATERIALIZED (SELECT")
    assert sql.startswith("WITH ")
    assert pick < sql.index(" LIMIT $") < sql.index("FOR UPDATE SKIP LOCKED)") < sql.index(write)
    assert governance_journal.bypasses() == []


async def test_under_the_clickhouse_authority_nothing_is_held_or_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse-only mode: a set or a revision the embedder refused answers its error, a
    get, a held write's status, a clear, its replay (`loom reconcile`), a rollback, a restore
    of a labelled row or an erasure export never reaches Postgres, a delete of a key with no
    head makes its exact and wide lookups only, and neither held-write worker runs, whatever
    the bounds and the admission's switch say."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "pg_held_admission_enabled", True)
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 1000)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 10000)
    # A fleet that would hold, so the authority alone turns holding off.
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)

    async def unreachable(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Postgres read under the ClickHouse authority")

    for name in (
        "hold",
        "newest_held",
        "forget",
        "status",
        "clear",
        "undecided",
        "undecided_keys",
        "writes_held_to",
    ):
        monkeypatch.setattr(pg_held, name, unreachable)
    monkeypatch.setattr(erasure_exports, "export_held_writes", unreachable)
    assert not held_writes.holding()
    error = ProviderUnavailableError()
    with pytest.raises(ProviderUnavailableError) as raised:
        await _hold_set(_input(), error)
    assert raised.value is error
    with pytest.raises(ProviderUnavailableError) as raised:
        await _hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), _head(), error
        )
    assert raised.value is error

    async def get(_input: Any, **_: Any) -> MemoryGetOutput:
        return MemoryGetOutput(found=False)

    monkeypatch.setattr(handlers, "_handle_memory_get", get)
    got = await handlers.handle_memory_get_op(
        MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    )
    assert got.held_version is None
    status = await held_writes.handle_memory_held_status(
        MemoryHeldStatusInput(org="o", held_id="h")
    )
    assert not status.found

    lookups: list[str] = []

    async def no_head(identity: Any, *_: Any, **__: Any) -> None:
        lookups.append(identity.agent)
        return None

    monkeypatch.setattr(handlers.labels, "key_pair", _served(no_head))
    # A delete naming its user: one naming none also reads which user the key is live under.
    gone = await handlers.handle_memory_delete(
        MemoryDeleteInput(org="o", namespace="n", agent="a", user_id="u", memory_key="k")
    )
    assert not gone.found
    assert lookups == ["a", "*"]

    async def tombstones(**_kwargs: Any) -> dict[str, int]:
        return {}

    async def no_subscribers(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(memory_repo, "bulk_tombstone_scope", tombstones)
    monkeypatch.setattr(protection_gate, "of", unreachable)
    monkeypatch.setattr(handlers.webhooks, "subscribers", no_subscribers)
    await handlers.handle_memory_clear(
        MemoryClearInput(org="o", namespace="n", user_id="alice", confirm_subject="alice")
    )
    at = datetime(2026, 3, 1, 10, 1)
    replay = journal_replay._Run(
        "clickhouse", parse_points([at.isoformat()]), apply=True, ch=None, started_at=at
    )
    # A record that names a bound for held writes: the replay's own gate leaves them alone.
    body = {"agent": "*", "user_id": "alice", "session_id": "*", "before": at.isoformat()}
    body["held_before"] = at.isoformat()
    record = journal_replay.Opened(1, "r-1", "memory.clear", "o", "n", at, {"body": body})
    assert await replay.clear(record) == ("applied", "0 memory rows tombstoned")
    await namespace_rollback.refuse_held_writes("o", "n", None)
    labelled = memory_repo.build_memory_version_row(_head(namespace=naming.shadow_of("n")))
    await snapshot_rows.refuse_held_writes("o", "n", [labelled])
    for scope_type, per_user in (("user_id", False), ("speaker", True)):
        export = ErasureExportInput.model_construct(scope_type=scope_type)
        sections = erasure_handlers._export_sections(export, None, None, per_user, None)
        assert "held_writes" not in sections
    running = registry.enabled_worker_names()
    assert "held_admission" not in running and "held_erasure_sweep" not in running


@pytest.mark.parametrize(
    ("postgres", "review"),
    [(True, False), (False, False), (True, True)],
    ids=["postgres", "clickhouse", "a batch of proposals"],
)
async def test_a_bulk_set_reads_its_keys_held_writes_before_their_heads(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, review: bool
) -> None:
    """Under Postgres a bulk_set reads which of its keys a write is held to before it
    reads their heads, so a held write admitted in between is in the heads it reads; under
    the ClickHouse authority it reads no held write, and neither does a batch of proposals,
    whose commit carries them."""
    reads: list[str] = []

    async def held_keys(identity: Any, memory_keys: Any) -> set[str]:
        reads.append("held")
        assert identity == ("o", "n", "a", "-", "-") and memory_keys == ["k", "j"]
        return {"k"}

    async def heads(*_: Any, **__: Any) -> dict[Any, Any]:
        reads.append("heads")
        return {}

    async def no_quota(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_held, "held_keys", held_keys)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(bulk_set.org_quota, "refuse", no_quota)
    entries = [{"memory_key": "k", "value": "v"}, {"memory_key": "j", "value": "w"}]
    input = MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=entries)
    state = _BulkWriteState()
    state.review = review
    await bulk_set._bulk_existing_lookup(None, input, state)
    reads_held = postgres and not review
    assert reads == (["held", "heads"] if reads_held else ["heads"])
    assert state.held_write_keys == ({"k"} if reads_held else set())


@pytest.mark.parametrize("pinned_by", ["", "agent"])
async def test_a_judged_bulk_set_asks_the_rule_for_a_protected_memory_a_write_is_held_to(
    monkeypatch: pytest.MonkeyPatch, pinned_by: str
) -> None:
    """Whose answer tells an entry restating it to leave the held write to its commit's
    carry (`bulk_rows._supersedes_held`); a memory nobody protects asks nothing."""
    asked: list[tuple[str, str]] = []
    key = ("o", "n", "a", "-", "-", "k")
    head = memory_head(org="o", namespace="n", agent="a", memory_key="k", pinned=1)
    head = head.model_copy(update={"pinned_by": pinned_by})

    async def held_keys(*_: Any) -> set[str]:
        return {"k"}

    async def heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {key: head}

    async def no_holders(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def nothing(*_: Any) -> Any:
        return None

    async def of(org: str, namespace: str, **_: Any) -> frozenset[tuple[str, str]]:
        asked.append((org, namespace))
        return frozenset({(org, namespace)})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "held_keys", held_keys)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(bulk_set.conflict_candidates, "pinned_key_holders", no_holders)
    monkeypatch.setattr(bulk_set.org_quota, "refuse", nothing)
    monkeypatch.setattr(bulk_set, "evidence_stored", nothing)
    monkeypatch.setattr(bulk_set, "hold_mark", nothing)
    monkeypatch.setattr(protection_gate, "judges", lambda: True)
    monkeypatch.setattr(protection_gate, "of", of)
    input = MemoryBulkSetInput(
        org="o", namespace="n", agent="a", entries=[{"memory_key": "k", "value": "v"}]
    )
    state = _BulkWriteState()
    await bulk_set._bulk_existing_lookup(None, input, state)
    protected = pinned_by == ""
    assert (state.people_only, asked) == (protected, [("o", "n")] if protected else [])


async def test_a_bulk_set_s_held_keys_are_those_of_its_undecided_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch's keys a write still waiting for its verdict is held to under the batch's
    identity, a decided write's kept verdict none. A key Postgres cannot store is left out
    and the batch's other keys are still read; an identity it cannot store runs no
    statement."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def _fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        sent.append((sql, args))
        return [{"memory_key": "k"}]

    monkeypatch.setattr(pg, "fetch", _fetch)
    assert await pg_held.held_keys(("o", "n", "a", "u", "s"), ["k", "j"]) == {"k"}
    assert await pg_held.held_keys(("o", "n", "a", "u", "s"), ["k", "j\x00"]) == {"k"}
    assert await pg_held.held_keys(("o", "n", "a", "u\x00", "s"), ["k"]) == set()
    [(sql, args), (_, narrowed)] = sent
    assert args == ("o", "n", ["k", "j"], "u", "s", "a")
    assert narrowed == ("o", "n", ["k"], "u", "s", "a")
    assert sql.endswith(" AND verdict = 'held'")


async def test_the_held_writes_to_a_namespaces_keys_are_read_with_identity_type_and_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Undecided writes only, to the keys named, with the identity, type and content hash
    the imports count; a key Postgres cannot store is left out, and a namespace it cannot
    store runs no statement."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    row = {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k"}

    async def _fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        sent.append((sql, args))
        return [row | {"memory_type": "definition"}]

    monkeypatch.setattr(pg, "fetch", _fetch)
    assert await pg_held.writes_held_to("o", "n", ["k", "j\x00"]) == [
        row | {"memory_type": "definition"}
    ]
    assert await pg_held.writes_held_to("o", "n\x00", ["k"]) == []
    [(sql, args)] = sent
    assert args == ("o", "n", ["k"])
    assert "AND verdict = 'held' " in sql and "content_sha256 FROM" in sql
    assert "request->'value'->'steps' IS NOT NULL AS procedure" in sql
    assert sql.endswith("ORDER BY held_at, held_id")  # oldest first: the newest decides


async def test_the_undecided_writes_of_a_namespace_are_counted_and_listed_by_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Undecided writes only, to the keys named (None or empty: any key; a key Postgres
    cannot store has no held write, so keys that are all such count none), counted, or
    their first keys listed in order; a namespace Postgres cannot store runs no statement."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def _fetchval(sql: str, *args: Any) -> int:
        sent.append((sql, args))
        return 0 if args[2] == [] else 2  # an empty $3 matches no key

    async def _fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        sent.append((sql, args))
        return [{"memory_key": "a"}, {"memory_key": "k"}]

    monkeypatch.setattr(pg, "fetchval", _fetchval)
    monkeypatch.setattr(pg, "fetch", _fetch)
    assert await pg_held.undecided("o", "n", ["k", "k\x00"]) == 2
    assert await pg_held.undecided("o", "n", ["k\x00"]) == 0
    assert await pg_held.undecided("o", "n", []) == 2
    assert await pg_held.undecided("o", "n") == 2
    assert await pg_held.undecided("o", "n\x00", ["k"]) == 0
    assert await pg_held.undecided_keys("o", "n", ["k", "k\x00"], 20) == ["a", "k"]
    assert await pg_held.undecided_keys("o", "n", None, 20) == ["a", "k"]
    assert await pg_held.undecided_keys("o", "n\x00", None, 20) == []
    assert [args for _, args in sent] == [
        ("o", "n", ["k"]),
        ("o", "n", []),
        ("o", "n", None),
        ("o", "n", None),
        ("o", "n", ["k"], 20),
        ("o", "n", None, 20),
    ]
    count, keys = sent[0][0], sent[4][0]
    assert count.startswith("SELECT count(*) FROM loom.memory_held_writes ")
    assert keys.startswith("SELECT DISTINCT memory_key FROM loom.memory_held_writes ")
    assert keys.endswith(" ORDER BY memory_key LIMIT $4")
    for statement in (count, keys):
        assert "AND verdict = 'held' " in statement
        assert "($3::text[] IS NULL OR memory_key = ANY($3::text[]))" in statement


@pytest.mark.parametrize("case", ["dry_run", "none_held", "held"])
async def test_a_rollback_that_applies_refuses_while_a_write_held_in_its_namespace_waits(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Under Postgres, before its plan's barrier, a rollback that applies counts the writes
    held to its keys that wait for their verdict, and answers 409 while any does, having
    read nothing else; a dry run counts none."""
    steps: list[Any] = []

    async def _undecided(*args: Any) -> int:
        steps.append(("undecided", *args))
        return 2 if case == "held" else 0

    async def _undecided_keys(*args: Any) -> list[str]:
        steps.append(("undecided_keys", *args))
        return ["k"]

    async def _published(*_: Any, **__: Any) -> None:
        steps.append("barrier")

    async def _earliest(*_: Any, **__: Any) -> int:
        return 1

    async def _rows(_org: str, name: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        steps.append(("plan", name))
        return []

    async def _nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "undecided", _undecided)
    monkeypatch.setattr(pg_held, "undecided_keys", _undecided_keys)
    monkeypatch.setattr(rollback_handler, "get_client", lambda: object())
    monkeypatch.setattr(past_time, "window_days", _nothing)  # no retention window
    monkeypatch.setattr(namespace_rollback, "wait_published", _published)
    monkeypatch.setattr(namespace_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(namespace_rollback, "change_rows", _rows)
    as_of = datetime(2026, 9, 24, tzinfo=UTC)
    body = NamespaceRollbackInput(
        org="o", namespace="n", as_of=as_of, dry_run=case == "dry_run", memory_keys=["k"]
    )
    if case == "held":
        with pytest.raises(PreconditionFailedError) as refused:
            await rollback_handler.handle_namespace_rollback(body)
        assert refused.value.extra["reason"] == "held_writes"
        assert refused.value.extra["held_writes"] == 2
        assert refused.value.extra["held_keys"] == ["k"]
        assert steps == [("undecided", "o", "n", ["k"]), ("undecided_keys", "o", "n", ["k"], 20)]
        return
    await rollback_handler.handle_namespace_rollback(body)
    counted = [] if case == "dry_run" else [("undecided", "o", "n", ["k"])]
    # The namespace is planned, then its derived shadow.
    assert steps == [*counted, "barrier", ("plan", "n"), ("plan", naming.shadow_of("n"))]
