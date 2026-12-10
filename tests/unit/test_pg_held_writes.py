"""Which writes are held, and what a held write answers (server/memory/app/held_writes.py).

The hold's storage, replay, bounds, erasure and redaction run against Postgres in
tests/integration/test_pg_held_writes.py; these pin the choice of what is held, the
answer's shape and the reads' authorization, without a database.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import types
import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import HTTPException

import server.memory.app.write as write_mod
from server.core import idempotency, instances, pg
from server.core.errors import EmbedderUnreachableError, ValidationError
from server.core.pg import PostgresUnavailableError
from server.embedding.documents import embedder_outage
from server.memory.api.models_crud import (
    MemoryGetOutput,
    MemoryHeldStatusInput,
    MemoryHeldStatusOutput,
    MemorySetInput,
    MemorySetOutput,
)
from server.memory.app import held_writes
from server.memory.store import pg_held
from server.memory.store.pg_memory import AdmissionContendedError, AdmissionDeadlineError
from server.settings import settings


def _input(**extra: Any) -> MemorySetInput:
    return MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value="the dog is Biscuit", **extra
    )


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    from server.observability import metrics as m

    monkeypatch.setattr(m, "record_memory_write", lambda *, outcome: calls.append(outcome))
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
    async def _raise(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        raise error

    return _raise


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (AdmissionDeadlineError("busy"), "deadline"),
        (EmbedderUnreachableError("down"), "embedder_unreachable"),
    ],
)
async def test_the_op_holds_a_write_that_failed_on_its_deadline_or_its_embedder(
    monkeypatch: pytest.MonkeyPatch,
    holds: list[Any],
    counted: list[str],
    error: Exception,
    reason: str,
) -> None:
    from server.memory.api.ops_crud import memory_set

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


async def test_a_held_answer_carries_the_value_shape_advisories(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """The advisory is about the value, so a held write earns it as a committed one does."""
    from server.memory.domain.value_shape import value_shape_advisories

    value = json.dumps(
        {"dog": "Biscuit", "owner": "the household", "breed": "beagle", "age": "four years"}
    )
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(AdmissionDeadlineError("late")))
    input = MemorySetInput(org="o", namespace="n", agent="a", memory_key="k", value=value)
    out = await write_mod.handle_memory_set_op(input)
    assert out.admission == "held"
    assert out.advisories == value_shape_advisories(value, input.memory_type) != []
    # The answer the hold stores for a retry carries them too, once.
    assert holds[0][1]["advisories"] == out.advisories


@pytest.mark.parametrize(
    ("refusal", "outcome"),
    [
        (HTTPException(422, {"code": "VALIDATION_FAILED"}), "rejected"),
        (ValidationError("a value its writer deleted"), "error"),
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
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    with pytest.raises(type(refusal)):
        await write_mod.handle_memory_set_op(_input())
    assert counted == [outcome]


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
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo, SigningAuthority
    from server.memory.app import provenance
    from server.operations.base import Role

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
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    token = current_auth_var.set(auth)
    try:
        await write_mod.handle_memory_set_op(input)
        actor = provenance.writer_actor()
    finally:
        current_auth_var.reset(token)
    [(write, _answer)] = holds
    assert write.source_class == provenance.set_source_class(input) == stamped
    assert write.actor == actor != ""
    from server.core.secrets_at_rest import unseal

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
    assert write.principal["token_id"] == write.token_id == "jti-1"


async def test_an_in_process_caller_a_dry_run_and_a_conditional_set_are_never_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any], counted: list[str]
) -> None:
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(AdmissionDeadlineError("busy")))
    with pytest.raises(AdmissionDeadlineError):
        await write_mod.handle_memory_set(_input())  # an in-process caller needs its commit
    with pytest.raises(AdmissionDeadlineError):
        await write_mod.handle_memory_set_op(_input(dry_run=True))
    for condition in ("absent", "0" * 64):
        with pytest.raises(AdmissionDeadlineError):
            await write_mod.handle_memory_set_op(_input(if_match_sha256=condition))
    assert holds == []
    assert counted == ["error"] * 4


async def test_without_the_postgres_authority_nothing_is_held(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    with pytest.raises(EmbedderUnreachableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("clickhouse"),
        # A head or a policy that moved, or rounds spent: another contention than the
        # deadline, which a later admission would meet again.
        AdmissionContendedError("kept changing"),
    ],
)
async def test_any_other_failure_answers_as_it_did(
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
    from types import SimpleNamespace

    from server.memory.api.models_crud import MemoryUpdateByIdInput

    monkeypatch.setattr(settings, unset, 0)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    with pytest.raises(EmbedderUnreachableError):
        await write_mod.handle_memory_set_op(_input())
    head = SimpleNamespace(
        namespace="n", agent="a", user_id="-", session_id="-", memory_key="k", version=3
    )
    error = EmbedderUnreachableError()
    with pytest.raises(EmbedderUnreachableError) as raised:
        await held_writes.hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), head, error
        )
    assert raised.value is error
    assert holds == []


@pytest.mark.parametrize("value", [{"x": float("nan")}, [float("inf")], float("-inf")])
async def test_a_value_its_json_would_not_keep_is_not_held(holds: list[Any], value: Any) -> None:
    """A NaN or an infinity reads back as null: the held request would not be the write
    its hash names, so the write answers its own error."""
    from types import SimpleNamespace

    from server.memory.api.models_crud import MemoryUpdateByIdInput

    error = EmbedderUnreachableError()
    with pytest.raises(EmbedderUnreachableError) as raised:
        await held_writes.hold_set(_input().model_copy(update={"value": value}), error)
    assert raised.value is error
    head = SimpleNamespace(
        namespace="n", agent="a", user_id="-", session_id="-", memory_key="k", version=3
    )
    with pytest.raises(EmbedderUnreachableError):
        await held_writes.hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value=value), head, error
        )
    assert holds == []


async def test_a_request_with_a_nan_in_another_field_is_not_held(holds: list[Any]) -> None:
    error = EmbedderUnreachableError()
    with pytest.raises(EmbedderUnreachableError):
        await held_writes.hold_set(_input().model_copy(update={"confidence": float("nan")}), error)
    assert holds == []


@pytest.mark.parametrize(
    "error", [EmbedderUnreachableError("down"), AdmissionDeadlineError("busy")]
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


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://embedder/v1/embeddings")
    return httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(code, request=request)
    )


@pytest.mark.parametrize(
    ("error", "unreachable"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ReadTimeout("slow"), True),
        (TimeoutError(), True),
        (_status(503), True),
        (_status(429), True),
        (_status(400), False),
        (ValueError("too large"), False),
    ],
)
def test_only_an_outage_of_the_embedder_is_unreachable(error: Exception, unreachable: bool) -> None:
    with pytest.raises(EmbedderUnreachableError if unreachable else type(error)):
        with embedder_outage():
            raise error


class _DownEmbedder:
    model_name = "down"
    dim = 4

    async def embed_many(self, _texts: list[str]) -> list[list[float]]:
        raise httpx.ConnectError("refused")


@pytest.mark.parametrize("key_text", ["", "the key"])
async def test_an_update_whose_embedder_is_down_raises_unreachable(key_text: str) -> None:
    from server.memory.app import update

    with pytest.raises(EmbedderUnreachableError):
        await update._embed_value_and_key(_DownEmbedder(), "the value", key_text)


@pytest.mark.parametrize("memory_key", ["k", "a key with words"])
async def test_a_set_whose_embedder_is_down_raises_unreachable(memory_key: str) -> None:
    from types import SimpleNamespace

    from server.memory.app import set_commit

    w = SimpleNamespace(input=_input().model_copy(update={"memory_key": memory_key}))
    w.serialized_value = "the dog is Biscuit"
    with pytest.raises(EmbedderUnreachableError):
        await set_commit._set_embed(w, _DownEmbedder())  # type: ignore[arg-type]


async def test_only_the_update_by_id_op_holds_a_revision(
    monkeypatch: pytest.MonkeyPatch, holds: list[tuple[pg_held.HeldWrite, dict[str, Any]]]
) -> None:
    """The op holds an unconditional update of the value; an in-process caller (the
    decision pass), a conditional update and one sending no value get the error."""
    from types import SimpleNamespace

    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.api.ops_crud import memory_update_by_id
    from server.memory.app import id_namespace, update
    from server.memory.store import pg_publish

    head = SimpleNamespace(
        namespace="n",
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k",
        actor="",
        source_class="asserted",
        version=7,
    )

    async def _namespace(*_a: Any, **_k: Any) -> str:
        return "n"

    async def _head(*_a: Any, **_k: Any) -> Any:
        return head

    async def _down(*_a: Any, **_k: Any) -> Any:
        raise EmbedderUnreachableError("down")

    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(memory_repo, "get_by_id", _head)
    monkeypatch.setattr(update, "_update_live_row", _down)
    input = MemoryUpdateByIdInput(org="o", memory_id="m", value="new")
    with pytest.raises(EmbedderUnreachableError):
        await update.handle_memory_update_by_id(input)
    assert holds == []
    out = await memory_update_by_id.handler(input)
    assert (out.admission, out.updated) == ("held", False)
    assert [w.over_version for w, _ in holds] == [7]
    for unheld in ({"if_match_sha256": "x"}, {"value": None, "tags": ["t"]}):
        with pytest.raises(EmbedderUnreachableError):
            await memory_update_by_id.handler(input.model_copy(update=unheld))
    assert len(holds) == 1

    # An update whose op committed a revision before it failed is not held either.
    async def _committed_then_down(*_a: Any, **_k: Any) -> Any:
        pg_publish._watch.get().committed = True  # type: ignore[union-attr]
        raise EmbedderUnreachableError("down")

    monkeypatch.setattr(update, "_update_live_row", _committed_then_down)
    with pytest.raises(EmbedderUnreachableError):
        await memory_update_by_id.handler(input)
    assert len(holds) == 1


async def test_an_embedder_outage_answers_503_backend_unavailable_with_nothing_held(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    from server.memory.api.ops_crud import memory_set

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    with pytest.raises(EmbedderUnreachableError) as raised:
        await memory_set.handler(_input())
    assert (raised.value.status_code, raised.value.code) == (503, "BACKEND_UNAVAILABLE")
    assert counted == ["error"]


def test_only_the_held_writes_module_stores_a_hold() -> None:
    """memory.bulk_set and memory.delete reach no hold: the only caller of the store's
    hold is `held_writes`, whose wrappers only the set op and memory.update_by_id call."""
    import re
    from pathlib import Path

    # The module's `hold` called through its name, or imported by itself.
    call = re.compile(r"pg_held\.hold\(|from server\.memory\.store\.pg_held import[^\n]*\bhold\b")
    root = Path(__file__).resolve().parents[2]
    callers = sorted(
        str(path.relative_to(root))
        for path in (root / "server").rglob("*.py")
        if call.search(path.read_text(encoding="utf-8"))
    )
    assert callers == ["server/memory/app/held_writes.py"]
    wrappers = re.compile(r"\bhold_set\(|\bhold_update_by_id\(")
    wrapper_callers = sorted(
        str(path.relative_to(root))
        for path in (root / "server").rglob("*.py")
        if path.name != "held_writes.py" and wrappers.search(path.read_text(encoding="utf-8"))
    )
    assert wrapper_callers == ["server/memory/app/update.py", "server/memory/app/write.py"]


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
    await pg_held.forget("o", "n", "-", None, "k\x00")
    assert await pg_held.status("o\x00", "11111111-1111-1111-1111-111111111111") is None
    assert await pg_held.newest_held("o", "n", "-", "-", "k\x00") is None


async def test_a_pin_is_never_held(monkeypatch: pytest.MonkeyPatch, holds: list[Any]) -> None:
    from server.memory.app import handlers

    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    with pytest.raises(EmbedderUnreachableError):
        await handlers.handle_memory_pin(_input())
    assert holds == []


def test_a_claim_belongs_to_its_own_operation() -> None:
    idempotency._bound.set(("o", "key", 3))
    idempotency._bound_op.set("memory.update_by_id")
    try:
        assert idempotency.claim_of("memory.update_by_id") == ("o", "key", 3)
        assert idempotency.claim_of("memory.set") is None
    finally:
        idempotency.unbind()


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
    "actor": "process:sa:writer",
    "token_id": "tok-1",
}


@pytest.mark.parametrize(
    ("in_namespace", "in_read_scope", "token_id", "found"),
    [
        (True, True, "", True),
        (False, True, "", False),
        (True, False, "", False),
        # Outside the read scope, the token's own write (a revision of another user's row),
        # not one another token of its subject wrote.
        (True, False, "tok-1", True),
        (False, False, "tok-1", False),
        (True, False, "tok-2", False),
    ],
)
async def test_held_status_answers_a_write_outside_the_callers_reach_as_none(
    monkeypatch: pytest.MonkeyPatch,
    in_namespace: bool,
    in_read_scope: bool,
    token_id: str,
    found: bool,
) -> None:
    async def _status(_org: str, _held_id: str) -> dict[str, Any]:
        # A caller with no token (auth off, in-process) asks of a row written with none.
        return {**_ROW, "token_id": "tok-1" if token_id else ""}

    asked: list[tuple[Any, ...]] = []

    async def _reach(*args: Any) -> bool:
        asked.append(args)
        return in_namespace

    def _read_scope(*args: Any) -> bool:
        asked.append(args)
        return in_read_scope

    from server.operations.base import Role

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "status", _status)
    monkeypatch.setattr(held_writes, "row_in_scope", _reach)
    monkeypatch.setattr(held_writes, "request_scope", lambda: "the scope")
    monkeypatch.setattr(held_writes, "row_in_read_scope", _read_scope)
    monkeypatch.setattr(held_writes, "_token_id", lambda: token_id)
    out = await held_writes.handle_memory_held_status(MemoryHeldStatusInput(org="o", held_id="h"))
    assert out.found is found
    # Viewer of the row's namespace, then the reader's scope over its user and session.
    expected = [("o", "n", Role.VIEWER), ("the scope", "u", "-")]
    assert asked == expected[: 1 if not in_namespace else 2]
    if found:
        assert (out.status, out.memory_key, out.version) == ("held", "k", 0)
    else:
        assert out.model_dump() == MemoryHeldStatusOutput(found=False).model_dump()


async def test_held_status_names_the_revision_a_write_was_admitted_as(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And reads nothing without the Postgres authority."""
    admitted = {**_ROW, "verdict": "admitted", "revision": {"memory_id": "m1", "version": 7}}

    async def _status(_org: str, _held_id: str) -> dict[str, Any]:
        return admitted

    async def _reach(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(pg_held, "status", _status)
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
    """Held under the head's key and version, with the head's writer as its actor (no
    token here) and the head's class, as the revision's commit would stamp them."""
    from types import SimpleNamespace

    from server.core.hashing import sha256_value
    from server.memory.api.models_crud import MemoryUpdateByIdInput

    head = SimpleNamespace(
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s1",
        memory_key="k",
        actor="service:w",
        source_class="derived",
        version=42,
    )
    out = await held_writes.hold_update_by_id(
        MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), head, EmbedderUnreachableError()
    )
    [(write, _answer)] = holds
    assert (write.key, write.over_version, write.operation) == (
        ("o", "n", "a", "u", "s1", "k"),
        42,
        "memory.update_by_id",
    )
    assert (write.actor, write.source_class) == ("service:w", "derived")
    assert write.content_sha256 == out.content_sha256 == sha256_value("new")
    assert (out.admission, out.updated) == ("held", False)

    # Under a token the actor is the reviser's, and the class stays the head's.
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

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
        await held_writes.hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="newer"),
            head,
            EmbedderUnreachableError(),
        )
    finally:
        set_current_auth(None)
    revised = holds[1][0]
    assert revised.actor == "process:reviser"
    assert revised.source_class == "derived"
    # The reviser's claims and token id, which the admission and `memory.held_status` read.
    assert (revised.principal["subject"], revised.token_id) == ("reviser", "tok-r")


