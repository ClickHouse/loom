"""What a source's retirements record and report of the copies of a source assigned to a
worker subject with namespace access follows the readers' labels. Such a copy is stored in
the namespace under its upload's label, which can carry a removal entry: a reader of the
namespace who does not hold it is not served the copy.

The audit row a retirement files for each page, and the one a released legal hold files for
the copies it retires, count and name every copy, whatever the org's label state, and go to
every reader of the namespace. So `audit.list` and an erasure export answer such a row
without the count or the keyed hashes, and the document check matches none of them and says
so, to a reader not served the counts over the namespace's documents, and a snapshot's audit
tail answers every caller so; an admin served every row reads and matches them whole. The
source's retirements go only to an admin served those counts, and a switch preview's
decisions only to a caller whose scope of the namespace leaves no row out, decided before
any read.

Each case runs two worlds that differ only in a copy, or a decision, carrying a removal
entry the reader does not hold. A defect these fail on: a count, a keyed hash, a record, a
matched row or a decision count that tells a world with the hidden copy from one without
it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.erasure.domain import failure_reason
from server.insights.api.models_audit import AuditListInput, AuditListOutput
from server.insights.app import audit as audit_list
from server.insights.store import audit as audit_store
from server.knowledge.app import removal_audit
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import removals
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store.document_removals import ListingRecord, RetirementTally
from server.memory.app import decision_narrowing
from server.observability import audit
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, ORG, _assign, _Registry, _remove
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_assigned_switch_plan import _preview, _World
from tests.unit.test_assigned_switch_plan import world as world  # the fixture
from tests.unit.test_audit_document_filter import admin as admin  # the fixture
from tests.unit.test_hold_release_leg import Leg, record, run_ns
from tests.unit.test_hold_release_leg import leg as leg  # the fixture
from tests.unit.test_source_turn_counts_labels import (
    ADMIN,
    ENTRY,
    EVERY,
    UNHELD,
    _roles_from_tokens,
    _shown,
    _Worlds,
)
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def _labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org may hold a labelled row, as its label state says in any process, the
    workers child among them."""

    async def may_hold(org: str) -> bool:
        return True

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows", may_hold)
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", may_hold)


def _retired(registry: _Registry, worlds: _Worlds, copy: str) -> list[dict[str, Any]]:
    """The subjects of the `knowledge.delete` rows a restorable removal of `notes` files
    for the copies it retires, `page-1` and, in the world with it, `page-2`, which carries
    ENTRY."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    _remove()
    return [row["subject"] for row in registry.audited if row["event"] == "knowledge.delete"]


def _unpassed(subject: dict[str, Any]) -> dict[str, Any]:
    """`subject` without its pass, a new one each call."""
    return {k: v for k, v in subject.items() if k != "pass_id"}


def test_a_retirements_audit_row_counts_and_names_its_copies_where_the_org_may_hold_a_label(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row counts or names fewer copies than it retired where the org may
    hold a labelled row: the reads cut it for a reader not served them, and an admin served
    every row reads it, and matches a copy's address by it, whole."""
    worlds.scope = UNHELD
    _labelled(monkeypatch)
    [subject] = _retired(registry, worlds, "hidden")
    source_id = registry.rows["notes"].source_id
    copies = [assigned_uri(source_id, page) for page in ("page-1", "page-2")]
    assert _unpassed(subject) == {
        "source_id": source_id,
        "source_name": "notes",
        "reason": "removed",
        "mechanism": "source_removed",
        "profile_digest": "ab" * 32,
        "documents": 2,
        "address_hmacs": [removal_audit.address_hmac(ORG, HOME, c) for c in copies],
    }


