"""A source's contract view: what an admin and any other reader are shown of it, the
admin's stored choice in it, a card that could not be read failing closed, and
`knowledge.source.list`, `.inspect` and the catalogue card answering the same view."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.api.models_contract import DeclaredContract
from server.knowledge.app import conformance, contract_view
from server.knowledge.domain.contract_choice import UNREAD, CardContract, card_contract
from server.knowledge.domain.modes import Rung
from server.operations.base import Role
from tests.unit import test_catalog_cards as catalogue
from tests.unit import test_knowledge_sources as sources
from tests.unit.test_catalog_cards import world as world  # the fixture
from tests.unit.test_declared_contract import DECLARED, _detail
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_conformance import DIGEST, _assigned, _report, _stored


# Fails when a reader who is no admin is shown the qualification report or why a word is
# unproven, or an admin is not.
def test_only_an_admin_is_shown_the_report_and_the_reasons() -> None:
    report = _report(listing=("proven", ""), removal_evidence=("failed", "no_criterion"))
    declared = DeclaredContract.model_validate(DECLARED)
    detail = conformance.contract_recorded(
        _stored(report), declared, profile_digest=DIGEST, done=True
    )
    src = _assigned()
    admin = contract_view.view(src, detail, CardContract(), admin=True)
    reader = contract_view.view(src, detail, CardContract(), admin=False)
    assert admin.qualification is not None and admin.qualification.stage == "live"
    assert any(w.reason for w in admin.words.values())
    assert reader.qualification is None
    assert all(w.reason == "" for w in reader.words.values())
    assert (admin.engine, admin.spec_digest) == ("worker", DIGEST)
    assert [d.name for d in admin.data_sets] == ["pages", "files"]
    assert (admin.terms.storage, admin.terms.bounded_days) == ("bounded", 30)
    # Each part but those two is the same to both.
    shown = {"qualification", "words"}
    assert admin.model_dump(exclude=shown) == reader.model_dump(exclude=shown)


def test_the_admins_stored_choice_is_in_the_view() -> None:
    stored = CardContract(
        mode_choices={"pages": Rung("none")}, lag_bounds={"content": 120}, terms=None
    )
    view = contract_view.view(_assigned(), _detail(), stored, admin=True)
    pages = next(d for d in view.data_sets if d.name == "pages")
    assert pages.mode.admin_choice is not None and pages.mode.admin_choice.name == "none"
    assert pages.mode.computed.name == "none"
    assert view.lag_bounds.content_s == 120


# Fails when a card that could not be read lets a data set serve above `none`.
def test_an_unread_card_reads_every_data_set_at_none() -> None:
    view = contract_view.view(_assigned(), _detail(), UNREAD, admin=True)
    assert {d.mode.computed.name for d in view.data_sets} == {"none"}


def test_no_view_is_answered_when_the_cards_were_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        contract_view.degradations, "partial", lambda op, effect: noted.append((op, effect))
    )
    views = contract_view.views([_assigned()], {}, {}, admin=True, op="knowledge.source.list")
    assert views == {}
    assert noted == [("knowledge.source.list", "contract_unread")]


# Fails when list and inspect answer a source's contract otherwise than the one view.
def test_list_and_inspect_answer_the_one_view(
    fake: Any, governed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(sources.app.handle_knowledge_source_add(sources._add()))
    src = fake.rows[(sources.ORG, sources.NS, "design-decks")]
    listed, inspected = sources._listed_and_inspected()
    expected = contract_view.view(src, {}, CardContract(), admin=True)
    assert listed.contract == inspected.contract == expected

    async def no_admin(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return role != Role.ADMIN

    monkeypatch.setattr(sources.app.authz, "row_in_scope", no_admin)
    listed, inspected = sources._listed_and_inspected()
    assert listed.contract == inspected.contract
    assert listed.contract is not None
    assert all(w.reason == "" for w in listed.contract.words.values())


# Fails when the catalogue card's mode, words or data sets are not its contract's, or
# its contract leaves out the admin's stored choice.
def test_the_catalogue_card_is_read_from_the_same_view(world: Any) -> None:
    columns = {"mode_choices": '{"documents":{"days":null,"name":"none","ttl_s":null}}'}
    world.cards[("chat", catalogue.SHARED.source_id)] = columns
    card = catalogue._card(catalogue._ask(), "chat")
    assert card.contract is not None
    assert card.contract == contract_view.view(
        catalogue.SHARED, {}, card_contract(columns), admin=False
    )
    assert card.mode == card.contract.data_sets[0].mode
    assert card.mode.admin_choice is not None and card.mode.admin_choice.name == "none"
    assert card.capabilities == card.contract.words
    assert card.data_sets == card.contract.data_sets
