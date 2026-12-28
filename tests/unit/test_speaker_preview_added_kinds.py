"""What a person preview lists beyond meetings and chats: a written thread's documents with
the person's role in each, an edit the source credits to another author, the items an
account id given or a source's user directory holds under the email finds, a source whose
items name authors by an account id the request gives and its directory holds none of, or
by display name alone while no name is given, or whose directory could not be read, a
repository's change-history rows by the person's login, counted under the org bound, a
history read elsewhere answered as not searched, and suggestions that carry their account
id, offer a second account in a source the account found keys, keep the label of a source
a name leaves with no line, come from one label read, and never name a bot. CH-free."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from server.core.errors import ValidationError
from server.erasure.app import speaker_preview as sp
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import person_directory
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain import kinds as source_kinds
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.test_speaker_preview import (
    ORG,
    ORG_ADMIN,
    Doc,
    World,
    _ids,
    _preview,
    built_uid_hashes,
    install_world,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install_world(monkeypatch)


def _source(name: str, kind: str, ns: str = "eng") -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=ns, name=name, kind=kind, source_id=f"src-{ns}-{name}"
    )


def _issue(uri: str, people: tuple[Participant, ...], turns: list[tuple[str, int, str]]) -> Doc:
    return Doc(
        ns="eng",
        uri=uri,
        title="Billing export",
        participants=[],
        people=people,
        turns=turns,
        kind="chat",
        item_type="issue_thread",
        sources=("Tracker",),
    )


ANA = Participant("Ana Ruiz", "ana@acme.com", "")
BEN = Participant("Ben", "ben@acme.com", "")


async def test_a_written_threads_documents_carry_the_persons_role(world: World) -> None:
    world.docs = [
        _issue("issue://1", (ANA, BEN), [("Ana Ruiz", 0, "export drops rows"), ("Ben", 1, "ok")]),
        _issue("issue://2", (BEN, ANA), [("Ben", 0, "export is slow"), ("Ana Ruiz", 1, "agreed")]),
    ]
    out = await _preview(world)
    roles = {d.source_uri: d.role for d in out.namespaces[0].documents}
    assert roles == {"issue://1": "authored", "issue://2": "commented"}


async def test_a_mail_thread_the_person_only_received_claims_no_written_role(
    world: World,
) -> None:
    """Fails when a thread the person is only a recipient of is answered as theirs to have
    commented on: a mail thread lists every visible recipient as a participant."""
    world.docs = [
        Doc(
            ns="eng",
            uri="mail://thread/1",
            title="Quarterly numbers",
            participants=[],
            people=(BEN, ANA),
            turns=[("Ben", 0, "the numbers are attached")],
            kind="chat",
            item_type="email_thread",
            sources=("Mail",),
        )
    ]
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.role, doc.participant_only, doc.turns) == ("participant", True, 0)


async def test_an_edit_the_source_credits_to_another_author_is_a_line_and_stays(
    world: World,
) -> None:
    edited = Participant("Ana Ruiz", "ana@acme.com", "", edits_unattributed=True)
    world.docs = [
        Doc(
            ns="eng",
            uri="wiki://page/1",
            title="Runbook",
            participants=[],
            people=(BEN, edited),
            turns=[("Ben", 0, "restart the export worker first")],
            kind="chat",
            item_type="other_document",
            sources=("Wiki",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert block.documents == []
    [line] = block.unchecked
    assert (line.reason, line.source_name, line.documents) == ("edits_unattributed", "Wiki", 1)
    assert "credits each edit to the passage's author" in line.hint


async def test_a_document_holding_the_persons_own_passage_is_listed_and_not_counted(
    world: World,
) -> None:
    """Fails when a listed document, which holds a passage of the person's beside their
    edit of another's, is also counted as holding only their edits."""
    edited = Participant("Ana Ruiz", "ana@acme.com", "", edits_unattributed=True)
    world.docs = [
        Doc(
            ns="eng",
            uri="wiki://page/2",
            title="Runbook",
            participants=[],
            people=(BEN, edited),
            turns=[("Ben", 0, "restart the worker"), ("Ana Ruiz", 1, "then clear the queue")],
            kind="chat",
            item_type="other_document",
            sources=("Wiki",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["wiki://page/2"]
    assert [u.reason for u in block.unchecked] == []


def _keyed_source(kind: str) -> KnowledgeSource:
    """A source of `kind` whose every item keys its authors by account id."""
    items = [{"type": "workspace", "include": ["issues"]}] if kind == "linear" else []
    return dataclasses.replace(_source("Work", kind), items=items)


def _keyed_world(world: World, kind: str) -> None:
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): kind}, frozenset(), served=(_keyed_source(kind),)
    )


