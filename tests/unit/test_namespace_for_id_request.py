"""`namespace_for_id`'s `via_request`: a caller that reaches no holder of a row still gets the
target of the shadow where an open publication request naming it lets it read that row, and
only the reads whose label scope serves the requested version alone ask for it
(`memory.get_by_id` addressed by the id alone, and the disclosure's read of its row); a read
as of a past time, whose history reads serve no requested version, does not."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import authz, fail_closed, namespace_labels
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import RequestedRow
from server.memory.app import id_namespace
from server.operations.base import Role

ROOT = Path(__file__).resolve().parents[2]
ROW = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192"
OTHER = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708193"
SHADOW = "t~derived"
SHA = "a" * 64


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A row held only in `t`'s shadow, which no grant of the caller reaches, and the rows
    the open requests naming the caller let in (`requested`, by shadow). The holders are
    named as `namespaces_of_id` names them: a shadow's head by its target; `gone`: the
    org's soft-deleted namespaces."""
    state: dict[str, Any] = {"requested": {}, "stored": ["t"], "reached": None, "gone": ()}

    async def namespaces_of_id(org: str, memory_id: str, **_: Any) -> list[str]:
        return list(state["stored"])

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset(state["gone"])

    async def requested_rows(org: str) -> Mapping[str, tuple[RequestedRow, ...]]:
        return state["requested"]

    async def row_reach(org: str, namespace: str, role: Role) -> bool:
        return state["reached"] == namespace

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(namespace_labels, "requested_rows", requested_rows)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(request_work, "note_row_namespace", lambda org, namespace: None)
    return state


async def test_a_requested_row_is_found_only_through_the_request(world: dict[str, Any]) -> None:
    world["requested"] = {SHADOW: (RequestedRow(ROW, 7, SHA, "t"),)}
    assert await id_namespace.namespace_for_id("acme", ROW, Role.VIEWER, strong=False) is None
    found = await id_namespace.namespace_for_id(
        "acme", ROW, Role.VIEWER, strong=False, via_request=True
    )
    assert found == "t"
    # A request lets a holder read; it never lets one write.
    assert (
        await id_namespace.namespace_for_id(
            "acme", ROW, Role.WRITER, strong=False, via_request=True
        )
        is None
    )


async def test_a_row_no_request_names_is_not_found(world: dict[str, Any]) -> None:
    world["requested"] = {SHADOW: (RequestedRow(OTHER, 7, SHA, "t"),)}
    assert (
        await id_namespace.namespace_for_id(
            "acme", ROW, Role.VIEWER, strong=False, via_request=True
        )
        is None
    )
    assert (
        await id_namespace.namespace_for_id(
            "acme", "not-an-id", Role.VIEWER, strong=False, via_request=True
        )
        is None
    )


async def test_a_soft_deleted_holder_is_never_found_through_a_request(
    world: dict[str, Any],
) -> None:
    """Fails when a namespace `namespace.delete` soft-deleted, which holds no memory id, is
    answered through a request left open on its shadow, or counts beside the live holder
    whose shadow holds the row under one: `u` is a restored copy of `t`, deleted since."""
    world["stored"], world["gone"] = ["t", "u"], {"u"}
    world["requested"] = {"u~derived": (RequestedRow(ROW, 7, SHA, "u"),)}
    assert (
        await id_namespace.namespace_for_id(
            "acme", ROW, Role.VIEWER, strong=False, via_request=True
        )
        is None
    )
    world["requested"][SHADOW] = (RequestedRow(ROW, 7, SHA, "t"),)
    found = await id_namespace.namespace_for_id(
        "acme", ROW, Role.VIEWER, strong=False, via_request=True
    )
    assert found == "t"


async def test_a_requested_row_whose_directory_read_fails_is_the_server_s(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a holder the directory could not check is answered through a request:
    it could be a soft-deleted copy. The read answers as for a missing id, marked as the
    server's failure."""
    world["requested"] = {SHADOW: (RequestedRow(ROW, 7, SHA, "t"),)}

    async def unread(org: str) -> frozenset[str]:
        raise BackendUnavailableError("the directory could not be read")

    monkeypatch.setattr(id_namespace, "soft_deleted", unread)
    request_work.begin()
    assert (
        await id_namespace.namespace_for_id(
            "acme", ROW, Role.VIEWER, strong=False, via_request=True
        )
        is None
    )
    assert fail_closed.answered_unverified()


async def test_a_holder_reached_by_a_grant_is_answered_as_before(world: dict[str, Any]) -> None:
    world["reached"] = "t"
    found = await id_namespace.namespace_for_id(
        "acme", ROW, Role.VIEWER, strong=False, via_request=True
    )
    assert found == "t"


async def test_only_the_requested_version_is_served_through_a_request(
    world: dict[str, Any],
) -> None:
    world["requested"] = {SHADOW: (RequestedRow(ROW, 7, SHA, "t"),)}

    def row(label_set_id: int, content: str = SHA) -> Any:
        return SimpleNamespace(
            memory_id=ROW, label_set_id=label_set_id, content_sha256=content, namespace=SHADOW
        )

    assert not await id_namespace.requested_only("acme", "t", row(7))
    assert await id_namespace.requested_only("acme", "t", row(8))
    # Another version under the same label set, whichever path wrote it.
    assert await id_namespace.requested_only("acme", "t", row(7, "b" * 64))
    world["reached"] = "t"
    assert not await id_namespace.requested_only("acme", "t", row(8))


async def test_a_row_dropped_past_an_unread_grant_is_the_server_s(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row answered as missing because the caller's grant on its namespace
    could not be read leaves the request unmarked, so an outage reads as a missing row; or
    when the requested version, served whole through the request, marks it."""
    world["requested"] = {SHADOW: (RequestedRow(ROW, 7, SHA, "t"),)}

    async def unread(org: str, namespace: str, role: Role) -> None:
        return None

    monkeypatch.setattr(authz, "row_reach", unread)
    row = SimpleNamespace(memory_id=ROW, label_set_id=7, content_sha256=SHA, namespace=SHADOW)
    request_work.begin()
    assert not await id_namespace.requested_only("acme", "t", row)
    assert not fail_closed.answered_unverified()
    row.label_set_id = 8
    assert await id_namespace.requested_only("acme", "t", row)
    assert fail_closed.answered_unverified()


def _via_request_callers() -> set[tuple[str, str]]:
    """Each (file, function) of server/ that calls with `via_request=True`."""
    found: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and any(
                    k.arg == "via_request"
                    and isinstance(k.value, ast.Constant)
                    and k.value.value is True
                    for k in node.keywords
                ):
                    found.add((str(path.relative_to(ROOT)), fn.name))
    return found


def test_only_the_reads_that_serve_the_requested_version_alone_ask_for_it() -> None:
    assert _via_request_callers() == {
        ("server/memory/app/handlers.py", "handle_memory_get_by_id"),
        ("server/memory/app/disclose_row.py", "_read_row"),
    }
