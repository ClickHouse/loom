"""The ids a person preview answers in clear and nowhere else: each matched chat member id
with its display names and current name, the search forms, the upstream ids the request
may give, the person keys of the records those ids name, which the record keeps for the
confirmation, and that no stored record of the preview, nor its audit row, holds an id in
clear. CH-free."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.keyed_hash import EntityKeyUnavailable
from server.erasure.app import speaker_preview as sp
from server.erasure.domain.person_hash import label_hashes, person_hash
from server.erasure.domain.scopes import MAX_IDENTIFIERS
from server.erasure.store import speaker_items
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.person_directory import Account, Directory, MemberNames
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.domain.person_identity import email_keys
from tests.unit.test_speaker_preview import (
    ORG,
    ORG_ADMIN,
    Doc,
    World,
    _ids,
    _input,
    _preview,
    built_uid_hashes,
    install_world,
)

CHAT = KnowledgeSource(
    org=ORG,
    namespace="eng",
    name="general",
    kind="slack",
    source_id="11111111-2222-4333-8444-000000000002",
)
ANA_UID = "a0000001-aaaa-4aaa-8aaa-000000000001"  # a tracker or wiki user id
BEN_UID = "b0000002-bbbb-4bbb-8bbb-000000000002"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = install_world(monkeypatch)
    w.sources = docs.SpeakerSources(
        ORG, (CHAT,), {("eng", "general"): "slack"}, frozenset(), served=(CHAT,)
    )
    w.spaces = [docs.SlackSpace("xoxb-1", CHAT, (("eng", "general"),))]
    return w


def _thread(member: str = "U07", label: str = "Ana Ruiz") -> Doc:
    """A chat thread where member `member` speaks under `label`, with no email stored."""
    return Doc(
        ns="eng",
        uri="slack://C1/1",
        title="#general",
        participants=[(label, "", member), ("Ben", "", "U99")],
        turns=[(label, 0, "the export is ready for review"), ("Ben", 1, "thanks")],
        kind="chat",
        sources=("general",),
    )


def _chat_ids(out: Any) -> list[dict[str, Any]]:
    [block] = out.namespaces
    return [
        {k: v for k, v in m.model_dump().items() if k != "id_sha256"}
        for m in block.matched_ids
        if m.kind == "slack"
    ]


async def test_a_member_id_found_by_email_carries_its_labels_and_current_name(
    world: World,
) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.directory = {"general": MemberNames(names={"U07": "ana.r"})}
    world.docs = [_thread()]
    out = await _preview(world)
    assert _chat_ids(out) == [
        {
            "kind": "slack",
            "id": "U07",
            "step": "slack_id",
            "display_names": ["Ana Ruiz"],
            "current_name": "ana.r",
            "no_display_name": False,
        }
    ]
    # The shipped resolution line is answered as before.
    [resolved] = out.namespaces[0].resolved
    assert (resolved.email, resolved.member_ids) == ("ana@acme.com", ["U07"])


async def test_a_member_id_stored_beside_the_email_finds_the_threads_that_store_none(
    world: World,
) -> None:
    # S8 reads the map that stores U07 beside the email; the thread stores no email.
    world.stored = [docs.StoredId("eng", "U07", "ana@acme.com")]
    stored_beside = Doc(
        ns="eng",
        uri="slack://C1/0",
        title="#general",
        participants=[("Ana Ruiz", "ana@acme.com", "U07")],
        turns=[("Ana Ruiz", 0, "hello all")],
        kind="chat",
        sources=("general",),
    )
    world.docs = [stored_beside, _thread()]
    out = await _preview(world)
    bases = {d.source_uri: (d.match_basis, d.role) for d in out.namespaces[0].documents}
    assert bases == {"slack://C1/0": ("email", "spoke"), "slack://C1/1": ("slack_id", "spoke")}
    [m] = _chat_ids(out)
    assert (m["id"], m["step"], m["display_names"]) == ("U07", "email", ["Ana Ruiz"])


async def test_a_member_id_with_no_name_anywhere_says_so(world: World) -> None:
    out = await _preview(world, identifiers=_ids(slack_user_ids=["U42"]))
    [m] = _chat_ids(out)
    assert (m["step"], m["display_names"], m["current_name"]) == ("supplied", [], "")
    assert m["no_display_name"] is True
    assert out.search_forms == ["@U42", "<@U42>"]


async def test_every_member_id_the_workspaces_found_is_matched_and_keys_its_threads(
    world: World,
) -> None:
    """Fails when one workspace's lookup hides another's member id for the same email, or a
    member id stored beside the email hides the one the lookup found (an account made
    again): the thread naming the person by the hidden id alone would not be listed, and
    `matched_ids` would disagree with `resolved`."""
    world.slack = docs.SlackResolution(
        {
            "eng": (
                (
                    docs.SlackFound("ana@acme.com", "acme", ("U07",)),
                    docs.SlackFound("ana@acme.com", "acme-eu", ("W09",)),
                ),
                (),
            )
        }
    )
    world.stored = [docs.StoredId("eng", "U01", "ana@acme.com")]
    world.docs = [
        _thread("W09"),
        Doc(
            ns="eng",
            uri="slack://C1/2",
            title="#general",
            participants=[("Ana R.", "", "U07"), ("Ben", "", "U99")],
            turns=[("Ana R.", 0, "shipping today"), ("Ben", 1, "ok")],
            kind="chat",
            sources=("general",),
        ),
    ]
    out = await _preview(world)
    assert [(m["id"], m["step"]) for m in _chat_ids(out)] == [
        ("U01", "email"),
        ("U07", "slack_id"),
        ("W09", "slack_id"),
    ]
    [block] = out.namespaces
    assert sorted(d.source_uri for d in block.documents) == ["slack://C1/1", "slack://C1/2"]
    resolved = {i for r in block.resolved for i in r.member_ids}
    assert resolved <= {m.id for m in block.matched_ids}


def _two_workspaces(world: World) -> None:
    """`eng` reads one workspace (`general`) and `ops` another (`random`)."""
    ops = KnowledgeSource(**{**CHAT.__dict__, "namespace": "ops", "name": "random"})
    world.sources = docs.SpeakerSources(
        ORG,
        (CHAT, ops),
        {("eng", "general"): "slack", ("ops", "random"): "slack"},
        frozenset(),
        served=(CHAT, ops),
    )
    world.spaces = [
        docs.SlackSpace("xoxb-1", CHAT, (("eng", "general"),)),
        docs.SlackSpace("xoxb-2", ops, (("ops", "random"),)),
    ]
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}


async def test_every_workspace_is_asked_every_member_id_once_by_the_lookups_deadline(
    world: World,
) -> None:
    """Fails when a workspace is not asked an id every block answers, so a namespace
    would say its chat source has no name for an id it never asked; or when the names pass
    may run past the share of the preview's deadline the lookups take."""
    _two_workspaces(world)
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.stored = [docs.StoredId("ops", "W09", "ana@acme.com")]
    started = time.monotonic()
    await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(emails=["ana@acme.com"], slack_user_ids=["U42"]),
    )
    ids = ["U07", "U42", "W09"]
    assert sorted(world.names_asked) == [("general", ids), ("random", ids)]
    assert all(by <= started + sp.LOOKUP_S + 1 for by in world.names_by)


