"""`id_namespace.namespaces_for_ids`: a page of memory ids, each resolved to the one
namespace holding a live head of it that the caller reaches, by one read of the heads
and one reach check a namespace; an id in none, in several, or behind a grant that could
not be read answers nothing, as `memory.get_by_id` does. A page of added documents names
its namespace."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pydantic
import pytest

import server.auth.authz as authz
import server.auth.fail_closed as fail_closed
import server.memory.store as memory_repo
from server.erasure.api.models_speaker import AddedRowsPage
from server.memory.app import id_namespace
from server.memory.store.rows import IdHead
from server.operations.base import Role

A, B, C, D, E = (f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 6))
HEADS = [
    IdHead("eng", A, None, "active", False),
    IdHead("eng", B, None, "active", False),
    IdHead("ops", B, None, "active", False),  # B: two reachable namespaces
    IdHead("vault", C, None, "active", False),  # C: a grant that could not be read
    IdHead("hr", D, None, "active", False),  # D: a namespace the caller does not reach
    IdHead("eng", E, datetime(2026, 1, 1, tzinfo=UTC), "active", False),  # E: deleted
]
REACH = {"eng": True, "ops": True, "vault": None, "hr": False}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def live_heads(org: str, ids: Sequence[str], **kw: object) -> list[IdHead]:
        seen.append(f"heads:{len(ids)}")
        return [h for h in HEADS if h.memory_id in ids]

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        seen.append(f"reach:{ns}:{role.name.lower()}")
        return REACH[ns]

    monkeypatch.setattr(memory_repo, "live_heads", live_heads)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: seen.append("unverified"))
    return seen


async def test_a_page_reads_the_heads_once_and_each_namespace_once(calls: list[str]) -> None:
    found = await id_namespace.namespaces_for_ids("acme", [A, B, C, D, E])
    assert found == {A: "eng"}
    assert calls[0] == "heads:5"
    reach = [c for c in calls if c.startswith("reach:")]
    assert (
        reach
        == sorted(set(reach))
        == [
            "reach:eng:viewer",
            "reach:hr:viewer",
            "reach:ops:viewer",
            "reach:vault:viewer",
        ]
    )
    assert "unverified" in calls


async def test_an_id_no_namespace_holds_answers_nothing(calls: list[str]) -> None:
    assert await id_namespace.namespaces_for_ids("acme", ["not-a-head"]) == {}


async def test_an_id_in_a_namespace_the_caller_does_not_reach_answers_as_missing(
    calls: list[str],
) -> None:
    assert await id_namespace.namespaces_for_ids("acme", [D]) == {}
    assert await id_namespace.namespaces_for_ids("acme", [C]) == {}


def test_a_page_of_documents_names_its_namespace() -> None:
    with pytest.raises(pydantic.ValidationError, match="names their namespace"):
        AddedRowsPage(documents=["drive://doc/1"])
    assert AddedRowsPage(memories=[A]).namespace is None
