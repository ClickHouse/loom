"""`audit.list` answers a row's `row_hash` only beside the subject the hash covers.

The hash is taken over the stored row (`server.observability.audit.audit_row`). A row
whose subject `audit.list` answers with a name, a count or an error's text left out
answers `row_hash` as '', the value a row that stores no hash answers; a row answered
as stored, or without its labels alone, answers the hash the row stores.

These tests fail when a row whose subject leaves something out carries the stored hash,
or when a row answered as stored, or without its labels alone, loses it.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.code.app import repos
from server.code.domain.repo_groups import DELETE_OP, SET_OP
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.app import restricted_access
from server.identity.domain.label_settings_audit import CHANGED_EVENT
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as handler
from server.insights.store.audit import AuditRow
from server.memory.domain.audit_naming import DECLASSIFIED_EVENT, MOVE_EVENT
from server.memory.domain.copy_rules import RUN_EVENT, SOURCE_NAMING_EVENTS
from server.observability import audit
from server.operations.base import Role

ORG, NS = "acme", "team"
NOW = datetime(2030, 1, 1, tzinfo=UTC)

LABEL_CHANGE = {
    "from": {"default_label": ["legal"]},
    "to": {"default_label": ["legal", "board"]},
    "counts": {"grant_holders": 3},
    "preview_sha256": "ab" * 32,
}
RUN = {"rule_id": "r1", "from_namespace": "board", "matched": 4, "applied": 2, "dry_run": False}
EDIT = {"group": "g", "members": ["code-a", "code-b"], "added": ["code-b"], "removed": []}
# A move's two rows: the op's own, filed where the documents were, and the row filed where
# they went.
LEFT = {"org": ORG, "namespace": NS, "to_namespace": "board", "source_uris": ["file:///a.md"]}
ARRIVED = {"from_namespace": "board", "source_uris": ["file:///a.md"]}
# A confirmed declassification's row, filed under its target.
DROPPED = {"target": NS, "dropped": ["legal", "board"], "count": 2, "preview_sha256": "ab" * 32}
# An erasure failure as a build before the error kind rule stored it: the driver's text.
DRIVER_TEXT = "memory.delete: DatabaseError: Code: 60. Table loom.memory does not exist"


def _stored(event: str, subject: dict[str, Any], request_id: str = "r1") -> AuditRow:
    """The row of `event` as the writer stores it, with the hash over it."""
    row = audit.audit_row(event, ORG, NS, "user:root", subject, request_id=request_id, ts=NOW)
    return AuditRow(**{name: row[name] for name in AuditRow.model_fields})


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[str]]:
    """What the caller reaches: the namespaces it reads as a viewer (`reads`) and the code
    namespaces `code.repos` lists to it (`listed`); none of either until a case adds one."""
    reach: dict[str, set[str]] = {"reads": set(), "listed": set()}

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        return namespace in reach["reads"]

    async def note(auth: Any, **_: Any) -> bool:
        return False

    async def listed(auth: Any, org: str, namespaces: Collection[str]) -> frozenset[str]:
        return frozenset(namespaces) & reach["listed"]

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    monkeypatch.setattr(repos, "listed", listed)
    return reach


async def _answered(row: AuditRow) -> tuple[bool, str]:
    """Whether `audit.list` answers `row`'s subject as stored, and the hash it answers."""
    [served] = await handler._caller_rows(ORG, [row])
    return served.subject == row.subject, served.row_hash


@pytest.mark.parametrize(
    ("reads", "whole"),
    [((), False), (("legal",), False), (("legal", "board"), True)],
    ids=["none", "some", "all"],
)
async def test_a_label_settings_row_answers_its_hash_only_beside_every_name(
    caller: dict[str, set[str]], reads: tuple[str, ...], whole: bool
) -> None:
    row = _stored(CHANGED_EVENT, LABEL_CHANGE)
    assert len(row.row_hash) == 64
    caller["reads"].update(reads)
    assert await _answered(row) == (whole, row.row_hash if whole else "")