async def test_a_workspace_read_only_by_unsearched_namespaces_is_asked_no_names(
    world: World,
) -> None:
    """Fails when the names pass asks a workspace read only by a namespace left unsearched
    (its ids would pass what an erasure request takes): the pass would spend that
    workspace's budget, and an id would carry the name it shows there."""
    _two_workspaces(world)
    world.stored = [
        *(docs.StoredId("eng", f"U{i:03d}", "ana@acme.com") for i in range(MAX_IDENTIFIERS + 1)),
        docs.StoredId("ops", "W09", "ana@acme.com"),
    ]
    world.directory = {
        "general": MemberNames(names={"W09": "Ana in eng"}),
        "random": MemberNames(names={"W09": "Ana Ruiz"}),
    }
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"])
    assert out.unchecked_namespaces == ["eng"]
    assert world.names_asked == [("random", ["W09"])]
    [block] = out.namespaces
    assert [(m.id, m.current_name) for m in block.matched_ids] == [("W09", "Ana Ruiz")]


async def test_a_names_pass_that_failed_reads_as_unknown_only_where_its_sources_are(
    world: World,
) -> None:
    """Fails when one workspace's failed pass leaves a member id nameless in a namespace
    whose own chat source answered: it would show no name, no `no_display_name` and no
    line saying why."""
    _two_workspaces(world)
    world.directory = {"random": MemberNames(readable=False)}
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(slack_user_ids=["U42"]),
    )
    by_ns = {b.namespace: b for b in out.namespaces}
    assert [m.no_display_name for m in by_ns["eng"].matched_ids] == [True]
    assert [m.no_display_name for m in by_ns["ops"].matched_ids] == [False]
    assert [u.reason for u in by_ns["eng"].unchecked] == []
    assert [(u.reason, u.source_name) for u in by_ns["ops"].unchecked] == [
        ("directory_unreadable", "random")
    ]


