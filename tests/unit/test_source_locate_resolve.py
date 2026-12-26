"""How `knowledge.source.locate` reads an entry, with no I/O: a web link names its kind's
native link forms, as each source of the kind stores them, and the stored link the store
looks up; a chat message link names its thread, its day and its channel's prefix in each
workspace a chat source reads; a link no form of the namespace reads names the kind whose
host it is on; a link pasted with no scheme on a native kind's host is a web link; a call
about one source names nothing of a kind it does not read; a code host's issue or pull
request link names its item's address; a link a source's proven link pattern reads names
that source's copy of the id; anything else is a stored address, owned by the one source
whose address form it is, and in a call about one source an address in another source's
form is that source's. Each unread reason answers a state."""

from __future__ import annotations

from typing import get_args

from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    copy_uri,
    encode_assigned_source,
)
from server.knowledge.domain.source_links import link_kind, web_link
from server.knowledge.domain.source_locate import (
    LOCATE_STATE,
    LocateState,
    Placed,
    SourceForms,
    resolve,
    sources_without_pattern,
    unread_state,
)
from server.knowledge.domain.source_unread import REASONS
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource

CHAT = "https://acme.slack.com/archives/C0123ABCD/p1700000000123456"
TEAM = "T0123ABCD"
THREAD = f"slack://{TEAM}/C0123ABCD/1700000000.123456"
DAY = f"slack://{TEAM}/C0123ABCD/day/2023-11-14"
CHANNEL = f"slack://{TEAM}/C0123ABCD/"
DOC = "https://docs.google.com/document/d/abc123/edit"
DOC_FORMS = (DOC, "https://docs.google.com/document/d/abc123/view")


def test_every_unread_reason_answers_a_state() -> None:
    assert set(LOCATE_STATE) == set(REASONS)
    assert set(LOCATE_STATE.values()) <= set(get_args(LocateState))
    assert [unread_state(r) for r in ("pending_notice", "acl_stale", "later_reason")] == [
        "pending",
        "withheld",
        "not_seen",
    ]


def test_only_an_http_link_is_a_web_link_and_has_a_kind() -> None:
    assert (
        web_link(f" {DOC} ") == DOC and web_link("HTTP://example.com/a") == "HTTP://example.com/a"
    )
    for address in ("gdrive:abc", "gdrive:abc#s1", "notes/what?.md", THREAD, "example.com/a"):
        assert web_link(address) == "", address
    assert [link_kind(e) for e in (DOC, "http://example.com/a", "gdrive:abc")] == ["gdrive", "", ""]


def test_a_link_pasted_with_no_scheme_on_a_native_host_reads_as_https() -> None:
    bare = DOC.removeprefix("https://")
    assert web_link(bare) == DOC and web_link(CHAT.removeprefix("https://")) == CHAT
    r = resolve(bare, [SourceForms("s1", "drive", "gdrive")])
    assert (r.link, r.placed) == (DOC, (Placed("", DOC_FORMS, "gdrive"),))


def test_a_chat_link_with_no_chat_source_names_the_kind_that_does_not_read_it() -> None:
    r = resolve(CHAT, [])
    assert (r.link, r.placed, r.kinds_not_reading) == (CHAT, (), ("slack",))


def test_a_chat_link_names_its_thread_day_and_channel_in_each_workspace_read() -> None:
    plain = resolve(CHAT, [SourceForms("s1", "eng", "slack", team_ids=(TEAM,))])
    assert plain.placed == (Placed("", (THREAD, DAY, CHANNEL), "slack"),)
    assert plain.kinds_not_reading == ()
    own = resolve(CHAT, [SourceForms("s1", "eng", "slack", team_ids=(TEAM,), suffixed=True)])
    # The channel's prefix names no document: it stays plain.
    assert own.placed == (Placed("s1", (f"{THREAD}#s1", f"{DAY}#s1", CHANNEL), "slack"),)


def test_a_page_link_names_its_forms_as_each_source_stores_them() -> None:
    r = resolve(
        DOC,
        [
            SourceForms("s1", "drive", "gdrive", suffixed=True),
            SourceForms("s2", "drive-2", "gdrive"),
            SourceForms("s3", "wiki", "notion"),
        ],
    )
    assert r.link == DOC
    assert r.placed == (
        Placed("s1", tuple(f"{f}#s1" for f in DOC_FORMS), "gdrive"),
        Placed("", DOC_FORMS, "gdrive"),
    )


def test_a_call_about_one_source_names_nothing_of_a_kind_it_does_not_read() -> None:
    wiki = [SourceForms("s3", "wiki", "notion")]
    for link in (DOC, CHAT):
        r = resolve(link, wiki, narrowed=True)
        assert (r.link, r.placed, r.kinds_not_reading) == (link, (), ())
    drive = [SourceForms("s2", "drive", "gdrive")]
    assert resolve(DOC, drive, narrowed=True).placed == (Placed("", DOC_FORMS, "gdrive"),)
    # A chat source that reads no workspace yet: its own kind's forms do not read it.
    assert resolve(CHAT, [SourceForms("s1", "eng", "slack")], narrowed=True).kinds_not_reading == (
        "slack",
    )


def test_a_page_link_with_no_source_of_its_kind_still_names_its_plain_forms() -> None:
    r = resolve(f"{DOC}?usp=sharing", [])
    assert r.placed[0].source_id == "" and r.placed[0].addresses[1:] == DOC_FORMS
    assert r.kinds_not_reading == ()


def test_a_link_on_another_host_names_only_its_stored_link() -> None:
    r = resolve("https://example.com/x?y=1", [])
    assert (r.link, r.placed, r.kinds_not_reading) == ("https://example.com/x?y=1", (), ())


