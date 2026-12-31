"""`id_namespace.namespaces_for_ids`: a page of memory ids, each resolved to the one
namespace holding a live head of it that the caller reaches, by one read of the heads
and one reach check a namespace; an id in none, in several, or behind a grant that could
not be read answers nothing, as `memory.get_by_id` does, and a grant that could not be
read is reported without naming its id; an id held only under a reserved name answers
nothing, since no caller reaches one. A page of added documents names its namespace."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime

import pydantic
import pytest

import server.auth.authz as authz
import server.auth.fail_closed as fail_closed
import server.memory.store as memory_repo
from server.core import label_scope, naming
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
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
ROW_REACH = authz.row_reach  # the real check, before the fixture replaces it


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def live_heads(org: str, ids: Sequence[str], **kw: object) -> list[IdHead]:
        seen.append(f"heads:{len(ids)}")
        return [h for h in HEADS if h.memory_id in ids]

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        seen.append(f"reach:{ns}:{role.name.lower()}")
        return REACH[ns]

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(memory_repo, "live_heads", live_heads)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: seen.append("unverified"))
    return seen


async def test_a_page_reads_the_heads_once_and_each_namespace_once(calls: list[str]) -> None:
    found, unverified = await id_namespace.namespaces_for_ids("acme", [A, B, C, D, E])
    assert (found, unverified) == ({A: "eng"}, True)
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


async def test_an_id_is_answered_under_each_spelling_given(calls: list[str]) -> None:
    """The heads carry the canonical id: an id sent upper case, braced or as a URN is
    answered under the spelling sent, so a caller that answers each id it was sent
    never also calls that id missing."""
    spellings = [A.upper(), f"{{{A}}}", f"urn:uuid:{A}"]
    found = await id_namespace.namespaces_for_ids("acme", spellings)
    assert found == (dict.fromkeys(spellings, "eng"), False)
    assert calls[0] == "heads:1"


async def test_an_id_no_namespace_holds_answers_nothing(calls: list[str]) -> None:
    assert await id_namespace.namespaces_for_ids("acme", ["not-a-head"]) == ({}, False)


async def test_ids_none_of_which_is_a_uuid_read_nothing(
    calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No head carries an id that is no UUID. Fails when a lookup of such ids, one or many,
    builds the org-wide label scope, which reads the publication requests naming the
    caller, or reads any head or grant."""
    loads: list[object] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loads.append(targets)
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await id_namespace.namespaces_for_ids("acme", ["not-a-head"]) == ({}, False)
    assert await id_namespace.namespace_for_id("acme", "not-a-head", strong=True) is None
    assert (calls, loads) == ([], [])


async def test_an_id_in_a_namespace_the_caller_does_not_reach_answers_as_missing(
    calls: list[str],
) -> None:
    assert await id_namespace.namespaces_for_ids("acme", [D]) == ({}, False)
    # Behind a grant that could not be read: the same answer, and the caller is told.
    assert await id_namespace.namespaces_for_ids("acme", [C]) == ({}, True)


async def test_a_holder_under_a_reserved_name_is_never_reached(
    calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`check_authorized` refuses every reserved name, so an id held only in a derived
    shadow or a mirror answers nothing, as one no namespace holds, unlike
    `namespace_for_id`, which answers a shadow's head as its target's."""
    shadow = naming.shadow_of("eng")

    async def live_heads(org: str, ids: Sequence[str], **kw: object) -> list[IdHead]:
        return [IdHead(shadow, C, None, "active", False)]

    monkeypatch.setattr(memory_repo, "live_heads", live_heads)
    monkeypatch.setattr(authz, "row_reach", ROW_REACH)
    assert await id_namespace.namespaces_for_ids("acme", [C]) == ({}, False)
    assert "unverified" not in calls


async def test_a_soft_deleted_holder_is_left_out(
    calls: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """As `namespace_for_id` answers it: a soft-deleted copy holds no id, so B, held in
    `eng` and a deleted `ops`, is `eng`'s; a directory that could not be read answers no
    id, is logged as `without_soft_deleted` logs it, and the caller is told."""

    async def ops_deleted(org: str) -> frozenset[str]:
        return frozenset({"ops"})

    monkeypatch.setattr(id_namespace, "soft_deleted", ops_deleted)
    assert await id_namespace.namespaces_for_ids("acme", [B]) == ({B: "eng"}, False)

    async def unread(org: str) -> frozenset[str]:
        raise BackendUnavailableError("directory down")

    monkeypatch.setattr(id_namespace, "soft_deleted", unread)
    with caplog.at_level(logging.WARNING, logger=id_namespace.__name__):
        assert await id_namespace.namespaces_for_ids("acme", [A]) == ({}, True)
    assert "unverified" in calls
    (line,) = caplog.messages
    assert "acme" in line and "BackendUnavailableError" in line


def test_a_page_of_documents_names_its_namespace() -> None:
    with pytest.raises(pydantic.ValidationError, match="names their namespace"):
        AddedRowsPage(documents=["drive://doc/1"])
    assert AddedRowsPage(memories=[A]).namespace is None