async def test_a_names_pass_that_failed_never_reads_as_no_name(world: World) -> None:
    """Fails when a rate-limited or timed-out names pass answers `no_display_name`: the
    tab and the CLI would say the chat source has no name for an id it never answered."""
    world.directory = {"general": MemberNames(readable=False)}
    out = await _preview(world, identifiers=_ids(slack_user_ids=["U42"]))
    [m] = _chat_ids(out)
    assert (m["current_name"], m["no_display_name"]) == ("", False)
    [line] = [u for u in out.namespaces[0].unchecked if u.reason == "directory_unreadable"]
    assert (line.source_name, line.documents) == ("general", None)
    assert "couldn't read the workspace's member names" in line.hint


async def test_a_workspace_that_never_answered_never_reads_as_no_name(world: World) -> None:
    """Fails when a chat source whose token opened no workspace (auth.test failed, its
    budget refused the call, its credential no longer opens) gets no names pass and its
    member ids answer `no_display_name`, as though the source had answered."""
    world.spaces = []
    world.slack = docs.SlackResolution({}, unanswered=(("eng", "general"),))
    world.stored = [docs.StoredId("eng", "U07", "ana@acme.com")]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], slack_user_ids=["U42"]))
    assert world.names_asked == []
    assert [(m["id"], m["no_display_name"]) for m in _chat_ids(out)] == [
        ("U07", False),
        ("U42", False),
    ]
    [line] = [u for u in out.namespaces[0].unchecked if u.reason == "directory_unreadable"]
    assert (line.source_name, line.documents) == ("general", None)


async def test_the_search_forms_hold_each_form_once_emails_then_ids_then_names(
    world: World,
) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.directory = {"general": MemberNames(names={"U07": "Ana Ruiz"})}
    world.docs = [_thread()]
    # A user id keys items alone: no text names the person by it.
    upstream = ["github:octo-ana", "github:id:4242", f"linear:{ANA_UID}"]
    ids = _ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"], upstream_ids=upstream)
    out = await _preview(world, identifiers=ids)
    assert out.search_forms == [
        "ana@acme.com",
        "octo-ana",
        "@octo-ana",
        "@Ana Ruiz",
        "@U07",
        "<@U07>",
        "Ana Ruiz",
    ]


