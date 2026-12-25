"""Each conversation, profile and tracker hit of a `search.query` answer names its audience
label from one lookup, on a page served from parked refs too; a hit that already carries
one, a failed section and every other field are left as they are, and a tracker issue is
labelled by the namespace that holds it in the org that read it, never by the namespace
the search was addressed to or a same-named one of the search's org, and one all of that
org's members read reads `members`."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Collection, Iterable, Mapping
from typing import Any

import pytest

from server.auth import audience_label, reach
from server.memory.app.loom_search import tracker_leg
from server.memory.app.loom_search.section_audience import label_sections
from server.tracker.api.models import TrackerDuplicateCheckOutput

# The search's org, and another whose trackers a code scope's duplicate check reads.
ORG, QA = "acme", "acme-qa"
LABELS = {
    ORG: {
        "team": "internal",
        "notes": "group:eng",
        "issues": "public",
        "bugs": "members",
        "vault": "public",
    },
    QA: {"vault": "restricted:vault", "issues": "members"},
}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, set[str]]]:
    asked: list[tuple[str, set[str]]] = []

    async def labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
        asked.append((org, set(namespaces)))
        return {ns: LABELS[org][ns] for ns in asked[-1][1]}

    monkeypatch.setattr(audience_label, "audience_labels", labels)
    return asked


def _payload() -> dict[str, Any]:
    return {
        "memory": {"results": [{"memory_key": "k", "audience_label": "personal"}]},
        "knowledge": {"results": [{"ref": "doc:1", "audience_label": "item_access"}]},
        "conversations": {
            "results": [
                {"ref": "session:a#1", "namespace": ""},
                {"ref": "session:b#2", "namespace": "notes"},
                {"ref": "session:c#3", "namespace": "notes", "audience_label": "personal"},
            ]
        },
        "profile": {
            "results": [
                {"label": "role", "value": "lead", "namespace": "notes"},
                {"label": "diet", "namespace": "team", "audience_label": "personal"},
            ]
        },
        "tracker": {
            "verdict": "likely_duplicate",
            "results": [{"number": 4, "namespace": "issues", "audience_label": "members"}],
        },
        "live": {"live": True, "results": [{"id": "x", "audience_label": "personal"}]},
    }


async def test_each_unlabelled_hit_is_labelled_from_one_lookup(
    calls: list[tuple[str, set[str]]],
) -> None:
    payload = _payload()
    await label_sections(ORG, payload, namespace="team")
    assert calls == [(ORG, {"team", "notes"})]
    labels = {
        name: [
            h["audience_label"] for key in ("results", "closest", "nearest") for h in s.get(key, [])
        ]
        for name, s in payload.items()
    }
    assert labels == {
        "memory": ["personal"],
        "knowledge": ["item_access"],
        # a turn only its writers may read comes labelled from its leg
        "conversations": ["internal", "group:eng", "personal"],
        "profile": ["group:eng", "personal"],
        # an issue comes labelled from its leg, in the org that read it
        "tracker": ["members"],
        "live": ["personal"],
    }


def _checked_in_qa(monkeypatch: pytest.MonkeyPatch, tracker: str) -> tracker_leg.TrackerSearchPlan:
    """A code scope's duplicate check of `acme-qa`'s one tracker `tracker`, inside a search
    of `acme`, which finds three issues and names no namespace on them."""
    from server.tracker.api.models import TrackerDuplicateCheckInput
    from server.tracker.app.dupcheck import DuplicateCheckPlan

    async def check(plan: DuplicateCheckPlan) -> TrackerDuplicateCheckOutput:
        return TrackerDuplicateCheckOutput(
            verdict="duplicate_of",
            items=[{"number": 4, "title": "Disk fills", "url": "https://x/4"}],
            closest=[{"number": 9, "title": "Disk fills up"}],
            nearest=[{"number": 12, "title": "Disk full"}],
        )

    monkeypatch.setattr("server.tracker.app.dupcheck.execute_duplicate_check", check)
    duplicate = DuplicateCheckPlan(
        input=TrackerDuplicateCheckInput(org=QA, namespace="team", title="disk fills"),
        targets=(tracker,),
        code_namespace="team",
        explicit=False,
        cache=False,
    )
    return tracker_leg.TrackerSearchPlan(
        org=QA,
        namespaces=(tracker,),
        deadline=asyncio.get_running_loop().time() + 5,
        namespace_limit=8,
        duplicate=duplicate,
    )


def _issues(section: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [h for key in ("results", "closest", "nearest") for h in section[key]]


async def test_the_tracker_leg_labels_each_issue_in_the_org_its_plan_read(
    calls: list[tuple[str, set[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acme-qa`'s `vault` is restricted and `acme`'s public. Fails when an issue of a
    check of one tracker, which names none, takes the label of the namespace the search
    was addressed to, or of the same-named namespace of the search's org: either can be
    wider than the issue's own."""
    section = await tracker_leg.tracker_leg("disk fills", plan=_checked_in_qa(monkeypatch, "vault"))
    assert section is not None and section["namespaces"] == []
    payload: dict[str, Any] = {"tracker": section}
    await label_sections(ORG, payload, namespace="team")
    assert calls == [(QA, {"vault"})]
    assert [(h["namespace"], h["audience_label"]) for h in _issues(section)] == [
        ("vault", "restricted:vault")
    ] * 3


