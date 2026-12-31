"""A source purge's receipt (`knowledge.source.copies_purged`) counts every copy the purge
reached, and names the legal holds that deferred some, whatever each reader of the
namespace may read: a copy can carry a removal entry a reader does not hold, and every
reader of the namespace reads the row. So `audit.list` and an erasure export answer its
counts null and no holds, with no row hash, to a reader whose label scope of the
namespace leaves a row out, and a snapshot's audit tail answers every caller so.

Each case runs two worlds that differ only in a copy the purge reached carrying a removal
entry the reader does not hold, which a legal hold deferred. A defect these fail on: a
count, a hold or a row hash that tells a world with the hidden copy from one without it.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.insights.app import audit as audit_list
from server.insights.store import audit as audit_store
from server.knowledge.app import revocation_purge, source_revocation
from server.knowledge.domain import removals
from server.knowledge.store.revocation_queue import Revocation
from server.observability import audit
from tests.unit.test_assigned_source import HOME, ORG
from tests.unit.test_source_retirement_labels import AT, _scoped, _stored
from tests.unit.test_source_revocation import SRC

HOLD = 7
# What the receipt says to every reader, in either world.
NAMED = {
    "source": "notes",
    "source_id": "s-1",
    "kind": "gdrive",
    "cause": "credential_revoked",
    "mechanism": "revocation",
    "done_at": (AT + timedelta(minutes=20)).isoformat(),
    "learned_at": AT.isoformat(),
    "due_by": (AT + timedelta(hours=1)).isoformat(),
    "late": False,
    "mirrored": False,
}
WITHHELD = {**NAMED, "removed": None, "deferred": None, "purged": None}


def _entry(copy: str) -> Revocation:
    """A finished purge that removed one copy every reader reads and, in the world with it,
    the hidden copy, which hold HOLD deferred."""
    hidden = copy == "hidden"
    return Revocation(
        org=ORG,
        namespace=HOME,
        name="notes",
        source_id="s-1",
        kind="gdrive",
        homes=(HOME,),
        tag="source:notes",
        prefix="",
        cause="credential_revoked",
        learned_at=AT,
        due_by=AT + timedelta(hours=1),
        removal_cause="credential_revoked",
        state="done",
        removed=1 + hidden,
        purged=1,
        deferred=int(hidden),
        hold_ids=(HOLD,) if hidden else (),
        done_at=AT + timedelta(minutes=20),
    )


async def _receipts(monkeypatch: pytest.MonkeyPatch, copy: str) -> list[audit_store.AuditRow]:
    """The receipt the revocation leg files for `_entry(copy)` and the one a Slack source's
    purge files for the same counts, as `loom.audit_log` stores them."""
    subjects: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        assert event_type == removals.COPIES_PURGED
        subjects.append(row["subject"])
        return ""

    monkeypatch.setattr(audit, "emit_strict", emit)
    entry = _entry(copy)
    await revocation_purge._receipt(entry, mirrored=False)
    await source_revocation.write_receipt(
        SRC,
        cause="credential_revoked",
        removed=entry.removed,
        deferred=entry.deferred,
        mirrored=False,
        actor="worker:knowledge-sync",
        now=AT,
    )
    return _stored(subjects, removals.COPIES_PURGED)


def _withheld_slack() -> dict[str, Any]:
    """The Slack source's receipt as a reader not served every row reads it."""
    return {
        "source": SRC.name,
        "source_id": SRC.source_id,
        "kind": SRC.kind,
        "cause": "credential_revoked",
        "mechanism": "revocation",
        "done_at": AT.isoformat(),
        "mirrored": False,
        "removed": None,
        "deferred": None,
    }


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_receipt_answers_no_count_or_hold_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The receipt counts 2 removed, 1 deferred and names hold HOLD in the world with the
    hidden copy, 1 and 0 and no hold without. Fails when `audit.list` answers a reader
    whose scope of the namespace leaves a row out a count, a hold or the stored row's
    hash."""
    _scoped(monkeypatch, hides=True)
    stored = await _receipts(monkeypatch, copy)
    served = await audit_list._caller_rows(ORG, stored)
    assert [(json.loads(r.subject), r.row_hash) for r in served] == [
        (WITHHELD, ""),
        (_withheld_slack(), ""),
    ]


async def test_a_receipt_answers_no_count_or_hold_where_the_readers_removals_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope whose removals could not be read is answered the receipt's counts
    or holds: it may leave any row out."""

    async def unread(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, summary_unread=True)

    monkeypatch.setattr(label_scope, "_loader", unread)
    stored = await _receipts(monkeypatch, "hidden")
    served = await audit_list._caller_rows(ORG, stored)
    assert [(json.loads(r.subject), r.row_hash) for r in served] == [
        (WITHHELD, ""),
        (_withheld_slack(), ""),
    ]


async def test_a_receipt_is_answered_as_stored_to_a_reader_served_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch, hides=False)
    stored = await _receipts(monkeypatch, "hidden")
    served = await audit_list._caller_rows(ORG, stored)
    assert [(r.subject, r.row_hash) for r in served] == [(r.subject, r.row_hash) for r in stored]
    assert json.loads(served[0].subject)["hold_ids"] == [HOLD]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_namespace_export_answers_a_receipt_by_the_readers_scope(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when an erasure export of the namespace answers a reader whose scope of it
    leaves a row out a receipt's count or hold, or cuts one for a reader served every
    row."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=hides)
    stored = await _receipts(monkeypatch, copy)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject} for r in stored
    ]
    _, audited = await handlers._as_answered(ORG, [], rows)
    answered = [json.loads(str(r["subject"])) for r in audited]
    if hides:
        assert answered == [WITHHELD, _withheld_slack()]
    else:
        assert [r["subject"] for r in audited] == [r.subject for r in stored]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_snapshot_tail_answers_no_receipt_count_or_hold_to_any_caller(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when a snapshot's audit tail holds a receipt's count or hold, for any caller:
    the file leaves the server, and its readers' scopes are checked by nobody."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    stored = [r.model_dump() for r in await _receipts(monkeypatch, copy)]

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return stored if "loom.audit_log" in sql else []

        async def query_one(self, sql: str, params: Any = None, **_: Any) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    _scoped(monkeypatch, hides=hides)
    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=HOME, include_audit_tail_n=10)
    )
    tail = sorted(json.dumps(json.loads(a.subject_json), sort_keys=True) for a in out.audit_tail)
    assert tail == sorted(json.dumps(w, sort_keys=True) for w in (WITHHELD, _withheld_slack()))


def test_a_receipt_given_as_any_mapping_is_cut() -> None:
    """Fails when the cut keeps a count or the holds of a receipt, or adds a key the
    receipt did not have."""
    given = {**NAMED, "removed": 2, "deferred": 1, "purged": 1, "hold_ids": [HOLD]}
    assert removals.uncounted(removals.COPIES_PURGED, given) == WITHHELD
    slack = {k: v for k, v in given.items() if k not in ("purged", "hold_ids")}
    assert removals.uncounted(removals.COPIES_PURGED, slack) == {
        **NAMED,
        "removed": None,
        "deferred": None,
    }
