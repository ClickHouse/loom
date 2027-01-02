"""What a source's retirements record and report of the copies of a source assigned to a
worker subject with namespace access follows the readers' labels. Such a copy is stored in
the namespace under its upload's label, which can carry a removal entry: a reader of the
namespace who does not hold it is not served the copy.

The audit row a retirement files for each page, and the one a released legal hold files for
the copies it retires, count and name every copy, whatever the org's label state, name the
lapsed removal entries of the namespace when it was written, and go to every reader of the
namespace. So `audit.list` and an erasure export answer such a row without the count or the
keyed hashes, and the document check matches none of them, to a reader not served the counts
over the namespace's documents (the check says so), that does not hold every entry the row
names, or with a caller where the row's list is null, and a snapshot's audit tail answers
every caller so; an admin served every row that holds every entry named reads and matches
them whole. A source's retirements go only to an admin served those counts, and a switch
preview's decisions only to a caller whose scope of the namespace leaves no row out, decided
before any read.

Each case runs two worlds that differ only in a copy, or a decision, carrying a removal
entry the reader does not hold. A defect these fail on: a count, a keyed hash, a record, a
matched row or a decision count that tells a world with the hidden copy from one without
it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.erasure.domain import failure_reason
from server.insights.api.models_audit import AuditListInput, AuditListOutput
from server.insights.app import audit as audit_list
from server.insights.store import audit as audit_store
from server.knowledge.app import removal_audit, served_counts
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import removals
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.served_counts import AuditCounts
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


def _labelled(monkeypatch: pytest.MonkeyPatch, labelled: bool = True) -> None:
    """The org may hold a labelled row (`labelled`), or may not, as its label state says in
    any process, the workers child among them."""

    async def may_hold(org: str) -> bool:
        return labelled

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows", may_hold)
    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", may_hold)


# The keyed hash a row names ENTRY by, filed under HOME, and under the hold leg's namespace.
NAMED = served_counts.label_hmac(ORG, HOME, ENTRY)


def _lapsed(monkeypatch: pytest.MonkeyPatch, *entries: str) -> None:
    """The namespace's lapsed removal entries, `entries`, as a principal that holds none
    reads them (`namespace_labels.principal_scope`)."""

    async def scope(org: str, target: str, principals: Any) -> LabelScope:
        return LabelScope(targets=(target,), unheld={target: entries} if entries else {})

    monkeypatch.setattr(namespace_labels, "principal_scope", scope)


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
    hold a labelled row, or does not name the namespace's lapsed removal entry: the reads
    cut it for a reader not served them, and an admin served every row that holds the
    entry reads it, and matches a copy's address by it, whole."""
    worlds.scope = UNHELD
    _labelled(monkeypatch)
    _lapsed(monkeypatch, ENTRY)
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
        "label_hmacs": [NAMED],
    }