async def test_no_stored_record_nor_the_audit_row_holds_an_id_in_clear(world: World) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.docs = [_thread()]
    request = _input(identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]))
    out = await sp.speaker_preview(request, caller=None)
    assert {m.id for b in out.namespaces for m in b.matched_ids} == {"U07"}
    stored = json.dumps(sorted(world.record.items()))
    subject = sp.preview_audit_subject(request, out.model_dump())
    for value in (stored, json.dumps(subject)):
        assert "U07" not in value and "octo-ana" not in value
    assert subject["identifiers"]["upstream_ids"] == 1
    assert person_hash(ORG, "uid", "github:octo-ana") in subject["person_sha256"]


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("tracker:7", "KIND one of github, linear, notion;"),
        ("slack:U07", "give a chat member id as slack_user_ids"),
        ("github:", "KIND:ID"),
        ("octo", "KIND:ID"),
    ],
)
def test_an_upstream_id_of_no_searched_kind_is_refused_naming_the_kinds(
    value: str, text: str
) -> None:
    with pytest.raises(PydanticValidationError, match=text):
        _input(identifiers=_ids(upstream_ids=[value]))


@pytest.mark.parametrize(
    "value",
    [
        "github:id:octo",
        "github:id:0",
        "github:id:04242",
        "github:ID:4242",
        "github:user:4242",
        "linear:u-ana-1",
        f"linear:{ANA_UID.replace('-', '')}",
        f"notion:{ANA_UID[:-1]}",
        "notion:u-ana-1",
    ],
)
def test_a_user_id_its_kind_s_maps_never_store_is_refused(value: str) -> None:
    """Such an id matches no one: answered as supplied, it would clear the source's
    unchecked line while nothing of the person was found. A code-host value with a `:`
    that is no user id is no login either: no login holds one."""
    forms = "github:id:<number>, linear:<user id>, notion:<user id>"
    with pytest.raises(PydanticValidationError, match=f"a user id is one of {forms},"):
        _input(identifiers=_ids(upstream_ids=[value]))


def test_a_user_id_is_taken_as_its_kind_s_maps_store_it() -> None:
    """A tracker or wiki UUID copied upper-cased, and a wiki's without its dashes, is
    written in the API's lower-case dashed form; a login stays as given."""
    given = [f"linear:{ANA_UID.upper()}", f"notion:{ANA_UID.replace('-', '').upper()}"]
    ids = _input(identifiers=_ids(upstream_ids=[*given, "github:Octo"])).identifiers
    assert ids.upstream_ids == [f"linear:{ANA_UID}", f"notion:{ANA_UID}", "github:Octo"]


def test_an_upstream_id_alone_names_the_person_and_twenty_is_the_most() -> None:
    for value in ("github:octo", "github:id:4242", f"linear:{ANA_UID}", f"notion:{ANA_UID}"):
        assert _input(identifiers=_ids(upstream_ids=[value])).identifiers.upstream_ids
    with pytest.raises(PydanticValidationError, match="at most 20 items"):
        _input(identifiers=_ids(upstream_ids=[f"github:u{i}" for i in range(21)]))


async def test_a_namespace_whose_stored_ids_were_not_read_in_full_is_left_unsearched(
    world: World,
) -> None:
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}
    world.stored_cut = {"ops"}
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert (out.unchecked_namespaces, out.truncated) == (["ops"], True)


def _identified(world: World, preview_id: str) -> dict[tuple[str, str], str]:
    """(namespace, key) -> value of the preview's recorded S10 rows."""
    return {
        (ns, key): value
        for (pid, kind, ns, key), value in world.record.items()
        if pid == preview_id and kind == speaker_items.PREVIEW_IDENTIFIED
    }


