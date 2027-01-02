"""A poll that holds the version gets the version back."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError
from server.memory.api.models_crud import MemoryGetInput
from server.memory.app import handlers as mem
from server.memory.store.rows import MemoryRow
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from tests.unit.memory_store import one_holder


def _row(version: int = 7, sensitivity: str = "") -> MemoryRow:
    now = datetime(2026, 9, 12, tzinfo=UTC)
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        value={"text": "deploys on Tuesday"},
        memory_type="semantic",
        confidence=1.0,
        version=version,
        created_at=now,
        updated_at=now,
        expires_at=None,
        on_expire="",
        expire_reason="",
        valid_at=None,
        valid_to=None,
        temporal_anchor=None,
        temporal_confidence=0.0,
        pinned=False,
        actor="",
        source_class="",
        sensitivity=sensitivity,
        recall_count=3,
        last_recalled_at=None,
        evidence_count=1,
        reinforcement_count=1,
        last_reinforced_at=None,
        tags=[],
        entities=[],
        status="active",
        source_trace="",
        run_id="-",
        verified_by="",
        verified_at=None,
        verified_sha256="",
        grounding="",
        evidence="",
        char_limit=None,
        mentioned_at=None,
        org="acme",
        namespace="ns",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from server.memory import store as memory_repo
    from server.observability import audit

    e = SimpleNamespace(row=_row(), audits=[], exposures=[], identity=None)

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        e.identity = identity
        return e.row

    async def emit(kind: str, **kw: Any) -> None:
        e.audits.append(kind)
        e.actor = kw.get("actor")

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(
        "server.memory.app.query._record_read_exposure",
        lambda op, inp, keys: e.exposures.append(keys),
    )
    return e


def _input(**kw: Any) -> MemoryGetInput:
    return MemoryGetInput(org="o", namespace="n", agent="a", memory_key="deploy_window", **kw)


@pytest.mark.asyncio
async def test_matching_version_returns_unchanged_without_body_audit_or_exposure(env) -> None:
    env.row = _row(version=7, sensitivity="high")
    note_budget_shape("")
    out = await mem.handle_memory_get(_input(if_version=7))
    assert out.found and out.unchanged and out.value is None and out.version == 7
    assert out.version_text == "7"  # exact for a JavaScript caller on this path too
    assert out.memory_id == env.row.memory_id
    assert env.audits == [] and env.exposures == []
    assert current_budget_shape() == ""  # no audit row, so the base budget


@pytest.mark.asyncio
async def test_stale_or_absent_precondition_returns_the_body(env) -> None:
    out = await mem.handle_memory_get(_input(if_version=6))
    assert out.found and not out.unchanged and out.value == {"text": "deploys on Tuesday"}
    assert env.exposures == [["deploy_window"]]
    out = await mem.handle_memory_get(_input())
    assert out.found and not out.unchanged and out.value is not None


@pytest.mark.asyncio
async def test_missing_row_is_still_not_found(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory import store as memory_repo

    async def none(identity: Any, key: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", none)
    out = await mem.handle_memory_get(_input(if_version=7))
    assert not out.found and not out.unchanged


@pytest.mark.asyncio
async def test_exact_get_obeys_the_tokens_pinned_user(env) -> None:
    auth = AuthInfo(
        subject="shared-b",
        org="o",
        namespaces=("n",),
        roles=(),
        is_service_account=True,
        read_scope="own_user",
        read_user_id="user-b",
    )
    token = current_auth_var.set(auth)
    try:
        with pytest.raises(AuthInsufficientError):
            await mem.handle_memory_get(_input(user_id="user-a"))
        await mem.handle_memory_get(_input())
        assert env.identity.user_id == "user-b"
    finally:
        current_auth_var.reset(token)


@pytest.mark.asyncio
async def test_a_get_names_the_rows_user_and_session(env) -> None:
    """A write back to the row (the dashboard's restore and verify) names its identity:
    a key repeats across users and sessions."""
    env.row = env.row.model_copy(update={"agent": "bot", "user_id": "u1", "session_id": "s2"})
    out = await mem.handle_memory_get(_input())
    assert (out.agent, out.user_id, out.session_id) == ("bot", "u1", "s2")
    dumped = out.model_dump()
    assert dumped["user_id"] == "u1" and dumped["session_id"] == "s2"


@pytest.mark.asyncio
async def test_a_high_read_is_audited_as_the_tokens_principal(env) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.principals import actor_for

    env.row = _row(sensitivity="high")
    set_current_auth(
        AuthInfo(
            subject="reader", org="acme", namespaces=("ns",), roles=(), is_service_account=True
        )
    )
    try:
        out = await mem._handle_memory_get(_input())
    finally:
        set_current_auth(None)
    assert out.found and env.audits == ["memory.sensitive_read"]
    assert env.actor == actor_for("reader", is_service_account=True)


@pytest.mark.asyncio
async def test_a_high_read_by_id_is_audited_as_the_tokens_principal(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.memory.store as memory_repo
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.principals import actor_for
    from server.memory.api.models_crud import MemoryGetByIdInput

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return _row(sensitivity="high")

    async def in_scope(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)

    monkeypatch.setattr(memory_repo, "namespaces_of_id", one_holder)
    monkeypatch.setattr("server.auth.authz.row_in_scope", in_scope)
    monkeypatch.setattr("server.auth.authz.row_reach", in_scope)
    set_current_auth(
        AuthInfo(
            subject="reader", org="acme", namespaces=("ns",), roles=(), is_service_account=True
        )
    )
    try:
        await mem.handle_memory_get_by_id(
            MemoryGetByIdInput(org="acme", memory_id="11111111-1111-1111-1111-111111111111")
        )
    finally:
        set_current_auth(None)
    assert env.audits == ["memory.sensitive_read"]
    assert env.actor == actor_for("reader", is_service_account=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("sensitivity", "shape"), [("high", "audited"), ("", "")])
async def test_a_get_is_held_to_the_audited_budget_only_when_it_audits(
    env, sensitivity: str, shape: str
) -> None:
    env.row = _row(sensitivity=sensitivity)
    note_budget_shape("")
    await mem.handle_memory_get(_input())
    assert current_budget_shape() == shape


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensitivity", "omit_high_value", "shape"),
    [("high", False, "audited"), ("", False, ""), ("high", True, "")],
)
async def test_a_get_by_id_is_held_to_the_audited_budget_only_when_it_audits(
    env, monkeypatch: pytest.MonkeyPatch, sensitivity: str, omit_high_value: bool, shape: str
) -> None:
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryGetByIdInput

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return _row(sensitivity=sensitivity)

    async def in_scope(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)

    monkeypatch.setattr(memory_repo, "namespaces_of_id", one_holder)
    monkeypatch.setattr("server.auth.authz.row_in_scope", in_scope)
    monkeypatch.setattr("server.auth.authz.row_reach", in_scope)
    note_budget_shape("")
    await mem.handle_memory_get_by_id(
        MemoryGetByIdInput(
            org="acme",
            memory_id="11111111-1111-1111-1111-111111111111",
            omit_high_value=omit_high_value,
        )
    )
    assert current_budget_shape() == shape
    # the caller that only names the row reads no high value, so nothing is audited
    assert env.audits == (["memory.sensitive_read"] if shape else [])


@pytest.mark.asyncio
async def test_include_shared_says_whether_the_namespace_shares_the_key(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read cannot tell a key the namespace shares from one it does not: the
    drawer then offers Stop sharing on every memory. The copy is keyed as memory.demote
    keys it, and a demoted one is no share."""
    from server.core.errors import PastTimeUnsupportedError

    asked: list[tuple[str, str, str]] = []
    copy: dict[str, Any] | None = None

    async def fetch_shared(org: str, namespace: str, key: str, **kw: Any) -> Any:
        asked.append((org, namespace, key))
        return copy

    monkeypatch.setattr(mem, "fetch_shared", fetch_shared)
    out = await mem.handle_memory_get(_input())
    assert out.shared is None and "shared" not in out.model_dump() and asked == []
    assert (await mem.handle_memory_get(_input(include_shared=True))).shared is False
    copy = {"tombstoned_at": datetime(2026, 9, 13)}
    assert (await mem.handle_memory_get(_input(include_shared=True))).shared is False
    copy = {"tombstoned_at": None}
    out = await mem.handle_memory_get(_input(include_shared=True))
    assert out.shared is True and out.model_dump()["shared"] is True
    assert asked == [("o", "ns", "k")] * 3
    with pytest.raises(PastTimeUnsupportedError, match="include_shared"):
        await mem.handle_memory_get(_input(include_shared=True, known_as_of=datetime.now(UTC)))


@pytest.mark.asyncio
async def test_include_embedding_models_names_the_models_holding_a_vector_of_the_served_text(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read cannot tell which embedding models hold a vector of the row it
    serves: an operator cannot check that an import or a re-embed left the row searchable.
    The vectors are those of the served row's own key and text, read only on request; none
    answers an empty list, and a time field refuses the flag."""
    from server.core.errors import PastTimeUnsupportedError
    from server.core.hashing import served_content_sha256

    asked: list[tuple[Any, ...]] = []
    models: list[str] = []

    env.row = env.row.model_copy(update={"applies_when": ["billing", "refund"]})

    async def vector_models(
        org: str, namespace: str, ident: Any, sha: str, cues: list[str]
    ) -> list[str]:
        asked.append((org, namespace, ident, sha, cues))
        return list(models)

    monkeypatch.setattr(mem, "vector_models", vector_models)
    out = await mem.handle_memory_get(_input())
    assert out.embedding_models is None and "embedding_models" not in out.model_dump()
    assert asked == []
    out = await mem.handle_memory_get(_input(include_embedding_models=True))
    assert out.model_dump()["embedding_models"] == []
    models.append("m1")
    out = await mem.handle_memory_get(_input(include_embedding_models=True))
    assert out.model_dump()["embedding_models"] == ["m1"]
    sha = served_content_sha256({"text": "deploys on Tuesday"})
    assert out.content_sha256 == sha
    assert asked == [("o", "ns", ("a", "-", "-", "k"), sha, ["billing", "refund"])] * 2
    with pytest.raises(PastTimeUnsupportedError, match="include_embedding_models"):
        await mem.handle_memory_get(
            _input(include_embedding_models=True, known_as_of=datetime.now(UTC))
        )


@pytest.mark.asyncio
async def test_include_embedding_models_reads_no_vector_for_an_answer_without_the_field(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the flag reads the row's vectors for an answer that carries no
    `embedding_models`: a miss, an unchanged poll and a field list that leaves the field
    out pay no read and answer no field."""
    from server.memory import store as memory_repo

    asked: list[str] = []

    async def vector_models(*args: Any) -> list[str]:
        asked.append("read")
        return ["m1"]

    monkeypatch.setattr(mem, "vector_models", vector_models)
    polled = await mem.handle_memory_get(_input(include_embedding_models=True, if_version=7))
    assert polled.unchanged and "embedding_models" not in polled.model_dump()
    projected = await mem.handle_memory_get(_input(include_embedding_models=True, fields=["value"]))
    assert projected.value is not None and "embedding_models" not in projected.model_dump()

    async def none(identity: Any, key: str, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", none)
    missed = await mem.handle_memory_get(_input(include_embedding_models=True))
    assert not missed.found and "embedding_models" not in missed.model_dump()
    assert asked == []


def _types_vote(monkeypatch: pytest.MonkeyPatch, answer: dict[str, str] | None) -> list[Any]:
    """The type vote a memory read asks for (`facts._memory_types`), answering `answer`,
    or failing for None; the reads it was asked, and each `entity_types_unread` noted, in
    order."""
    from server.memory.app import facts

    asked: list[Any] = []

    async def vote(org: str, namespace: str, entities: Any, *, op: str) -> dict[str, str]:
        asked.append((org, namespace, list(entities), op))
        if answer is None:
            raise RuntimeError("TIMEOUT")
        return answer

    monkeypatch.setattr(facts, "_memory_types", vote)

    def partial(op: str, reason: str, *_a: Any) -> None:
        if reason == "entity_types_unread":
            asked.append((op, reason))

    monkeypatch.setattr(facts.degradations, "partial", partial)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{"acme": "account"}, None])
async def test_with_entity_types_answers_the_rows_types_and_null_when_the_vote_fails(
    env, monkeypatch: pytest.MonkeyPatch, answer: dict[str, str] | None
) -> None:
    """Fails when the flag reads types for an answer that did not ask, reads another
    namespace's or a sentinel, fails the read when the vote fails, or answers `{}` for a
    vote that failed: the inspector says the types could not be read only for `null`. A
    time field refuses the flag."""
    from server.core.errors import PastTimeUnsupportedError

    env.row = _row().model_copy(update={"entities": ["acme", "_none_"]})
    asked = _types_vote(monkeypatch, answer)
    assert "entity_types" not in (await mem.handle_memory_get(_input())).model_dump()
    assert asked == []
    out = await mem.handle_memory_get(_input(with_entity_types=True))
    assert out.found and out.model_dump()["entity_types"] == answer
    unread = [] if answer is not None else [("memory.get", "entity_types_unread")]
    assert asked == [("o", "ns", ["acme"], "memory.get"), *unread]
    with pytest.raises(PastTimeUnsupportedError, match="with_entity_types"):
        await mem.handle_memory_get(_input(with_entity_types=True, known_as_of=datetime.now(UTC)))


@pytest.mark.asyncio
async def test_with_entity_types_types_a_labelled_row_under_its_target(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the vote for a labelled row, stored in its target's derived shadow, is
    asked under the shadow's name: no type is registered there, and a label scope over a
    shadow's name is the plain filter, whose vote counts every row of the shadow, those of
    label sets the caller does not read too. The target's vote judges each row by the
    caller's scope."""
    env.row = _row().model_copy(update={"entities": ["acme"], "namespace": "ns~derived"})
    asked = _types_vote(monkeypatch, {"acme": "account"})
    out = await mem.handle_memory_get(_input(with_entity_types=True))
    assert out.found and out.model_dump()["entity_types"] == {"acme": "account"}
    assert asked == [("o", "ns", ["acme"], "memory.get")]


@pytest.mark.asyncio
async def test_the_flagged_reads_run_at_once(env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when memory.get makes the vectors, shared-copy and entity-type reads one after
    another: each waits here until all three have started."""
    from server.memory.app import facts

    started = asyncio.Barrier(3)

    async def vector_models(*_a: Any) -> list[str]:
        await started.wait()
        return ["m1"]

    async def fetch_shared(*_a: Any, **_k: Any) -> None:
        await started.wait()

    async def vote(*_a: Any, **_k: Any) -> dict[str, str]:
        await started.wait()
        return {}

    env.row = _row().model_copy(update={"entities": ["acme"]})
    monkeypatch.setattr(mem, "vector_models", vector_models)
    monkeypatch.setattr(mem, "fetch_shared", fetch_shared)
    monkeypatch.setattr(facts, "_memory_types", vote)
    flags = {"include_embedding_models": True, "include_shared": True, "with_entity_types": True}
    out = await asyncio.wait_for(mem.handle_memory_get(_input(**flags)), timeout=10)
    assert (out.embedding_models, out.shared, out.entity_types) == (["m1"], False, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("reached", [True, False])
async def test_get_by_id_reads_the_types_in_the_namespace_that_holds_the_row(
    env, monkeypatch: pytest.MonkeyPatch, reached: bool
) -> None:
    """Fails when a read by id labels the row's entities from another namespace than the
    one holding it, or when a caller who does not reach that namespace gets any other
    answer than the one for a missing row, or a type read. A time field refuses the flag."""
    import server.memory.store as memory_repo
    from server.core.errors import PastTimeUnsupportedError
    from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetByIdOutput

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return _row().model_copy(update={"entities": ["acme"]})

    async def reach(*_a: Any, **_k: Any) -> bool:
        return reached

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", one_holder)
    monkeypatch.setattr("server.auth.authz.row_in_scope", reach)
    monkeypatch.setattr("server.auth.authz.row_reach", reach)
    asked = _types_vote(monkeypatch, {"acme": "account"})
    ask = MemoryGetByIdInput(
        org="acme", memory_id="11111111-1111-1111-1111-111111111111", with_entity_types=True
    )
    out = await mem.handle_memory_get_by_id(ask)
    if reached:
        assert out.found and out.model_dump()["entity_types"] == {"acme": "account"}
        assert asked == [("acme", "ns", ["acme"], "memory.get_by_id")]
    else:
        assert out == MemoryGetByIdOutput(found=False) and asked == []
    with pytest.raises(PastTimeUnsupportedError, match="with_entity_types"):
        await mem.handle_memory_get_by_id(ask.model_copy(update={"known_as_of": datetime.now(UTC)}))


@pytest.mark.asyncio
@pytest.mark.parametrize("omit_high_value", [True, False])
async def test_get_by_id_types_no_entity_of_a_high_row_it_answers_without_its_value(
    env, monkeypatch: pytest.MonkeyPatch, omit_high_value: bool
) -> None:
    """Fails when a read by id that withholds a 'high' row's value answers the names of its
    entities as `entity_types` keys, or reads a vote for them: the names are its content,
    and such a read audits no sensitive read. A read that serves the value audits it and
    types its entities."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryGetByIdInput

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return _row(sensitivity="high").model_copy(update={"entities": ["acme"]})

    async def reach(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", one_holder)
    monkeypatch.setattr("server.auth.authz.row_in_scope", reach)
    monkeypatch.setattr("server.auth.authz.row_reach", reach)
    asked = _types_vote(monkeypatch, {"acme": "account"})
    out = await mem.handle_memory_get_by_id(
        MemoryGetByIdInput(
            org="acme",
            memory_id="11111111-1111-1111-1111-111111111111",
            omit_high_value=omit_high_value,
            with_entity_types=True,
        )
    )
    if omit_high_value:
        assert out.found and out.value is None and out.model_dump()["entity_types"] == {}
        assert asked == [] and env.audits == []
    else:
        assert out.model_dump()["entity_types"] == {"acme": "account"}
        assert env.audits == ["memory.sensitive_read"]