@pytest.mark.parametrize(
    ("bound", "default"),
    [("pg_held_writes_per_namespace", 1000), ("pg_held_writes_per_org", 10000)],
)
def test_holding_is_on_by_default_and_a_bound_of_0_or_an_older_replica_turns_it_off(
    monkeypatch: pytest.MonkeyPatch, bound: str, default: int
) -> None:
    from server.settings import Settings
    from server.settings._live import coerce

    assert Settings.model_fields[bound].default == default
    for name in ("pg_held_writes_per_namespace", "pg_held_writes_per_org"):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    assert held_writes.holding()
    # A live replica below the migration, or a fleet not read: nothing is held.
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: False)
    assert not held_writes.holding()
    monkeypatch.setattr(instances, "every_live_replica_at", _fleet_at_admission)
    monkeypatch.setattr(settings, bound, coerce(Settings, bound, 0))
    assert not held_writes.holding()


async def test_a_set_whose_verdict_keeps_going_stale_past_the_deadline_raises_the_holdable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verdict loop of `_memory_set_once` answers AdmissionDeadlineError, the one
    contention a write is held on, once commits in its namespace kept its verdict stale
    past `pg_admission_deadline_ms`."""
    from types import SimpleNamespace

    from server.memory.app import set_commit

    now = [0.0]
    attempts: list[int] = []

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _resolve(inp: MemorySetInput) -> Any:
        return inp, inp.memory_type, ""

    async def _fetch(_inp: MemorySetInput) -> Any:
        return None, None

    async def _verdict(_w: Any, _cfg: Any) -> Any:
        return None, SimpleNamespace(verdict="clear"), [], None

    async def _stale(_w: Any, _commit: Any) -> Any:
        attempts.append(1)
        now[0] += 0.4  # each round takes 400 ms
        _commit.close()
        raise set_commit.VerdictStale()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "pg_admission_deadline_ms", 1000)
    monkeypatch.setattr(write_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(write_mod, "get_client", lambda: None)
    monkeypatch.setattr(write_mod, "get_embedder", lambda: SimpleNamespace(dim=4))
    monkeypatch.setattr(write_mod.codes_state, "refuse_width", _none)
    monkeypatch.setattr(write_mod, "_set_resolve_type", _resolve)
    monkeypatch.setattr(write_mod, "_set_fetch_existing", _fetch)
    monkeypatch.setattr(write_mod, "_set_expiry", _none)
    monkeypatch.setattr(write_mod, "_set_prepare_value", _none)
    monkeypatch.setattr(write_mod, "_set_check_if_match", _none)
    monkeypatch.setattr(write_mod, "_set_build_memory_row", lambda _w: None)
    monkeypatch.setattr(write_mod, "is_embedded", lambda *_a: True)
    monkeypatch.setattr(write_mod, "_set_embed", _none)
    monkeypatch.setattr(write_mod, "_set_conflict_verdict", _verdict)
    monkeypatch.setattr(write_mod, "_stamp_lifecycle", lambda *_a: "")
    monkeypatch.setattr(write_mod, "_set_dual_write", _none)
    monkeypatch.setattr(write_mod, "settled", _stale)
    with pytest.raises(AdmissionDeadlineError) as raised:
        await write_mod._memory_set_once(_input())
    # Held writes off, the caller retries it as a contended write.
    assert (raised.value.status_code, raised.value.code) == (503, "ADMISSION_CONTENDED")
    assert len(attempts) == 3  # 0.4, 0.8 and 1.2 s: the third round passes the deadline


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
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers
    from server.observability.budget_shape import budget_shape_var, note_budget_shape

    asked: list[tuple[str, ...]] = []

    async def _newest(*key: str) -> dict[str, Any]:
        asked.append(key)
        return {
            "held_id": "h",
            "held_at": datetime(2026, 1, 1, tzinfo=UTC),
            "content_sha256": "s",
            "operation": "memory.set",
        }

    async def _get(_input: Any) -> MemoryGetOutput:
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
    assert asked == [("o", "n", "-", "-", key)] * reads
    # The read runs in the request's context: the budget shape it notes is the request's.
    assert budget_shape_var.get() == "audited"
    held = out.model_dump().get("held_version")
    assert (held or {}).get("held_id") == ("h" if reads else None)
    # An in-process reader (a profile, a procedure) never reads the held table.
    await handlers.handle_memory_get(MemoryGetInput(**body))
    assert len(asked) == reads


@pytest.mark.parametrize("instant", [{"version": 3}, {"as_of": "2026-01-01T00:00:00Z"}])
async def test_a_get_for_another_time_reads_no_held_write(
    monkeypatch: pytest.MonkeyPatch, instant: dict[str, Any]
) -> None:
    """A held write is of now: a read for another time shows none and reads nothing more."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers

    async def _newest(*_key: str) -> dict[str, Any]:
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
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers

    body = MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    reading = False

    async def _down(*_key: str) -> None:
        assert not reading
        raise PostgresUnavailableError("down")

    async def _found(_input: Any) -> MemoryGetOutput:
        nonlocal reading
        reading = True
        await asyncio.sleep(0)
        reading = False
        return MemoryGetOutput(found=False)

    monkeypatch.setattr(pg_held, "newest_held", _down)
    monkeypatch.setattr(handlers, "_handle_memory_get", _found)
    with pytest.raises(PostgresUnavailableError):
        await handlers.handle_memory_get_op(body)

    lookups: list[tuple[str, ...]] = []

    async def _lookup(*key: str) -> None:
        lookups.append(key)

    async def _failing(_input: Any) -> MemoryGetOutput:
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
    await pg_held.forget("o", "n", "-", None, "k")