ANA_UID, BEN_UID = "a0000001-aaaa-4aaa-8aaa-000000000001", "b0000002-bbbb-4bbb-8bbb-000000000002"
ITEM_IDS = {
    "github": "github:id:4242",
    "linear": f"linear:{ANA_UID}",
    "notion": f"notion:{ANA_UID}",
}


@pytest.mark.parametrize("kind", sorted(ITEM_IDS))
async def test_a_source_keyed_by_account_id_is_one_line_until_its_kinds_id_is_given(
    world: World, kind: str
) -> None:
    """An email finds no item of a source that keys its authors by account id: the line
    names the id to give. An id of the source's kind searches its items, and so does a
    name where their turns carry names; a page store's turns carry none, so its line asks
    for the id alone and stays under a name. An id of another kind searches nothing."""
    _keyed_world(world, kind)
    out = await _preview(world)
    [line] = out.namespaces[0].unchecked
    assert (line.reason, line.source_name, line.documents) == ("no_author_ids", "Work", None)
    spec = source_kinds.spec(kind)
    assert spec is not None
    form = spec.author_id_form
    named = kind != "notion"
    assert spec.names_authors is named
    ask = f"Give the id as {form}, or add the name" if named else f"Give the id as {form} to"
    assert ask in line.hint
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    assert [u.hint for u in out.namespaces[0].unchecked] == ([] if named else [line.hint])
    out = await _preview(world, identifiers=_ids(upstream_ids=[ITEM_IDS[kind]]))
    assert out.namespaces[0].unchecked == []
    other = next(v for k, v in ITEM_IDS.items() if k != kind)
    out = await _preview(world, identifiers=_ids(upstream_ids=[other]))
    assert [u.reason for u in out.namespaces[0].unchecked] == ["no_author_ids"]


async def test_a_code_host_login_searches_no_issue(world: World) -> None:
    """A login keys the change history alone: a code-host source's issues key their
    authors by user id, so a login leaves the source a line."""
    _keyed_world(world, "github")
    out = await _preview(world, identifiers=_ids(upstream_ids=["github:octo-ana"]))
    [line] = out.namespaces[0].unchecked
    assert line.reason == "no_author_ids" and "github:id:<number>" in line.hint


@pytest.mark.parametrize(
    ("include", "some"), [(["issues", "projects"], True), (["projects"], False)]
)
async def test_a_tracker_source_naming_authors_by_name_is_a_line_until_a_name_is_given(
    world: World, include: list[str], some: bool
) -> None:
    """A tracker id finds a team's issues; its projects and their documents name their
    authors by display name alone, so a source that reads them is a line, which says
    whether some or all of its items do. Fails when the line stays once a name is given,
    whether beside the id or the account the directory found: the name searches them."""
    src = dataclasses.replace(
        _source("Work", "linear"), items=[{"type": "workspace", "include": include}]
    )
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): "linear"}, frozenset(), served=(src,)
    )
    out = await _preview(world, identifiers=_ids(upstream_ids=[ITEM_IDS["linear"]]))
    [line] = out.namespaces[0].unchecked
    assert line.reason == "no_author_ids"
    lead = "some of its items name" if some else "its items name"
    assert f"Work: {lead} their authors by display name alone" in line.hint
    assert line.hint.endswith(
        "Add the name as it appears there, or pick one Loom suggests, to search them."
    )
    named = _ids(upstream_ids=[ITEM_IDS["linear"]], speaker_names=["Ana Ruiz"])
    assert (await _preview(world, identifiers=named)).namespaces[0].unchecked == []
    world.accounts = _listed("linear", ANA_UID)
    found = _ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    assert (await _preview(world, identifiers=found)).namespaces[0].unchecked == []