async def test_a_member_id_whose_participant_holds_the_emails_key_keys_its_threads(
    world: World,
) -> None:
    """Fails when S10 is bound by anything but the email's person keys, when the id it finds
    keys no thread or is listed apart from the ids found from the email, or when the record
    holds the id in clear instead of its hash."""
    world.identified = [docs.StoredId("eng", "U07", "ana@acme.com")]
    world.directory = {"general": MemberNames(names={"U07": "ana.r"})}
    world.docs = [_thread()]
    out = await _preview(world)
    assert world.identified_keys == [{k: "ana@acme.com" for k in email_keys(ORG, ["ana@acme.com"])}]
    assert [(d.source_uri, d.match_basis) for d in out.namespaces[0].documents] == [
        ("slack://C1/1", "slack_id")
    ]
    [m] = _chat_ids(out)
    assert (m["id"], m["step"], m["display_names"], m["current_name"]) == (
        "U07",
        "email",
        ["Ana Ruiz"],
        "ana.r",
    )
    [resolved] = out.namespaces[0].resolved
    assert (resolved.email, resolved.workspace, resolved.member_ids) == (
        "ana@acme.com",
        "",
        ["U07"],
    )
    assert _identified(world, out.preview_id) == {
        ("eng", person_hash(ORG, "slack_id", "U07")): "slack_id"
    }
    assert "U07" not in json.dumps(sorted(world.record.items()))


async def test_every_block_the_member_ids_key_records_every_found_id_and_no_other_block_does(
    world: World,
) -> None:
    """Fails when a block records only the ids S10 found in its own namespace, so a
    confirmation of that namespace alone would miss an id another found, or when a block
    the chat member ids do not key records them."""
    _two_workspaces(world)
    world.discussion = ["eng", "ops", "wiki"]
    world.admin_of = set(world.discussion)
    world.identified = [
        docs.StoredId("eng", "U07", "ana@acme.com"),
        docs.StoredId("ops", "W09", "ana@acme.com"),
    ]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=world.discussion)
    assert [b.namespace for b in out.namespaces] == ["eng", "ops", "wiki"]
    hashes = [person_hash(ORG, "slack_id", m) for m in ("U07", "W09")]
    assert sorted(_identified(world, out.preview_id)) == sorted(
        (ns, h) for ns in ("eng", "ops") for h in hashes
    )


async def test_a_workspace_that_cannot_look_up_emails_leaves_the_id_found_by_identity(
    world: World,
) -> None:
    """Fails when a chat source whose token may not read emails hides the member id S10
    found: the thread naming the person by it alone would not be listed."""
    world.counts = {"eng": {"source:general": {"chat": 1}}}
    miss = docs.SlackMiss("general", "slack_email_scope_missing")
    world.slack = docs.SlackResolution({"eng": ((), (miss,))})
    world.identified = [docs.StoredId("eng", "U07", "ana@acme.com")]
    world.docs = [_thread()]
    out = await _preview(world)
    [block] = out.namespaces
    assert [(m["id"], m["step"]) for m in _chat_ids(out)] == [("U07", "email")]
    assert [d.source_uri for d in block.documents] == ["slack://C1/1"]
    assert [u.reason for u in block.unchecked] == ["slack_email_scope_missing"]
    assert _identified(world, out.preview_id) == {
        ("eng", person_hash(ORG, "slack_id", "U07")): "slack_id"
    }


async def test_an_id_the_lookup_and_the_identity_both_find_keeps_email_and_is_recorded(
    world: World,
) -> None:
    """Fails when the lookup's answer hides the id S10 found from the record, so a
    confirmation whose request leaves it out would not add it, or when `resolved` lists
    it twice."""
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.identified = [docs.StoredId("eng", "U07", "ana@acme.com")]
    world.docs = [_thread()]
    out = await _preview(world)
    assert [(m["id"], m["step"]) for m in _chat_ids(out)] == [("U07", "email")]
    assert [(r.workspace, r.member_ids) for r in out.namespaces[0].resolved] == [("acme", ["U07"])]
    assert _identified(world, out.preview_id) == {
        ("eng", person_hash(ORG, "slack_id", "U07")): "slack_id"
    }