@pytest.mark.parametrize(
    ("memory_key", "value", "subject", "actor", "token_id"),
    [
        ("k\x00", "v", "s", "", ""),
        ("k", "a NUL \x00 in the value", "s", "", ""),
        ("k", "\ud800", "s", "", ""),
        ("k", "v", "a NUL \x00 in a claim", "", ""),
        ("k", "v", "s", "a NUL \x00 in the actor", ""),
        ("k", "v", "s", "", "a NUL \x00 in the token id"),
    ],
)
async def test_text_postgres_cannot_store_is_never_held(
    monkeypatch: pytest.MonkeyPatch,
    memory_key: str,
    value: str,
    subject: str,
    actor: str,
    token_id: str,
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
        token_id=token_id,
    )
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
) -> list[str]:
    """A transaction that records what a hold does, in order, under `counts` held writes
    and the key's `head`; `no_turn` is what the wait for the org's turn raises."""
    from server.memory.store import refusals

    steps: list[str] = []

    class Conn:
        async def execute(self, sql: str, *_args: Any) -> None:
            if "pg_advisory_xact_lock" in sql:
                if no_turn is not None:
                    raise no_turn
                steps.append("turn")
            elif "INSERT INTO loom.memory_held_writes" in sql:
                steps.append("stored")
            elif "FOR SHARE" in sql:
                steps.append("generation")

        async def fetchrow(self, sql: str, *_args: Any) -> Any:
            if "count(*)" in sql:
                steps.append("bounds")
                return counts
            if "memory_current" in sql:
                return head
            return None

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def bound(_conn: Any) -> None:
        return None

    async def lock(_conn: Any, rows: Any, **_kw: Any) -> None:
        steps.append("scope locks")

    async def check(_conn: Any, rows: Any, **_kw: Any) -> None:
        steps.append("refusals")
        if refused is not None:
            raise refused

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "bound_lock_waits", bound)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "check_postgres", check)
    monkeypatch.setattr(idempotency, "claim_of", lambda _op: None)
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 2)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 3)
    return steps


