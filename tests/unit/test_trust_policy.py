"""A source's trust policy: the first entry that matches a link's origin makes it strong
and names itself; no match leaves a lead. A defect these fail on: a later entry that
wins over an earlier one, a container matched other than as a prefix of the owning
item's address, an author compared without case-folding, and a policy that turns a
relation of class `lead` strong."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.app import item_links_write
from server.knowledge.app.item_links_write import Entry
from server.knowledge.domain import source_fields
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    DeriveInput,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile, TrustEntry
from server.knowledge.domain.trust_policy import Origin, decide, origin_of

OWNER = "https://tracker.example.com/acme/41"


def _item(metadata: dict[str, Any] | None = None) -> DeriveInput:
    return DeriveInput(
        item=ItemRef("acme", "eng", OWNER, 1, "tickets"),
        owner_address=OWNER,
        title="",
        text="",
        tags=(),
        metadata=metadata or {},
        profile=StoredProfile(SourceProfile()),
        writer_is_sync=True,
    )


def _entry(i: str, **fields: str) -> TrustEntry:
    return TrustEntry.model_validate({"id": i, **fields})


def test_the_first_match_wins_and_names_itself() -> None:
    policy = [_entry("by_field", field="fixed_by"), _entry("by_rule", rule="fixed_by")]
    origin = origin_of(_item(), rule="fixed_by", field="fixed_by")
    assert decide(policy, origin) == (Authority.STRONG, "by_field")
    assert decide(policy[::-1], origin) == (Authority.STRONG, "by_rule")


def test_no_match_is_a_lead() -> None:
    policy = [_entry("text_only", rule="text")]
    assert decide(policy, origin_of(_item(), rule="fixed_by", field="fixed_by")) == (
        Authority.LEAD,
        "",
    )
    assert decide([], origin_of(_item(), rule="text", field="")) == (Authority.LEAD, "")


def test_every_field_an_entry_sets_must_match() -> None:
    policy = [_entry("both", rule="fixed_by", field="other")]
    assert decide(policy, origin_of(_item(), rule="fixed_by", field="fixed_by"))[0] == (
        Authority.LEAD
    )


@pytest.mark.parametrize(
    ("container", "strong"),
    [
        ("https://tracker.example.com/acme/", True),
        (OWNER, True),
        ("https://tracker.example.com/other/", False),
        ("tracker.example.com/acme", False),
        ("https://Tracker.Example.com/acme/", True),
        (" HTTPS://TRACKER.EXAMPLE.COM/acme/#top", True),
        ("https://tracker.example.com/ACME/", False),
    ],
)
def test_a_container_is_a_prefix_of_the_owning_items_address(container: str, strong: bool) -> None:
    origin = origin_of(_item(), rule="text", field="")
    assert origin.container == OWNER
    assert (decide([_entry("home", container=container)], origin)[0] == Authority.STRONG) is strong


def test_the_author_is_case_folded_from_the_item_or_given() -> None:
    stored = _item({source_fields.AUTHOR_KEY: "Ada.Lovelace"})
    assert origin_of(stored, rule="text", field="").author == "ada.lovelace"
    assert origin_of(stored, rule="text", field="", author="BO").author == "bo"
    assert origin_of(_item(), rule="text", field="").author == ""
    policy = [_entry("ada", author="ADA.LOVELACE")]
    assert decide(policy, origin_of(stored, rule="text", field="")) == (Authority.STRONG, "ada")
    assert decide(policy, Origin("text", "", OWNER, "bo"))[0] == Authority.LEAD


def test_a_trust_entry_sets_one_field_at_least() -> None:
    with pytest.raises(ValueError, match="at least one"):
        TrustEntry.model_validate({"id": "none"})


def test_a_container_is_kept_in_canonical_form() -> None:
    entry = _entry("home", container="HTTPS://Tracker.Example.com/acme/")
    assert entry.container == "https://tracker.example.com/acme/"
    assert TrustEntry.model_validate(entry.model_dump()) == entry
    with pytest.raises(PydanticValidationError) as e:
        _entry("home", container="entity:person/")
    # The field is the error's location: the text does not name it again.
    (error,) = e.value.errors()
    assert error["loc"] == ("container",)
    assert error["msg"] == "Value error, an address prefix of an item"


def test_a_lead_relation_stays_a_lead_whatever_the_policy_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The contributor says strong; the plan settles it against the relation's class."""
    index = relations.index(
        [RelationDef("mentions", inverse="mentioned_by", authority_class="lead")]
    )

    async def registry(org: str, namespace: str) -> Any:
        return index

    async def nothing(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(item_links_write, "load_relations", registry)
    monkeypatch.setattr(item_links_write.store, "live_owned", nothing)
    item = ItemRef("acme", "eng", OWNER, 1, "tickets")
    said = LinkAssertion(
        relation="mentions",
        from_address=OWNER,
        to_address="https://tracker.example.com/acme/42",
        basis=Basis.DECLARED,
        authority=Authority.STRONG,
        asserter="field:see_also",
        authority_rule="trusted",
    )
    p = asyncio.run(
        item_links_write.plan(
            "acme",
            "eng",
            [Entry(item, Writer(actor="worker", source_class="imported"), links=(said,))],
            asserters=("field:",),
            aliases=frozenset(),
            records=False,
        )
    )
    (written,) = p.owners[0].links.inserts
    assert written.assertion.authority == Authority.LEAD
    assert written.assertion.authority_rule == ""