@pytest.mark.parametrize("kind", sorted(ITEM_IDS))
async def test_an_id_given_finds_the_items_its_kind_keys_and_is_listed_as_supplied(
    world: World, kind: str
) -> None:
    """A thread whose map keys its author `uid:<kind>:<id>`, with no email beside it, is
    the person's by the id given; the block lists the id as supplied, which a request
    built from the answer carries as an upstream id. Another author's thread is not."""
    _keyed_world(world, kind)
    _, _, ident = ITEM_IDS[kind].partition(":")
    ana = Participant("Ana Ruiz", "", ident, store_kind=kind)
    ben = Participant("Ben", "", BEN_UID, store_kind=kind)
    world.docs = [
        _issue("item://1", (ana, ben), [("Ana Ruiz", 0, "export drops rows")]),
        _issue("item://2", (ben,), [("Ben", 0, "ship it")]),
    ]
    assert (await _preview(world)).namespaces[0].documents == []
    out = await _preview(world, identifiers=_ids(upstream_ids=[ITEM_IDS[kind]]))
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["item://1"]
    assert [(m.kind, m.id, m.step) for m in block.matched_ids] == [(kind, ident, "supplied")]


@pytest.mark.parametrize(
    ("kind", "given"),
    [("linear", ANA_UID.upper()), ("notion", ANA_UID.upper().replace("-", ""))],
)
async def test_a_user_id_copied_in_another_form_is_matched_and_answered_as_stored(
    world: World, kind: str, given: str
) -> None:
    """Fails when an id copied upper-cased, or a wiki's without its dashes, is refused or
    keyed as given: the map stores the API's lower-case dashed form, so it would find
    nothing, and a request built from the answer would carry an id that keys no one."""
    _keyed_world(world, kind)
    ana = Participant("Ana Ruiz", "", ANA_UID, store_kind=kind)
    world.docs = [_issue("item://1", (ana,), [("Ana Ruiz", 0, "export drops rows")])]
    out = await _preview(world, identifiers=_ids(upstream_ids=[f"{kind}:{given}"]))
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["item://1"]
    assert [(m.kind, m.id, m.step) for m in block.matched_ids] == [(kind, ANA_UID, "supplied")]


def _listed(kind: str, ident: str) -> person_directory.Directory:
    """The `Work` source's user directory, holding `ident` of `kind` under the email."""
    account = person_directory.Account(kind, ident, "ana-r")
    return person_directory.Directory({("eng", "Work"): (account,)})


def _authored(kind: str, ident: str) -> list[Doc]:
    """An item whose map keys Ana by `ident` of `kind`, with no email, and one of Ben's."""
    ana = Participant("Ana Ruiz", "", ident, store_kind=kind)
    ben = Participant("Ben", "", BEN_UID, store_kind=kind)
    return [
        _issue("item://1", (ana, ben), [("Ana Ruiz", 0, "export drops rows")]),
        _issue("item://2", (ben,), [("Ben", 0, "ship it")]),
    ]


@pytest.mark.parametrize("kind", sorted(ITEM_IDS))
async def test_an_account_the_directory_holds_under_the_email_finds_its_items(
    world: World, kind: str
) -> None:
    """Fails when an email finds no item of a source whose user directory holds the
    person's account under it: the admin would look the id up by hand, and a request built
    from the answer would not carry it. The id is answered with step `directory` and the
    login or name the directory holds, and the source is no line."""
    _keyed_world(world, kind)
    _, _, ident = ITEM_IDS[kind].partition(":")
    world.docs = _authored(kind, ident)
    world.accounts = _listed(kind, ident)
    out = await _preview(world)
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["item://1"]
    matched = [(m.kind, m.id, m.step, m.current_name) for m in block.matched_ids]
    assert matched == [(kind, ident, "directory", "ana-r")]
    assert block.unchecked == []
    given = _ids(emails=["ana@acme.com"])
    assert built_uid_hashes(given, out) == [person_hash(ORG, "uid", ITEM_IDS[kind])]
    [(asked, emails, _)] = world.accounts_asked
    assert (asked, emails) == (["Work"], ["ana@acme.com"])