_HELD = pg_held.HeldWrite(
    key=("o", "n", "a", "-", "-", "k"),
    operation="memory.set",
    request={"value": "v"},
    principal={},
    actor="",
    source_class="asserted",
    content_sha256="s",
    reason="embedder_unreachable",
)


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


@pytest.mark.parametrize("error", [asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError])
async def test_a_hold_whose_turn_does_not_come_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, no_turn=error("lock timeout"))
    assert await pg_held.hold(_HELD, {}) is None
    assert steps == []


@pytest.mark.parametrize("head", [None, {"seq": 1, "memory_id": "m", "version": 4}])
async def test_a_held_revision_over_a_head_that_moved_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, head: dict[str, Any] | None
) -> None:
    """Held over version 3: a key with no head, or a head at another version, stores
    nothing, so the revision never overwrites a commit it did not read."""
    steps = _hold_world(monkeypatch, {"ns": 0, "org": 0}, head=head)
    assert await pg_held.hold(dataclasses.replace(_HELD, over_version=3), {}) is None
    assert "stored" not in steps
    steps = _hold_world(
        monkeypatch, {"ns": 0, "org": 0}, head={"seq": 1, "memory_id": "m", "version": 3}
    )
    assert await pg_held.hold(dataclasses.replace(_HELD, over_version=3), {}) is not None
    assert steps[-1] == "stored"


