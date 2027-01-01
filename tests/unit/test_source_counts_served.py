"""A source removal's counts, and the previews of a retention change and of an exclusion
rule, against a document the caller is not served: a copy of the source stored in the
namespace with a removal entry the caller does not hold.

Each case runs the same request in two worlds that differ only by that copy. The removal
deletes every copy, and a retention change or a rule deletes every copy it reaches, so
what they count is the record of every copy, never of those the caller reads: a caller
whose labels hide no row of the namespace is answered the counts whole, any other caller
none of them, decided by its label state before anything is counted, and its answer is
the same in both worlds. The audit row records the counts whole, whoever the caller,
and each reader is served them where its labels hide no copy they count
(`test_source_audit_counts.py`); the administrators' email counts the copies only in an
org that may hold no labelled row, where no reader is hidden a row. The change row a
removal for good writes keeps every copy it found: no op serves it.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, naming, request_work
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import (
    KnowledgeSourceRemoveInput,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRulesInput,
)
from server.knowledge.app import legal_holds, source_controls, source_set_rules
from server.knowledge.app import sources as source_app
from tests.unit import test_source_set_retention as retention
from tests.unit import test_source_set_rules as rules
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_set_retention import World
from tests.unit.test_source_set_retention import world as world  # the fixture
from tests.unit.test_source_set_rules import w as w  # the fixture

# A removal entry of the namespace that lapsed, which the partial reader does not hold.
ENTRY = "hr#1:everyone"
SOURCE = "design-decks"


def _install(monkeypatch: pytest.MonkeyPatch, partial: bool, *, labelled: bool = True) -> None:
    """The request's label scope: a reader who lacks a removal of the namespace, or one
    who reads every row of it and of its shadow; and whether the org may hold a labelled
    row."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if partial:
            return LabelScope(targets=names, unheld={n: (ENTRY,) for n in names})
        shadows = {naming.shadow_of(n): (7,) for n in names}
        loaded = {naming.shadow_of(n): frozenset({7}) for n in names}
        return LabelScope(targets=names, shadows=shadows, loaded=loaded)

    async def possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)


# ---- knowledge.source.remove ----


def _source_world(fake: _Store, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> None:
    """The source with 7 live copies, 5 of which the request's bound removes and one a
    hold keeps; the hidden world adds a held copy the partial reader is not served."""
    fake.documents[SOURCE] = 8 if hidden else 7
    fake.removed_now = 5
    held = AsyncMock(return_value=2 if hidden else 1)
    monkeypatch.setattr(legal_holds, "held_count_of_source", held)


def _remove(**kw: Any) -> KnowledgeSourceRemoveInput:
    return KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=SOURCE, confirm=SOURCE, **kw)


