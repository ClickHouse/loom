"""The audit rows Loom writes one per document it removes, defers, purges or rewrites
(`knowledge.document.*`), or whose waiting erasure it finishes once a legal hold is
released (`erasure.hold_wait.finished`), name the document by a keyed hash of its address
and carry no label: their writers read none of the copy's. A copy of a source assigned to
a worker subject with namespace access is stored in the namespace under its upload's
label, which can carry a removal entry, so a reader of the namespace whose label scope
leaves the copy out would count its rows, read its item time and type, and, as a
namespace admin, match a guessed address to them. Such a row goes only to a reader whose
label scope of the namespace it is filed under leaves no row out, decided from the scope:
`audit.list`, its org-wide pages, a snapshot's audit tail and an erasure export's audit
section leave the rows out for any other reader, a document check by address matches none
of them for it and one by day reads none, each saying so (`documents_withheld`), and the
compliance estimate counts none.

Each case runs two worlds that differ only in the copy at page-2, which carries a removal
entry the reader does not hold. A defect these fail on: an answer that tells the world with
the hidden copy from the one without it.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import hold_waits
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as handler
from server.insights.app import audit_pages
from server.insights.domain.compliance import Window
from server.insights.store import audit as audit_store
from server.insights.store import compliance as compliance_store
from server.knowledge.app import removal_audit, speaker_documents
from server.knowledge.app.removal_audit import RemovedRow
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.served_counts import AuditCounts
from server.observability import audit
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.test_audit_document_filter import admin as admin  # the fixture
from tests.unit.test_audit_hidden_rows import NS as HOME
from tests.unit.test_audit_hidden_rows import ORG
from tests.unit.test_audit_hidden_rows import viewer as viewer  # the fixture

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

OTHER = "ops"
SOURCE = "11111111-2222-4333-8444-555555555555"
# The copy every reader is served, and the one carrying ENTRY.
SERVED = assigned_uri(SOURCE, "page-1")
HIDDEN = assigned_uri(SOURCE, "page-2")
ENTRY = "e-1"
AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
DOCUMENT_ROWS = (
    removal_audit.REMOVED,
    removal_audit.DEFERRED,
    removal_audit.PURGED,
    speaker_documents.REWRITTEN_EVENT,
    "erasure.hold_wait.finished",
)
# A row of the namespace that names no document: served in either world.
EDIT = "knowledge.source.update"


async def _written(
    monkeypatch: pytest.MonkeyPatch, copy: str, namespace: str = HOME
) -> list[audit_store.AuditRow]:
    """The rows the writers file in `namespace` for the copies of the world of `copy`
    (page-1, and page-2 in the world with it): a `.removed`, `.deferred` and `.purged` row
    each, as a removal for good, its legal hold and its purge write them, a `.rewritten`
    row each, as a person's erasure writes it, and an `erasure.hold_wait.finished` row
    each, as the erasure that waited for the hold's release writes it; then a source
    edit's row. Newest first, the store's order."""
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit_many(event_type: str, *, subjects: list[dict[str, Any]], **_: Any) -> None:
        emitted.extend((event_type, s) for s in subjects)

    monkeypatch.setattr(audit, "emit_many", emit_many)
    uris = [SERVED, *([HIDDEN] if copy == "hidden" else [])]
    removed = [
        RemovedRow(ORG, namespace, u, "document", AT, "source_removed", "notes") for u in uris
    ]
    for event in DOCUMENT_ROWS[:3]:
        await removal_audit.audit_removed(
            removed, event_type=event, pass_id="p_1", actor="worker:sync"
        )
    for uri in uris:
        rewrite = SimpleNamespace(turns_removed=2, participants_removed=1, retitled=False)
        await speaker_documents.audit_rewritten(
            ORG,
            namespace,
            SimpleNamespace(source_uri=uri),  # type: ignore[arg-type]
            rewrite,  # type: ignore[arg-type]
            cause="erasure",
            run_id="e_1",
            actor="worker:erasure",
        )
    held = [{"erasure_id": "e_1", "source_uri": u, "scope_type": "namespace"} for u in uris]
    await hold_waits._audit_finished(ORG, namespace, held)
    emitted.append((EDIT, {"source_name": "notes"}))
    rows = [
        audit.audit_row(
            event,
            ORG,
            namespace,
            "worker:sync",
            subject,
            request_id=f"{namespace}-r{i}",
            ts=AT + timedelta(seconds=i),
        )
        for i, (event, subject) in enumerate(emitted)
    ]
    stored = [
        audit_store.AuditRow(**{k: r[k] for k in audit_store.AuditRow.model_fields}) for r in rows
    ]
    return stored[::-1]


def _scoped(monkeypatch: pytest.MonkeyPatch, *, hides: set[str]) -> None:
    """The caller's label scope of each namespace of `hides` leaves its rows carrying ENTRY
    out; of any other namespace, none of its rows."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: (ENTRY,) for t in targets or () if t in hides}
        return LabelScope(targets=targets, unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", load)


class _Log:
    """clickhouse-local over `loom.audit_log` as schema.sql has it, holding `rows`; a
    statement of any other table answers no row."""

    def __init__(self, rows: list[audit_store.AuditRow]) -> None:
        self.rows = [
            {**r.model_dump(mode="json"), "ts": r.ts.strftime("%Y-%m-%d %H:%M:%S.000")}
            for r in rows
        ]
        self.statements: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        if "loom.audit_log" not in sql:
            return []
        self.statements.append(sql)
        setup = [
            ddl("audit_log"),
            "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, "
            "request_id, row_hash) SELECT * FROM format(JSONEachRow, 'ts DateTime64(3), "
            "event_type String, org String, namespace String, actor String, subject String, "
            "request_id String, row_hash String', {audit_rows:String})",
        ]
        bound = {**(params or {}), "audit_rows": "\n".join(json.dumps(r) for r in self.rows)}
        return run(setup, sql, bound)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


def _installed(monkeypatch: pytest.MonkeyPatch, rows: list[audit_store.AuditRow]) -> _Log:
    log = _Log(rows)
    for target in ("server.core.ch", "server.insights.app.audit"):
        monkeypatch.setattr(f"{target}.get_client", lambda: log)
    return log


def _events(rows: Any) -> list[str]:
    return [r.event_type for r in rows]


# The term of a page statement that leaves the rows of one document out.
_LEFT_OUT = "event_type NOT IN {per_document_events:Array(String)}"


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_audit_list_serves_no_document_row_to_a_reader_whose_scope_hides_a_row(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the listing answers a reader whose scope of the namespace leaves a row out
    a `knowledge.document.*` row: one each for the hidden copy, beside the served copy's, in
    its world. The statement leaves them out, decided from the scope before it is sent, so
    the page reads none of them past."""
    log = _installed(monkeypatch, await _written(monkeypatch, copy))
    _scoped(monkeypatch, hides={HOME})
    out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=HOME))
    assert (_events(out.rows), out.documents_withheld) == ([EDIT], True)
    assert all(_LEFT_OUT in sql for sql in log.statements)


# Filters of one namespace's listing that admit no row of one document.
_NO_DOCUMENT_ROW = {
    "event_type": {"event_type": EDIT},
    "term_kind": {"term_kind": "entity_type"},
    "resolver_memory_ids": {"resolver_memory_ids": ["m-1"]},
    "the org's own rows": {"namespace": "-"},
}


@pytest.mark.parametrize("filters", list(_NO_DOCUMENT_ROW.values()), ids=list(_NO_DOCUMENT_ROW))
async def test_a_cut_listing_whose_filters_admit_no_document_row_is_not_marked(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any]
) -> None:
    """Fails when a listing whose scope leaves a row out answers `documents_withheld`
    though its filters admit no row of one document, so none was left out: another event
    type, a vocabulary term, resolver memory ids, or `-`, under which no writer files such
    a row. Decided from the input and the scope, as the mark of a listing that admits them
    is; the statement still leaves those rows out."""
    log = _installed(monkeypatch, await _written(monkeypatch, "hidden"))
    _scoped(monkeypatch, hides={HOME, "-"})
    out = await handler.handle_audit_list(AuditListInput(org=ORG, **{"namespace": HOME, **filters}))
    assert out.documents_withheld is None
    assert not {r.event_type for r in out.rows} & set(DOCUMENT_ROWS)
    assert all(_LEFT_OUT in sql for sql in log.statements)


async def test_a_cut_listing_of_one_document_event_is_marked(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(monkeypatch, await _written(monkeypatch, "hidden"))
    _scoped(monkeypatch, hides={HOME})
    removed = await handler.handle_audit_list(
        AuditListInput(org=ORG, namespace=HOME, event_type=removal_audit.REMOVED)
    )
    assert (removed.rows, removed.documents_withheld) == ([], True)


async def test_audit_list_serves_document_rows_to_a_reader_served_every_row(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = await _written(monkeypatch, "hidden")
    log = _installed(monkeypatch, rows)
    _scoped(monkeypatch, hides=set())
    out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=HOME))
    assert [(r.event_type, r.subject) for r in out.rows] == [
        (r.event_type, r.subject) for r in rows
    ]
    assert out.documents_withheld is None
    assert not any(_LEFT_OUT in sql for sql in log.statements)


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_the_rows_of_several_namespaces_cut_document_rows_by_the_namespace_filed_under(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The filter of every listing, an org-wide one among them: a document row is served
    where the caller's scope of the namespace it is filed under leaves no row out, and cut
    where it leaves one out."""
    _scoped(monkeypatch, hides={HOME})
    home = await _written(monkeypatch, copy)
    other = await _written(monkeypatch, "absent", OTHER)
    served = await audit_pages.decided(audit_pages.served(ORG, [*home, *other]))
    assert [(r.namespace, r.event_type) for r in served] == [
        (HOME, EDIT),
        *((r.namespace, r.event_type) for r in other),
    ]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_an_org_wide_listing_cuts_the_rows_of_the_hiding_namespace_and_says_nothing(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """`audit.list` with no namespace, for a caller who reads HOME and OTHER and whose scope
    of HOME leaves a row out. Fails when the answer serves a row of one document of HOME,
    cuts OTHER's, or answers `documents_withheld`: across namespaces the mark would come
    from the rows the page read, and tell that a namespace the caller is cut from holds
    such rows."""
    from server.auth import context

    async def both(org: str, **_: Any) -> context.OrgScopeFilter:
        return context.OrgScopeFilter(
            accessible=True,
            where=" AND namespace IN {ns_list:Array(String)}",
            params={"ns_list": [HOME, OTHER]},
            names=(HOME, OTHER),
        )

    monkeypatch.setattr(context, "resolve_org_scope", both)
    other = await _written(monkeypatch, "absent", OTHER)
    _installed(monkeypatch, [*await _written(monkeypatch, copy), *other])
    _scoped(monkeypatch, hides={HOME})
    out = await handler.handle_audit_list(AuditListInput(org=ORG))
    assert sorted((r.namespace, r.event_type) for r in out.rows) == sorted(
        [(HOME, EDIT), *((r.namespace, r.event_type) for r in other)]
    )
    assert out.documents_withheld is None


async def test_the_answer_notes_the_platform_access_of_the_scopes_that_let_its_rows_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform grant admits the caller on each namespace, which a real scope notes each
    time a read takes it (`namespace_labels._note_taken`). The filter judges the rows of
    one document of both namespaces and the answer serves only those of HOME. Fails when
    the answer leaves no `namespace.platform_access` row for the grant that admitted HOME's
    scope, or leaves one for OTHER, whose rows only the filter read."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        access = frozenset((org, target) for target in targets or ())
        for pair in sorted(access):
            request_work.note_platform_access(*pair)
        return LabelScope(targets=targets, platform_access=access)

    monkeypatch.setattr(label_scope, "_loader", load)
    rows = [*await _written(monkeypatch, "absent"), *await _written(monkeypatch, "absent", OTHER)]
    request_work.begin()
    try:
        served = await audit_pages.decided(audit_pages.served(ORG, rows))
        judged = request_work.take_platform_access()
        answered = [r for r in served if r.namespace == HOME]
        await audit_pages.answered(ORG, map(audit_pages.judged, answered))
        noted = request_work.take_platform_access()
    finally:
        request_work._current.set(None)
    assert len(served) == len(rows)
    assert (judged, noted) == ([], [(ORG, HOME)])


def _noting(monkeypatch: pytest.MonkeyPatch, *, hides: set[str]) -> None:
    """As `_scoped`, with a platform grant that admits the caller on each namespace, which a
    real scope notes each time a read takes it, unless it is taken unnoted
    (`label_scope.unnoted_scope`, `namespace_labels._note_taken`)."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        access = frozenset((org, target) for target in targets or ())
        if label_scope.noting():
            for pair in sorted(access):
                request_work.note_platform_access(*pair)
        unheld = {t: (ENTRY,) for t in targets or () if t in hides}
        return LabelScope(targets=targets, unheld=unheld, platform_access=access)

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_a_listing_of_one_namespace_notes_its_scope_only_with_the_rows_it_let_in(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing decides from the caller's scope of the namespace whether it reads the
    rows of one document before any row is read (`_noting`). Fails when a listing whose
    scope leaves a row out, or whose filter admits no row of one document, leaves a
    `namespace.platform_access` row for that scope, though it serves no row the scope let
    in, or when a listing that serves such rows leaves none."""
    _installed(monkeypatch, await _written(monkeypatch, "hidden"))

    async def listed(hides: set[str], **filters: Any) -> tuple[list[str], list[Any]]:
        _noting(monkeypatch, hides=hides)
        request_work.begin()
        try:
            out = await handler.handle_audit_list(
                AuditListInput(org=ORG, namespace=HOME, **filters)
            )
            return _events(out.rows), request_work.take_platform_access()
        finally:
            request_work._current.set(None)

    assert await listed({HOME}) == ([EDIT], [])
    assert await listed(set(), event_type=EDIT) == ([EDIT], [])
    events, noted = await listed(set())
    assert set(events) == {EDIT, *DOCUMENT_ROWS}
    assert noted == [(ORG, HOME)]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_the_snapshot_tail_holds_no_document_row_for_a_reader_whose_scope_hides_a_row(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    log = _installed(monkeypatch, await _written(monkeypatch, copy))
    _scoped(monkeypatch, hides={HOME})
    tail = await handler.namespace_tail(ORG, HOME, 3, ch=log)
    assert _events(tail) == [EDIT]


async def test_the_snapshot_tail_notes_its_scope_only_with_the_rows_it_let_in(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail decides as the listing does, from a scope taken unnoted (`_noting`). Fails
    when the tail of a reader whose scope leaves a row out leaves a
    `namespace.platform_access` row for that scope, or when a tail that serves the rows of
    one document leaves none."""
    log = _installed(monkeypatch, await _written(monkeypatch, "hidden"))

    async def tail(hides: set[str]) -> tuple[list[str], list[Any]]:
        _noting(monkeypatch, hides=hides)
        request_work.begin()
        try:
            rows = await handler.namespace_tail(ORG, HOME, 3, ch=log)
            return _events(rows), request_work.take_platform_access()
        finally:
            request_work._current.set(None)

    assert await tail({HOME}) == ([EDIT], [])
    events, noted = await tail(set())
    assert events[0] == EDIT and set(events[1:]) <= set(DOCUMENT_ROWS)
    assert noted == [(ORG, HOME)]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_an_export_audit_section_serves_no_document_row_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    _scoped(monkeypatch, hides={HOME})
    rows = [r.model_dump() for r in await _written(monkeypatch, copy)]
    served = await audit_pages.decided(erasure_handlers._label_served(ORG, rows))
    assert [r["event_type"] for r in served] == [EDIT]


async def _day_check(monkeypatch: pytest.MonkeyPatch, copy: str) -> tuple[Any, _Log]:
    log = _installed(monkeypatch, await _written(monkeypatch, copy))
    out = await handler.handle_audit_list(
        AuditListInput(
            org=ORG, namespace=HOME, document_source="notes", document_day=date(2026, 3, 1)
        )
    )
    return out, log


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_day_check_reads_no_document_row_for_an_admin_whose_scope_hides_a_row(
    admin: list, viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the check by day answers an admin whose scope of the namespace leaves a
    row out the keyed hashes of the day's documents (two in the world with the hidden copy,
    one without), or reads the rows that name them: decided from the scope before any row
    is read."""
    _scoped(monkeypatch, hides={HOME})
    out, log = await _day_check(monkeypatch, copy)
    assert (out.rows, out.document_hmacs, out.document_sha256s) == ([], [], [])
    assert out.documents_withheld is True
    assert log.statements == []


# A day check's filters, and whether they admit a row the check matches, which it leaves
# every one of out for an admin whose scope leaves a row out: it reads no hash to match by.
_DAY_FILTERS = {
    "a retirement's delete": ("knowledge.delete", True),
    "an exclusion": ("knowledge.source.exclude", True),
    "a removal": (removal_audit.REMOVED, True),
    "a source edit": (EDIT, None),
    "a move": ("knowledge.move", None),
}


@pytest.mark.parametrize(
    ("event_type", "withheld"), list(_DAY_FILTERS.values()), ids=list(_DAY_FILTERS)
)
async def test_a_cut_day_check_says_rows_were_left_out_where_its_filter_admits_one_it_matches(
    admin: list,
    viewer: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    withheld: bool | None,
) -> None:
    """A day check matches rows by the day's hashes, of which it reads none for an admin
    whose scope of the namespace leaves a row out, so every row it would match was left out:
    the delete a retirement or a released hold lists its documents in and an exclusion
    among them. Fails when such a check filtered to one of those events answers
    `documents_withheld` null, which reads as no deletion, or when one filtered to an event
    no check by day matches says rows were left out: a source edit, or a move, which names
    its document by `source_uri` alone."""
    log = _installed(monkeypatch, await _written(monkeypatch, "hidden"))
    _scoped(monkeypatch, hides={HOME})
    out = await handler.handle_audit_list(
        AuditListInput(
            org=ORG,
            namespace=HOME,
            document_source="notes",
            document_day=date(2026, 3, 1),
            event_type=event_type,
        )
    )
    assert (out.rows, out.documents_withheld) == ([], withheld)
    assert log.statements == []


async def test_a_day_check_notes_its_scope_only_where_it_answers_the_days_hashes(
    admin: list, viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer of a day check names the day's hashes, which the caller's scope of the
    namespace let it read (`_noting`). Filtered to a source edit, which no check by day
    matches, it serves no row, and the listed-delete decision, which takes a scope of its
    own, answers as it would for this admin without taking one, so only the hashes can note
    that scope. Fails when an admin whose scope leaves a row out, answered no hash, leaves a
    `namespace.platform_access` row for it, or when one served every row, answered the
    hashes, leaves none."""
    _installed(monkeypatch, await _written(monkeypatch, "hidden"))

    async def listed_shown(org: str, checked: str | None) -> AuditCounts:
        return AuditCounts(documents=True, erasures=True, labels=None)

    monkeypatch.setattr(handler, "_listed_shown", listed_shown)

    async def checked(hides: set[str]) -> tuple[list[str], list[Any]]:
        _noting(monkeypatch, hides=hides)
        request_work.begin()
        try:
            out = await handler.handle_audit_list(
                AuditListInput(
                    org=ORG,
                    namespace=HOME,
                    document_source="notes",
                    document_day=date(2026, 3, 1),
                    event_type=EDIT,
                )
            )
            assert out.rows == []
            return out.document_hmacs, request_work.take_platform_access()
        finally:
            request_work._current.set(None)

    assert await checked({HOME}) == ([], [])
    hmacs, noted = await checked(set())
    assert sorted(hmacs) == sorted(
        removal_audit.address_hmac(ORG, HOME, u) for u in (SERVED, HIDDEN)
    )
    assert noted == [(ORG, HOME)]


async def test_a_day_check_answers_every_document_to_an_admin_served_every_row(
    admin: list, viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _scoped(monkeypatch, hides=set())
    out, _ = await _day_check(monkeypatch, "hidden")
    assert sorted(out.document_hmacs) == sorted(
        removal_audit.address_hmac(ORG, HOME, u) for u in (SERVED, HIDDEN)
    )
    assert set(_events(out.rows)) == set(DOCUMENT_ROWS)
    assert out.documents_withheld is None


async def _address_check(monkeypatch: pytest.MonkeyPatch, copy: str) -> tuple[Any, _Log]:
    """The check of page-2's address, as an admin who guessed it asks."""
    log = _installed(monkeypatch, await _written(monkeypatch, copy))
    out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=HOME, document=HIDDEN))
    return out, log


# A term of the statement that matches the rows about one document.
_MATCHED = "JSONExtractString(subject, 'address_hmac') IN {doc_k:Array(String)}"


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_an_address_check_matches_no_document_row_for_an_admin_whose_scope_hides_a_row(
    admin: list, viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the check of the hidden copy's address answers an admin whose scope of the
    namespace leaves a row out one row of that copy, in the world that holds it, which
    confirms the guessed address and dates its removal; or when the answer does not say
    the rows of one document were left out. The statement matches the document and leaves
    those rows out, decided from the scope before it is sent."""
    _scoped(monkeypatch, hides={HOME})
    out, log = await _address_check(monkeypatch, copy)
    assert (out.rows, out.documents_withheld) == ([], True)
    assert log.statements
    assert all(_MATCHED in sql and _LEFT_OUT in sql for sql in log.statements)


async def test_an_address_check_answers_the_copy_to_an_admin_served_every_row(
    admin: list, viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _scoped(monkeypatch, hides=set())
    out, log = await _address_check(monkeypatch, "hidden")
    assert sorted(_events(out.rows)) == sorted(DOCUMENT_ROWS)
    assert {json.loads(r.subject)["address_hmac"] for r in out.rows} == {
        removal_audit.address_hmac(ORG, HOME, HIDDEN)
    }
    assert out.documents_withheld is None
    assert not any(_LEFT_OUT in sql for sql in log.statements)


async def test_the_compliance_estimate_counts_no_document_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row a caller can be refused counts in no estimate, as a labelled one does not.
    Fails when the estimate of the world with the hidden copy is larger than the one
    without it."""

    async def estimate(copy: str) -> int:
        log = _Log(await _written(monkeypatch, copy))
        return await compliance_store.audit_estimate(
            ORG,
            " AND namespace = {ns:String}",
            {"ns": HOME},
            Window(AT - timedelta(days=1), AT + timedelta(days=1)),
            row_bytes=100,
            ch=log,
        )

    absent, hidden = await estimate("absent"), await estimate("hidden")
    [edit] = [r for r in await _written(monkeypatch, "absent") if r.event_type == EDIT]
    assert (absent, hidden) == (100 + len(edit.subject), 100 + len(edit.subject))
