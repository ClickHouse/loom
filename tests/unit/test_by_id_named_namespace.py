"""An in-process caller of an op by memory id that names the namespace of the row acts on
that namespace's row: the decision extractor's tag write, a correction plan's read of the
row it revises and a removal request's read of its decision.

A namespace restored from another's snapshot holds the same ids and values, and a
soft-deleted namespace holds no id for an op addressed by the id alone, so the id alone
would name another namespace's row, or none. The handlers run here over stand-in stores,
under the Postgres authority, whose head read is one function."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import authz, fail_closed
from server.core import pg, request_work
from server.core.hashing import served_content_sha256
from server.identity.app.request_scope import request_scope
from server.knowledge.api.models_reports import KnowledgeReportsRequestRemovalInput
from server.knowledge.app import correction_plan, removal_requests
from server.memory.api.models_crud import (
    MemoryGetByIdInput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
)
from server.memory.app import decision_extract, decision_trust, handlers, id_namespace, query
from server.memory.app import update as memory_update
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import pg_memory
from server.observability import audit
from server.operations.base import Role

pytestmark = pytest.mark.asyncio

MID = "6b47c9b7-0000-0000-0000-0000000000a1"
VALUE = "We ship the beta on Friday."
# The version of the id's head in each namespace: a restore writes its rows as fresh ones.
VERSIONS = {"x": 3, "y": 5}
TAGS = ["decision", "source-changed"]
# The states of a namespace `x` a call names: (the org's soft-deleted namespaces, the
# holders of the id).
ALONE_AND_DELETED = ({"x"}, ("x",))
BESIDE_A_LIVE_COPY = (set(), ("x", "y"))
DELETED_BESIDE_A_LIVE_COPY = ({"x"}, ("x", "y"))


def _head(namespace: str) -> dict[str, Any]:
    return {
        "memory_id": MID,
        "org": "o",
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": "beta-date",
        "memory_type": "decision",
        "value": f'"{VALUE}"',
        "confidence": 1.0,
        "version": VERSIONS[namespace],
        "created_at": "2026-02-01 00:00:00",
        "status": "active",
        "pinned": False,
        "run_id": "-",
        "source_trace": "",
        "source_resource_id": f"knowledge:{namespace}/zoom://m#Weekly",
        "tags": ["decision"],
        "entities": [],
        "evidence_count": 0,
        "recall_count": 0,
        "last_recalled_at": None,
    }


def _edge(key: Any) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=key,
        doc_namespace=key[0],
        source_uri="zoom://m",
        memory_id=MID,
        section="Weekly",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="p",
    )


class _CH:
    """Answers every statement empty: the reads beside the row find nothing."""

    async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


class _World:
    """The holders of `MID`, the org's soft-deleted namespaces and the caller's reach of
    each namespace (reached unless said: False, or None for a grant that could not be
    read); the namespaces whose head was read, whose grant was asked and at which role,
    and the rows written."""

    def __init__(self) -> None:
        self.holders: tuple[str, ...] = ("x",)
        self.deleted: set[str] = set()
        self.reach: dict[str, bool | None] = {}
        self.read: list[str] = []
        self.asked: list[tuple[str, Role]] = []
        self.written: list[tuple[str, list[str] | None]] = []

    def state(self, state: tuple[set[str], tuple[str, ...]]) -> None:
        self.deleted, self.holders = state


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def head(memory_id: str, *, namespace: str, **_: Any) -> dict[str, Any] | None:
        w.read.append(namespace)
        return _head(namespace) if namespace in w.holders else None

    async def holders(*_: Any, **__: Any) -> list[str]:
        return sorted(w.holders)

    async def reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        w.asked.append((namespace, role))
        return w.reach.get(namespace, True)

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset(w.deleted)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def edges(org: str, keys: list[Any]) -> dict[Any, Any]:
        return {k: [_edge(k)] for k in keys}

    async def no_facts(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def write(input: Any, existing: Any, *_: Any, **__: Any) -> MemoryUpdateByIdOutput:
        w.written.append((existing.namespace, input.tags))
        return MemoryUpdateByIdOutput(updated=True)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "head_by_id", head)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(memory_update, "get_client", lambda: _CH())
    monkeypatch.setattr(memory_update, "_update_live_row", write)
    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", no_facts)
    return w


def _by_id() -> MemoryGetByIdInput:
    return MemoryGetByIdInput(org="o", memory_id=MID)


def _tags() -> MemoryUpdateByIdInput:
    return MemoryUpdateByIdInput(org="o", memory_id=MID, tags=TAGS)


@pytest.mark.parametrize("state", [DELETED_BESIDE_A_LIVE_COPY, ALONE_AND_DELETED])
async def test_the_extractors_tag_write_lands_in_the_namespace_of_the_row_it_read(
    world: _World, state: tuple[set[str], tuple[str, ...]]
) -> None:
    """Fails when the decision extractor's tag write for a row it read in `x`, a
    soft-deleted namespace, lands in `y`, a live namespace restored from `x` that holds
    the id and the value the write's hash matches, or reports the row deleted where `x`
    alone holds the id."""
    world.state(state)
    row = SimpleNamespace(org="o", namespace="x", memory_id=MID, char_limit=None, value=VALUE)
    assert await decision_extract._set_tags(row, TAGS, label=None) == ""  # type: ignore[arg-type]
    assert world.written == [("x", TAGS)]
    assert world.read == ["x"] and world.asked == [("x", Role.WRITER)]


@pytest.mark.parametrize(
    "state", [ALONE_AND_DELETED, BESIDE_A_LIVE_COPY, DELETED_BESIDE_A_LIVE_COPY]
)
async def test_a_correction_plan_reads_the_row_it_revises_in_its_own_namespace(
    world: _World, state: tuple[set[str], tuple[str, ...]]
) -> None:
    """Fails when a correction plan filed in `x` shows the row a `revise` item changes as
    gone: `x` is soft-deleted, which a call that names it still reads, or a namespace
    restored from `x` holds the id too. Or when it reads that namespace's row."""
    world.state(state)
    sha = served_content_sha256(VALUE)
    plan = {"org": "o", "namespace": "x", "correction_id": "c1"}
    target = {"memory_id": MID, "version": 3, "content_sha256": sha}
    item = {"action": "revise", "target": target, "value": VALUE}
    current, moved = await correction_plan._existing(plan, item)
    # The stored row names no class, so the plan reads it as `imported`.
    assert current == {
        "value": VALUE,
        "version": 3,
        "content_sha256": sha,
        "source_class": "imported",
    }
    assert moved is False
    assert world.read == ["x"]


