"""Mining a conversation: the profile an item type is read under, the namespace's
categories in the prompt and the reply, and the people a decision is recorded with, each
only where a located quote states it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import BaseModel

from server.identity.app import decision_categories as categories_app
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.memory.app import decision_extract as de
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_categories import (
    DEFAULT_CATEGORIES,
    OTHER,
    categories_of,
    category_in,
    is_category,
)
from server.memory.domain.decision_people import People, PersonRef


@pytest.mark.parametrize(
    ("item_type", "profile"),
    [
        ("meeting_transcript", "discussion"),
        ("slack_thread", "discussion"),
        ("slack_channel_day", "discussion"),
        ("issue_thread", "discussion"),
        ("email_thread", "discussion"),
        # Only the pull request run builds a description's source.
        ("pr_description", "design_doc"),
        ("other_document", "design_doc"),
        ("a_kind_not_known", "design_doc"),
    ],
)
def test_the_profile_of_each_item_type(item_type: str, profile: str) -> None:
    assert dx.profile_for(item_type) == profile


@pytest.mark.parametrize(
    ("meta", "item_type"),
    [
        ({ITEM_TYPE_KEY: "issue_thread"}, "issue_thread"),
        ({ITEM_TYPE_KEY: "email_thread"}, "email_thread"),
        ({"ingested_format": "transcript"}, "meeting_transcript"),
        ({ITEM_TYPE_KEY: "not_a_discussion"}, "other_document"),
        ({}, "other_document"),
        # Free-form metadata: a list or a map is no item type.
        ({ITEM_TYPE_KEY: ["issue_thread"]}, "other_document"),
        ({ITEM_TYPE_KEY: {"type": "email_thread"}}, "other_document"),
    ],
)
def test_a_stated_discussion_item_type_is_read_as_stated(
    meta: dict[str, Any], item_type: str
) -> None:
    assert de._item_type(meta) == item_type


def test_the_prompt_lists_the_namespace_categories() -> None:
    listed = ("billing", "data platform", "hiring")
    prompt = dx.system_prompt(3, profile="discussion", categories=listed)
    assert json.dumps(list(listed)) in prompt
    assert "{categories}" not in prompt and "{max_per_section}" not in prompt
    assert dx.system_prompt(3, profile="design_doc", categories=listed) == dx.SYSTEM.replace(
        "{max_per_section}", "3"
    )


def _item(**over: Any) -> dict[str, Any]:
    item = {
        "category": "Billing",
        "scenario": "how refunds are approved",
        "outcome": "refunds over the limit need a second approver",
        "evidence": ["refunds over the limit need a second approver"],
        "reasons": [],
        "rejected": [],
        "is_constraint": True,
        "stage": "decided",
        "mentions": [],
        "decision_maker": {"name": "Dana", "evidence": "Dana decided on a second approver"},
        "owner": {"name": "Quinn", "evidence": "I will update the refund form"},
        "due": {"text": "by Friday", "evidence": "I will update the refund form by Friday"},
    }
    item.update(over)
    return item


def _reply(**over: Any) -> str:
    return json.dumps({"decisions": [_item(**over)]})


def test_a_listed_category_is_kept_and_an_unlisted_one_reads_other() -> None:
    (kept,) = dx.parse_candidates(_reply(), ("billing", "hiring")) or []
    assert kept.category == "billing"
    (unlisted,) = dx.parse_candidates(_reply(category="design:spilling"), ("billing",)) or []
    assert unlisted.category == OTHER


def test_only_a_restated_decision_keeps_its_recorded_category() -> None:
    """Fails when a new decision takes the category of one recorded earlier from the same
    conversation, or when one that restates it loses its key."""
    recorded = [("infra:caching", "how long cached pages live")]
    reply = json.dumps(
        {
            "decisions": [
                _item(category="Infra:Caching", scenario="How long cached pages live"),
                _item(category="infra:caching", scenario="who reviews refunds"),
            ]
        }
    )
    restated, new = dx.parse_candidates(reply, ("billing",), recorded) or []
    # As it was recorded, so the key is the recorded decision's.
    assert restated.category == "infra:caching"
    assert new.category == OTHER


def test_a_conversation_reply_carries_its_people_and_a_document_reply_none() -> None:
    (cand,) = dx.parse_candidates(_reply(), ("billing",)) or []
    assert (cand.decision_maker, cand.maker_evidence) == (
        "Dana",
        "Dana decided on a second approver",
    )
    assert (cand.owner, cand.due_text) == ("Quinn", "by Friday")
    (plain,) = dx.parse_candidates(_reply()) or []
    assert (plain.category, plain.decision_maker, plain.owner, plain.due_text) == (
        "Billing",
        "",
        "",
        "",
    )
    # A person with no quote is no person.
    (bare,) = dx.parse_candidates(_reply(owner={"name": "Quinn"}), ("billing",)) or []
    assert bare.owner == ""


def test_categories_default_and_match_letter_case_aside() -> None:
    assert categories_of(None) == categories_of([]) == DEFAULT_CATEGORIES
    assert categories_of(["billing", "billing", "Bad Case"]) == ("billing",)
    assert category_in("  Data   Platform ", ("data platform",)) == "data platform"
    assert category_in("data", ("data platform",)) == OTHER
    # A listed category is answered as it is listed.
    assert category_in("deploy", ("billing", "Deploy")) == "Deploy"
    assert is_category("data platform") and not is_category("x" * 41)
    assert not is_category(" ") and not is_category("Billing")


class _Sent(BaseModel):
    decision_categories: list[str] | None = None


def test_a_sent_list_is_stored_collapsed_each_once_and_null_keeps() -> None:
    sent = _Sent(decision_categories=["data  platform", "billing", "data platform"])
    assert categories_app.patch_of(sent) == {"decision_categories": ["data platform", "billing"]}
    assert categories_app.patch_of(_Sent(decision_categories=[])) == {"decision_categories": []}
    assert categories_app.patch_of(_Sent(decision_categories=None)) == {}
    assert categories_app.patch_of(_Sent()) == {}


@pytest.mark.asyncio
async def test_a_write_of_the_list_waits_for_the_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import machines

    asked: list[int] = []

    async def require_fleet(ch: Any, migration: int) -> None:
        asked.append(migration)

    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    await categories_app.admit({}, None)
    assert asked == []
    await categories_app.admit({"decision_categories": []}, None)
    assert asked == [categories_app.DECISION_CATEGORIES_MIGRATION]


@pytest.mark.asyncio
async def test_mining_reads_the_stored_list_else_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.store import namespaces as namespaces_repo

    read: list[tuple[str, ...]] = []

    async def lifecycle_rows(
        org: str, namespaces: list[str], *, also: tuple[str, ...] = ()
    ) -> dict[str, dict[str, Any]]:
        read.append(also)
        stored = {"plans": {"decision_categories": ["billing"]}}
        return {ns: stored[ns] for ns in namespaces if ns in stored}

    monkeypatch.setattr(namespaces_repo, "lifecycle_rows", lifecycle_rows)
    assert await categories_app.of("acme", "plans") == ("billing",)
    assert await categories_app.of("acme", "unregistered") == DEFAULT_CATEGORIES
    # The registry read names the list's column, not the whole row.
    assert read == [("decision_categories",)] * 2


# ------------------------------------------------------------------ people


@dataclass(frozen=True)
class _Line:
    speaker: str
    text: str
    said_at: datetime


_LINES = (
    _Line(
        "Ben Okafor",
        "Dana decided on a second approver for large refunds.",
        datetime(2026, 11, 4, 9, 0, tzinfo=UTC),
    ),
    _Line(
        "Quinn Ito",
        "I will update the refund form by Friday.",
        datetime(2026, 11, 4, 9, 1, tzinfo=UTC),
    ),
    _Line(
        "Dana Smith",
        "Dana announced the new limit at the all-hands.",
        datetime(2026, 11, 4, 9, 2, tzinfo=UTC),
    ),
    _Line(
        "Ben Okafor",
        "Maybe Priya will look at the old refunds.",
        datetime(2026, 11, 4, 9, 3, tzinfo=UTC),
    ),
)


def _located(head: str = "", lines: tuple[_Line, ...] = _LINES) -> de.Located:
    """A chat whose paragraphs are `lines`, each a turn of its speaker, after `head`."""
    text, turns = head, []
    for n, line in enumerate(lines, start=1):
        start = len(text)
        text += f"{line.speaker}: {line.text}\n\n"
        turns.append(
            Turn(
                turn_id=n,
                speaker=line.speaker,
                speaker_ref=-1,
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=line.said_at,
                char_start=start,
                char_end=len(text) - 2,
                permalink="",
                asr_confidence=None,
            )
        )
    item_time = lines[0].said_at
    tm = TurnMap(
        "chat", "slack_thread", item_time, "turn", None, "", "", (), tuple(turns), (), False
    )
    return de.Located(doc_text=text, turn_map=tm, origin="chat", item_time=item_time)


def _cand(**people: str) -> dx.Candidate:
    return dx.Candidate(
        category="billing",
        scenario="how refunds are approved",
        outcome="a second approver for large refunds",
        evidence=["a second approver for large refunds"],
        stage="decided",
        **people,
    )


def test_quoted_people_are_stated() -> None:
    cand = _cand(
        decision_maker="Dana",
        maker_evidence="Dana decided on a second approver",
        owner="Quinn Ito",
        owner_evidence="I will update the refund form by Friday",
        due_text="by Friday",
        due_evidence="I will update the refund form by Friday",
    )
    people = de._stated_people(cand, _located())
    assert people == People(
        decision_maker=PersonRef("Dana"),
        decision_maker_basis="stated",
        owner=PersonRef("Quinn Ito"),
        owner_basis="stated",
        # Said on a Wednesday: the Friday after it.
        due=date(2026, 11, 6),
        due_basis="stated",
        due_text="by Friday",
    )


@pytest.mark.parametrize(
    "people",
    [
        # A quote the text does not hold.
        {"decision_maker": "Dana", "maker_evidence": "Dana decided to drop refunds entirely"},
        # Announced is not decided.
        {"decision_maker": "Dana", "maker_evidence": "Dana announced the new limit"},
        # The quote names someone other than the proposed person.
        {"decision_maker": "Priya", "maker_evidence": "Dana decided on a second approver"},
        # A hedge is no commitment.
        {"owner": "Priya", "owner_evidence": "Maybe Priya will look at the old refunds"},
        # A due date in no located quote.
        {"due_text": "by Friday", "due_evidence": "we ship it by Friday"},
    ],
)
def test_an_unlocated_or_unstated_person_is_dropped(people: dict[str, str]) -> None:
    assert de._stated_people(_cand(**people), _located()) == People()


def test_a_capitalised_opener_is_no_part_of_the_name() -> None:
    """Fails when a capitalised word before the proposed name in the quote is stored with
    it or keeps the quote from matching a fuller proposal, or when the quote's fuller
    name, or the speaker's label, is cut to the proposal."""
    lines = (
        ("Ben Okafor", "Ultimately Dana decided on a second approver", "Dana", "Dana"),
        ("Ben Okafor", "Ultimately Dana decided on a second approver", "Dana Smith", "Dana"),
        ("Ben Okafor", "Dana Smith decided on a second approver", "Dana", "Dana Smith"),
        ("Quinn Ito", "I decided on a second approver", "Quinn", "Quinn Ito"),
    )
    for speaker, text, proposed, stored in lines:
        said = _Line(speaker, f"{text}.", _LINES[0].said_at)
        loc = _located(lines=(said,))
        cand = _cand(decision_maker=proposed, maker_evidence=text)
        assert de._stated_people(cand, loc).decision_maker == PersonRef(stored), text