def _tracker_issue(author: str = ANA_UID) -> Doc:
    """A tracker issue `author` opened with no email stored, and Ben's comment."""
    return Doc(
        ns="eng",
        uri="tracker://ENG-7",
        title="Retry uploads",
        participants=[],
        people=(
            Participant("Ana Ruiz", "", author, store_kind="linear"),
            Participant("Ben", "", BEN_UID, store_kind="linear"),
        ),
        turns=[("Ana Ruiz", 0, "uploads should retry with backoff"), ("Ben", 1, "agreed")],
        kind="chat",
        item_type="issue_thread",
        sources=("Tracker",),
    )


def _items(out: Any) -> list[tuple[str, str, str]]:
    return [
        (m.kind, m.id, m.step) for b in out.namespaces for m in b.matched_ids if m.kind != "slack"
    ]


async def test_a_tracker_author_whose_participant_holds_the_emails_key_keys_its_issue(
    world: World,
) -> None:
    """Fails when S10 answers only chat member ids: an issue whose author stores no email
    and is named by no id given would not be listed, or its id would be left to the
    request to name, so a confirmation of a request without it would leave the turns."""
    world.identified_upstream = [docs.IdentifiedId("eng", "linear", ANA_UID, ("k",))]
    world.docs = [_tracker_issue()]
    out = await _preview(world)
    [block] = out.namespaces
    assert [(d.source_uri, d.match_basis, d.role) for d in block.documents] == [
        ("tracker://ENG-7", "uid", "authored")
    ]
    assert _items(out) == [("linear", ANA_UID, "email")]
    assert block.resolved == []  # a user id is no chat member id
    found = person_hash(ORG, "uid", f"linear:{ANA_UID}")
    assert _identified(world, out.preview_id) == {("eng", found): "uid"}
    assert ANA_UID not in json.dumps(sorted(world.record.items()))


async def test_a_user_id_given_and_found_by_identity_keeps_supplied_and_is_recorded(
    world: World,
) -> None:
    """Fails when the id S10 found is answered twice beside the one given, or left out of
    the record because the request gives it: a confirmation of a request that drops it
    would then leave the author's turns."""
    world.identified_upstream = [docs.IdentifiedId("eng", "linear", ANA_UID, ("k",))]
    world.docs = [_tracker_issue()]
    out = await _preview(
        world, identifiers=_ids(emails=["ana@acme.com"], upstream_ids=[f"linear:{ANA_UID}"])
    )
    assert _items(out) == [("linear", ANA_UID, "supplied")]
    found = person_hash(ORG, "uid", f"linear:{ANA_UID}")
    assert _identified(world, out.preview_id) == {("eng", found): "uid"}


async def test_the_copies_earlier_erasures_left_are_looked_up_by_the_ids_a_request_names(
    world: World,
) -> None:
    """Fails when the preview looks up the copies earlier erasures left outside their
    reach by other upstream ids than a request built from its answer names, which its
    confirmation judges them by: by none, so a preview by user ids alone lists no copy an
    erasure of those ids recorded; without the user id S10 finds, which the confirmation
    adds to the person's; by a given id no block matches, which no built request names,
    so it lists a copy its confirmation never judges; or, beside a name, not by the name,
    so a preview none of whose blocks matches the id misses the copies an erasure by that
    name and id recorded under it."""
    item = f"linear:{ANA_UID}"
    world.docs = [_tracker_issue()]
    given = _ids(upstream_ids=[item])
    out = await _preview(world, identifiers=given)
    assert built_uid_hashes(given, out) == [person_hash(ORG, "uid", item)]
    assert world.outside_asked == [(["eng"], [person_hash(ORG, "uid", item)])]
    world.outside_asked.clear()
    world.identified_upstream = [docs.IdentifiedId("eng", "linear", ANA_UID, ("k",))]
    by_email = _ids(emails=["ana@acme.com"])
    out = await _preview(world, identifiers=by_email)
    [(_nss, hashes)] = world.outside_asked
    assert built_uid_hashes(by_email, out) == [person_hash(ORG, "uid", item)]
    assert {person_hash(ORG, "email", "ana@acme.com"), person_hash(ORG, "uid", item)} <= set(hashes)
    # A user id of a kind no source of the namespace keys, with no document to read in
    # full: no block matches it, and no request built from the answer names it.
    world.outside_asked.clear()
    world.docs, world.identified_upstream = [], []
    out = await _preview(world, identifiers=_ids(upstream_ids=[item]))
    assert out.namespaces[0].matched_ids == []
    assert world.outside_asked == [(["eng"], [])]
    # Beside a name, that id's copies are looked up by the name, which the record of an
    # erasure by the name and the id keeps.
    world.outside_asked.clear()
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"], upstream_ids=[item]))
    assert out.namespaces[0].matched_ids == []
    assert world.outside_asked == [(["eng"], sorted(label_hashes(ORG, ["Ana Ruiz"])))]