async def test_an_id_given_that_the_directory_also_holds_stays_supplied(world: World) -> None:
    """Fails when the directory's answer turns an id the admin gave into one it found, or
    answers it twice; the id is answered as its kind's maps store it, whatever form the
    directory holds it in."""
    _keyed_world(world, "linear")
    world.docs = _authored("linear", ANA_UID)
    world.accounts = _listed("linear", ANA_UID.upper())
    given = _ids(emails=["ana@acme.com"], upstream_ids=[ITEM_IDS["linear"]])
    out = await _preview(world, identifiers=given)
    matched = [(m.kind, m.id, m.step, m.current_name) for m in out.namespaces[0].matched_ids]
    assert matched == [("linear", ANA_UID, "supplied", "ana-r")]


@pytest.mark.parametrize("kind", sorted(ITEM_IDS))
async def test_a_source_whose_directory_was_not_read_says_so_in_place_of_no_author_ids(
    world: World, kind: str
) -> None:
    """Fails when a refused or failed directory read reads as "no account": the source
    would be answered `no_author_ids` as though the email held none there, or no line at
    all once an id of its kind was given, though another account of the person's there
    may be missed."""
    _keyed_world(world, kind)
    world.accounts = person_directory.Directory(unread=frozenset({("eng", "Work")}))
    out = await _preview(world)
    [line] = out.namespaces[0].unchecked
    assert (line.reason, line.source_name, line.documents) == ("directory_unreadable", "Work", None)
    spec = source_kinds.spec(kind)
    assert spec is not None
    assert "user directory" in line.hint and f"give the id as {spec.author_id_form}" in line.hint
    given = _ids(emails=["ana@acme.com"], upstream_ids=[ITEM_IDS[kind]])
    out = await _preview(world, identifiers=given)
    assert [u.reason for u in out.namespaces[0].unchecked] == ["directory_unreadable"]


async def test_a_source_whose_items_name_authors_by_name_alone_stays_no_author_ids(
    world: World,
) -> None:
    """A directory's account finds no item a display name alone names, so a source of such
    items keeps its `no_author_ids` line whether or not its directory was read."""
    src = dataclasses.replace(
        _source("Work", "linear"), items=[{"type": "workspace", "include": ["projects"]}]
    )
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): "linear"}, frozenset(), served=(src,)
    )
    world.accounts = person_directory.Directory(unread=frozenset({("eng", "Work")}))
    out = await _preview(world)
    assert [u.reason for u in out.namespaces[0].unchecked] == ["no_author_ids"]


async def test_a_suggestion_carries_the_user_id_its_sampled_participant_holds(
    world: World,
) -> None:
    """Fails when a source whose directory was not read is left out of the suggestions, or
    a suggestion names its label alone: the account id it holds is what finds its items
    once given. A participant with no user id suggests none."""
    _keyed_world(world, "linear")
    world.accounts = person_directory.Directory(unread=frozenset({("eng", "Work")}))
    keyed = Participant("Ana Ruiz", "", ANA_UID.upper(), store_kind="linear")
    named = Participant("Ana R.", "", "")
    world.docs = [
        _issue("issue://9", (keyed,), [("Ana Ruiz", 0, "export drops rows")]),
        _issue("issue://8", (named,), [("Ana R.", 0, "retry the export")]),
    ]
    world.labels = [
        docs.LabelCount("source:Work", "name:ana ruiz", 4, "issue://9"),
        docs.LabelCount("source:Work", "name:ana r.", 2, "issue://8"),
    ]
    out = await _preview(world)
    suggested = [(s.label, s.upstream_id) for s in out.namespaces[0].name_suggestions]
    assert suggested == [("Ana Ruiz", f"linear:{ANA_UID}"), ("Ana R.", "")]


GH_ANA = Participant("ana-ruiz", "", "id:4242", store_kind="github")
GH_OPS = Participant("ana-ops", "", "id:5151", store_kind="github")  # Ana's second account
GH_BEN = Participant("ben", "", "id:7", store_kind="github")