def test_no_turn_map_states_no_one() -> None:
    cand = _cand(decision_maker="Dana", maker_evidence="Dana decided on a second approver")
    loc = _located()
    assert de._stated_people(cand, de.Located(loc.doc_text, None, "", None)) == People()


def _source(item_type: str, loc: de.Located) -> Any:
    return type("S", (), {"metadata": {ITEM_TYPE_KEY: item_type}, "located": loc})()


@pytest.mark.parametrize(
    ("item_type", "head", "owner"),
    [
        ("issue_thread", "Issue: Refunds\nAssignee: Priya Rao\n\n", PersonRef("Priya Rao")),
        ("issue_thread", "Issue: Refunds\nAssignee: Priya\nAssignee: Ben\n\n", None),
        ("issue_thread", "Issue: Refunds\n\n", None),
        ("slack_thread", "Issue: Refunds\nAssignee: Priya Rao\n\n", None),
    ],
)
def test_an_issue_assignee_is_an_owner_lead(
    item_type: str, head: str, owner: PersonRef | None
) -> None:
    state = de._Kept(max_per_section=3)
    people = de._people_of(_source(item_type, _located(head)), state, "k")
    assert people.owner == owner
    assert people.owner_basis == ("field" if owner else None)


def test_a_stated_owner_wins_over_the_assignee() -> None:
    state = de._Kept(max_per_section=3)
    state.people["k"] = People(owner=PersonRef("Quinn Ito"), owner_basis="stated")
    loc = _located("Issue: Refunds\nAssignee: Priya Rao\n\n")
    people = de._people_of(_source("issue_thread", loc), state, "k")
    assert (people.owner, people.owner_basis) == (PersonRef("Quinn Ito"), "stated")


