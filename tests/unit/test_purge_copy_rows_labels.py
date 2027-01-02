"""The audit rows that each name one document of their namespace by the keyed hash of its
address (`removals.ONE_DOCUMENT_EVENTS`): the `knowledge.document.removed`,
`.deferred` and `.purged` row a removal writes for one copy, a speaker erasure's
`knowledge.document.rewritten` row and the `erasure.hold_wait.finished` row of an erasure's
wait on a hold. A copy can carry a removal entry a reader of the namespace does not hold,
and the row names no label, so its existence, its hash and how many such rows there are tell
such a reader about a copy it is not served. `audit.list`, an erasure export and a snapshot's
audit tail serve such a row only to a reader whose label scope of the row's namespace leaves
no row out, a document check by day matches nothing for any other, a document check tells
any other that rows were left out (`documents_withheld`), and a compliance pack's estimate
counts none of them.

Each label case runs two worlds that differ only in a hidden copy's rows. A defect these fail
on: a served row, a matched hash or a count that tells a world with the hidden copy from one
without it, or a document check that does not say rows were left out.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.insights.api.models_audit import AuditListInput, AuditListRow
from server.insights.app import audit as audit_list
from server.insights.store import audit as audit_store
from server.insights.store import compliance as compliance_store
from server.knowledge.app import removal_audit
from server.knowledge.domain import removals
from server.observability import audit
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_assigned_source import HOME, ORG
from tests.unit.test_audit_document_filter import admin as admin  # the fixture
from tests.unit.test_source_retirement_labels import AT, _AuditLog, _scoped, _stored

SHARED = "https://docs.example.com/shared"
HIDDEN = "https://docs.example.com/hidden"
DELETED = "https://docs.example.com/deleted"


def _removed_row(uri: str) -> removal_audit.RemovedRow:
    return removal_audit.RemovedRow(
        org=ORG,
        namespace=HOME,
        source_uri=uri,
        item_type="meeting",
        item_time=AT,
        cause="privacy_request",
        source_name="notes",
        mechanism="request",
    )


async def _copy_rows(monkeypatch: pytest.MonkeyPatch, copy: str) -> list[audit_store.AuditRow]:
    """The rows a removal for good files for SHARED, which every reader reads, and, in the
    world with it, for HIDDEN, as `loom.audit_log` stores them, then a person's delete of
    one address, which names its address and is no such row. HIDDEN's removal a hold
    deferred; SHARED was removed and purged."""
    written: list[tuple[str, dict[str, Any]]] = []

    async def emit_many(event_type: str, **row: Any) -> None:
        written.extend((event_type, s) for s in row["subjects"])

    monkeypatch.setattr(audit, "emit_many", emit_many)
    for event, uris in (
        (removal_audit.REMOVED, [SHARED]),
        (removal_audit.DEFERRED, [HIDDEN] if copy == "hidden" else []),
        (removal_audit.PURGED, [SHARED]),
    ):
        await removal_audit.audit_removed(
            [_removed_row(u) for u in uris], event_type=event, pass_id="p-1", actor="sync"
        )
    rows = [r for event, s in written for r in _stored([s], event)]
    return [*rows, *_stored([{"source_uri": DELETED}])]


def _events(rows: list[AuditListRow]) -> list[str]:
    return [r.event_type for r in rows]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_audit_list_serves_no_copy_row_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when `audit.list` serves a reader whose scope of the namespace leaves a row out
    a row of one copy: in the world with the hidden copy one row more, its deferral."""
    _scoped(monkeypatch, hides=True)
    served = await audit_list._caller_rows(ORG, await _copy_rows(monkeypatch, copy))
    assert [(r.event_type, json.loads(r.subject)) for r in served] == [
        ("knowledge.delete", {"source_uri": DELETED})
    ]