def _second_account(world: World, *items: tuple[str, Participant]) -> None:
    """A code-host source whose directory holds Ana's first account under her email and not
    her second, with an item by each (uri, author) and its label counted."""
    _keyed_world(world, "github")
    account = person_directory.Account("github", "id:4242", "ana-ruiz")
    world.accounts = person_directory.Directory({("eng", "Work"): (account,)})
    world.docs = [_issue(uri, (p, GH_BEN), [(p.name, 0, "export drops rows")]) for uri, p in items]
    world.labels = [
        docs.LabelCount("source:Work", f"name:{p.name}", n, uri)
        for n, (uri, p) in enumerate(items, start=1)
    ]


async def test_a_second_account_in_a_source_the_found_account_keys_is_suggested(
    world: World,
) -> None:
    """Fails when a source the directory's account keys in full is left out of the
    suggestions: it answers no line, so the person's second account there, which the
    directory holds under no email given, would never be offered and the erasure would
    miss its items. Its id, once given, finds them."""
    _second_account(world, ("item://1", GH_ANA), ("item://2", GH_OPS))
    out = await _preview(world)
    [block] = out.namespaces
    assert [(m.id, m.step) for m in block.matched_ids] == [("id:4242", "directory")]
    assert [d.source_uri for d in block.documents] == ["item://1"]
    [ops] = [s for s in block.name_suggestions if s.label == "ana-ops"]
    assert ops.upstream_id == "github:id:5151"
    assert [(s.name, s.items) for s in ops.sources] == [("Work", 2)]
    given = _ids(emails=["ana@acme.com"], upstream_ids=[ops.upstream_id])
    [block] = (await _preview(world, identifiers=given)).namespaces
    steps = {(m.id, m.step) for m in block.matched_ids}
    assert steps == {("id:4242", "directory"), ("id:5151", "supplied")}
    assert [d.source_uri for d in block.documents] == ["item://1", "item://2"]


async def test_a_keyed_sources_label_of_an_account_found_is_not_suggested(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a label of a keyed source whose sampled participant holds an id the
    preview already matched is suggested: the account's items are already listed or
    counted. Here the first account's older login labels an item past the listing bound."""
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 1)
    old = dataclasses.replace(GH_ANA, name="ana-old")
    _second_account(world, ("item://1", GH_ANA), ("item://2", GH_OPS), ("item://3", old))
    [block] = (await _preview(world)).namespaces
    assert block.documents_more == 1
    assert [s.label for s in block.name_suggestions] == ["ana-ops", "ana-ruiz"]


async def test_a_namespace_listing_none_of_the_persons_items_suggests_a_second_account(
    world: World,
) -> None:
    """Fails when a namespace no map of which names the person suggests nothing for lack
    of an unchecked line: its keyed source may hold their second account."""
    _second_account(world, ("item://2", GH_OPS))
    [block] = (await _preview(world)).namespaces
    assert (block.documents, block.unchecked) == ([], [])
    suggested = [(s.label, s.upstream_id) for s in block.name_suggestions]
    assert suggested == [("ana-ops", "github:id:5151")]


async def test_a_partly_keyed_source_a_name_leaves_with_no_line_still_suggests_its_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a label of a tracker source that also reads projects is dropped because
    its sampled issue's participant holds the id the directory found: the name given
    leaves the source with no line, the projects name their authors by that label alone,
    and the erasure would miss them. The label's issue is past the listing bound, so no
    listed item puts it among the person's matched labels."""
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 1)
    src = dataclasses.replace(
        _source("Work", "linear"), items=[{"type": "workspace", "include": ["issues", "projects"]}]
    )
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): "linear"}, frozenset(), served=(src,)
    )
    world.accounts = _listed("linear", ANA_UID)
    world.docs = [
        _issue(uri, (Participant(name, "", ANA_UID, store_kind="linear"),), [(name, 0, "retry")])
        for uri, name in (("item://1", "Ana Ruiz"), ("item://2", "Ana R."))
    ]
    world.labels = [docs.LabelCount("source:Work", "name:ana r.", 3, "item://2")]
    found = _ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    [block] = (await _preview(world, identifiers=found)).namespaces
    assert (block.unchecked, block.documents_more) == ([], 1)
    suggested = [(s.label, s.upstream_id) for s in block.name_suggestions]
    assert suggested == [("Ana R.", f"linear:{ANA_UID}")]