def test_a_released_holds_audit_row_counts_and_names_its_copies_where_the_org_may_hold_a_label(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a retirement deferred under a legal hold is retired once the hold is
    released. Fails when that row counts or names fewer copies than it retired where the
    org may hold a labelled row."""
    _labelled(monkeypatch)
    copies = [assigned_uri(SOURCE, page) for page in ("page-1", "page-2")]
    for uri in copies:
        leg.add(record(uri, source="notes"))
        leg.head(uri, source="notes")
    _more, result = run_ns(leg)
    assert result.released == 2
    [row] = leg.audits
    assert _unpassed(row["subject"]) == {
        "source_name": "notes",
        "reason": "legal_hold_released",
        "mechanism": "lookup",
        "documents": 2,
        "address_hmacs": [removal_audit.address_hmac(ORG, "eng", c) for c in copies],
    }


def _counted(monkeypatch: pytest.MonkeyPatch, n: int) -> list[str]:
    """The source's retirement records counting `n` copies: its retirement summary and last
    listing. The reads made of them."""
    made: list[str] = []

    async def summary(org: str, namespace: str, **_: Any) -> list[RetirementTally]:
        made.append("retirement_summary")
        return [RetirementTally("listing", "store_retired", n, AT)]

    async def last(org: str, namespace: str, **_: Any) -> ListingRecord:
        made.append("last_listing")
        return ListingRecord(AT, "p_1", n, "ab" * 32, "", n)

    monkeypatch.setattr(source_ops.removals_store, "retirement_summary", summary)
    monkeypatch.setattr(source_ops.removals_store, "last_listing", last)
    return made


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_sources_retirements_go_to_no_admin_whose_labels_may_hide_a_document(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The retirement records and the listing decision count every copy: 2 in the world
    with the hidden copy, 1 without. Fails when inspect answers them to a namespace admin
    whose labels may hide a document of the namespace, or reads them for it."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    _roles_from_tokens(monkeypatch)
    made = _counted(monkeypatch, 2 if copy == "hidden" else 1)
    _listed, inspected = _shown(registry, ADMIN)
    assert inspected.retirements is None
    assert made == []


def test_a_sources_retirements_go_to_an_admin_served_every_document(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.put(_assign().source_id, "page-1")
    worlds.scope = EVERY
    _roles_from_tokens(monkeypatch)
    made = _counted(monkeypatch, 1)
    _listed, inspected = _shown(registry, ADMIN)
    assert sorted(made) == ["last_listing", "retirement_summary"]
    assert inspected.retirements is not None
    assert [c.count for c in inspected.retirements.counts] == [1]
    assert inspected.retirements.last_listing is not None
    assert inspected.retirements.last_listing.retired == 1


def test_a_withheld_narrowing_preview_answers_no_decisions(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A narrowing whose preview withholds the decisions (`decision_narrowing.preview`
    answers None) answers `decisions` null, not zero counts, so no client words a count."""

    async def withheld(org: str, collection: str, source_name: str) -> None:
        return None

    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    monkeypatch.setattr(decision_narrowing, "preview", withheld)
    out = _preview(access="mirrored")
    assert (out.switch, out.copies, out.decisions) == ("narrow", 1, None)


# The copy at page-1, served to every reader, and the one at page-2, carrying ENTRY, whose
# address a reader whose scope leaves it out guesses; and a document a person deleted.
SOURCE = "11111111-2222-4333-8444-555555555555"
SERVED = assigned_uri(SOURCE, "page-1")
GUESS = assigned_uri(SOURCE, "page-2")
DELETED = "file:///notes/old.md"


def _page_subjects(copy: str) -> list[dict[str, Any]]:
    """The `knowledge.delete` rows of one retirement page of page-1 and, in its world,
    page-2: as this build writes it, by keyed hash, and as an earlier build wrote it, by
    sha256; and a person's delete of DELETED."""
    uris = [SERVED, *([GUESS] if copy == "hidden" else [])]
    page = {"source_name": "notes", "reason": "removed"}
    return [
        {
            **page,
            "documents": len(uris),
            "address_hmacs": [removal_audit.address_hmac(ORG, HOME, u) for u in uris],
        },
        {
            **page,
            "documents": len(uris),
            "address_sha256s": [removal_audit.address_sha256(u) for u in uris],
        },
        {"source_uri": DELETED},
    ]


def _stored(
    subjects: list[dict[str, Any]], event_type: str = "knowledge.delete"
) -> list[audit_store.AuditRow]:
    """`subjects` as the writer stores their `event_type` rows, each with its hash."""
    rows = [
        audit.audit_row(event_type, ORG, HOME, "sync", s, request_id=f"r{i}", ts=AT)
        for i, s in enumerate(subjects)
    ]
    return [
        audit_store.AuditRow(**{k: r[k] for k in audit_store.AuditRow.model_fields}) for r in rows
    ]


# A reader of the namespace: a request with no caller is served every count.
READER = principal("viewer", org=ORG, namespaces=(HOME,))


def _scoped(monkeypatch: pytest.MonkeyPatch, *, hides: bool) -> None:
    """The caller's label scope of each namespace leaves its rows carrying ENTRY out
    (`hides`), or none of them."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: (ENTRY,) for t in targets or ()} if hides else {}
        return LabelScope(targets=targets, unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", load)


class _AuditLog:
    """clickhouse-local over `loom.audit_log` as schema.sql has it, holding `rows`."""

    def __init__(self, rows: list[audit_store.AuditRow]) -> None:
        self.rows = [{**r.model_dump(mode="json"), "ts": "2026-03-01 12:00:00.000"} for r in rows]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return self.run(sql, params)

    def run(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        setup = [
            ddl("audit_log"),
            "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, "
            "request_id, row_hash) SELECT * FROM format(JSONEachRow, 'ts DateTime64(3), "
            "event_type String, org String, namespace String, actor String, subject String, "
            "request_id String, row_hash String', {audit_rows:String})",
        ]
        bound = {**(params or {}), "audit_rows": "\n".join(json.dumps(r) for r in self.rows)}
        return run(setup, sql, bound)


async def _checked(copy: str, address: str, *, listed_deletes: bool) -> list[str]:
    """The request ids of the rows a document check of `address` matches in the world of
    `copy`, with or without the rows that name their addresses in a list."""
    document = audit_list._match_of(ORG, [address], (HOME,), [address])
    rows = await audit_store.list_page(
        ORG,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": HOME},
        document=document,
        listed_deletes=listed_deletes,
        limit=10,
        ch=_AuditLog(_stored(_page_subjects(copy))),
    )
    return sorted(r.request_id for r in rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_document_check_without_listed_deletes_matches_no_page_row_naming_a_hidden_copy(
    copy: str,
) -> None:
    """Fails when the check, as it runs for a reader whose scope leaves a row out, matches
    a page row that names the guessed address of the hidden copy (both rows in its world,
    none without), or leaves out a person's delete, which names its one address."""
    assert await _checked(copy, GUESS, listed_deletes=False) == []
    assert await _checked(copy, DELETED, listed_deletes=False) == ["r2"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_document_check_with_listed_deletes_matches_both_forms_of_a_page_row() -> None:
    assert await _checked("hidden", GUESS, listed_deletes=True) == ["r0", "r1"]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
async def test_a_document_check_leaves_out_listed_deletes_for_a_reader_whose_scope_hides_a_row(
    admin: list, monkeypatch: pytest.MonkeyPatch, hides: bool
) -> None:
    """Fails when `audit.list` matches the page rows for a reader whose scope of the
    namespace leaves a row out, or leaves them out for one served every row: decided from
    the scope, in the one statement of the page. Or when the answer does not say it left
    them out (`documents_withheld`), so a client reads no deletion where a retirement's row
    was not served."""
    _scoped(monkeypatch, hides=hides)
    ch = (
        RecordingCH()
        .on("FROM loom.audit_log", [])
        .install(monkeypatch, "server.insights.app.audit")
    )
    with acting_as(READER):
        out = await audit_list.handle_audit_list(
            AuditListInput(org=ORG, namespace=HOME, document=GUESS)
        )
    [page] = ch.statements("FROM loom.audit_log")
    assert ("JSONHas(subject, 'address_hmacs')" in page.sql) is hides
    assert out.documents_withheld is (True if hides else None)


async def test_a_document_check_of_another_event_says_no_delete_row_was_left_out(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check filtered to another event admits no delete row, so it left none out."""
    _scoped(monkeypatch, hides=True)
    RecordingCH().on("FROM loom.audit_log", []).install(monkeypatch, "server.insights.app.audit")
    with acting_as(READER):
        out = await audit_list.handle_audit_list(
            AuditListInput(
                org=ORG, namespace=HOME, document=GUESS, event_type="knowledge.document.removed"
            )
        )
    assert out.documents_withheld is None


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_admin_served_every_row_finds_a_retired_copy_in_an_org_that_may_hold_a_label(
    registry: _Registry, worlds: _Worlds, admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace admin whose labels hide no row of the namespace, in an org
    that may hold a labelled row, checks the address of a copy a retirement retired and is
    answered no deletion: the row the retirement wrote is matched, and answered whole."""
    _labelled(monkeypatch)
    [subject] = _retired(registry, worlds, "absent")
    copy = assigned_uri(registry.rows["notes"].source_id, "page-1")
    _scoped(monkeypatch, hides=False)
    log = _AuditLog(_stored([subject]))
    RecordingCH(strict=False).on("FROM loom.audit_log", log.run).install(
        monkeypatch, "server.insights.app.audit"
    )

    async def check() -> AuditListOutput:
        with acting_as(READER):
            return await audit_list.handle_audit_list(
                AuditListInput(org=ORG, namespace=HOME, document=copy)
            )

    out = asyncio.run(check())
    answered = [(r.event_type, json.loads(r.subject)) for r in out.rows]
    assert (answered, out.documents_withheld) == ([("knowledge.delete", subject)], None)


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_page_row_answers_no_count_or_hash_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A page's row counts and names every copy of the page: 2 in the world with the hidden
    copy, 1 without. Fails when `audit.list` answers a reader whose scope of the namespace
    leaves a row out the count, a hash or the stored row's hash; a person's delete is
    answered as stored."""
    _scoped(monkeypatch, hides=True)
    rows = _stored(_page_subjects(copy))
    with acting_as(READER):
        served = await audit_list._caller_rows(ORG, rows)
    withheld = {"source_name": "notes", "reason": "removed", "documents": None}
    assert [(json.loads(r.subject), r.row_hash) for r in served] == [
        (withheld, ""),
        (withheld, ""),
        ({"source_uri": DELETED}, rows[2].row_hash),
    ]


async def test_a_page_row_is_answered_as_stored_to_a_reader_served_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch, hides=False)
    rows = _stored(_page_subjects("hidden"))
    with acting_as(READER):
        served = await audit_list._caller_rows(ORG, rows)
    assert [(r.subject, r.row_hash) for r in served] == [(r.subject, r.row_hash) for r in rows]


# What a reader not served every row of the namespace reads of `_page_subjects`, in either
# world.
WITHHELD = [
    {"source_name": "notes", "reason": "removed", "documents": None},
    {"source_name": "notes", "reason": "removed", "documents": None},
    {"source_uri": DELETED},
]


def test_a_listed_delete_given_as_any_mapping_is_cut() -> None:
    listed = MappingProxyType({"documents": 2, "address_hmacs": ["a", "b"]})
    assert removals.uncounted_delete(listed) == {"documents": None}


def test_a_delete_row_that_is_no_json_object_is_withheld_whole() -> None:
    """No builder writes one, so its count cannot be told from the rest: fails when it is
    answered as stored to a reader not served the counts."""
    answered = failure_reason.caller_audit_subject("knowledge.delete", "[2]", org=ORG)
    assert answered == '{"documents": null}'


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_namespace_export_answers_no_count_or_hash_of_a_page_row_to_a_hidden_reader(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when an erasure export of the namespace answers a reader whose scope of it
    leaves a row out a count or an address hash a page row holds, in either form; a
    person's delete is answered as stored."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=True)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject}
        for r in _stored(_page_subjects(copy))
    ]
    with acting_as(READER):
        _, audited = await handlers._as_answered(ORG, [], rows)
    assert [json.loads(str(r["subject"])) for r in audited] == WITHHELD


async def test_a_namespace_export_answers_a_page_row_as_stored_to_a_reader_served_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=False)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject}
        for r in _stored(_page_subjects("hidden"))
    ]
    with acting_as(READER):
        _, audited = await handlers._as_answered(ORG, [], rows)
    assert [r["subject"] for r in audited] == [r["subject"] for r in rows]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_snapshot_tail_answers_no_count_or_hash_of_a_page_row_to_any_caller(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when a snapshot's audit tail holds a count or an address hash a page row
    holds, for any caller: the file leaves the server, and its readers' scopes are checked
    by nobody."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    stored = [r.model_dump() for r in _stored(_page_subjects(copy))]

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
    with acting_as(READER):
        out = await ns_handlers.handle_namespace_snapshot(
            NamespaceSnapshotInput(org=ORG, namespace=HOME, include_audit_tail_n=10)
        )
    tail = sorted(json.dumps(json.loads(a.subject_json), sort_keys=True) for a in out.audit_tail)
    assert tail == sorted(json.dumps(w, sort_keys=True) for w in WITHHELD)
