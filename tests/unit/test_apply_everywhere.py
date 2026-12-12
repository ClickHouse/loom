"""memory.apply_everywhere: a memory kept for one session, branch or person is revised to a
version without its scope tags, through memory.update_by_id's revision path, and an undo
writes the previous version's tags back while the two newest versions differ in them
alone. The table is the in-process `MemoryStore`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory.api.models_crud import (
    MemoryApplyEverywhereInput,
    MemorySetInput,
    MemoryUpdateByIdInput,
)
from server.memory.app import apply_everywhere as ae
from server.memory.app import update as update_mod
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS, KEY = "acme", "shop", "port_now"
SCOPED = ["topic", "scope:session", "lineage:s1"]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """The store behind the write paths, the key resolution and the history read."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    monkeypatch.setattr(ae, "live_rows_for_key", store.live_rows_for_key)

    async def history(input: Any) -> SimpleNamespace:
        """memory.history's two newest versions of the key, from the store's versions."""
        head = store.head(memory_key=input.memory_key, agent=input.agent)
        versions = store.history(str(head["memory_id"])) if head else []
        newest = sorted(versions, key=lambda r: -int(r["version"]))[: input.limit]
        return SimpleNamespace(
            rows=[
                SimpleNamespace(
                    version=int(r["version"]),
                    tags=list(r["tags"]),
                    content_sha256=r["content_sha256"],
                )
                for r in newest
            ]
        )

    monkeypatch.setattr(ae, "handle_memory_history", history)
    return store


async def _seed(
    tags: list[str], *, agent: str = "claude-code", key: str = KEY, char_limit: int | None = None
) -> str:
    out = await write_mod.handle_memory_set(
        MemorySetInput(
            org=ORG,
            namespace=NS,
            agent=agent,
            memory_key=key,
            value="use port 8081 for now",
            tags=tags,
            classify=False,
            char_limit=char_limit,
        )
    )
    return out.memory_id


def _apply(memory_id: str = "", **more: Any) -> Any:
    return ae.handle_memory_apply_everywhere(
        MemoryApplyEverywhereInput(org=ORG, memory_id=memory_id, **more)
    )


def _head(store: MemoryStore) -> dict[str, Any]:
    head = store.head(memory_key=KEY)
    assert head is not None
    return head


async def test_apply(store: MemoryStore) -> None:
    memory_id = await _seed(SCOPED)
    before = _head(store)
    out = await _apply(memory_id)
    assert (out.applied, out.reason, out.scope_before, out.scope_after) == (
        True,
        "",
        "session",
        "everywhere",
    )
    head = _head(store)
    # The scope tags leave and the provenance stays; the text is the same.
    assert sorted(head["tags"]) == ["lineage:s1", "topic"]
    assert head["value"] == before["value"]
    assert int(head["version"]) > int(before["version"])
    assert (out.memory_id, out.memory_key, out.namespace) == (memory_id, KEY, NS)
    assert out.new_version == int(head["version"])
    assert out.content_sha256 == head["content_sha256"]


async def test_not_scoped(store: MemoryStore) -> None:
    memory_id = await _seed(["topic"])
    written = len(store.versions)
    out = await _apply(memory_id)
    assert (out.applied, out.reason, out.scope_before, out.scope_after) == (
        False,
        "not_scoped",
        "everywhere",
        "everywhere",
    )
    assert len(store.versions) == written


async def test_undo(store: MemoryStore) -> None:
    memory_id = await _seed(SCOPED)
    await _apply(memory_id)
    out = await _apply(memory_id, undo=True)
    assert (out.applied, out.scope_before, out.scope_after) == (True, "everywhere", "session")
    assert sorted(_head(store)["tags"]) == sorted(SCOPED)
    # An undo of the undo has nothing to give back: its last change was no apply.
    again = await _apply(memory_id, undo=True)
    assert (again.applied, again.reason) == (False, "nothing_to_undo")


async def test_apply_and_undo_keep_the_cap_and_name_the_branch(store: MemoryStore) -> None:
    """Only the scope tags change: the row's char cap stays through an apply and an undo,
    and both answers name the branch of the scope removed or restored."""
    branch = ["scope:branch", "branch:feat/x", "repo:0123456789"]
    memory_id = await _seed(branch, char_limit=200)
    applied = await _apply(memory_id)
    assert (applied.scope_before, applied.fact_branch) == ("branch", "feat/x")
    assert _head(store)["char_limit"] == 200
    undone = await _apply(memory_id, undo=True)
    assert (undone.applied, undone.scope_after, undone.fact_branch) == (True, "branch", "feat/x")
    head = _head(store)
    assert (sorted(head["tags"]), head["char_limit"]) == (sorted(branch), 200)