async def test_one_label_read_serves_the_unchecked_and_the_keyed_sources(world: World) -> None:
    """Fails when a block reads the labels of its unchecked sources and of its keyed ones
    apart: each read runs over every turn map of the namespace."""
    _second_account(world, ("item://1", GH_ANA), ("item://2", GH_OPS))
    world.counts = {"eng": {"source:Weekly": {"no_emails": 1}}}
    world.labels.append(docs.LabelCount("source:Weekly", "name:ana r.", 1, "zoom://w"))
    [block] = (await _preview(world)).namespaces
    assert {"ana-ops", "ana r."} <= {s.label for s in block.name_suggestions}
    assert [r for r in world.reads if r[0] == "S4t"] == [("S4t", "eng")]


async def test_a_request_of_ids_alone_reads_no_label(world: World) -> None:
    """Fails when a block reads the labels for a request with no name and no email: no
    label can resemble the person, so the read over every turn map would find nothing."""
    _second_account(world, ("item://1", GH_ANA), ("item://2", GH_OPS))
    [block] = (await _preview(world, identifiers=_ids(upstream_ids=["github:id:4242"]))).namespaces
    assert [d.source_uri for d in block.documents] == ["item://1"]
    assert "ana-ops" not in {s.label for s in block.name_suggestions}
    assert not [r for r in world.reads if r[0] == "S4t"]


async def test_an_id_keys_a_namespace_that_holds_no_source_of_its_kind(world: World) -> None:
    """A copy keyed by the id in a namespace with no source of its kind is found too, and
    the block that lists it answers the id; a namespace with neither lists no id."""
    ana = Participant("Ana Ruiz", "", ANA_UID, store_kind="linear")
    world.docs = [_issue("item://1", (ana,), [("Ana Ruiz", 0, "export drops rows")])]
    out = await _preview(world, identifiers=_ids(upstream_ids=[ITEM_IDS["linear"]]))
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["item://1"]
    assert [(m.kind, m.id) for m in block.matched_ids] == [("linear", ANA_UID)]
    world.docs = []
    out = await _preview(world, identifiers=_ids(upstream_ids=[ITEM_IDS["linear"]]))
    assert out.namespaces[0].matched_ids == []


async def test_a_source_whose_items_name_unresolved_accounts_suggests_its_labels(
    world: World,
) -> None:
    """Fails when a source no email or id can search is left out of the suggestions: its
    items keep their authors' names, so a label that resembles the person finds them."""
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): "linear"}, frozenset(), served=(_source("Work", "linear"),)
    )
    named = Participant("Ana Ruiz", "", "")  # an author kept by name alone
    world.docs = [_issue("issue://9", (named,), [("Ana Ruiz", 0, "export drops rows")])]
    world.labels = [docs.LabelCount("source:Work", "name:ana ruiz", 4, "issue://9")]
    out = await _preview(world)
    assert [s.label for s in out.namespaces[0].name_suggestions] == ["Ana Ruiz"]


async def test_the_unnamed_label_is_never_suggested(world: World) -> None:
    """Fails when `(unnamed)`, which names no one, becomes a suggestion candidate: a label
    stored with that spelling would be offered as the person's name."""
    nameless = Participant("", "ana@acme.com", "")  # an attendee listed by email alone
    world.docs = [_issue("issue://5", (nameless, BEN), [("Ben", 1, "ok")])]
    world.labels = [docs.LabelCount("source:Tracker", f"name:{sm.UNNAMED}", 2, "issue://5")]
    out = await _preview(world)
    [block] = out.namespaces
    assert [d.matched_names for d in block.documents] == [[sm.UNNAMED]]
    assert block.name_suggestions == []


async def test_a_first_comment_on_an_issue_with_an_empty_body_makes_no_author(
    world: World,
) -> None:
    """Fails when the first turn of an issue whose body is empty, a comment, makes its
    writer the issue's author: the map lists the author first and holds no body turn."""
    world.docs = [
        _issue("issue://3", (BEN, ANA), [("Ana Ruiz", 1, "seen on staging too")]),
        _issue("issue://4", (ANA, BEN), [("Ana Ruiz", 0, "steps to reproduce below")]),
    ]
    out = await _preview(world)
    roles = {d.source_uri: d.role for d in out.namespaces[0].documents}
    assert roles == {"issue://3": "commented", "issue://4": "authored"}