async def test_a_held_set_does_not_flag_the_scan_ceiling(
    monkeypatch: pytest.MonkeyPatch, holds: list[Any]
) -> None:
    """A held write adds no vector row, so it starts no count of the namespace's rows."""
    from server.memory.app import scan_ceiling

    flagged: list[tuple[str, str]] = []
    monkeypatch.setattr(scan_ceiling, "flag_write", lambda org, ns: flagged.append((org, ns)))
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError("down")))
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
    answers as it did: holding it would store a committed write a second time."""
    from server.memory.store import pg_memory, pg_publish

    async def _commit_versions(*_: Any, **__: Any) -> Any:
        return types.SimpleNamespace(admitted_held=False)

    monkeypatch.setattr(pg_memory, "commit_versions", _commit_versions)
    monkeypatch.setattr(pg_publish, "_writer", lambda: "service:w")

    async def _commits_then_fails(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        await pg_publish.commit([])
        raise EmbedderUnreachableError("down after the commit")

    monkeypatch.setattr(write_mod, "_handle_memory_set", _commits_then_fails)
    with pytest.raises(EmbedderUnreachableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []

    # A commit made in a task the op started is the op's too.
    async def _commits_in_a_task_then_fails(_input: MemorySetInput, **_: Any) -> MemorySetOutput:
        await asyncio.create_task(pg_publish.commit([]))
        raise EmbedderUnreachableError("down after the commit")

    monkeypatch.setattr(write_mod, "_handle_memory_set", _commits_in_a_task_then_fails)
    with pytest.raises(EmbedderUnreachableError):
        await write_mod.handle_memory_set_op(_input())
    assert holds == []
    assert counted == ["error", "error"]
    # The watch ends with the op: a later op's failure is held as before.
    monkeypatch.setattr(write_mod, "_handle_memory_set", _failing(EmbedderUnreachableError()))
    assert (await write_mod.handle_memory_set_op(_input())).admission == "held"


@pytest.mark.parametrize(("member", "actor"), [(True, "member-a"), (False, None)])
async def test_a_code_members_delete_names_its_actor_to_the_held_writes_it_supersedes(
    monkeypatch: pytest.MonkeyPatch, member: bool, actor: str | None
) -> None:
    from server.code.app import member_writes
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers

    asked: list[Any] = []

    async def _forget(*args: Any, **kwargs: Any) -> None:
        asked.append(kwargs["actor"])

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_held, "forget", _forget)
    monkeypatch.setattr(handlers, "writer_actor", lambda: "member-a")
    token = member_writes._member_write.set(member)
    try:
        body = MemoryDeleteInput(org="o", namespace="code-n", agent="a", memory_key="k")
        await handlers._forget_held(body, None)
        assert handlers._member_actor() == actor
    finally:
        member_writes._member_write.reset(token)
    assert asked == [actor]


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
    import server.memory.store as memory_repo
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.code.app import member_writes
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers, provenance
    from server.operations.base import Role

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
            actor=provenance.writer_actor(),
            version=1,
        )

        async def _head(*_a: Any, **_k: Any) -> Any:
            return head

        async def _tombstone(_row: Any, **kw: Any) -> None:
            seen.append(kw["forget_held"])
            raise _Stop

        monkeypatch.setattr(memory_repo, "get_by_key", _head)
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
    counted; a dry run counts every row it would write. One neither root opens is named."""
    rows = [
        {"org": "o", "held_id": "a", "sealed": "old-a"},
        {"org": "o", "held_id": "b", "sealed": "old-b"},
        {"org": "o", "held_id": "c", "sealed": "lost"},
        {"org": "o", "held_id": "d", "sealed": "current"},
    ]
    written: list[str] = []

    async def _fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return rows

    async def _execute(sql: str, *args: Any) -> str:
        written.append(args[1])
        return "UPDATE 1" if args[1] == "a" else "UPDATE 0"

    monkeypatch.setattr(pg, "fetch", _fetch)
    monkeypatch.setattr(pg, "execute", _execute)
    # "current" already opens with the current root: nothing to write, and not lost.
    monkeypatch.setattr(
        pg_held, "resealed", lambda purpose, v: None if v in ("lost", "current") else f"new-{v}"
    )
    monkeypatch.setattr(
        pg_held, "unseal", lambda purpose, v, *, warn: v if v == "current" else None
    )

    assert await pg_held.reseal_signing(dry_run=dry_run) == (count, ["o/c"])
    assert written == ([] if dry_run else ["a", "b"])