async def test_user_ids_found_by_identity_count_toward_what_one_erasure_takes(
    world: World,
) -> None:
    """Fails when the user ids S10 found are not bounded with those given: the request
    built from the answer would carry more upstream ids than an erasure takes and be
    refused."""
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}
    given = [f"github:octo-{i}" for i in range(MAX_IDENTIFIERS - 1)]
    world.identified_upstream = [
        docs.IdentifiedId("eng", "linear", ANA_UID, ("k",)),
        docs.IdentifiedId("ops", "linear", BEN_UID, ("k",)),
    ]
    world.docs = [_tracker_issue()]
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=given),
    )
    assert ([b.namespace for b in out.namespaces], out.unchecked_namespaces) == (["eng"], ["ops"])
    found = person_hash(ORG, "uid", f"linear:{ANA_UID}")
    assert _identified(world, out.preview_id) == {("eng", found): "uid"}


async def test_user_ids_the_directories_found_count_toward_what_one_erasure_takes(
    world: World,
) -> None:
    """Fails when the user ids the sources' directories found are not bounded with those
    given: the request built from the answer would carry more upstream ids than an erasure
    takes and be refused. A request built from the answer carries each such id, so the
    record holds none of them as found by identity."""
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}
    given = [f"github:octo-{i}" for i in range(MAX_IDENTIFIERS - 1)]
    world.accounts = Directory(
        {
            ("eng", "Tracker"): (Account("linear", ANA_UID, "ana"),),
            ("ops", "Tracker"): (Account("linear", BEN_UID, "ben"),),
        }
    )
    world.docs = [_tracker_issue()]
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=given),
    )
    assert ([b.namespace for b in out.namespaces], out.unchecked_namespaces) == (["eng"], ["ops"])
    assert _items(out) == [("linear", ANA_UID, "directory")]
    assert _identified(world, out.preview_id) == {}


async def test_a_member_id_the_request_leaves_out_is_neither_matched_nor_recorded(
    world: World,
) -> None:
    world.identified = [docs.StoredId("eng", "U07", "ana@acme.com")]
    world.docs = [_thread()]
    out = await _preview(
        world, identifiers=_ids(emails=["ana@acme.com"], left_out_slack_user_ids=["U07"])
    )
    assert _chat_ids(out) == []
    assert out.namespaces[0].documents == []
    assert _identified(world, out.preview_id) == {}


async def test_member_ids_found_by_identity_count_toward_what_one_erasure_takes(
    world: World,
) -> None:
    world.identified = [
        docs.StoredId("eng", f"U{i:03d}", "ana@acme.com") for i in range(MAX_IDENTIFIERS + 1)
    ]
    out = await _preview(world)
    assert (out.namespaces, out.unchecked_namespaces) == ([], ["eng"])
    assert _identified(world, out.preview_id) == {}


async def test_a_namespace_whose_identified_ids_were_not_read_in_full_is_left_unsearched(
    world: World,
) -> None:
    """More accounts than S10 reads holding the person's key is a shared address: the
    namespace is answered as unchecked, never searched by part of them."""
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}
    world.identified_cut = {"ops"}
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert (out.unchecked_namespaces, out.truncated) == (["ops"], True)