@pytest.mark.parametrize("event", sorted(SOURCE_NAMING_EVENTS))
async def test_a_copy_row_answers_its_hash_only_to_a_reader_of_its_source(
    caller: dict[str, set[str]], event: str
) -> None:
    row = _stored(event, RUN)
    assert await _answered(row) == (False, "")
    caller["reads"].add("board")
    assert await _answered(row) == (True, row.row_hash)


@pytest.mark.parametrize("subject", ["not json", "[]"])
async def test_a_run_row_whose_subject_is_no_object_answers_no_hash(
    caller: dict[str, set[str]], subject: str
) -> None:
    """Its source cannot be read from it, so the subject is withheld whole, to a reader
    of its source too."""
    row = _stored(RUN_EVENT, RUN).model_copy(update={"subject": subject})
    caller["reads"].add("board")
    assert await _answered(row) == (False, "")


@pytest.mark.parametrize("subject", [LEFT, ARRIVED], ids=["left", "arrived"])
async def test_a_move_row_answers_its_hash_only_to_a_reader_of_its_other_end(
    caller: dict[str, set[str]], subject: dict[str, Any]
) -> None:
    row = _stored(MOVE_EVENT, subject)
    assert await _answered(row) == (False, "")
    caller["reads"].add("board")
    assert await _answered(row) == (True, row.row_hash)


@pytest.mark.parametrize(
    ("reads", "whole"),
    [((), False), (("legal",), False), (("legal", "board"), True)],
    ids=["none", "some", "all"],
)
async def test_a_declassification_row_answers_its_hash_only_beside_every_dropped_name(
    caller: dict[str, set[str]], reads: tuple[str, ...], whole: bool
) -> None:
    row = _stored(DECLASSIFIED_EVENT, DROPPED)
    assert len(row.row_hash) == 64
    caller["reads"].update(reads)
    assert await _answered(row) == (whole, row.row_hash if whole else "")


@pytest.mark.parametrize(
    ("event", "subject"),
    [
        (MOVE_EVENT, {"org": ORG, "namespace": NS, "source_uris": ["file:///a.md"]}),
        # A reviewed confirm rewrites nothing and drops nothing.
        (DECLASSIFIED_EVENT, {**DROPPED, "reviewed": True, "dropped": [], "count": 0}),
    ],
)
async def test_a_move_or_declassification_row_that_names_no_other_namespace_keeps_its_hash(
    caller: dict[str, set[str]], event: str, subject: dict[str, Any]
) -> None:
    row = _stored(event, subject)
    assert await _answered(row) == (True, row.row_hash)


@pytest.mark.parametrize("event", [MOVE_EVENT, DECLASSIFIED_EVENT])
@pytest.mark.parametrize("subject", ["not json", "[]"])
async def test_a_move_or_declassification_row_whose_subject_is_no_object_answers_no_hash(
    caller: dict[str, set[str]], event: str, subject: str
) -> None:
    """The namespaces it names cannot be read from it, so the subject is withheld whole,
    to a reader of `legal` and `board` too."""
    row = _stored(event, DROPPED).model_copy(update={"subject": subject})
    caller["reads"].update(("legal", "board"))
    assert await _answered(row) == (False, "")


@pytest.mark.parametrize("event", [SET_OP, DELETE_OP])
async def test_a_group_edit_answers_its_hash_only_beside_every_member(
    caller: dict[str, set[str]], event: str
) -> None:
    row = _stored(event, EDIT)
    for listed in ((), ("code-a",)):
        caller["listed"].update(listed)
        assert await _answered(row) == (False, "")
    caller["listed"].add("code-b")
    assert await _answered(row) == (True, row.row_hash)


async def test_a_trunk_access_change_answers_its_hash_only_beside_every_branch(
    caller: dict[str, set[str]],
) -> None:
    row = _stored("code.repo.set_access", {"applied_to": ["code-a", "code-b"]})
    caller["listed"].add("code-a")
    assert await _answered(row) == (False, "")
    caller["listed"].add("code-b")
    assert await _answered(row) == (True, row.row_hash)


