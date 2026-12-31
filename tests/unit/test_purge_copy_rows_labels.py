"""The audit rows that each name one document of their namespace by the keyed hash of its
address (`removals.ONE_DOCUMENT_EVENTS`): the `knowledge.document.removed`,
`.deferred` and `.purged` row a removal writes for one copy, a speaker erasure's
`knowledge.document.rewritten` row and the `erasure.hold_wait.finished` row of an erasure's
wait on a hold. A copy can carry a removal entry a reader of the namespace does not hold,
and the row names no label, so its existence, its hash and how many such rows there are tell
such a reader about a copy it is not served. `audit.list`, an erasure export and a snapshot's
audit tail serve such a row only to a reader whose label scope of the row's namespace leaves
no row out, a document check by day matches nothing for any other, a document check tells
any other that it cannot answer (`withheld`), and a compliance pack's estimate counts none
of them.

A purge's receipt (`knowledge.source.copies_purged`) whose purge could reach a copy in the
namespace's mirror may count copies each with its own access list, so its counts go only to
an admin of the namespace, and a receipt that does not say whether it could (one an earlier
build wrote) is answered so too. Every reader reads `mirrored`, so it says where the purge
could find a copy, never whether it found one.

Each label case runs two worlds that differ only in a hidden copy's rows. A defect these fail
on: a served row, a matched hash, a count or a `mirrored` that tells a world with the hidden
copy from one without it, a document check that does not say it cannot answer, or a mirrored
receipt's count answered to a reader who is no admin.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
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
from server.knowledge.app import removal_audit, revocation_purge, source_revocation
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import removals
from server.knowledge.store import document_removals as removals_store
from server.observability import audit
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_assigned_source import HOME, ORG
from tests.unit.test_audit_document_filter import admin as admin  # the fixture
from tests.unit.test_purge_receipt_labels import NAMED, _entry
from tests.unit.test_source_retirement_labels import AT, _AuditLog, _scoped, _stored
from tests.unit.test_source_revocation import SRC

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
    assert out.withheld is hides


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
async def test_an_address_check_says_whether_the_callers_labels_withhold_rows(
    admin: list[Any], monkeypatch: pytest.MonkeyPatch, hides: bool
) -> None:
    """Fails when a document check by address answers a reader whose scope of the namespace
    leaves a row out without `withheld`, which a client reads as no deletion recorded, or
    says it of a reader served every row, or when a listing with no check says it."""
    _scoped(monkeypatch, hides=hides)
    ch = (
        RecordingCH()
        .on("FROM loom.audit_log", [])
        .install(monkeypatch, "server.insights.app.audit")
    )
    monkeypatch.setattr(audit_store, "_default_client", lambda: ch)
    out = await audit_list.handle_audit_list(
        AuditListInput(org=ORG, namespace=HOME, document=HIDDEN)
    )
    assert (out.rows, out.withheld) == ([], hides)
    listing = await audit_list.handle_audit_list(AuditListInput(org=ORG, namespace=HOME))
    assert listing.withheld is False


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


# ---- a mirrored source's receipt ---------------------------------------------------------------


MIRROR = f"{SRC.namespace}~mirror"
# The records the Slack leg counts in a world where the mirror held copies, and in one where
# it held none.
HELD, NONE_HELD = {"removed": 2, "deferred": 1}, {}


async def _slack_receipt(
    monkeypatch: pytest.MonkeyPatch, home: str, counted: dict[str, int]
) -> dict[str, Any]:
    """The subject a Slack source's purge files for the records `counted` at `home`."""
    subjects: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        subjects.append(row["subject"])
        return ""

    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        return counted

    @asynccontextmanager
    async def lease(*_: Any) -> AsyncIterator[None]:
        yield

    async def running(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(audit, "emit_strict", emit)
    monkeypatch.setattr(removals_store, "state_counts", counts)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_revocation, "_running", running)
    await source_revocation._receipt(SRC, home, AT, AT)
    [subject] = subjects
    return subject


@pytest.mark.parametrize(
    ("home", "counted", "mirrored"),
    [(SRC.namespace, HELD, False), (MIRROR, HELD, True), (MIRROR, NONE_HELD, True)],
    ids=["namespace", "mirror", "mirror-empty"],
)
async def test_a_slack_receipt_says_whether_its_copies_are_kept_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch, home: str, counted: dict[str, int], mirrored: bool
) -> None:
    """Fails when a Slack source's receipt says `mirrored` from whether the mirror, its
    home, held a copy rather than from where its copies are kept: every reader of the
    receipt reads the key, its counts withheld or not."""
    assert (await _slack_receipt(monkeypatch, home, counted))["mirrored"] is mirrored


async def _revocation_receipt(monkeypatch: pytest.MonkeyPatch, copy: str) -> dict[str, Any]:
    """The subject the revocation leg files for `_entry(copy)` walked over the namespace
    and its mirror, where the hidden copy, in the world with it, was."""
    subjects: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        subjects.append(row["subject"])
        return ""

    monkeypatch.setattr(audit, "emit_strict", emit)
    await revocation_purge._receipt(replace(_entry(copy), homes=(HOME, f"{HOME}~mirror")))
    [subject] = subjects
    return subject