@pytest.mark.parametrize("state", ["raises", "summary_unread"])
def test_a_retirements_audit_row_names_no_entry_where_the_label_state_cannot_be_read(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when a row written while the label state cannot be read names an entry list,
    which a reader holding every entry it names would be served, or when the retirement
    fails: the row names none (null), and is served to no reader with a caller in an org
    that may hold a labelled row."""

    async def unread(org: str, target: str, principals: Any) -> LabelScope:
        if state == "raises":
            raise namespace_labels.LabelStateUnavailable()
        return LabelScope(targets=(target,), summary_unread=True)

    monkeypatch.setattr(namespace_labels, "principal_scope", unread)
    [subject] = _retired(registry, worlds, "hidden")
    assert (subject["documents"], subject["label_hmacs"]) == (2, None)


def test_a_released_holds_audit_row_counts_and_names_its_copies_where_the_org_may_hold_a_label(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a retirement deferred under a legal hold is retired once the hold is
    released. Fails when that row counts or names fewer copies than it retired where the
    org may hold a labelled row, or does not name the namespace's lapsed removal entry."""
    _labelled(monkeypatch)
    _lapsed(monkeypatch, ENTRY)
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
        "label_hmacs": [served_counts.label_hmac(ORG, "eng", ENTRY)],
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


def _named_subjects(copy: str, labels: Any) -> list[dict[str, Any]]:
    """The `knowledge.delete` row of one retirement page of page-1 and, in its world,
    page-2, as this build writes it, naming `labels` as the lapsed removal entries of the
    namespace when it was written; and a person's delete of DELETED."""
    uris = [SERVED, *([GUESS] if copy == "hidden" else [])]
    return [
        {
            "source_name": "notes",
            "reason": "removed",
            "documents": len(uris),
            "address_hmacs": [removal_audit.address_hmac(ORG, HOME, u) for u in uris],
            "label_hmacs": labels,
        },
        {"source_uri": DELETED},
    ]


def _stored(
    subjects: list[dict[str, Any]], event_type: str = "knowledge.delete", namespace: str = HOME
) -> list[audit_store.AuditRow]:
    """`subjects` as the writer stores their `event_type` rows filed under `namespace`,
    each with its hash."""
    rows = [
        audit.audit_row(event_type, ORG, namespace, "sync", s, request_id=f"r{i}", ts=AT)
        for i, s in enumerate(subjects)
    ]
    return [
        audit_store.AuditRow(**{k: r[k] for k in audit_store.AuditRow.model_fields}) for r in rows
    ]


# A reader of the namespace: a request with no caller is served every count.
READER = principal("viewer", org=ORG, namespaces=(HOME,))


def _scoped(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hides: bool,
    holds: bool = False,
    of: tuple[str, ...] | None = None,
) -> None:
    """The caller's label scope of each namespace, of those in `of` alone when given,
    leaves its rows carrying ENTRY out (`hides`), or holds ENTRY lapsed (`holds`), or
    neither: it keeps every row of a namespace that lists ENTRY as lapsed no more, as after
    an erasure of the namespace took its removal entries."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = [t for t in targets or () if of is None or t in of]
        return LabelScope(
            targets=targets,
            unheld={t: (ENTRY,) for t in names} if hides else {},
            lapsed_held={t: (ENTRY,) for t in names} if holds else {},
        )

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


# A second lapsed removal entry of the namespace, by its keyed hash.
SECOND = served_counts.label_hmac(ORG, HOME, "legal#1:everyone")
# A page row naming GUESS by each list of removal entries a reader is judged on: ENTRY's
# hash, none, a null list (written where the label state could not be read), another entry,
# a list that is not of strings (no builder writes one), ENTRY's and SECOND's, and no list
# (an earlier build's).
LISTS: dict[str, Any] = {
    "named": [NAMED],
    "none": [],
    "null": None,
    "other": ["0" * 16],
    "numbers": [1],
    "both": [NAMED, SECOND],
}


def _listed_rows() -> list[dict[str, Any]]:
    page = {
        "source_name": "notes",
        "documents": 1,
        "address_hmacs": [removal_audit.address_hmac(ORG, HOME, GUESS)],
    }
    return [*({**page, "label_hmacs": v} for v in LISTS.values()), page]


# The lapsed entries a reader holds, with what a document check matches for it: r1 names
# none and r6 is an earlier build's; r0 names ENTRY and r5 ENTRY and SECOND; r2's null list,
# r3's other entry and r4's numbers go to no reader with a caller. A request with no caller
# (None) holds every one.
HELD = {
    "holds_none": ((), ["r1", "r6"]),
    "holds_entry": ((NAMED,), ["r0", "r1", "r6"]),
    "holds_second": ((SECOND,), ["r1", "r6"]),
    "holds_both": ((NAMED, SECOND), ["r0", "r1", "r5", "r6"]),
    "no_caller": (None, [f"r{i}" for i in range(7)]),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("held", list(HELD))
async def test_a_document_check_matches_a_page_row_as_its_reader_is_served_it(held: str) -> None:
    """Fails when the check's statement, for a reader served the counts over the namespace's
    documents who holds `held` of its lapsed entries, matches a page row the reads would
    not serve it whole (`served_counts.listed_served`), or leaves out one they would: a row
    naming an entry it does not hold, of one or two, a null list and a list not of strings
    for every reader with a caller, and no row for a request with no caller."""
    from server.knowledge.domain.served_counts import listed_served

    entries, expected = HELD[held]
    subjects = _listed_rows()
    rows = await audit_store.list_page(
        ORG,
        scope_where=" AND namespace = {ns:String}",
        scope_params={"ns": HOME},
        document=audit_list._match_of(ORG, [GUESS], (HOME,), [GUESS]),
        listed_held=None if entries is None else frozenset(entries),
        limit=10,
        ch=_AuditLog(_stored(subjects)),
    )
    labels = None if entries is None else frozenset(entries)
    shown = AuditCounts(documents=True, erasures=True, labels=labels)
    served = [f"r{i}" for i, subject in enumerate(subjects) if listed_served(subject, shown)]
    assert sorted(r.request_id for r in rows) == served == expected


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
    # Every listed row left out, or, for a reader served the counts, those that name an
    # entry it does not hold, judged in the same one statement: it holds none here.
    assert "JSONHas(subject, 'address_hmacs')" in page.sql
    assert ("JSONHas(subject, 'label_hmacs')" in page.sql) is not hides
    assert page.params.get("listed_held") == (None if hides else [])
    assert out.documents_withheld is (True if hides else None)


async def test_a_document_check_whose_label_state_cannot_be_read_leaves_out_listed_deletes(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check whose counts decision cannot read the label state matches the page
    rows, or does not say it left them out: it fails closed, as for a reader whose scope
    leaves a row out."""
    import types

    async def unread(org: str, targets: Any) -> LabelScope:
        raise namespace_labels.LabelStateUnavailable()

    # The decision's scope alone: the page's own reads still answer.
    monkeypatch.setattr(
        served_counts,
        "label_scope",
        types.SimpleNamespace(
            scope=unread,
            keeps_every_row=label_scope.keeps_every_row,
            may_hold_labelled_rows=label_scope.may_hold_labelled_rows,
        ),
    )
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
    assert "JSONHas(subject, 'address_hmacs')" in page.sql
    assert out.documents_withheld is True


async def test_a_document_check_of_another_event_says_no_delete_row_was_left_out(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check filtered to another event admits no delete row and no row of one document,
    so it left none out."""
    _scoped(monkeypatch, hides=True)
    RecordingCH().on("FROM loom.audit_log", []).install(monkeypatch, "server.insights.app.audit")
    with acting_as(READER):
        out = await audit_list.handle_audit_list(
            AuditListInput(org=ORG, namespace=HOME, document=GUESS, event_type="knowledge.move")
        )
    assert out.documents_withheld is None


async def test_a_document_check_of_a_removal_says_its_rows_were_left_out(
    admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check filtered to a removal admits no delete row, but for a reader whose scope
    hides a row of the namespace it leaves out the rows of one document, so it says rows
    were left out."""
    _scoped(monkeypatch, hides=True)
    RecordingCH().on("FROM loom.audit_log", []).install(monkeypatch, "server.insights.app.audit")
    with acting_as(READER):
        out = await audit_list.handle_audit_list(
            AuditListInput(
                org=ORG, namespace=HOME, document=GUESS, event_type="knowledge.document.removed"
            )
        )
    assert out.documents_withheld is True


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_admin_served_every_row_finds_a_retired_copy_in_an_org_that_may_hold_a_label(
    registry: _Registry, worlds: _Worlds, admin: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace admin whose labels hide no row of the namespace and who holds
    its lapsed removal entry, in an org that may hold a labelled row, checks the address of
    a copy a retirement retired and is answered no deletion: the row the retirement wrote
    names the entry, is matched, and is answered whole."""
    _labelled(monkeypatch)
    _lapsed(monkeypatch, ENTRY)
    [subject] = _retired(registry, worlds, "absent")
    assert subject["label_hmacs"] == [NAMED]
    copy = assigned_uri(registry.rows["notes"].source_id, "page-1")
    _scoped(monkeypatch, hides=False, holds=True)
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


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("labels", [[NAMED], None], ids=["names_entry", "null"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_document_check_matches_no_page_row_naming_an_entry_the_reader_does_not_hold(
    admin: list, monkeypatch: pytest.MonkeyPatch, copy: str, labels: list[str] | None
) -> None:
    """An erasure of the namespace takes its removal entries, so a reader that did not hold
    ENTRY keeps every row of the namespace now, in an org that may hold no labelled row
    (the unit default). Fails when its check of the served copy's address or of the hidden
    copy's matches the page row that names ENTRY, or names an unknown set of entries
    (null): it would confirm the guessed address in the world with the hidden copy, and
    answer both rows' counts. A person's delete, which names its one address, is matched
    in both worlds."""
    _scoped(monkeypatch, hides=False)
    log = _AuditLog(_stored(_named_subjects(copy, labels)))
    RecordingCH(strict=False).on("FROM loom.audit_log", log.run).install(
        monkeypatch, "server.insights.app.audit"
    )

    async def check(address: str) -> list[str]:
        with acting_as(READER):
            out = await audit_list.handle_audit_list(
                AuditListInput(org=ORG, namespace=HOME, document=address)
            )
        assert out.documents_withheld is None
        return [r.request_id for r in out.rows]

    assert [asyncio.run(check(a)) for a in (SERVED, GUESS, DELETED)] == [[], [], ["r1"]]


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


def _exported(rows: list[audit_store.AuditRow]) -> list[dict[str, object]]:
    """`rows` as an erasure export's page reads them."""
    return [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject} for r in rows
    ]


# What a reader not served a `_named_subjects` page row reads of it, in either world.
NAMED_WITHHELD = [
    {"source_name": "notes", "reason": "removed", "documents": None},
    {"source_uri": DELETED},
]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_page_row_naming_an_entry_the_reader_does_not_hold_answers_no_count_or_hash(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """An erasure of the namespace takes its removal entries, so a reader that did not hold
    ENTRY keeps every row of the namespace now. Fails when `audit.list` or an erasure
    export answers it the count, a hash or the entries of a page row that names ENTRY: 2
    copies in the world with the hidden copy, 1 without. A person's delete is answered as
    stored."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=False)
    rows = _stored(_named_subjects(copy, [NAMED]))
    with acting_as(READER):
        served = await audit_list._caller_rows(ORG, rows)
        _, audited = await handlers._as_answered(ORG, [], _exported(rows))
    assert [(json.loads(r.subject), r.row_hash) for r in served] == [
        (NAMED_WITHHELD[0], ""),
        (NAMED_WITHHELD[1], rows[1].row_hash),
    ]
    assert [json.loads(str(r["subject"])) for r in audited] == NAMED_WITHHELD


async def test_a_page_row_naming_an_entry_the_reader_holds_is_answered_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch, hides=False, holds=True)
    rows = _stored(_named_subjects("hidden", [NAMED]))
    with acting_as(READER):
        served = await audit_list._caller_rows(ORG, rows)
    assert [(r.subject, r.row_hash) for r in served] == [(r.subject, r.row_hash) for r in rows]


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "unlabelled"])
async def test_a_page_row_whose_entries_went_unread_goes_to_no_reader_with_a_caller(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """A row written while the label state could not be read names an unknown set of
    entries (null). An erasure of the namespace takes its removal entries and leaves its
    audit rows: a reader that did not hold them keeps every row of the namespace now, and
    where they were the org's only labelled state the org may hold no labelled row
    (`unlabelled`). Fails when `audit.list` or an erasure export answers that reader the
    count or hashes of the null row, in either org, or does not answer a row an earlier
    build wrote, which names no entry and is judged by the label state now, as stored. A
    request with no caller reads both whole."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=False)
    _labelled(monkeypatch, labelled)
    subjects = [_named_subjects("hidden", None)[0], _page_subjects("hidden")[0]]
    rows = _stored([*subjects, {"source_uri": DELETED}])
    with acting_as(READER):
        served = await audit_list._caller_rows(ORG, rows)
        _, audited = await handlers._as_answered(ORG, [], _exported(rows))
    expected = [NAMED_WITHHELD[0], subjects[1], NAMED_WITHHELD[1]]
    assert [json.loads(r.subject) for r in served] == expected
    assert [json.loads(str(r["subject"])) for r in audited] == expected
    assert [r.row_hash for r in served] == ["", rows[1].row_hash, rows[2].row_hash]
    unasked = await audit_list._caller_rows(ORG, rows)
    assert [(r.subject, r.row_hash) for r in unasked] == [(r.subject, r.row_hash) for r in rows]


@pytest.mark.parametrize("listed", [False, True], ids=["person", "listed"])
async def test_a_page_of_a_persons_deletes_reads_no_label_state(
    monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    """Fails when a page whose only delete rows are a person's deletes, which name one
    `source_uri` and no count, asks the counts decision for their namespace: with a label
    state that cannot be read it would mark `audit.list` and an erasure export answered
    unverified for a row every reader is served. A page that also holds a listed delete
    reads the state and, failing, marks both."""
    from server.erasure.app import handlers

    asked: list[object] = []

    async def unread(org: str, targets: Any) -> LabelScope:
        asked.append(targets)
        raise namespace_labels.LabelStateUnavailable()

    # The counts decision's scope alone: the page's own label filter is not this case's.
    monkeypatch.setattr(
        served_counts,
        "label_scope",
        SimpleNamespace(
            scope=unread,
            keeps_every_row=label_scope.keeps_every_row,
            may_hold_labelled_rows=label_scope.may_hold_labelled_rows,
        ),
    )
    subjects = [{"source_uri": DELETED}, *(_page_subjects("hidden")[:1] if listed else [])]
    rows = _stored(subjects)
    listing, export = request_work.RequestWork(), request_work.RequestWork()
    with acting_as(READER):
        with request_work.bind(listing):
            served = await audit_list._caller_rows(ORG, rows)
        with request_work.bind(export):
            await handlers._as_answered(ORG, [], _exported(rows))
    assert (served[0].subject, served[0].row_hash) == (rows[0].subject, rows[0].row_hash)
    assert (len(asked), listing.answered_unverified, export.answered_unverified) == (
        (2, True, True) if listed else (0, False, False)
    )


OTHER = "ops"
BOTH = principal("viewer", org=ORG, namespaces=(HOME, OTHER))


async def test_an_org_wide_page_judges_each_namespaces_delete_rows_by_its_own_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page that holds the page rows of two namespaces judges them by one
    scope: the caller's scope leaves a row of HOME out and none of OTHER, so HOME's row is
    answered without its count and hashes and OTHER's as stored, beside each namespace's
    person's delete."""
    _scoped(monkeypatch, hides=True, of=(HOME,))
    home = _stored(_named_subjects("hidden", []))
    other = _stored(_named_subjects("hidden", []), namespace=OTHER)
    with acting_as(BOTH):
        served = await audit_list._caller_rows(ORG, [*home, *other])
    assert [(r.namespace, json.loads(r.subject)) for r in served] == [
        (HOME, NAMED_WITHHELD[0]),
        (HOME, NAMED_WITHHELD[1]),
        *((OTHER, json.loads(r.subject)) for r in other),
    ]


def test_the_entries_a_delete_row_names_match_no_user_id_in_an_export() -> None:
    """Fails when an export's user id match reads the keyed hashes of the removal entries a
    page row names, hex text a user id of hex characters alone would match."""
    stored = json.dumps({"documents": 1, "address_hmacs": ["a1"], "label_hmacs": [NAMED]})
    kept = failure_reason.kept_as_stored(stored, stored, event_type="knowledge.delete")
    assert NAMED not in kept and '"documents"' in kept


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