async def test_apply_holds_the_head_it_read(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An apply sent without `if_match_sha256` is conditional on the head it was decided
    on: a revision of the value since then answers 409, and the new value stays."""
    memory_id = await _seed(SCOPED)
    resolve = ae._resolve

    async def raced(input: MemoryApplyEverywhereInput) -> Any:
        head = await resolve(input)
        await update_mod.handle_memory_update_by_id(
            MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="use port 8082 for now")
        )
        return head

    monkeypatch.setattr(ae, "_resolve", raced)
    with pytest.raises(HTTPException) as e:
        await _apply(memory_id)
    assert (e.value.status_code, e.value.detail["code"]) == (409, "PRECONDITION_FAILED")
    head = _head(store)
    assert head["tags"] == SCOPED and "8082" in str(head["value"])


async def test_undo_refuses_after_edit(store: MemoryStore) -> None:
    memory_id = await _seed(SCOPED)
    await _apply(memory_id)
    await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="use port 8082 for now")
    )
    written = len(store.versions)
    out = await _apply(memory_id, undo=True)
    assert (out.applied, out.reason, out.scope_after) == (False, "nothing_to_undo", "everywhere")
    assert len(store.versions) == written


async def test_history_behind(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    memory_id = await _seed(SCOPED)
    await _apply(memory_id)

    async def lagging(input: Any) -> SimpleNamespace:
        return SimpleNamespace(rows=[SimpleNamespace(version=1, tags=SCOPED, content_sha256="")])

    monkeypatch.setattr(ae, "handle_memory_history", lagging)
    out = await _apply(memory_id, undo=True)
    assert (out.applied, out.reason) == (False, "history_behind")


async def test_if_match_409(store: MemoryStore) -> None:
    memory_id = await _seed(SCOPED)
    written = len(store.versions)
    with pytest.raises(HTTPException) as e:
        await _apply(memory_id, if_match_sha256="0" * 64)
    assert (e.value.status_code, e.value.detail["code"]) == (409, "PRECONDITION_FAILED")
    assert len(store.versions) == written


async def test_other_namespace_not_found(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row in a namespace the caller cannot write answers as a missing one, by id and
    by key, and nothing is written."""
    from server.auth import authz

    memory_id = await _seed(SCOPED)

    async def no_reach(org: str, namespace: str, role: Any = None) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", no_reach)
    monkeypatch.setattr(ae, "row_reach", no_reach)
    written = len(store.versions)
    assert (await _apply(memory_id)).reason == "not_found"
    assert (await _apply(namespace=NS, memory_key=KEY)).reason == "not_found"
    assert len(store.versions) == written


async def test_key_ambiguous_409(store: MemoryStore) -> None:
    await _seed(SCOPED, agent="claude-code")
    await _seed(SCOPED, agent="codex")
    with pytest.raises(HTTPException) as e:
        await _apply(namespace=NS, memory_key=KEY)
    assert (e.value.status_code, e.value.detail["code"]) == (409, "AMBIGUOUS_KEY")
    assert {c["agent"] for c in e.value.detail["candidates"]} == {"claude-code", "codex"}
    # A named agent narrows it to one row.
    out = await _apply(namespace=NS, memory_key=KEY, agent="codex")
    assert out.applied and store.head(memory_key=KEY, agent="claude-code")["tags"] == SCOPED


async def test_key_with_agent_wildcard(store: MemoryStore) -> None:
    memory_id = await _seed(SCOPED)
    out = await _apply(namespace=NS, memory_key=KEY, agent="*")
    assert (out.applied, out.memory_id) == (True, memory_id)


async def test_pinned_conflict_409(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The revision is checked as an everywhere write: a pinned memory it contradicts
    refuses it, and the row keeps its scope."""
    from server.memory.app import conflicts as cf

    memory_id = await _seed(SCOPED)

    async def pinned(**_: Any) -> ConflictResult:
        return ConflictResult(verdict="rejected", peers=[], pinned_blocker_id="pinned-id")

    monkeypatch.setattr(cf, "check_on_commit", pinned)
    with pytest.raises(HTTPException) as e:
        await _apply(memory_id)
    assert (e.value.status_code, e.value.detail["code"]) == (409, "PINNED_CONFLICT")
    assert e.value.detail["pinned_blocker_id"] == "pinned-id"
    assert _head(store)["tags"] == SCOPED


@pytest.mark.parametrize(
    "named",
    [{}, {"namespace": NS}, {"memory_key": KEY}, {"memory_id": "x", "memory_key": KEY}],
)
async def test_names_one_memory(store: MemoryStore, named: dict[str, str]) -> None:
    from server.core.errors import ValidationError

    with pytest.raises(ValidationError):
        await ae.handle_memory_apply_everywhere(MemoryApplyEverywhereInput(org=ORG, **named))
