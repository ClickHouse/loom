"""A source removal's counts, and the previews of a retention change and of an exclusion
rule, against a document the caller is not served: a copy of the source stored in the
namespace with a removal entry the caller does not hold.

Each case runs the same request in two worlds that differ only by that copy. The removal
deletes every copy, and a retention change or a rule deletes every copy it reaches, so
what they count is the record of every copy, never of those the caller reads: a caller
whose labels hide no row of the namespace is answered the counts whole, any other caller
none of them, decided by its label state before anything is counted, and its answer is
the same in both worlds. The audit row and the administrators' email record the counts
only in an org that may hold no labelled row, where no reader is hidden a row. The
change row a removal for good writes keeps every copy it found: no op serves it.
"""

from __future__ import annotations

import asyncio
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
def test_a_removals_audit_row_records_counts_only_where_no_reader_is_hidden_a_row(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    """Fails when the audit row of a removal for good, which every reader of the
    namespace's audit lists, records its counts in an org that may hold a row some reader
    is not served, whoever the caller, or records none in an org that holds no such row."""
    _install(monkeypatch, partial=partial, labelled=labelled)
    audit = _removed(fake, monkeypatch, hidden=False)["audit"]
    if labelled:
        assert _removed(fake, monkeypatch, hidden=True)["audit"] == audit
        assert (audit["documents_pending"], audit["documents_on_hold"]) == (None, None)
    else:
        assert (audit["documents_pending"], audit["documents_on_hold"]) == (2, 1)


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


def test_a_partial_readers_retention_change_always_takes_its_confirm(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when whether a retention change of a caller whose labels may hide a copy
    takes a confirm depends on the copies: one that deletes nothing that caller reads
    would go through at once, and so tell that a hidden copy is past the cut-off where it
    is refused."""
    _install(monkeypatch, partial=True)
    retention._transcripts(world, 2)  # nothing past the cut-off
    with pytest.raises(ValidationError) as e:
        _retention(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert world.writes() == 0
    digest = _retention(retention_days=30, dry_run=True).would_delete.preview_sha256
    out = _retention(retention_days=30, confirm=retention.NAME, preview_sha256=digest)
    assert out.changed and out.retention_days == 30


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
def test_a_retention_audit_row_records_counts_only_where_no_reader_is_hidden_a_row(
    world: World, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    """Fails when a retention change's audit row records what it deletes in an org that
    may hold a row some reader is not served, or none in an org that holds no such row."""
    _install(monkeypatch, partial=partial, labelled=labelled)
    _retention_world(world, hidden=False)
    body = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=retention.NS, name=retention.NAME, retention_days=30, dry_run=True
    )

    async def subject() -> dict[str, Any]:
        out = await source_controls.handle_knowledge_source_set_retention(body)
        return source_controls.set_retention_audit_subject(body, out.model_dump())

    got = asyncio.run(subject())
    assert (got["documents"] is None, got["by_type"] is None) == (labelled, labelled)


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
    assert out.changed


@pytest.mark.parametrize(("partial", "labelled"), [(False, False), (False, True), (True, True)])
def test_a_rules_audit_row_records_counts_only_where_no_reader_is_hidden_a_row(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch, partial: bool, labelled: bool
) -> None:
    _install(monkeypatch, partial=partial, labelled=labelled)
    _rules_world(w, hidden=False)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=rules.NAME, add=[rules._title("salary")], dry_run=True
    )

    async def subject() -> dict[str, Any]:
        out = await source_set_rules.handle_knowledge_source_set_rules(body)
        return source_set_rules.set_rules_audit_subject(body, out.model_dump())

    got = asyncio.run(subject())
    assert (got["matches"] is None, got["documents"] is None) == (labelled, labelled)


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