async def test_a_preview_without_an_email_reads_no_identity_and_records_none(
    world: World,
) -> None:
    world.key_unavailable = True  # never asked: no email, no person key
    out = await _preview(world, identifiers=_ids(slack_user_ids=["U42"]))
    assert ("S8", "") not in world.reads and ("S10", "") not in world.reads
    assert _identified(world, out.preview_id) == {}


async def test_an_unloadable_entity_key_refuses_before_any_stored_id_is_read(
    world: World,
) -> None:
    """Fails open when the preview answers without S10 while the key cannot be loaded: a
    thread naming the person only by an id S10 would find would be left out."""
    world.key_unavailable = True
    world.docs = [_thread()]
    with pytest.raises(EntityKeyUnavailable):
        await _preview(world)
    assert ("S8", "") not in world.reads and ("S10", "") not in world.reads
    assert world.record == {}


TRACKER = KnowledgeSource(
    org=ORG,
    namespace="eng",
    name="Tracker",
    kind="linear",
    source_id="11111111-2222-4333-8444-000000000003",
)


def _keys_row(world: World, preview_id: str) -> list[str]:
    """The keys of the record's one person-keys row."""
    value = world.record[(preview_id, speaker_items.PREVIEW_PERSON_KEYS, "", "")]
    return list(json.loads(value)["keys"])


async def test_the_record_holds_the_keys_the_upstream_ids_name_in_their_sources_streams(
    world: World,
) -> None:
    """Fails when the keys of the records a member id and a tracker id name in the identity
    stream of a searched source of their kind are not recorded for the confirmation, or
    when the decisions are matched by other keys than the emails' and those: a decision
    whose owner a record of the person names would be kept with the person's keys."""
    world.sources = replace(
        world.sources,
        kinds={("eng", "general"): "slack", ("eng", "Tracker"): "linear"},
        active=(CHAT, TRACKER),
    )
    world.linked = {
        ("eng", "stream:general"): {"U07": ("pk-chat",)},
        ("eng", "stream:Tracker"): {ANA_UID: ("pk-chat", "pk-tracker"), BEN_UID: ("pk-ben",)},
    }
    world.docs = [_thread(), _tracker_issue()]
    out = await _preview(
        world,
        identifiers=_ids(
            emails=["ana@acme.com"], slack_user_ids=["U07"], upstream_ids=[f"linear:{ANA_UID}"]
        ),
    )
    assert sorted(world.linked_asked) == [
        ("eng", "stream:Tracker", [ANA_UID]),
        ("eng", "stream:general", ["U07"]),
    ]
    assert _keys_row(world, out.preview_id) == ["pk-chat", "pk-tracker"]
    # The emails' keys are those S10 read by, drawn once.
    [keyed] = world.identified_keys
    assert set(world.keys_read) == {frozenset({*keyed, "pk-chat", "pk-tracker"})}


async def test_a_preview_whose_ids_name_no_record_still_writes_the_row(world: World) -> None:
    """The row marks a record this build wrote: `[]` when no upstream id names a record, and
    no identity stream is read for an id of no searched source's kind."""
    world.docs = [_tracker_issue()]
    out = await _preview(world, identifiers=_ids(upstream_ids=[f"linear:{ANA_UID}"]))
    assert world.linked_asked == []
    assert _keys_row(world, out.preview_id) == []


async def test_a_failed_identity_stream_read_fails_the_preview(world: World) -> None:
    """Fails when a failed read counts as no link: the confirmation would store no key of
    the person's records, and a decision they own would keep them."""
    world.sources = replace(world.sources, active=(CHAT,))
    world.linked_fail = True
    world.docs = [_thread()]
    with pytest.raises(RuntimeError):
        await _preview(world, identifiers=_ids(slack_user_ids=["U07"]))