async def test_a_revision_the_store_does_not_hold_answers_its_own_error(
    holds: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past a bound, or over a head that moved since its read, `pg_held.hold` stores
    nothing, and the update answers the error it failed with, not a held answer."""
    from types import SimpleNamespace

    from server.memory.api.models_crud import MemoryUpdateByIdInput

    async def _full(_write: Any, _answer: Any) -> None:
        return None

    monkeypatch.setattr(pg_held, "hold", _full)
    head = SimpleNamespace(
        namespace="n",
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k",
        actor="service:w",
        source_class="derived",
        version=42,
    )
    error = EmbedderUnreachableError()
    with pytest.raises(EmbedderUnreachableError) as raised:
        await held_writes.hold_update_by_id(
            MemoryUpdateByIdInput(org="o", memory_id="m", value="new"), head, error
        )
    assert raised.value is error


@pytest.mark.parametrize("actor", [None, "member-a"])
async def test_a_deletes_commit_supersedes_only_the_actors_held_writes(actor: str | None) -> None:
    """The tombstone's commit passes the deleter's actor to both statements, so a code
    namespace's member supersedes only the writes it held; none for any other delete."""
    from server.memory.store import pg_memory

    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            calls.append((sql, args))
            return []

        async def execute(self, sql: str, *args: Any) -> str:
            return ""

        async def executemany(self, sql: str, args: Any) -> None:
            return None

    forget = pg_memory.HeldForget(
        head=("o", "n", "a", "-", "-", "k"),
        key=pg_memory.HeldKey("o", "n", "k", "-", None),
        actor=actor,
    )
    await pg_memory._held_writes(
        _Conn(),
        [],
        {},
        [],
        refuse_values=False,
        forget_held=forget,
        carry_held=False,
        admitting=None,
        supersedes=[],
    )
    held = [
        (sql, args)
        for sql, args in calls
        if sql in (pg_memory.SUPERSEDE_HELD, pg_memory.FORGET_HELD)
    ]
    assert [sql for sql, _ in held] == [pg_memory.SUPERSEDE_HELD, pg_memory.FORGET_HELD]
    assert [args[-1] for _, args in held] == [actor, actor]


def test_the_statements_that_lock_several_held_writes_take_them_in_one_order() -> None:
    """A redaction shares no earlier lock with a forget or a clear: each locks the held
    writes it changes in `(org, held_id)` order, so they cannot deadlock on two writes of one
    key. A release shares none with anything that locks them, so it skips what is locked."""
    from server.memory.store import pg_held, pg_held_admission, pg_memory

    statements = (
        pg_memory.SUPERSEDE_HELD,
        pg_memory.FORGET_HELD,
        pg_memory.REFUSE_REDACTED_HELD,
        pg_held._CLEAR_HELD,
    )
    for sql in statements:
        assert "ORDER BY h.org, h.held_id FOR UPDATE OF h" in " ".join(sql.split())
    assert "FOR UPDATE OF h SKIP LOCKED" in " ".join(pg_held_admission.RELEASE.split())
    assert "FOR UPDATE SKIP LOCKED" in " ".join(pg_held_admission.SWEEP_VERDICTS.split())


async def test_a_clear_takes_each_users_lock_alone_before_it_supersedes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a forget does: a write of that user checking the refusals waits for the clear's,
    so it never commits text the clear refuses."""
    from server.memory.store import refusals

    steps: list[Any] = []

    class Conn:
        async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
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
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "record_postgres", record)
    assert await pg_held.clear("o", "n", None, None) == 0
    assert steps == [(["u", "v"], {"forgetting": True}), "supersede"]


@pytest.mark.parametrize("erasure", [("user_id", "o", "u"), ("namespace", "o", "n")])
async def test_the_sweeps_try_locks_are_the_ones_an_erasure_holds_alone(
    erasure: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`try_lock_unerased` tries the lock names an erasure takes exclusively: a user
    erasure's org lock, another's namespace lock."""
    from server.memory.store import refusals

    held: list[str] = []
    tried: list[str] = []

    async def _advisory(conn: Any, name: str, *, exclusive: bool) -> None:
        if exclusive:
            held.append(name)

    class Conn:
        async def fetchval(self, sql: str, name: str) -> bool:
            tried.append(name)
            return name not in held

    monkeypatch.setattr(refusals, "_advisory_lock", _advisory)
    row = {"org": "o", "namespace": "n", "user_id": "u"}
    await refusals.lock_postgres(Conn(), [row], erasure=erasure)
    assert await refusals.try_lock_unerased(Conn(), "o", "n") is False
    assert held[0] in tried
    assert await refusals.try_lock_unerased(Conn(), "o2", "n") is True


async def test_the_erasure_sweep_locks_the_scopes_first_and_leaves_an_erased_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep takes the writer locks of the scopes it read before it locks a held write,
    as a commit does, skipping the rows another statement holds; the writes of a scope an
    erasure is running in (`try_lock_unerased`: its org or its namespace) are left, and
    another org's are swept."""
    from server.memory.store import pg_held_admission, refusals

    steps: list[Any] = []
    swept = {"org": "o1", "namespace": "n", "user_id": "u", "held_id": uuid.uuid4()}
    erased = {"org": "o2", "namespace": "n", "user_id": "u", "held_id": uuid.uuid4()}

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

    async def unerased(conn: Any, org: str, namespace: str) -> bool:
        return org != "o2"

    async def lock(conn: Any, rows: Any, **kw: Any) -> None:
        steps.append(("lock scopes", list(rows)))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "try_lock_unerased", unerased)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    assert await pg_held_admission.sweep_erased(10) == (0, "")
    assert steps == ["read", ("lock scopes", [swept]), ("lock rows", [swept["held_id"]])]


