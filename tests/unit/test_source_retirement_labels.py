"""What a source's retirements record and report of the copies of a source assigned to a
worker subject with namespace access follows the readers' labels. Such a copy is stored in
the namespace under its upload's label, which can carry a removal entry: a reader of the
namespace who does not hold it is not served the copy.

The audit rows a retirement files, and those a released legal hold files for the copies it
retires, go to every reader of the namespace, whose scopes the writer does not hold, so
neither counts the copies nor names their keyed hashes wherever the org may hold a labelled
row; a removal for good's row records no copies a legal hold keeps either. Such a row an
earlier build wrote, or one written while the org held no labelled row, still counts and
names them, so `audit.list` and an erasure export answer it with neither, and the document
check matches none of them, to a reader whose scope of the namespace leaves a row out, and
a snapshot's audit tail answers every caller so. The source's
retirements, the decisions mined from its copies, the documents a legal hold keeps, and a
switch preview's decisions go only to a caller whose scope of the namespace leaves no row
out, decided before any read.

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
from server.insights.api.models_audit import AuditListInput
from server.insights.app import audit as audit_list
from server.insights.store import audit as audit_store
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_sources import SourceDecisions
from server.knowledge.app import removal_audit
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import removals
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import source_tag
from server.knowledge.store.document_removals import ListingRecord, RetirementTally
from server.memory.app import decision_narrowing
from server.memory.store import decision_sources
from server.observability import audit
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, HOST, ORG, _assign, _Registry, _remove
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
    _audited,
    _roles_from_tokens,
    _shown,
    _Worlds,
)
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def _labelled(monkeypatch: pytest.MonkeyPatch, labelled: bool) -> None:
    """The org may hold a labelled row (`labelled`), as its label state says in any
    process, the workers child among them."""

    async def may_hold(org: str) -> bool:
        return labelled

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows", may_hold)


def _retired(registry: _Registry, worlds: _Worlds, copy: str) -> list[dict[str, Any]]:
    """The subjects of the `knowledge.delete` rows a restorable removal of `notes` files
    for the copies it retires, `page-1` and, in the world with it, `page-2`, which carries
    ENTRY; without their pass, a new one each call."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    _remove()
    return [
        {k: v for k, v in row["subject"].items() if k != "pass_id"}
        for row in registry.audited
        if row["event"] == "knowledge.delete"
    ]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_retirements_audit_row_counts_and_names_no_copy_where_the_org_may_hold_a_label(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the row, which every reader of the namespace reads, counts the copies it
    retired (2 in the world with the hidden copy, 1 without) or names their keyed hashes,
    which a document check matches a guessed address of a hidden copy by."""
    worlds.scope = UNHELD
    _labelled(monkeypatch, True)
    [subject] = _retired(registry, worlds, copy)
    assert subject == {
        "source_id": registry.rows["notes"].source_id,
        "source_name": "notes",
        "reason": "removed",
        "mechanism": "source_removed",
        "profile_digest": "ab" * 32,
        "documents": None,
    }


def test_a_retirements_audit_row_counts_where_no_row_is_labelled(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    _labelled(monkeypatch, False)
    [subject] = _retired(registry, worlds, "absent")
    copy = assigned_uri(registry.rows["notes"].source_id, "page-1")
    assert subject["documents"] == 1
    assert subject["address_hmacs"] == [removal_audit.address_hmac(ORG, HOME, copy)]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_released_holds_audit_row_counts_and_names_no_copy_where_the_org_may_hold_a_label(
    leg: Leg, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A copy a retirement deferred under a legal hold is retired once the hold is
    released. Fails when that row counts the copies (2 with the hidden one, 1 without) or
    names their keyed hashes."""
    _labelled(monkeypatch, True)
    pages = ["page-1", *(["page-2"] if copy == "hidden" else [])]
    for page in pages:
        uri = assigned_uri("11111111-2222-4333-8444-555555555555", page)
        leg.add(record(uri, source="notes"))
        leg.head(uri, source="notes")
    _more, result = run_ns(leg)
    assert result.released == len(pages)
    [row] = leg.audits
    assert {k: v for k, v in row["subject"].items() if k != "pass_id"} == {
        "source_name": "notes",
        "reason": "legal_hold_released",
        "mechanism": "lookup",
        "documents": None,
    }


def test_a_released_holds_audit_row_counts_a_document_that_is_no_copy(
    leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native source's document carries no upload label: its row counts as it did."""
    _labelled(monkeypatch, True)
    leg.add(record("u1"))
    leg.head("u1")
    run_ns(leg)
    [row] = leg.audits
    keyed = removal_audit.address_hmac(ORG, "eng", "u1")
    assert (row["subject"]["documents"], row["subject"]["address_hmacs"]) == (1, [keyed])


def _for_good(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, *, held: int
) -> tuple[Any, dict[str, Any]]:
    """A removal for good of `notes`, as the subject that assigned it, in an org that may
    hold a labelled row, where a legal hold keeps `held` copies: its answer and the subject
    of the audit row the HTTP transport writes for it."""
    from server.identity.app import admin_mail
    from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
    from server.knowledge.app import legal_holds, source_retirements, source_rules
    from server.knowledge.domain import source_controls as controls_domain

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def holds(*_: Any) -> int:
        return held

    async def change(src: Any, *_: Any) -> tuple[Any, Any]:
        return src, controls_domain.removal_change(
            src.source_id,
            "pc_1",
            documents=held,
            reason="privacy",
            requester="",
            confirmed_by="",
            now=AT,
        )

    async def left(src: Any, change: Any, **_: Any) -> int:
        return 0

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(source_rules, "require_privacy_fleet", nothing)
    monkeypatch.setattr(legal_holds, "held_count_of_source", holds)
    monkeypatch.setattr(source_ops, "_write_removal_change", change)
    monkeypatch.setattr(source_retirements, "remove_removed", left)
    monkeypatch.setattr(admin_mail, "tell_source_admins", nothing)
    monkeypatch.setattr(source_ops.label_scope, "may_hold_labelled_rows", labelled)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=HOME, name="notes", confirm="notes", delete_documents=True
    )

    async def call() -> Any:
        with acting_as(principal("admin", subject=HOST, namespaces=(HOME,))):
            return await source_ops.handle_knowledge_source_remove(body)

    out = asyncio.run(call())
    return out, _audited(monkeypatch, body, out.model_dump())


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_removal_for_good_counts_no_held_copy_for_a_hidden_caller_or_in_its_audit_row(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A legal hold keeps `page-1` and, in its world, `page-2`, which carries ENTRY. Fails
    when the removal answers its caller, whose scope may hide a copy, the copies held, or
    when its audit row, which every reader of the namespace reads, records them."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    out, audited = _for_good(registry, monkeypatch, held=2 if copy == "hidden" else 1)
    assert (out.documents_on_hold, out.documents_withheld) == (0, True)
    assert (audited["documents_on_hold"], audited["documents_pending"]) == (None, None)


def _counted(monkeypatch: pytest.MonkeyPatch, n: int) -> list[str]:
    """The source's records, lineage and legal holds counting `n` copies: its retirement
    summary and last listing, and the copies whose deletion waits on a hold, beside the
    hold that names the source and the copies it keeps that the caller's scope keeps, and
    the decisions the cascade retired and those mined from its live copies whose rows the
    scope admits, as `decision_sources` counts them (one of two where the scope hides the
    second). The reads made of the records, the lineage and the waiting deletions, in
    order."""
    from server.knowledge.app import legal_holds

    made: list[str] = []

    async def summary(org: str, namespace: str, **_: Any) -> list[RetirementTally]:
        made.append("retirement_summary")
        return [RetirementTally("listing", "store_retired", n, AT)]

    async def last(org: str, namespace: str, **_: Any) -> ListingRecord:
        made.append("last_listing")
        return ListingRecord(AT, "p_1", n, "ab" * 32, "", n)

    def served(scope: LabelScope, namespace: str) -> int:
        return n - (n > 1 and scope.leaves_out(namespace))

    async def cascade(org: str, namespace: str, *, scope: LabelScope, **_: Any) -> Any:
        made.append("cascade_counts")
        return {"retired": served(scope, namespace)}

    async def cascades(
        org: str, namespace: str, names: list[str], *, scope: LabelScope, **_: Any
    ) -> dict[str, Any]:
        made.append("cascade_by_sources")
        return {name: {"retired": served(scope, namespace)} for name in names}

    async def live(org: str, namespace: str, name: str, *, scope: LabelScope, **_: Any) -> Any:
        made.append("source_decisions")
        return served(scope, namespace), 0

    async def held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        return {ns: HeldSet(sources={"notes": (1,)}, docs={}) for ns in namespaces}

    async def on_hold(org: str, namespace: str, held: Any, scope: LabelScope) -> dict[str, int]:
        return {source_tag("notes"): n - (n > 1 and scope.leaves_out(namespace))}

    async def deferred(org: str, namespace: str) -> dict[str, dict[str, int]]:
        made.append("deferred_by_source")
        return {"notes": {"store_retired": n}}

    monkeypatch.setattr(source_ops.removals_store, "retirement_summary", summary)
    monkeypatch.setattr(source_ops.removals_store, "last_listing", last)
    monkeypatch.setattr(decision_sources, "cascade_counts", cascade)
    monkeypatch.setattr(decision_sources, "cascade_by_sources", cascades)
    monkeypatch.setattr(decision_sources, "source_decisions", live)
    monkeypatch.setattr(legal_holds, "admin_held_sets", held_sets)
    monkeypatch.setattr(legal_holds, "documents_on_hold", on_hold)
    monkeypatch.setattr(legal_holds, "deferred_by_source", deferred)
    return made


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_an_admin_whose_scope_may_hide_a_copy_gets_no_retirements_but_the_decisions_it_is_served(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The retirement records, the listing decision and the deletions waiting on a legal
    hold count every copy: 2 in the world with the hidden copy, 1 without. Fails when a
    namespace admin whose scope may hide a copy is answered any of them by inspect or the
    list, or when either reads them for it, or is not told they were not made; the hold
    that names the source, the one copy it keeps that the admin reads, and the decisions
    whose rows the admin is served are still answered."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    _roles_from_tokens(monkeypatch)
    made = _counted(monkeypatch, 2 if copy == "hidden" else 1)
    listed, inspected = _shown(registry, ADMIN)
    assert listed.cascade == CascadeCounts(retired=1)
    assert (listed.on_hold, listed.hold_ids) == (True, ["H-1"])
    assert (listed.documents_on_hold, listed.deferred_deletions) == (1, None)
    assert inspected.retirements is None
    assert inspected.cascade == CascadeCounts(retired=1)
    assert inspected.decisions == SourceDecisions(unfrozen=1)
    assert (listed.counts_withheld, inspected.counts_withheld) == (True, True)
    assert sorted(made) == ["cascade_by_sources", "cascade_counts", "source_decisions"]


def test_a_sources_retirements_and_decisions_go_to_an_admin_served_every_copy(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.put(_assign().source_id, "page-1")
    worlds.scope = EVERY
    _roles_from_tokens(monkeypatch)
    made = _counted(monkeypatch, 1)
    listed, inspected = _shown(registry, ADMIN)
    assert listed.cascade == CascadeCounts(retired=1)
    assert (listed.documents_on_hold, listed.deferred_deletions) == (1, {"store_retired": 1})
    assert sorted(made) == [
        "cascade_by_sources",
        "cascade_counts",
        "deferred_by_source",
        "last_listing",
        "retirement_summary",
        "source_decisions",
    ]
    assert inspected.retirements is not None
    assert [c.count for c in inspected.retirements.counts] == [1]
    assert inspected.retirements.last_listing is not None
    assert inspected.retirements.last_listing.retired == 1
    assert (inspected.cascade.retired, inspected.decisions.unfrozen) == (1, 1)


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
    page-2: as this build writes it where the org holds no labelled row, and as an earlier
    build wrote it, by sha256; and a person's delete of DELETED."""
    uris = [SERVED, *([GUESS] if copy == "hidden" else [])]
    page = {"source_name": "notes", "reason": "removed"}
    return [
        {**page, **removal_audit.documents_counted(ORG, HOME, uris)},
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
        setup = [
            ddl("audit_log"),
            "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, "
            "request_id, row_hash) SELECT * FROM format(JSONEachRow, 'ts DateTime64(3), "
            "event_type String, org String, namespace String, actor String, subject String, "
            "request_id String, row_hash String', {audit_rows:String})",
        ]
        bound = {**(params or {}), "audit_rows": "\n".join(json.dumps(r) for r in self.rows)}
        return run(setup, sql, bound)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        found = await self.query_all(sql, params)
        return found[0] if found else None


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
    the scope, in the one statement of the page."""
    _scoped(monkeypatch, hides=hides)
    ch = (
        RecordingCH()
        .on("FROM loom.audit_log", [])
        .install(monkeypatch, "server.insights.app.audit")
    )
    await audit_list.handle_audit_list(AuditListInput(org=ORG, namespace=HOME, document=GUESS))
    [page] = ch.statements("FROM loom.audit_log")
    assert ("JSONHas(subject, 'address_hmacs')" in page.sql) is hides


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_page_row_answers_no_count_or_hash_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A row an earlier build, or this build in an org with no labelled row, wrote counts
    and names every copy of the page: 2 in the world with the hidden copy, 1 without.
    Fails when `audit.list` answers a reader whose scope of the namespace leaves a row out
    the count, a hash or the stored row's hash; a person's delete is answered as stored."""
    _scoped(monkeypatch, hides=True)
    rows = _stored(_page_subjects(copy))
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
    served = await audit_list._caller_rows(ORG, rows)
    assert [(r.subject, r.row_hash) for r in served] == [(r.subject, r.row_hash) for r in rows]


REMOVAL = {"org": ORG, "namespace": HOME, "name": "notes", "delete_documents": True}


def _removal_subject(copy: str) -> dict[str, Any]:
    """The row of a removal for good as an earlier build wrote it: it counts the copies left
    and those a legal hold keeps, the hidden copy among them in its world."""
    hidden = 1 if copy == "hidden" else 0
    return {
        **REMOVAL,
        "reason": "privacy",
        "requester": "user:root",
        "documents_pending": 1 + hidden,
        "documents_on_hold": hidden,
        "change_id": "c1",
    }


def _older(copy: str) -> list[audit_store.AuditRow]:
    """The rows of `_page_subjects` and a removal's row, as an earlier build stored them."""
    removal = _stored([_removal_subject(copy)], "knowledge.source.remove")
    return [*_stored(_page_subjects(copy)), *removal]


# What a reader not served every row of the namespace reads of `_older`, in either world.
WITHHELD = [
    {"source_name": "notes", "reason": "removed", "documents": None},
    {"source_name": "notes", "reason": "removed", "documents": None},
    {"source_uri": DELETED},
    {
        **REMOVAL,
        "reason": "privacy",
        "requester": "user:root",
        "documents_pending": None,
        "documents_on_hold": None,
        "change_id": "c1",
    },
]


def test_a_listed_delete_given_as_any_mapping_is_cut() -> None:
    listed = MappingProxyType({"documents": 2, "address_hmacs": ["a", "b"]})
    assert removals.uncounted("knowledge.delete", listed) == {"documents": None}


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_an_older_removal_row_answers_no_count_to_a_reader_whose_scope_hides_a_row(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when `audit.list` answers a reader whose scope of the namespace leaves a row out
    the copies an earlier build's removal row counts as left or held (2 and 1 in the world
    with the hidden copy, 1 and 0 without), or the stored row's hash."""
    _scoped(monkeypatch, hides=True)
    [served] = await audit_list._caller_rows(ORG, _older(copy)[3:])
    assert (json.loads(served.subject), served.row_hash) == (WITHHELD[3], "")


@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_namespace_export_answers_no_count_or_hash_of_an_older_row_to_a_hidden_reader(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when an erasure export of the namespace answers a reader whose scope of it
    leaves a row out a count or an address hash an earlier build's page or removal row
    holds; a person's delete is answered as stored."""
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=True)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject}
        for r in _older(copy)
    ]
    _, audited = await handlers._as_answered(ORG, [], rows)
    assert [json.loads(str(r["subject"])) for r in audited] == WITHHELD


async def test_a_namespace_export_answers_an_older_row_as_stored_to_a_reader_served_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import handlers

    _scoped(monkeypatch, hides=False)
    rows: list[dict[str, object]] = [
        {"event_type": r.event_type, "namespace": r.namespace, "subject": r.subject}
        for r in _older("hidden")
    ]
    _, audited = await handlers._as_answered(ORG, [], rows)
    assert [r["subject"] for r in audited] == [r["subject"] for r in rows]


@pytest.mark.parametrize("hides", [True, False], ids=["unheld", "every"])
@pytest.mark.parametrize("copy", ["absent", "hidden"])
async def test_a_snapshot_tail_answers_no_count_or_hash_of_an_older_row_to_any_caller(
    monkeypatch: pytest.MonkeyPatch, copy: str, hides: bool
) -> None:
    """Fails when a snapshot's audit tail holds a count or an address hash an earlier
    build's page or removal row holds, for any caller: the file leaves the server, and its
    readers' scopes are checked by nobody."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    stored = [r.model_dump() for r in _older(copy)]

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
    assert tail == sorted(json.dumps(w, sort_keys=True) for w in WITHHELD)