@pytest.mark.parametrize("audience", ["", "everyone", "group:eng"])
async def test_an_issue_of_a_tracker_all_of_another_orgs_members_read_reads_members(
    monkeypatch: pytest.MonkeyPatch, audience: str
) -> None:
    """Fails when an issue of a tracker every member of `acme-qa` reads takes `internal`,
    which a client posts to any audience of `acme`, whose members need not be
    `acme-qa`'s; with an audience or without one."""

    async def looked_up(org: str, namespaces: Collection[str]) -> Any:
        return audience_label._Lookup(dict.fromkeys(namespaces, "internal"))

    monkeypatch.setattr(audience_label, "_labels", looked_up)
    plan = _checked_in_qa(monkeypatch, "all-hands")
    with reach.bound(reach.Reach(org=ORG, audience=reach.parse_audience(audience))):
        section = await tracker_leg.tracker_leg("disk fills", plan=plan)
    assert section is not None
    assert [h["audience_label"] for h in _issues(section)] == ["members"] * 3


async def test_a_failed_section_and_a_labelled_hit_are_left_alone(
    calls: list[tuple[str, set[str]]],
) -> None:
    payload = {
        "conversations": {"error": "timeout", "results": []},
        "profile": {"results": [{"label": "role", "namespace": "notes", "audience_label": "x"}]},
        "tracker": None,
    }
    before = copy.deepcopy(payload)
    await label_sections(ORG, payload, namespace="team")
    assert payload == before
    assert calls == []


