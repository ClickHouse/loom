"""What a source's retirements record and report of the copies of a source assigned to a
worker subject with namespace access follows the readers' labels. Such a copy is stored in
the namespace under its upload's label, which can carry a removal entry: a reader of the
namespace who does not hold it is not served the copy.

The audit rows a retirement files, and those a released legal hold files for the copies it
retires, go to every reader of the namespace, whose scopes the writer does not hold, so
neither counts the copies nor names their keyed hashes wherever the org may hold a labelled
row; a removal for good's row records no copies a legal hold keeps either. The source's
retirements, the decisions mined from its copies, and a switch preview's decisions go only
to a caller whose scope of the namespace leaves no row out, decided before any read.

Each case runs two worlds that differ only in a copy, or a decision, carrying a removal
entry the reader does not hold. A defect these fail on: a count, a keyed hash, a record or
a decision count that tells a world with the hidden copy from one without it.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_sources import SourceDecisions
from server.knowledge.app import removal_audit
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store.document_removals import ListingRecord, RetirementTally
from server.memory.app import decision_lineage, decision_narrowing
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, HOST, ORG, _assign, _Registry, _remove
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_assigned_switch_plan import _preview, _World
from tests.unit.test_assigned_switch_plan import world as world  # the fixture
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
    assert subject["documents"] is None and "address_hmacs" not in subject
    assert (subject["source_name"], subject["reason"]) == ("notes", "removed")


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
    assert row["subject"]["documents"] is None and "address_hmacs" not in row["subject"]
    assert row["subject"]["reason"] == "legal_hold_released"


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


def _counted(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    """The source's records and lineage counting `n` copies: its retirement summary and
    last listing, the decisions the cascade retired and those mined from its live copies."""

    async def summary(org: str, namespace: str, **_: Any) -> list[RetirementTally]:
        return [RetirementTally("listing", "store_retired", n, AT)]

    async def last(org: str, namespace: str, **_: Any) -> ListingRecord:
        return ListingRecord(AT, "p_1", n, "ab" * 32, "", n)

    async def cascade(org: str, namespace: str, name: str) -> Any:
        return decision_lineage.CascadeTally(retired=n)

    async def cascades(org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        return {name: decision_lineage.CascadeTally(retired=n) for name in names}

    async def live(org: str, namespace: str, name: str) -> Any:
        return decision_lineage.SourceTally(unfrozen=n)

    monkeypatch.setattr(source_ops.removals_store, "retirement_summary", summary)
    monkeypatch.setattr(source_ops.removals_store, "last_listing", last)
    monkeypatch.setattr(decision_lineage, "cascade_by_source", cascade)
    monkeypatch.setattr(decision_lineage, "cascade_by_sources", cascades)
    monkeypatch.setattr(decision_lineage, "source_decisions", live)


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_sources_retirements_and_decisions_go_to_no_admin_whose_scope_may_hide_a_copy(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The retirement records, the listing decision and the decision counts count every
    copy: 2 in the world with the hidden copy, 1 without. Fails when a namespace admin
    whose scope may hide a copy is answered any of them by inspect or the list."""
    source_id = _assign().source_id
    registry.put(source_id, "page-1", *(["page-2"] if copy == "hidden" else []))
    worlds.removed[assigned_uri(source_id, "page-2")] = (ENTRY,)
    worlds.scope = UNHELD
    _roles_from_tokens(monkeypatch)
    _counted(monkeypatch, 2 if copy == "hidden" else 1)
    listed, inspected = _shown(registry, ADMIN)
    assert listed.cascade is None
    assert inspected.retirements is None
    assert (inspected.cascade, inspected.decisions) == (CascadeCounts(), SourceDecisions())


def test_a_sources_retirements_and_decisions_go_to_an_admin_served_every_copy(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.put(_assign().source_id, "page-1")
    worlds.scope = EVERY
    _roles_from_tokens(monkeypatch)
    _counted(monkeypatch, 1)
    listed, inspected = _shown(registry, ADMIN)
    assert listed.cascade == CascadeCounts(retired=1)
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