@pytest.mark.parametrize("leg", ["slack", "revocation"])
async def test_a_member_reads_one_receipt_whether_or_not_the_mirror_held_a_copy(
    monkeypatch: pytest.MonkeyPatch, leg: str
) -> None:
    """Fails when a reader served every row of the namespace, who is no admin of it, is
    answered the receipt of a purge that could reach the mirror otherwise in a world where
    the mirror held a copy than in one where it held none, which would tell that reader of
    a copy under an access list it may not be on. The Slack worlds differ in the records
    the purge counted at the mirror, so `mirrored`, a count or a hold fails it. The
    revocation worlds both walk the mirror and differ only in what the entry counted, so
    they check the counts and the holds alone; `test_revocation_purge.py` runs that leg's
    `mirrored` (`test_the_receipt_says_mirrored_wherever_its_walk_took_the_mirror`)."""
    _scoped(monkeypatch, hides=False)
    _admin_of(monkeypatch, False)
    answered = []
    for world in ("held", "none"):
        if leg == "slack":
            subject = await _slack_receipt(monkeypatch, MIRROR, HELD if world == "held" else {})
        else:
            subject = await _revocation_receipt(
                monkeypatch, "hidden" if world == "held" else "absent"
            )
        [row] = await audit_list._caller_rows(ORG, _stored([subject], removals.COPIES_PURGED))
        answered.append((json.loads(row.subject), row.row_hash))
    assert answered[0] == answered[1]
    assert answered[0][0]["mirrored"] is True and answered[0][0]["removed"] is None


# A receipt's keys but `mirrored`, which each case sets or, as an earlier build, leaves out.
UNSAID = {k: v for k, v in NAMED.items() if k != removals.RECEIPT_MIRRORED}
COUNTED = {**UNSAID, "removed": 2, "deferred": 1, "purged": 1, "hold_ids": [7]}
WITHHELD = {**UNSAID, "removed": None, "deferred": None, "purged": None}


def _admin_of(monkeypatch: pytest.MonkeyPatch, admin: bool) -> list[str]:
    """The caller administers every namespace an answer asks about (`admin`), or none; the
    namespaces asked, recorded."""
    asked: list[str] = []

    async def administered(org: str, namespaces: Any) -> frozenset[str]:
        names = sorted(set(namespaces))
        asked.extend(names)
        return frozenset(names) if admin else frozenset()

    monkeypatch.setattr(removal_audit, "administered_namespaces", administered)
    return asked


@pytest.mark.parametrize(
    ("mirrored", "admin", "counted"),
    [
        (True, False, False),
        (True, True, True),
        (None, False, False),
        (None, True, True),
        (False, False, True),
    ],
    ids=["mirrored-member", "mirrored-admin", "unsaid-member", "unsaid-admin", "namespace"],
)
async def test_a_mirrored_receipt_counts_only_to_an_admin_of_its_namespace(
    monkeypatch: pytest.MonkeyPatch, mirrored: bool | None, admin: bool, counted: bool
) -> None:
    """Fails when `audit.list` or an erasure export answers a reader served every row but no
    admin of the namespace the counts of a receipt whose purge could reach the mirror, or of
    one that does not say (an earlier build's), or withholds an admin's or a namespace-only
    receipt's."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=False)
    subject = {**COUNTED, **({} if mirrored is None else {"mirrored": mirrored})}
    stored = _stored([subject], removals.COPIES_PURGED)
    _admin_of(monkeypatch, admin)
    listed = await audit_list._caller_rows(ORG, stored)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject} for r in stored
    ]
    _, exported = await handlers._as_answered(ORG, [], rows)
    if counted:
        assert [(r.subject, r.row_hash) for r in listed] == [
            (stored[0].subject, stored[0].row_hash)
        ]
        assert [r["subject"] for r in exported] == [stored[0].subject]
        return
    unsaid = {} if mirrored is None else {"mirrored": mirrored}
    assert [(json.loads(r.subject), r.row_hash) for r in listed] == [({**WITHHELD, **unsaid}, "")]
    assert [json.loads(str(r["subject"])) for r in exported] == [{**WITHHELD, **unsaid}]


def test_a_receipt_that_does_not_say_it_stayed_out_of_the_mirror_may_count_one() -> None:
    def counts(subject: str) -> bool:
        return removals.counts_mirror_copies(removals.COPIES_PURGED, subject)

    assert counts(json.dumps({"mirrored": False})) is False
    for subject in ('{"mirrored": true}', "{}", '{"mirrored": 0}', "[]", "not json"):
        assert counts(subject) is True
    assert removals.counts_mirror_copies("knowledge.delete", "{}") is False


async def test_a_receipt_asks_no_admin_check_of_a_namespace_only_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch, hides=False)
    stored = _stored([{**COUNTED, "mirrored": False}], removals.COPIES_PURGED)
    asked = _admin_of(monkeypatch, False)
    await audit_list._caller_rows(ORG, stored)
    assert asked == []