async def test_a_turn_of_a_namespace_that_records_no_conversations_reads_personal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn of a namespace with recording off, which only its session's
    writers may read, is left for its namespace's label: every reader of the namespace
    would read as its audience."""
    from datetime import datetime

    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app import conversations, session_search
    from server.knowledge.domain.session_refs import SessionHit
    from server.memory.app.loom_search.fanout import _conversations_section

    async def namespaces(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return ["team", "notes"], []

    async def search(q: Any) -> session_search.SessionPage:
        hits = [
            SessionHit(
                namespace=ns,
                session_id="t",
                msg_id=ns,
                content_hash=1,
                said="user",
                ts=datetime(2026, 1, 2),
                writer="w",
                source="conversation",
                match="lexical",
                turn=1,
            )
            for ns in q.namespaces
        ]
        return session_search.SessionPage(hits=hits, recording=frozenset({"notes"}))

    monkeypatch.setattr(conversations, "namespaces_to_search", namespaces)
    monkeypatch.setattr(session_search, "search", search)
    asked = ConversationSearchInput(org=ORG, namespace="team", agent="a", query="disk")
    found = await conversations.handle_conversation_search(asked, deletable=False)
    section = _conversations_section(found)
    labels = [(h["namespace"], h.get("audience_label")) for h in section["results"]]
    assert labels == [("", "personal"), ("notes", None)]
    assert "audience_label" not in found.model_dump()["hits"][0], "never on the op's wire"


async def test_a_profile_section_kept_for_one_user_reads_personal(
    calls: list[tuple[str, set[str]]],
) -> None:
    """Fails when a user's profile section is labelled by its namespace, as a shared one:
    a row kept for one person reads `personal` whatever its namespace declares."""
    from server.memory.app.profile_search import rank_profile_hits

    def row(key: str, user_id: str) -> dict[str, Any]:
        ident = {"namespace": "team", "agent": "a", "user_id": user_id, "session_id": "-"}
        return {**ident, "memory_key": key, "value": '"tea"'}

    hits = rank_profile_hits(
        "what do I drink",
        [row("drink", "alice"), row("office drink", "-")],
        {},
        hard=0.4,
        soft=0.3,
        margin=0.1,
        top_k=5,
        lexical=lambda *_: True,
    )
    payload = {"profile": {"results": hits}}
    await label_sections(ORG, payload, namespace="notes")
    assert calls == [(ORG, {"team"})]
    assert [(h["label"], h["audience_label"]) for h in hits] == [
        ("drink", "personal"),
        ("office drink", "internal"),
    ]


async def test_a_page_served_from_parked_refs_labels_every_hit(
    calls: list[tuple[str, set[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `search.query` page served from the refs a reply budget cut parked
    serves a memory or conversation hit without its label: a client could post none of
    them past the first page. A document, a catalogue card and a tracker record are
    labelled by their reads."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.loom_search import parked

    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets or ())), shadows={})

    monkeypatch.setattr(label_scope, "scope", scope)
    memory = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="rotate the logs",
        distance=0.1,
        similarity=0.9,
    )
    memory._row_identity = ("writer", "-", "-")
    answer = parked.PageAnswer(
        blob_key="page/k",
        served={
            "memory": [(0, memory)],
            "conversations": [
                (1, {"ref": "session:a#1", "namespace": "notes"}),
                # a turn only its writers may read comes labelled from its read
                (2, {"ref": "session:b#2", "namespace": "", "audience_label": "personal"}),
            ],
            "tracker": [
                (3, {"number": 4, "kind": "issue", "namespace": "issues", "audience_label": "x"})
            ],
        },
        failed=0,
    )
    asked = SearchInput(org=ORG, namespace="team", query="rotate logs")
    sections = await parked._page_sections(asked, answer)
    assert calls == [(ORG, {"team"}), (ORG, {"notes"})]
    labels = {
        name: [h["audience_label"] for h in sections[name]["results"]]
        for name in ("memory", "conversations", "tracker")
    }
    assert labels == {
        "memory": ["internal"],
        "conversations": ["group:eng", "personal"],
        "tracker": ["x"],
    }


async def test_a_page_labels_each_tracker_record_in_the_org_it_was_read_in(
    calls: list[tuple[str, set[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page labels a parked tracker record in the search's org rather than
    the org its ref was read in, whose same-named namespace can be wider."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.tracker.app import parked_reads

    async def serve(refs: Any) -> tuple[list[tuple[int, Any]], int]:
        return [(i, {"number": int(ref["item"]), "namespace": ref["ns"]}) for i, ref in refs], 0

    monkeypatch.setattr(parked_reads, "serve_parked_records", serve)
    record = {"section": "tracker", "kind": "issue", "ns": "issues"}
    refs: list[Any] = [
        (0, {**record, "org": ORG, "item": "4"}),
        (1, {**record, "org": QA, "item": "9"}),
    ]
    asked = SearchInput(org=ORG, namespace="team", query="disk fills")
    hits, missed, _ = await parked._serve_section("tracker", asked, {}, refs)
    assert calls == [(ORG, {"issues"}), (QA, {"issues"})]
    assert [(i, h["number"], h["audience_label"]) for i, h in hits] == [
        (0, 4, "public"),
        (1, 9, "members"),
    ]
    assert missed == 0