def test_an_address_is_owned_by_the_one_source_whose_form_it_is() -> None:
    drive = SourceForms("s1", "drive", "gdrive", suffixed=True)
    r = resolve("gdrive:abc#s1", [drive])
    assert (r.link, r.placed) == ("", (Placed("s1", ("gdrive:abc#s1",), "gdrive"),))
    chat = SourceForms("s2", "eng", "slack", team_ids=(TEAM,))
    assert resolve(THREAD, [chat]).placed == (Placed("s2", (THREAD,), "slack"),)


def test_an_address_two_sources_could_own_is_owned_by_neither() -> None:
    chats = [
        SourceForms("s1", "eng", "slack", team_ids=(TEAM,)),
        SourceForms("s2", "ops", "slack", team_ids=(TEAM,)),
    ]
    assert resolve(THREAD, chats).placed == (Placed("", (THREAD,), "slack"),)
    assert resolve("notion:page:1", chats).placed == (Placed("", ("notion:page:1",), ""),)


def test_a_call_about_one_source_answers_an_address_in_another_sources_form_as_theirs() -> None:
    wiki = [SourceForms("s3", "wiki", "notion")]
    worker_sid = "44444444-4444-4444-8444-444444444444"
    for address in ("gdrive:abc#s1", assigned_uri(worker_sid, "item-1")):
        r = resolve(address, wiki, narrowed=True, others={"s1", worker_sid})
        assert (r.link, r.placed, r.kinds_not_reading, r.other_source) == ("", (), (), True)
    # A suffix that names no source of the namespace stays a plain address.
    plain = resolve("notion:page#s9", wiki, narrowed=True, others={"s1"})
    assert (plain.placed, plain.other_source) == ((Placed("", ("notion:page#s9",), ""),), False)
    # The source's own suffixed copy is its own.
    drive = [SourceForms("s1", "drive", "gdrive", suffixed=True)]
    own = resolve("gdrive:abc#s1", drive, narrowed=True, others={"s3"})
    assert (own.placed, own.other_source) == ((Placed("s1", ("gdrive:abc#s1",), "gdrive"),), False)


ISSUE = "https://github.com/Acme/Widgets/issues/7"
ISSUE_FORMS = ("github://acme/widgets/issues/7", "github://acme/widgets/pull/7")
PAGES_ID = "55555555-5555-4555-8555-555555555555"
PATTERN = "https://pages.example.com/p/{id}"


def test_a_code_hosts_issue_link_names_its_items_address() -> None:
    """The issue's address first, then the pull request's of the same number, which the
    host serves at either link; a pull request's link the other way round. A link to the
    repository names no item, so the kind's forms do not read it."""
    tracker = SourceForms("s4", "issues", "github")
    r = resolve(f"{ISSUE}#issuecomment-1", [tracker])
    assert (r.placed, r.kinds_not_reading) == ((Placed("", ISSUE_FORMS, "github"),), ())
    pull = resolve("https://www.github.com/acme/widgets/pull/7/files", [])
    assert pull.placed == (Placed("", ISSUE_FORMS[::-1], "github"),)
    assert (
        web_link("github.com/acme/widgets/issues/7") == "https://github.com/acme/widgets/issues/7"
    )
    repo = resolve("https://github.com/acme/widgets", [tracker])
    assert (repo.placed, repo.kinds_not_reading) == ((), ("github",))
    assert resolve(ISSUE, [SourceForms("s3", "wiki", "notion")], narrowed=True).placed == ()


def _assigned(access: str) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref="pages-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    return encode_assigned_source(
        org="acme",
        namespace="docs",
        name="pages",
        source_id=PAGES_ID,
        worker_subject="worker-1",
        registrant="sa:control",
        access=access,
        config=config,
        items=(AssignedItem(id="site"),),
    )


def test_a_proven_pattern_names_the_sources_copy_of_the_id_it_reads() -> None:
    """At the address the source stores its copy of the id at (`copy_uri`), with its suffix
    for a source that keeps its copies in the mirror; a link the pattern does not read, or
    a source with no proven pattern, names nothing."""
    link = "https://pages.example.com/p/page-1?ref=mail"
    for access, suffixed in ((NAMESPACE_ACCESS, False), (MIRRORED_ACCESS, True)):
        src = SourceForms(PAGES_ID, "pages", "mcp", suffixed=suffixed, pattern=PATTERN, spec=True)
        r = resolve(link, [src])
        expected = copy_uri(_assigned(access), "page-1")
        assert (r.link, r.placed, r.kinds_not_reading) == (
            link,
            (Placed(PAGES_ID, (expected,), "mcp"),),
            (),
        )
    proven = SourceForms(PAGES_ID, "pages", "mcp", pattern=PATTERN, spec=True)
    assert resolve("https://example.com/p/page-1", [proven]).placed == ()
    unproven = SourceForms(PAGES_ID, "pages", "mcp", spec=True)
    assert resolve(link, [unproven]).placed == ()
    # A call about another source reads no pattern of this one.
    wiki = SourceForms("s3", "wiki", "notion")
    assert resolve(link, [wiki], narrowed=True).placed == ()


def test_the_sources_without_pattern_are_those_that_run_a_spec_and_read_none() -> None:
    forms = [
        SourceForms("s5", "zeta", "mcp", spec=True),
        SourceForms(PAGES_ID, "pages", "mcp", pattern=PATTERN, spec=True),
        SourceForms("s6", "alpha", "mcp", spec=True),
        SourceForms("s3", "wiki", "notion"),
    ]
    assert sources_without_pattern(forms) == ("alpha", "zeta")
    assert sources_without_pattern(forms[1:2]) == ()