@pytest.mark.parametrize(
    "state", [ALONE_AND_DELETED, BESIDE_A_LIVE_COPY, DELETED_BESIDE_A_LIVE_COPY]
)
async def test_a_removal_request_reads_its_decision_in_its_own_namespace(
    world: _World, state: tuple[set[str], tuple[str, ...]]
) -> None:
    """Fails when a removal request filed in `x` answers that its decision was not found:
    `x` is soft-deleted, which a call that names it still reads, or a namespace restored
    from `x` holds the id too. Or when it reads that namespace's row."""
    world.state(state)
    asked = KnowledgeReportsRequestRemovalInput(
        org="o", namespace="x", target={"memory_id": MID}, remove_what="item"
    )
    target = await removal_requests._removal_target(asked)
    assert (target["target_kind"], target["target_key"], target["target_version"]) == (
        "memory",
        "beta-date",
        3,
    )
    assert world.read == ["x"]


async def test_a_named_namespace_is_read_at_the_ops_role_and_noted_for_the_calls_row(
    world: _World,
) -> None:
    """Fails when a read or a write by id in a named namespace asks another role than
    the op's, asks the grant of another holder, or leaves the call's ledger row outside
    the namespace it acted in."""
    world.state(BESIDE_A_LIVE_COPY)
    request_work.begin()
    got = await handlers.handle_memory_get_by_id(_by_id(), in_namespace="x")
    assert (got.found, got.namespace, got.version) == (True, "x", 3)
    assert request_work.row_namespace() == ("o", "x")
    request_work.begin()
    out = await memory_update.handle_memory_update_by_id(_tags(), in_namespace="x")
    assert out.updated and world.written == [("x", TAGS)]
    assert request_work.row_namespace() == ("o", "x")
    assert world.asked == [("x", Role.VIEWER), ("x", Role.WRITER)]
    assert not fail_closed.answered_unverified()


@pytest.mark.parametrize(("verdict", "marked"), [(None, True), (False, False)])
async def test_a_named_namespace_the_caller_does_not_reach_answers_as_missing(
    world: _World, verdict: bool | None, marked: bool
) -> None:
    """Fails when a read or a write by id in a named namespace the caller does not reach,
    or whose grant could not be read, serves or writes a row, there or in `y`, a holder
    the caller reaches; or when an unread grant leaves the request unmarked as the
    server's failure, or a refusal marks it."""
    world.state(BESIDE_A_LIVE_COPY)
    world.reach = {"x": verdict}
    request_work.begin()
    got = await handlers.handle_memory_get_by_id(_by_id(), in_namespace="x")
    assert got == handlers.MemoryGetByIdOutput(found=False)
    assert fail_closed.answered_unverified() is marked
    request_work.begin()
    out = await memory_update.handle_memory_update_by_id(_tags(), in_namespace="x")
    assert out == MemoryUpdateByIdOutput(updated=False)
    assert fail_closed.answered_unverified() is marked
    assert request_work.row_namespace() is None
    assert world.read == [] and world.written == []
    assert world.asked == [("x", Role.VIEWER), ("x", Role.WRITER)]


async def test_a_named_namespace_that_holds_no_row_of_the_id_answers_as_missing(
    world: _World,
) -> None:
    """Fails when a read or a write by id in a named namespace serves or writes the row
    another namespace holds under the id, or files the call in the namespace named: the
    answer is the one for an id no namespace holds."""
    world.holders = ("y",)
    request_work.begin()
    got = await handlers.handle_memory_get_by_id(_by_id(), in_namespace="x")
    assert got == handlers.MemoryGetByIdOutput(found=False)
    assert request_work.row_namespace() is None
    request_work.begin()
    out = await memory_update.handle_memory_update_by_id(_tags(), in_namespace="x")
    assert out == MemoryUpdateByIdOutput(updated=False)
    assert request_work.row_namespace() is None
    assert world.read == ["x", "x"] and world.written == []


async def test_a_text_that_is_no_id_names_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read by id in a named namespace sends ClickHouse a text that is no
    id: the statement fails, where the Postgres read answers no row."""

    class _Unread:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"a statement was sent: {name}")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    got = await memory_repo.get_by_id(
        "not-an-id", org="o", namespace="x", scope=request_scope(), ch=_Unread()
    )
    assert got is None


async def test_a_read_at_a_past_time_takes_no_named_namespace(world: _World) -> None:
    """Fails when a read with a time field drops the namespace its caller named without
    a word: it resolves the id alone, so it could answer another holder's row."""
    world.state(BESIDE_A_LIVE_COPY)
    at = _by_id().model_copy(update={"known_as_of": datetime(2020, 1, 1, tzinfo=UTC)})
    with pytest.raises(ValueError, match="takes no named namespace"):
        await handlers.handle_memory_get_by_id(at, in_namespace="x")
    assert world.read == []