async def test_audit_list_serves_no_copy_row_where_the_readers_removals_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, summary_unread=True)

    monkeypatch.setattr(label_scope, "_loader", unread)
    served = await audit_list._caller_rows(ORG, await _copy_rows(monkeypatch, "hidden"))
    assert _events(served) == ["knowledge.delete"]


async def test_audit_list_serves_every_copy_row_as_stored_to_a_reader_served_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch, hides=False)
    stored = await _copy_rows(monkeypatch, "hidden")
    served = await audit_list._caller_rows(ORG, stored)
    assert [(r.subject, r.row_hash) for r in served] == [(r.subject, r.row_hash) for r in stored]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("event", ["knowledge.document.rewritten", "erasure.hold_wait.finished"])
async def test_every_row_that_names_one_document_by_its_hash_is_cut_alike(
    monkeypatch: pytest.MonkeyPatch, event: str, hides: bool
) -> None:
    """A speaker erasure's rewrite of one document and the end of an erasure's wait on a
    hold over one name it by its keyed hash too. Fails when such a row is served to a
    reader whose scope of the namespace leaves a row out, or is not served as stored to one
    served every row."""
    _scoped(monkeypatch, hides=hides)
    named = {"address_hmac": removal_audit.address_hmac(ORG, HOME, HIDDEN), "cause": "erasure"}
    stored = _stored([named], event)
    served = await audit_list._caller_rows(ORG, stored)
    expected = [] if hides else [(r.subject, r.row_hash) for r in stored]
    assert [(r.subject, r.row_hash) for r in served] == expected


async def test_every_writer_of_a_row_of_one_document_files_an_event_the_cut_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer of a row that names one document by its keyed hash files it
    under an event the cut does not name, which every reader would then serve: each writer
    is run, a removal's with each event it takes, and the events they filed are the set."""
    from server.erasure.app import hold_waits
    from server.knowledge.app import speaker_documents

    events: list[str] = []

    async def emit_many(event_type: str, **_: Any) -> None:
        events.append(event_type)

    monkeypatch.setattr(audit, "emit_many", emit_many)
    for event in (removal_audit.REMOVED, removal_audit.DEFERRED, removal_audit.PURGED):
        await removal_audit.audit_removed(
            [_removed_row(HIDDEN)], event_type=event, pass_id="p-1", actor="sync"
        )
    with pytest.raises(ValueError, match="not a document removal event"):
        await removal_audit.audit_removed(
            [_removed_row(HIDDEN)], event_type="knowledge.delete", pass_id="p-1", actor="sync"
        )
    waited = {"erasure_id": "e-1", "source_uri": HIDDEN, "scope_type": "namespace"}
    await hold_waits._audit_finished(ORG, HOME, [waited])
    await speaker_documents.audit_rewritten(
        ORG,
        HOME,
        SimpleNamespace(source_uri=HIDDEN),  # type: ignore[arg-type]
        SimpleNamespace(turns_removed=1, participants_removed=0, retitled=False),  # type: ignore[arg-type]
        cause="erasure",
        run_id="e-1",
        actor="sync",
    )
    assert sorted(events) == sorted(removals.ONE_DOCUMENT_EVENTS)


# The modules that file an audit row naming one document by `address_hmac`, each run above.
WRITERS = [
    "server/erasure/app/hold_waits.py",
    "server/knowledge/app/removal_audit.py",
    "server/knowledge/app/speaker_documents.py",
]