def _removed(fake: _Store, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> dict[str, Any]:
    """A removal for good of the source in one world: its answer and audit subject."""
    fake.rows.clear()
    fake.documents.clear()
    fake.changes.clear()
    fake.mailed.clear()
    asyncio.run(source_app.handle_knowledge_source_add(_add()))
    _source_world(fake, monkeypatch, hidden=hidden)
    body = _remove(delete_documents=True)

    async def run() -> dict[str, Any]:
        out = (await source_app.handle_knowledge_source_remove(body)).model_dump()
        return {"answer": out, "audit": source_app.source_remove_audit_subject(body, out)}

    return asyncio.run(run())


def test_a_removal_answers_a_partial_reader_no_count_of_the_copies(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removal's answer to a caller whose labels hide a copy of the
    namespace differs with that copy: the copies left, those a hold keeps."""
    _install(monkeypatch, partial=True)
    without = _removed(fake, monkeypatch, hidden=False)["answer"]
    assert _removed(fake, monkeypatch, hidden=True)["answer"] == without
    assert without["documents_withheld"] is True
    assert (without["documents_pending"], without["documents_on_hold"]) == (None, None)


def test_a_removal_answers_a_whole_reader_every_copy(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row of the namespace is not answered what
    is left of every copy, the one other readers are not served counted."""
    _install(monkeypatch, partial=False)
    got = _removed(fake, monkeypatch, hidden=True)["answer"]
    assert got["documents_withheld"] is False
    assert (got["documents_pending"], got["documents_on_hold"]) == (3, 2)


@pytest.mark.parametrize("partial", [False, True])
def test_the_change_row_records_every_copy_the_removal_found(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """Fails when the change row a removal for good writes, which no op serves and which
    records what it removed, counts only the copies the caller reads."""
    _install(monkeypatch, partial=partial)
    _removed(fake, monkeypatch, hidden=True)
    [change] = fake.changes
    assert change["documents"] == 8


@pytest.mark.parametrize(("partial", "labelled"), [(False, False), (False, True), (True, True)])
def test_a_removals_audit_row_records_every_copy_whoever_the_caller(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    """Fails when the audit row of a removal for good records less than every copy it
    counted, in an org that may hold a labelled row or for a caller whose answer withheld
    the counts: each reader is served them as its labels allow when the row is read."""
    _install(monkeypatch, partial=partial, labelled=labelled)
    audit = _removed(fake, monkeypatch, hidden=True)["audit"]
    assert (audit["documents_pending"], audit["documents_on_hold"]) == (3, 2)


@pytest.mark.parametrize("partial", [False, True])
def test_a_removal_holds_its_store_figures_back_in_a_labelled_org(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """Fails when a removal answers the statements and bytes it read, which count every
    copy whatever its caller reads, in an org that may hold a labelled row."""
    _install(monkeypatch, partial=partial)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    _removed(fake, monkeypatch, hidden=False)
    assert held


# ---- the administrators' email ----


@pytest.mark.parametrize("labelled", [False, True])
def test_the_administrators_email_counts_copies_only_where_no_reader_is_hidden_a_row(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """Fails when the email every administrator of the namespace gets counts the copies,
    or goes out only once a copy was found, in an org that may hold a row some of them is
    not served: once sent, it cannot be cut for each reader."""
    from server.identity.app import admin_mail, invites, mail

    _install(monkeypatch, partial=False, labelled=labelled)
    told: list[dict[str, Any]] = []

    async def admins(ch: Any, org: str, namespace: str) -> list[str]:
        return ["ann"]

    async def mailable(org: str, maker: Any, admins: Any, *, what: str) -> list[str]:
        return ["ann@example.com"]

    async def removal(to: str, **kw: Any) -> bool:
        told.append(kw)
        return True

    monkeypatch.setattr(invites, "mail_maker", lambda org: "pat")
    monkeypatch.setattr(mail, "can_send", lambda: True)
    monkeypatch.setattr(admin_mail, "list_namespace_admins", admins)
    monkeypatch.setattr(invites, "admins_to_mail", mailable)
    monkeypatch.setattr(mail, "send_privacy_removal", removal)

    async def tell(documents: int) -> None:
        await admin_mail.tell_source_admins(
            ORG, NS, source=SOURCE, documents=documents, held=1, reason="privacy"
        )

    asyncio.run(tell(3))
    asyncio.run(tell(0))
    if labelled:
        assert [m["counts"] for m in told] == [None, None]
    else:
        assert [m["counts"] for m in told] == [mail.RemovalCounts(3, held=1)]


# ---- knowledge.source.set_retention ----


def _retention_world(world: World, *, hidden: bool) -> None:
    """Two transcripts past a 30-day cut-off and one within it; the hidden world adds one
    past it that the partial reader is not served."""
    retention._transcripts(world, 40, 31, 2, *((45,) if hidden else ()))


def _retention(**kw: Any) -> Any:
    return retention.call(**kw)


def _refusal(**kw: Any) -> dict[str, Any]:
    try:
        _retention(**kw)
    except (ValidationError, PreconditionFailedError) as e:
        return {k: v for k, v in e.extra.items() if k != "message"}
    raise AssertionError("not refused")


def test_a_retention_preview_answers_a_partial_reader_no_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retention change's preview, or the refusal of its confirm, to a
    caller whose labels hide a copy of the namespace differs with that copy: what it
    deletes, holds or shortens, by type, the decisions it takes, the hash."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _retention_world(world, hidden=hidden)
        seen.append(
            (
                _retention(retention_days=30, dry_run=True).model_dump(),
                _refusal(retention_days=30),
                _refusal(retention_days=30, confirm=retention.NAME, preview_sha256="0" * 64),
            )
        )
    assert seen[0] == seen[1]
    from server.knowledge.domain.source_controls import withheld_sha256

    would = seen[0][0]["would_delete"]
    assert would["counts_withheld"] is True
    for field in ("documents", "by_type", "decisions_deleted", "documents_on_hold"):
        assert would[field] is None
    assert would["preview_sha256"] == withheld_sha256(
        {
            "op": "set_retention",
            "source_id": retention.SID,
            "retention_days": 30,
            "retention_scope": "all",
        },
        would["as_of"],
    )
    assert seen[0][1]["would_delete"]["counts_withheld"] is True


def test_a_partial_readers_retention_change_always_takes_its_confirm_and_its_hour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when whether a retention change of a caller whose labels may hide a copy
    takes a confirm, or waits its hour, depends on the copies: one that deletes nothing
    that caller reads would go through at once, and so tell that a hidden copy is past the
    cut-off where it is refused or held back."""
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 2)  # nothing past the cut-off
    with pytest.raises(ValidationError) as e:
        _retention(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert world.writes() == 0
    digest = _retention(retention_days=30, dry_run=True).would_delete.preview_sha256
    out = _retention(retention_days=30, confirm=retention.NAME, preview_sha256=digest)
    assert out.changed and out.pending_change is not None and out.retention_days == 0


def test_a_whole_readers_retention_preview_counts_every_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row is answered less than every copy the
    change deletes."""
    _install(monkeypatch, partial=False)
    _retention_world(world, hidden=True)
    would = _retention(retention_days=30, dry_run=True).would_delete
    assert would.counts_withheld is False and would.documents == 3


@pytest.mark.parametrize(("partial", "labelled"), [(False, False), (False, True), (True, True)])
def test_a_retention_audit_row_records_what_the_preview_counted(
    world: World, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    """Fails when a retention preview's audit row records less than what it counted, in an
    org that may hold a labelled row, or a count for a caller whose preview counted
    nothing."""
    _install(monkeypatch, partial=partial, labelled=labelled)
    _retention_world(world, hidden=False)
    body = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=retention.NS, name=retention.NAME, retention_days=30, dry_run=True
    )

    async def subject() -> dict[str, Any]:
        out = await source_controls.handle_knowledge_source_set_retention(body)
        return source_controls.set_retention_audit_subject(body, out.model_dump())

    got = asyncio.run(subject())
    assert (got["documents"] is None, got["by_type"] is None) == (partial, partial)


@pytest.mark.parametrize("partial", [False, True])
def test_a_retention_change_holds_its_store_figures_back_in_a_labelled_org(
    world: World, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    _install(monkeypatch, partial=partial)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    _retention_world(world, hidden=False)
    _retention(retention_days=30, dry_run=True)
    assert held


# ---- knowledge.source.set_rules ----


def _rules_world(w: GovWorld, *, hidden: bool) -> None:
    w.sources.clear()
    w.docs.clear()
    src = rules._drive(w)
    if hidden:
        w.doc(src, "https://drive/9", 3, item_type="other_document", title="Salary hidden")


def _rule_refusal(**kw: Any) -> dict[str, Any]:
    try:
        rules.call(**kw)
    except (ValidationError, PreconditionFailedError) as e:
        return {k: v for k, v in e.extra.items() if k != "message"}
    raise AssertionError("not refused")


def test_a_rule_preview_answers_a_partial_reader_no_count_and_no_sample(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule's preview to a caller whose labels hide a copy of the namespace
    differs with that copy: its matches, its samples, its warnings, what it deletes, the
    hash."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _rules_world(w, hidden=hidden)
        seen.append(
            (
                rules.call(add=[rules._title("salary")], dry_run=True).model_dump(),
                _rule_refusal(add=[rules._title("salary")]),
            )
        )
    assert seen[0] == seen[1]
    (preview,) = seen[0][0]["previews"]
    assert preview["counts_withheld"] is True
    assert (preview["matches"], preview["partial"], preview["sample"]) == (None, None, [])
    assert preview["warnings"] == []
    would = seen[0][0]["would_delete"]
    assert would["counts_withheld"] is True and would["documents"] is None


def test_a_partial_readers_rule_always_takes_its_confirm(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule that matches no copy the caller reads saves without a confirm
    for a caller whose labels may hide one: whether it is refused would tell."""
    _install(monkeypatch, partial=True)
    _rules_world(w, hidden=False)
    with pytest.raises(ValidationError) as e:
        rules.call(add=[rules._title("budget")])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    digest = rules.call(add=[rules._title("budget")], dry_run=True).would_delete.preview_sha256
    out = rules.call(add=[rules._title("budget")], confirm=rules.NAME, preview_sha256=digest)
    assert out.changed and len(out.pending_changes) == 1


@pytest.mark.parametrize(("partial", "labelled"), [(False, False), (False, True), (True, True)])
def test_a_rules_audit_row_records_what_the_preview_counted(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    """Fails when a rule preview's audit row records less than what it counted, in an org
    that may hold a labelled row, or a count for a caller whose preview counted nothing."""
    _install(monkeypatch, partial=partial, labelled=labelled)
    _rules_world(w, hidden=False)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=rules.NAME, add=[rules._title("salary")], dry_run=True
    )

    async def subject() -> dict[str, Any]:
        out = await source_set_rules.handle_knowledge_source_set_rules(body)
        return source_set_rules.set_rules_audit_subject(body, out.model_dump())

    got = asyncio.run(subject())
    assert (got["matches"] is None, got["documents"] is None) == (partial, partial)


@pytest.mark.parametrize("partial", [False, True])
def test_a_rule_change_holds_its_store_figures_back_in_a_labelled_org(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    _install(monkeypatch, partial=partial)
    held: list[bool] = []
    monkeypatch.setattr(request_work, "withhold_store_parts", lambda: held.append(True))
    _rules_world(w, hidden=False)
    rules.call(add=[rules._title("salary")], dry_run=True)
    assert held


# ---- what a partial reader's confirm answers, and what it reads ----


def _fresh(world: World) -> None:
    """A source with no controls row, change, check or candidate yet."""
    world.controls.clear()
    world.changes.clear()
    world.candidates.clear()
    world.statements.clear()
    world.store.clear()
    world.check_row = None
    world.live = None
    world.change_no = 0


def _raising(*_: Any, **__: Any) -> Any:
    raise AssertionError("a withheld dry run reads no document")


def test_a_partial_readers_retention_confirm_answers_the_same_in_both_worlds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm of a caller whose labels may hide a copy tells what its
    preview withheld: whether the change opened a pending one or applied at once, and the
    count and types of what it deletes."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _fresh(world)
        retention._transcripts(world, 2, *((45,) if hidden else ()))
        digest = _retention(retention_days=30, dry_run=True).would_delete.preview_sha256
        seen.append(
            _retention(
                retention_days=30, confirm=retention.NAME, preview_sha256=digest
            ).model_dump()
        )
    assert seen[0] == seen[1]
    change = seen[0]["pending_change"]
    assert change is not None and (change["documents"], change["by_type"]) == (None, None)
    assert seen[0]["retention_days"] == 0  # in force once the hour is over
    [row] = world.newest(world.changes, "change_id").values()
    assert row["documents"] == 1  # the change row keeps every copy it deletes


def test_a_pending_change_refuses_and_answers_a_partial_reader_without_its_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change another admin confirmed is named to a caller whose labels may
    hide a copy with the count of what it deletes: in the refusal of a new change, dry run
    or not, its message, or the answer of a save that changes nothing."""
    seen = []
    for hidden in (False, True):
        _fresh(world)
        _install(monkeypatch, partial=False)
        retention._transcripts(world, 40, *((45,) if hidden else ()))
        retention._confirmed(world)
        _install(monkeypatch, partial=True)
        got: list[Any] = [_retention(retention_days=0).model_dump()]
        for dry_run in (False, True):
            with pytest.raises(PreconditionFailedError) as e:
                _retention(retention_days=20, dry_run=dry_run)
            got.append(dict(e.value.extra))
        seen.append(got)
    assert seen[0] == seen[1]
    assert seen[0][0]["pending_change"]["documents"] is None
    refusal = seen[0][1]
    assert refusal["reason"] == "change_pending"
    assert refusal["pending_change"]["documents"] is None
    assert refusal["pending_change"]["by_type"] is None


@pytest.mark.parametrize("days", [0, 90])
def test_a_partial_readers_change_that_reaches_nothing_new_is_in_force_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    """Fails when turning retention off, or lengthening it, as a caller whose labels may
    hide a copy is previewed as a change that deletes and asks for the confirm: it reaches
    nothing the retention in force does not, which the values alone tell."""
    retention._transcripts(world, 2)
    assert _retention(retention_days=30).retention_days == 30
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 2, 45, 100)
    monkeypatch.setattr(retention.gov_store, "plan_items", _raising)
    assert _retention(retention_days=days, dry_run=True).would_delete is None
    out = _retention(retention_days=days)
    assert out.changed and out.retention_days == days and out.pending_change is None


def test_a_partial_readers_follow_the_store_preview_and_confirm_count_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when turning follow-the-store on as a caller whose labels may hide a copy
    answers the store check's counts, a preview that differs with a copy the check found
    gone at Zoom, or a confirm that applies at once where none was found."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _fresh(world)
        world.done_check(*(("zoom://rec/1",) if hidden else ()))
        dry = _retention(follow_store=True, dry_run=True)
        refused = _refusal(follow_store=True)
        digest = dry.would_delete.preview_sha256
        done = _retention(follow_store=True, confirm=retention.NAME, preview_sha256=digest)
        seen.append((dry.model_dump(), refused, done.model_dump()))
    assert seen[0] == seen[1]
    dry_out, refused, done_out = seen[0]
    for check_view in (dry_out["store_check"], dry_out["would_delete"]["store_check"]):
        assert (check_view["checked"], check_view["total"], check_view["missing_at_store"]) == (
            None,
            None,
            None,
        )
    assert dry_out["would_delete"]["counts_withheld"] is True
    assert refused["code"] == "CONFIRM_REQUIRED"
    assert done_out["pending_change"]["documents"] is None and not done_out["follow_store"]
    # The hash binds the check: one done since does not confirm with it.
    _fresh(world)
    world.done_check(check_id="sc_2")
    with pytest.raises(PreconditionFailedError) as e:
        _retention(follow_store=True, confirm=retention.NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"


def test_a_partial_reader_starts_a_store_check_without_its_counts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when starting a check as a caller whose labels may hide a copy answers how
    many transcripts Loom holds."""
    _install(monkeypatch, partial=True)
    world.documents = 1030
    out = _retention(start_store_check=True).store_check
    assert out.state == "running"
    assert (out.checked, out.total, out.missing_at_store) == (None, None, None)


def test_a_partial_readers_dry_runs_read_no_document_and_no_hold(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a withheld preview of a retention change or of follow-the-store reads
    the documents, the threads, the check's candidates, the decisions or the hold state it
    does not answer: an outage of the hold state refuses it, and a large source costs every
    read for no count."""
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 45)
    world.done_check("zoom://rec/0")
    world.held = None  # an unreadable hold state
    for target, name in [
        (retention.gov_store, "plan_items"),
        (retention.gov_store, "plan_threads"),
        (retention.decision_lineage, "removal_effects"),
        (retention.document_removals, "removals_where"),
    ]:
        monkeypatch.setattr(target, name, _raising)
    assert _retention(retention_days=30, dry_run=True).would_delete.counts_withheld
    assert _retention(follow_store=True, dry_run=True).would_delete.counts_withheld


def test_a_partial_readers_stale_confirm_under_the_lease_plans_nothing_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm of a caller whose labels may hide a copy, whose controls
    moved between its plan and the lease, plans every document again only to answer no
    count."""
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 45)
    digest = _retention(retention_days=30, dry_run=True).would_delete.preview_sha256
    real = source_controls.read_state
    reads = 0

    async def read_state(src: Any) -> Any:
        nonlocal reads
        reads += 1
        if reads == 2:  # the re-read under the lease sees another admin's save
            controls = replace(
                source_controls.defaults("recording", retention.SID), follow_store=True
            )
            world.controls.append(
                retention.store.controls_row(world.src, controls, "", actor="x", version=9)
            )
        return await real(src)

    monkeypatch.setattr(source_controls, "read_state", read_state)
    with pytest.raises(PreconditionFailedError) as e:
        _retention(retention_days=30, confirm=retention.NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_delete"]["counts_withheld"] is True
    assert world.statements.count("plan items") <= 1


def test_a_partial_readers_stale_follow_confirm_under_the_lease_plans_nothing_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the follow-the-store confirm of a caller whose labels may hide a copy,
    whose check moved between its plan and the lease, reads the new check's candidates
    only to answer no count."""
    _install(monkeypatch, partial=True)
    world.done_check("zoom://rec/1")
    digest = _retention(follow_store=True, dry_run=True).would_delete.preview_sha256
    real = retention.check_store.read_checks
    reads = 0

    async def read_checks(org: str, ns: str, names: Any) -> Any:
        nonlocal reads
        reads += 1
        if world.leased:  # the check under the lease is a new one
            world.done_check(check_id="sc_9")
        return await real(org, ns, names)

    monkeypatch.setattr(retention.check_store, "read_checks", read_checks)
    before = world.statements.count("removals where")
    with pytest.raises(PreconditionFailedError) as e:
        _retention(follow_store=True, confirm=retention.NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_delete"]["counts_withheld"] is True
    assert world.statements.count("removals where") - before <= 1


def _rules_fresh(w: GovWorld, *, hidden: bool) -> None:
    _rules_world(w, hidden=hidden)
    w.rules.clear()
    w.changes.clear()
    w.states.clear()
    w.sync.clear()
    w.candidates_of.clear()  # type: ignore[attr-defined]


def test_a_partial_readers_rule_confirm_answers_the_same_in_both_worlds(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm of a rule by a caller whose labels may hide a copy tells
    what its preview withheld: whether it opened a pending change, the change's count and
    types, and the rules' tallies."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _rules_fresh(w, hidden=hidden)
        rule = rules._title("hidden")
        digest = rules.call(add=[rule], dry_run=True).would_delete.preview_sha256
        seen.append(rules.call(add=[rule], confirm=rules.NAME, preview_sha256=digest).model_dump())
    assert seen[0] == seen[1]
    (change,) = seen[0]["pending_changes"]
    assert (change["documents"], change["by_type"]) == (None, None)
    (out,) = seen[0]["rules"]
    assert (out["removed"], out["excluded"], out["unchecked"]) == (None, None, None)
    assert out["pending_change"] == change["id"]


def test_a_partial_readers_rule_dry_run_answers_no_tally_and_scans_nothing(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule's dry run by a caller whose labels may hide a copy scans the
    stored items, counts decisions or reads the hold state it does not answer, or lists a
    stored rule's tallies of every item."""
    from server.knowledge.app import source_rules

    _install(monkeypatch, partial=True)
    _rules_fresh(w, hidden=True)
    src = w.sources[0]
    w.rule(src, "title_contains", {"text": "roadmap"})
    monkeypatch.setattr(source_rules, "stored_matches", _raising)
    monkeypatch.setattr(rules.decision_lineage, "removal_effects", _raising)
    monkeypatch.setattr(source_controls, "_held", _raising)
    out = rules.call(add=[rules._title("salary")], dry_run=True)
    assert out.would_delete.counts_withheld
    (stored,) = out.rules
    assert (stored.removed, stored.excluded, stored.unchecked) == (None, None, None)


def _new_rule_under_the_lease(w: GovWorld) -> Any:
    """A hook for the first read of the rules that makes the next one, the read under the
    lease, see a rule another admin wrote."""
    src = w.sources[0]

    def after_plan() -> None:
        w.before["read rules"] = lambda: w.rule(src, "title_contains", {"text": "roadmap"})

    return after_plan


def test_a_partial_readers_stale_rule_confirm_answers_the_same_in_both_worlds(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of a rule's confirm with a hash no live preview answers, or
    one whose rules moved under the lease, differs for a caller whose labels may hide a
    copy with that copy."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        _rules_fresh(w, hidden=hidden)
        rule = rules._title("salary")
        stale = _rule_refusal(add=[rule], confirm=rules.NAME, preview_sha256="0" * 64)
        digest = rules.call(add=[rule], dry_run=True).would_delete.preview_sha256
        w.before["read rules"] = _new_rule_under_the_lease(w)
        moved = _rule_refusal(add=[rule], confirm=rules.NAME, preview_sha256=digest)
        w.before.clear()
        seen.append((stale, moved))
    assert seen[0] == seen[1]
    for refusal in seen[0]:
        assert refusal["reason"] == "preview_stale"
        assert refusal["would_delete"]["counts_withheld"] is True


def test_a_rules_audit_row_records_no_count_a_withheld_answer_left_out(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the audit row of a rule change whose answer withheld its counts, and so
    counted nothing, records 0 for them."""
    _install(monkeypatch, partial=True, labelled=False)
    _rules_world(w, hidden=False)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=rules.NAME, add=[rules._title("salary")], dry_run=True
    )

    async def subject() -> dict[str, Any]:
        out = await source_set_rules.handle_knowledge_source_set_rules(body)
        return source_set_rules.set_rules_audit_subject(body, out.model_dump())

    got = asyncio.run(subject())
    assert (got["matches"], got["documents"]) == (None, None)


@pytest.mark.parametrize("copies", [False, True])
def test_a_partial_readers_removal_of_an_assigned_source_says_nothing_of_its_copies(
    registry: Any, monkeypatch: pytest.MonkeyPatch, copies: bool
) -> None:
    """Fails when removing a source assigned to a worker subject, as a caller whose labels
    may hide a copy, says whether it held a copy: the copies left, and the word for them."""
    from tests.unit import test_assigned_source as assigned

    _install(monkeypatch, partial=True)
    source_id = assigned._assign().source_id
    if copies:
        registry.put(source_id, "page-1", "page-2")
    out = assigned._remove()
    assert (out.documents_pending, out.documents_on_hold) == (None, None)
    assert (out.copies, out.documents_withheld) == ("retiring", True)


@pytest.mark.parametrize(
    ("before", "after", "may"),
    [
        ((30, "all"), (10, "all"), True),  # shorter
        ((0, "all"), (30, "all"), True),  # a retention where none was
        ((30, "discussions"), (30, "all"), True),  # over more item types
        ((30, "discussions"), (10, "all"), True),
        ((30, "all"), (90, "all"), False),  # longer
        ((30, "all"), (0, "all"), False),  # cleared
        ((0, "all"), (0, "all"), False),
        ((30, "all"), (30, "discussions"), False),  # over fewer item types
        ((30, "all"), (90, "discussions"), False),
        ((30, "all"), (30, "all"), False),
    ],
)
def test_whether_a_retention_change_may_delete_is_told_by_its_values(
    before: tuple[int, str], after: tuple[int, str], may: bool
) -> None:
    """Fails when a change that reaches a document the retention in force keeps reads as
    one that cannot delete, which a caller whose labels may hide a copy then applies at
    once with no confirm and no hour, or when one that reaches nothing new is gated."""
    from server.knowledge.domain.source_controls import Controls, may_delete

    def controls(days: int, scope: str) -> Controls:
        return Controls(source_id=retention.SID, retention_days=days, retention_scope=scope)

    assert may_delete(controls(*before), controls(*after), "gdrive") is may


def test_a_partial_readers_wider_retention_takes_its_confirm_and_its_hour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when retention over more item types at the same days, asked by a caller
    whose labels may hide a copy, is in force at once: it may delete documents the
    retention in force keeps."""
    world.src = replace(world.src, kind="gdrive")
    assert _retention(retention_days=30, retention_scope="discussions").retention_days == 30
    _install(monkeypatch, partial=True)
    would = _retention(retention_scope="all", dry_run=True).would_delete
    assert would is not None and would.counts_withheld
    with pytest.raises(ValidationError) as e:
        _retention(retention_scope="all")
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    out = _retention(
        retention_scope="all", confirm=retention.NAME, preview_sha256=would.preview_sha256
    )
    assert out.changed and out.pending_change is not None
    assert out.retention_scope == "discussions"  # in force once its hour is over


def test_a_partial_reader_is_refused_follow_the_store_without_the_checks_counts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal of follow-the-store for want of a finished check counts, to
    a caller whose labels may hide a copy, the transcripts a running check has asked
    about."""
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 45)
    _retention(start_store_check=True)
    refused = _refusal(follow_store=True)
    assert refused["reason"] == "store_check_required"
    shown = refused["store_check"]
    assert (shown["checked"], shown["total"], shown["missing_at_store"]) == (None, None, None)


def test_a_partial_readers_rule_confirm_with_a_wrong_name_or_hash_scans_nothing(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule's confirm by a caller whose labels may hide a copy scans the
    stored items before its name and hash are checked: the refusal would cost every read,
    and one could differ with what the scan found."""
    from server.knowledge.app import source_rules

    _install(monkeypatch, partial=True)
    _rules_fresh(w, hidden=True)
    monkeypatch.setattr(source_rules, "stored_matches", _raising)
    rule = rules._title("salary")
    assert _rule_refusal(add=[rule], confirm="another-name")["code"] == "CONFIRM_REQUIRED"
    stale = _rule_refusal(add=[rule], confirm=rules.NAME, preview_sha256="0" * 64)
    assert stale["reason"] == "preview_stale"


def test_a_partial_readers_rule_removal_answers_no_count_of_what_returns(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal preview of a rule, to a caller whose labels may hide a copy,
    counts what the rule kept out of the store's listing, or reads it: the gate keeps out
    an item Loom stores under a label too, so the count gives back the rule's withheld
    tally."""
    _install(monkeypatch, partial=True)
    monkeypatch.setattr(source_set_rules, "_returns_now", _raising)
    seen = []
    for hidden in (False, True):
        _rules_fresh(w, hidden=hidden)
        src = w.sources[0]
        rule_id = w.rule(src, "title_contains", {"text": "salary"})
        kept = {f"f{n}": "2026-12-01T00:00:00Z" for n in range(3 if hidden else 2)}
        w.sync[(retention.ORG, "legal", rules.NAME)] = {"kept_out": {rule_id: kept}}
        dry = rules.call(remove=[rule_id], dry_run=True)
        seen.append((dry.returns_now, dry.returns_now_exact))
    assert seen == [(None, True), (None, True)]