def _rows(world: World, ns: str, login: str, n: int, kind: str = "change") -> None:
    world.code_rows.setdefault(ns, []).extend(
        (login, {"number": i + 1, "row_kind": kind, "time": NOW - timedelta(hours=i)})
        for i in range(n)
    )


async def test_a_repository_namespace_lists_the_logins_rows_newest_first(world: World) -> None:
    world.discussion = ["code-app"]
    world.admin_of = {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "Octo-Ana", 2)
    _rows(world, "code-app", "someone-else", 3, kind="issue")
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:octo-ana"])
    )
    [block] = out.namespaces
    assert [(r.repository, r.number, r.row_kind) for r in block.code_rows] == [
        ("acme/app", 1, "change"),
        ("acme/app", 2, "change"),
    ]
    # The login as the history writes it.
    assert [(m.kind, m.id, m.step) for m in block.matched_ids] == [
        ("github", "Octo-Ana", "supplied")
    ]
    assert not out.leads_with_unchecked


async def test_the_copies_earlier_erasures_left_are_looked_up_by_the_login_a_request_names(
    world: World,
) -> None:
    """Fails when the preview looks up the copies earlier erasures left outside their
    reach by other upstream ids than a request built from its answer names, which its
    confirmation judges them by: by none, so a preview by a login alone lists no copy an
    erasure of that login recorded, or by the login as given where the history writes it
    otherwise, so it lists a copy its confirmation never judges."""
    world.admin_of = {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "Octo-Ana", 1)
    given = _ids(upstream_ids=["github:octo-ana"])
    out = await _preview(world, namespaces=["code-app"], identifiers=given)
    written = person_hash(ORG, "uid", "github:Octo-Ana")
    assert built_uid_hashes(given, out) == [written]
    assert world.outside_asked == [(["code-app"], [written])]


async def test_rows_past_the_bound_are_counted(world: World) -> None:
    world.admin_of = {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1003)
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:octo-ana"])
    )
    [block] = out.namespaces
    assert (len(block.code_rows), block.code_rows_more, out.truncated) == (1000, 3, True)


async def test_a_login_is_matched_only_in_its_repositorys_namespace(world: World) -> None:
    world.discussion = ["eng", "code-app"]
    world.admin_of = {"eng", "code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "code-app"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]),
    )
    by_ns = {b.namespace: b for b in out.namespaces}
    assert [r.number for r in by_ns["code-app"].code_rows] == [1]
    assert [(m.id, m.step) for m in by_ns["code-app"].matched_ids] == [("octo-ana", "supplied")]
    assert by_ns["eng"].code_rows == [] and by_ns["eng"].matched_ids == []