def test_the_writers_run_are_every_module_that_names_one_document_by_its_hash() -> None:
    """Fails when a module the case above does not run writes a subject key `address_hmac`,
    the key a row of one document names it by: run it there too."""
    root = Path(__file__).parents[2]
    found = sorted(
        str(path.relative_to(root))
        for path in (root / "server").rglob("*.py")
        if '"address_hmac": ' in path.read_text()
    )
    assert found == WRITERS


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_namespace_export_serves_a_copy_row_by_the_readers_scope(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when an erasure export serves a reader whose scope of the namespace leaves a
    row out a row of one copy, or leaves one out for a reader served every row."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=hides)
    stored = await _copy_rows(monkeypatch, copy)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject} for r in stored
    ]
    served = await handlers._label_served(ORG, rows)
    assert served == (rows[-1:] if hides else rows)


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_snapshot_tail_holds_a_copy_row_by_the_callers_scope(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when a snapshot's audit tail holds a row of one copy for a caller whose scope
    of the namespace leaves a row out: the count of its rows would tell the hidden copy."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    stored = [r.model_dump() for r in await _copy_rows(monkeypatch, copy)]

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
    tail = [a.event_type for a in out.audit_tail]
    assert tail == (["knowledge.delete"] if hides else [r["event_type"] for r in stored])


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
async def test_a_day_check_reads_no_copy_row_for_a_reader_whose_scope_hides_a_row(
    admin: list[Any], monkeypatch: pytest.MonkeyPatch, hides: bool
) -> None:
    """Fails when a document check by day reads the hashes the day's copy rows name for a
    reader whose scope of the namespace leaves a row out: the answer names each hash it
    matched on, so their number would tell the hidden copies."""
    _scoped(monkeypatch, hides=hides)
    day_rows = [{"k": "a" * 64, "h": ""}]
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT JSONExtractString(subject, 'address_hmac')", day_rows)
        .on("FROM loom.audit_log", [])
        .install(monkeypatch, "server.insights.app.audit")
    )
    monkeypatch.setattr(audit_store, "_default_client", lambda: ch)
    out = await audit_list.handle_audit_list(
        AuditListInput(
            org=ORG, namespace=HOME, document_source="notes", document_day=date(2026, 3, 1)
        )
    )
    assert (out.document_hmacs == []) is hides
    assert bool(ch.statements("SELECT DISTINCT")) is not hides
    assert out.documents_withheld is (True if hides else None)


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
async def test_an_address_check_says_whether_the_callers_labels_withhold_rows(
    admin: list[Any], monkeypatch: pytest.MonkeyPatch, hides: bool
) -> None:
    """Fails when a document check by address whose filters admit a row of one document
    and no delete row answers a reader whose scope of the namespace leaves a row out
    without `documents_withheld`, which a client reads as no deletion recorded, or says it
    of a reader served every row, or when a listing with no check, or a check whose filters
    admit neither, says it."""
    _scoped(monkeypatch, hides=hides)
    ch = (
        RecordingCH()
        .on("FROM loom.audit_log", [])
        .install(monkeypatch, "server.insights.app.audit")
    )
    monkeypatch.setattr(audit_store, "_default_client", lambda: ch)

    async def check(**filters: Any) -> Any:
        return await audit_list.handle_audit_list(
            AuditListInput(org=ORG, namespace=HOME, **filters)
        )

    out = await check(document=HIDDEN, event_type=removal_audit.DEFERRED)
    assert (out.rows, out.documents_withheld) == ([], True if hides else None)
    assert (await check()).documents_withheld is None
    moves = await check(document=HIDDEN, event_type="knowledge.move")
    assert moves.documents_withheld is None


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_compliance_estimate_counts_no_copy_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the audit section's estimate counts a row of one copy: the caller is told
    the estimate, which then tells the hidden copy's rows."""
    from server.insights.app.compliance_sections import ROW_BYTES
    from server.insights.domain.compliance import Window

    window = Window(since=AT - timedelta(days=1), until=AT + timedelta(days=1))
    estimate = await compliance_store.audit_estimate(
        ORG,
        " AND namespace = {ns:String}",
        {"ns": HOME},
        window,
        row_bytes=ROW_BYTES["audit"],
        ch=_AuditLog(await _copy_rows(monkeypatch, copy)),  # type: ignore[arg-type]
    )
    # The person's delete alone, whose subject can be answered cut (`CUT_EVENTS`), so its
    # stored length adds nothing.
    assert estimate == ROW_BYTES["audit"]