def test_the_conversation_prompts_name_the_conversation() -> None:
    """Fails when the support check of a conversation with stored decisions still calls
    it a document anywhere."""
    prompt = dx.support_system(True, profile="discussion", deleted=True)
    assert prompt.startswith(dx.DISCUSSION_SUPPORT_SYSTEM)
    assert "the document" not in prompt.removesuffix(dx.DELETED_NOTE)
    assert "earlier reading of the conversation" in prompt


@pytest.mark.asyncio
async def test_the_fake_model_reads_a_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the fake model, which local runs and the integration tests mine with,
    answers a conversation's read or support prompt with no decision or verdict."""
    from server.llm import customer
    from server.llm.fake import FakeLLMClient

    async def named() -> None:
        return None

    monkeypatch.setattr(customer, "require", named)
    user = "[section: Refunds]\n\nBen: Refunds need a second approver.\nAna: Fraud doubled."
    read = await FakeLLMClient().complete(
        dx.system_prompt(3, profile="discussion", categories=("billing", "hiring")), user
    )
    (cand,) = dx.parse_candidates(read.text, ("billing", "hiring")) or []
    assert (cand.category, cand.scenario) == ("billing", "Refunds")
    claims = '[{"id": "1.o", "claim": "The conversation says: refunds need two approvers"}]'
    support = await FakeLLMClient().complete(dx.support_system(False, profile="discussion"), claims)
    assert json.loads(support.text)["claims"][0]["supported"] is True