async def test_the_erasure_sweep_records_one_refusal_call_per_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writes a pass deletes have their text refused in one call per erasure scope,
    not one per write, and are deleted in one statement."""
    from server.memory.store import pg_held_admission, refusals

    def row(user: str, scope_type: str, scope_value: str) -> dict[str, Any]:
        return {
            "org": "o",
            "namespace": "n",
            "user_id": user,
            "held_id": uuid.uuid4(),
            "scope_type": scope_type,
            "scope_value": scope_value,
        }

    rows = [row("u1", "namespace", "n"), row("u2", "namespace", "n"), row("u3", "user_id", "u3")]
    deletes: list[Any] = []

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return rows

        async def execute(self, sql: str, *args: Any) -> None:
            deletes.append(sorted(args[1]))

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def unerased(conn: Any, org: str, namespace: str) -> bool:
        return True

    async def lock(conn: Any, rows: Any, **kw: Any) -> None:
        return None

    recorded: list[Any] = []

    async def record(conn: Any, texts: Any, *, scope_kind: str, scope_value: Any) -> None:
        recorded.append((scope_kind, scope_value, texts))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "try_lock_unerased", unerased)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "held_text_rows", lambda rs: [r["held_id"] for r in rs])
    monkeypatch.setattr(refusals, "record_postgres", record)
    assert await pg_held_admission.sweep_erased(10) == (3, "")
    ids = [r["held_id"] for r in rows]
    assert recorded == [("namespace", None, ids[:2]), ("user_id", "u3", ids[2:])]
    assert deletes == [sorted(ids)]


async def test_a_full_sweep_page_moves_the_cursor_past_its_last_pair_and_reads_every_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full page answers a cursor past its last pair (when it was held, the write, the
    erasure), and the writes it deletes have their text refused under every erasure that
    covers them, those whose pairs fall past the page included."""
    from server.memory.store import pg_held_admission, refusals

    held_at = datetime(2030, 1, 1, tzinfo=UTC)
    first, second = uuid.uuid4(), uuid.uuid4()
    by_namespace, by_user = uuid.uuid4(), uuid.uuid4()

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
    every = [*page, pair(second, by_user, "user_id", "u")]

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            if "FOR UPDATE" in sql:
                return every
            return page

        async def execute(self, sql: str, *args: Any) -> None:
            return None

    @contextlib.asynccontextmanager
    async def transaction() -> Any:
        yield Conn()

    async def unerased(conn: Any, org: str, namespace: str) -> bool:
        return True

    async def lock(conn: Any, rows: Any, **kw: Any) -> None:
        return None

    recorded: list[Any] = []

    async def record(conn: Any, texts: Any, *, scope_kind: str, scope_value: Any) -> None:
        recorded.append((scope_kind, scope_value, texts))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "try_lock_unerased", unerased)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "held_text_rows", lambda rs: [r["held_id"] for r in rs])
    monkeypatch.setattr(refusals, "record_postgres", record)
    erased, cursor = await pg_held_admission.sweep_erased(2)
    assert erased == 2
    assert cursor == f"{held_at.isoformat()}|{second}|{by_namespace}"
    assert recorded == [("namespace", None, [first, second]), ("user_id", "u", [second])]


async def test_under_the_clickhouse_authority_nothing_is_held_or_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse-only mode: a write the embedder refused fails as before, and a get or a
    delete of a key with no head never reaches Postgres, whatever the bounds say."""
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryGetInput
    from server.memory.app import handlers

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "pg_held_writes_per_namespace", 1000)
    monkeypatch.setattr(settings, "pg_held_writes_per_org", 10000)

    async def unreachable(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Postgres read under the ClickHouse authority")

    for name in ("hold", "newest_held", "forget"):
        monkeypatch.setattr(pg_held, name, unreachable)
    assert not held_writes.holding()
    error = EmbedderUnreachableError()
    with pytest.raises(EmbedderUnreachableError) as raised:
        await held_writes.hold_set(_input(), error)
    assert raised.value is error

    async def get(input: Any) -> MemoryGetOutput:
        return MemoryGetOutput(found=False, namespace=input.namespace, memory_key="k")

    monkeypatch.setattr(handlers, "_handle_memory_get", get)
    got = await handlers.handle_memory_get_op(
        MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    )
    assert got.held_version is None
    await handlers._forget_held(
        MemoryDeleteInput(org="o", namespace="n", agent="a", memory_key="k"), None
    )