@pytest.mark.parametrize(
    ("event", "field"), [("erasure.failed", "error"), ("erasure.abandoned", "last_error")]
)
async def test_an_erasure_failure_answers_its_hash_only_beside_its_stored_reason(
    caller: dict[str, set[str]], event: str, field: str
) -> None:
    cut = _stored(event, {"erasure_id": "e1", field: DRIVER_TEXT})
    assert await _answered(cut) == (False, "")
    kept = _stored(event, {"erasure_id": "e1", field: "memory.delete: DatabaseError"})
    assert await _answered(kept) == (True, kept.row_hash)


async def test_a_row_of_another_event_answers_the_hash_it_stores(
    caller: dict[str, set[str]],
) -> None:
    """The same fields under an event no reader scopes are answered as stored."""
    for subject in (LABEL_CHANGE, RUN, EDIT, LEFT, ARRIVED, DROPPED):
        row = _stored("memory.set", subject)
        assert await _answered(row) == (True, row.row_hash)


async def test_a_row_that_stores_no_hash_answers_none(caller: dict[str, set[str]]) -> None:
    unhashed = _stored("memory.set", {"memory_key": "k"}).model_copy(update={"row_hash": ""})
    assert await _answered(unhashed) == (True, "")


async def test_a_row_answered_without_its_labels_alone_keeps_its_hash(
    caller: dict[str, set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller served a row that names a labelled row holds every entry of its label, so
    the row keeps its hash; a subject that also leaves a name out answers none."""
    shadow = f"{NS}~derived"
    labels = [
        {"namespace": shadow, "input_namespaces": ["r1#0"], "label_set_id": 7, "reach_removed": []}
    ]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=(NS,), shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    judged = _stored("memory.conflict_resolver", {"memory_id": "m1", "row_labels": labels})
    assert "row_labels" in judged.subject
    [served] = await handler._caller_rows(ORG, [judged])
    assert json.loads(served.subject) == {"memory_id": "m1"}
    assert served.row_hash == judged.row_hash
    copied = _stored("memory.copy_to", {**RUN, "row_labels": labels})
    [served] = await handler._caller_rows(ORG, [copied])
    assert "row_labels" not in served.subject and served.row_hash == ""
    caller["reads"].add("board")
    [served] = await handler._caller_rows(ORG, [copied])
    assert "row_labels" not in served.subject and served.row_hash == copied.row_hash


async def test_a_page_answers_each_row_its_own_hash_and_pages_by_the_stored_rows(
    caller: dict[str, set[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row that answers no hash changes what the page's other rows answer,
    or the cursor of the page after it."""
    older = datetime(2029, 12, 31, tzinfo=UTC)
    rows = [
        _stored(CHANGED_EVENT, LABEL_CHANGE, "r3"),
        _stored("memory.set", {"memory_key": "k"}, "r2"),
        _stored(CHANGED_EVENT, LABEL_CHANGE, "r1").model_copy(update={"ts": older}),
    ]

    async def gate_row(op: str) -> None:
        return None

    async def list_page(org: str, **kw: Any) -> list[AuditRow]:
        before = kw.get("before")
        return [r for r in rows if before is None or (r.ts, r.request_id) < before][: kw["limit"]]

    caller["reads"].add(NS)  # the namespace the call names, and no name of a subject
    monkeypatch.setattr(handler, "gate_row", gate_row)
    monkeypatch.setattr(handler.audit_repo, "list_page", list_page)
    monkeypatch.setattr(handler, "get_client", lambda: None)
    asked = AuditListInput(org=ORG, namespace=NS, limit=2)
    out = await handler.handle_audit_list(asked)
    assert [(r.request_id, r.row_hash) for r in out.rows] == [("r3", ""), ("r2", rows[1].row_hash)]
    assert out.next_cursor is not None
    opened = handler.audit_pages.opened(handler.list_scope(asked, "audit.list"), out.next_cursor)
    assert opened == (rows[1].ts, "r2")
    hashes = await handler.handle_audit_list(asked.model_copy(update={"fields": ["row_hash"]}))
    assert [r.row_hash for r in hashes.rows] == ["", rows[1].row_hash]