async def test_every_namespace_adds_the_repositories_in_view_holding_the_logins_rows(
    world: World,
) -> None:
    """Fails when `["*"]` leaves out a repository namespace with the person's rows and no
    discussion, or adds one hidden from the requester or of another forge."""
    world.discussion = ["eng"]
    world.hidden = ["code-closed"]
    world.repositories = {"code-app": "acme/app", "code-closed": "acme/closed"}
    for ns in ("code-app", "code-closed", "code-forge"):
        _rows(world, ns, "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["code-app", "eng"]
    assert [r.repository for r in out.namespaces[0].code_rows] == ["acme/app"]
    # The read is bound to the repository namespaces: another forge's is never read.
    assert world.code_namespaces_asked == [["code-app", "code-closed"]]


async def test_a_history_read_elsewhere_than_the_code_host_is_answered_as_not_searched(
    world: World,
) -> None:
    """Fails when a repository whose change history names its authors by another forge's
    accounts or the commits' author names reads as holding nothing of the person's: named,
    its block says the history was not searched; under `["*"]` each such namespace in the
    requester's view is searched for that line, and one hidden from them is not."""
    world.admin_of = {"code-forge"}
    world.elsewhere = {
        "code-forge": ("acme/forge", "forgejo"),
        "code-log": ("acme/log", "git"),
        "code-hidden": ("acme/hidden", "forgejo"),
    }
    logins = _ids(upstream_ids=["github:octo-ana"])
    out = await _preview(world, namespaces=["code-forge"], identifiers=logins)
    [block] = out.namespaces
    [line] = block.unchecked
    assert (line.source_name, line.documents, line.reason) == ("acme/forge", None, "no_author_ids")
    assert "Forgejo accounts" in line.hint
    assert (block.code_rows, block.matched_ids, out.leads_with_unchecked) == ([], [], True)
    # Without a login nothing was asked of its history.
    out = await _preview(world, namespaces=["code-forge"], identifiers=_ids(emails=["a@acme.com"]))
    assert out.namespaces[0].unchecked == []
    world.hidden = ["code-hidden"]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"], identifiers=logins)
    lines = {b.namespace: [u.source_name for u in b.unchecked] for b in out.namespaces}
    assert lines == {"code-forge": ["acme/forge"], "code-log": ["acme/log"], "eng": []}
    [log] = [u for b in out.namespaces for u in b.unchecked if u.source_name == "acme/log"]
    assert "the commits' author names" in log.hint


async def test_every_namespace_with_no_repository_reads_no_change_history(world: World) -> None:
    _rows(world, "code-forge", "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert world.code_namespaces_asked == []


async def test_repository_namespaces_count_under_the_org_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `["*"]` adds the repository namespaces holding the person's rows past
    `erasure_preview_org_max_namespaces`: the preview would search more namespaces than
    the setting allows."""
    monkeypatch.setattr(settings, "erasure_preview_org_max_namespaces", 2)
    world.discussion = ["eng", "ops"]
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1)
    with pytest.raises(ValidationError) as refused:
        await _preview(
            world,
            caller=ORG_ADMIN,
            namespaces=["*"],
            identifiers=_ids(upstream_ids=["github:octo-ana"]),
        )
    assert refused.value.extra == {"reason": "preview_org_too_large"}
    # At the bound with no repository past it, the preview runs.
    world.code_rows = {}
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["eng", "ops"]


async def test_a_bot_among_the_top_labels_leaves_the_list_as_long_as_it_can_be(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the list is cut to its bound before the bots are dropped: a bot ranked
    first would leave one suggestion fewer than the labels allow."""
    monkeypatch.setattr(sm, "MAX_SUGGESTIONS", 1)
    monkeypatch.setattr(sp, "SUGGESTIONS_SAMPLED", 2)
    bot = Participant("Ana Bot", "", "B1", non_human=True)
    ana = Participant("Ana Ruiz", "", "")
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/b",
            title="Standup",
            participants=[],
            people=(bot, ana),
            turns=[("Ana Bot", 0, "reminder: notes are due"), ("Ana Ruiz", 1, "on it")],
        )
    ]
    world.counts = {"eng": {"source:Weekly": {"no_emails": 1}}}
    world.labels = [
        docs.LabelCount("source:Weekly", "name:ana bot", 9, "zoom://1/b"),
        docs.LabelCount("source:Weekly", "name:ana ruiz", 1, "zoom://1/b"),
    ]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana"]))
    assert [s.label for s in out.namespaces[0].name_suggestions] == ["Ana Ruiz"]


@pytest.mark.parametrize("non_human", [True, False])
async def test_a_bot_is_never_suggested(world: World, non_human: bool) -> None:
    """Fails when a label that resembles the person is suggested though its participant is
    a bot: it would be added as a name of the person."""
    bot = Participant("Ana Bot", "", "B1", non_human=non_human)
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/b",
            title="Standup",
            participants=[],
            people=(bot, BEN),
            turns=[("Ana Bot", 0, "reminder: standup notes are due"), ("Ben", 1, "thanks")],
        )
    ]
    world.counts = {"eng": {"source:Weekly": {"no_emails": 1}}}
    world.labels = [docs.LabelCount("source:Weekly", "name:ana bot", 1, "zoom://1/b")]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana"]))
    labels = [s.label for s in out.namespaces[0].name_suggestions]
    assert labels == ([] if non_human else ["Ana Bot"])
