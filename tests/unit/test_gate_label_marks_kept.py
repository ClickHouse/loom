"""The gate's label step marks the answer the server's when it could not read the caller's
reach on a label's namespace (`namespace_labels._held`). A check keeps that mark through
the private work a request with a mirror runs its page reads in
(`fail_closed.keeping_unverified`) when its namespace is one the caller is served or
names, or when the answer already notes the same unverified check (the namespaces that
hold a page's marks, a source's overlaps, a consolidation's opened sources, the
namespaces of a read's entities and a session start's kept count). A document's
dependants, which a link read finds past rows the caller may not read, keep it through
their caller (`item_links_read.uncounted`). A check whose mark private work drops by design
keeps it to itself there, inside a block that keeps its checks' marks too
(`fail_closed.unkept_in_private_work`), and marks the request outside private work."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, fail_closed, namespace_labels
from server.core import request_work
from server.core.diagnostics import private_work

ORG = "acme"
# The namespace whose label's reach could not be read.
HIDDEN = "hidden"
# The namespace whose grant could not be read, with no label step reached.
GRANT_UNREAD = "grant-unread"


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Iterator[request_work.RequestWork]:
    """A request whose every check of `HIDDEN` stops at a label step that could not read
    the caller's reach on the label's namespace, whose check of `GRANT_UNREAD` refuses
    after a grant read failed, and which admits any other namespace."""
    monkeypatch.setattr(namespace_labels, "_caller_reads", AsyncMock(return_value=None))

    async def check(*a: Any, **k: Any) -> None:
        namespace = k.get("namespace", a[3] if len(a) > 3 else "")
        if namespace not in (HIDDEN, GRANT_UNREAD):
            return
        if namespace == HIDDEN:
            assert await namespace_labels._held(cast(Any, None), ORG, "labels") == "unverified"
        e = PermissionError("refused")
        e.unverified = True  # type: ignore[attr-defined]
        raise e

    async def gate_check(self: authz.CachedGate, auth: Any, namespace: str, *a: Any) -> None:
        await check(auth, None, ORG, namespace)

    monkeypatch.setattr(authz, "check_authorized", check)
    monkeypatch.setattr(authz.CachedGate, "_check", gate_check)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        yield bag


async def _code_readers(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app.code_readers import CodeReaders

    assert not await CodeReaders(ORG).reads(HIDDEN)


async def _links_named(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import links_read

    mp.setattr(links_read, "titles", AsyncMock(return_value={}))
    assert await links_read._named(ORG, {(HIDDEN, "doc://a")}) == (set(), {})


async def _consolidate_opened(mp: pytest.MonkeyPatch) -> None:
    from server.identity.app import collection_readers
    from server.knowledge.app import consolidate
    from server.knowledge.store import sources

    other = SimpleNamespace(source_id="s2", namespace=HIDDEN, name="docs")
    mp.setattr(collection_readers, "below", AsyncMock(return_value=[HIDDEN]))
    mp.setattr(sources, "active_sources_in", AsyncMock(return_value=[other]))
    mp.setattr(consolidate, "counts_shown", lambda s: True)
    survivor = SimpleNamespace(org=ORG, namespace="team", source_id="s1")
    assert await consolidate._opened(cast(Any, survivor), set()) == ([], False)


async def _overlap_shown(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import overlap
    from server.knowledge.store import sources

    row = SimpleNamespace(active=True, source_id="s2", namespace=HIDDEN, name="docs")
    mp.setattr(sources, "latest_by_id", AsyncMock(return_value=[row]))
    mp.setattr(overlap, "counts_shown", lambda s: True)
    got = await overlap.shown(
        cast(Any, SimpleNamespace(org=ORG)), {overlap.OVERLAPS_KEY: {"s2": 3}}
    )
    assert got is not None and [(o.namespace, o.name) for o in got] == [("", "")]


async def _composite_cards(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import composites

    found = [(SimpleNamespace(namespace=HIDDEN), None)]
    mp.setattr(composites, "_approved", AsyncMock(return_value=found))
    assert await composites.CompositeCards().cards(ORG, [HIDDEN]) == []


async def _mark_namespaces(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import marks_read

    mp.setattr(marks_read, "current_auth", object)
    assert await marks_read._namespace_reader(ORG)([HIDDEN, "team"]) == ["team"]


async def _code_link_namespaces(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import code_link_reads

    assert await code_link_reads.readable_namespaces(ORG, {HIDDEN, "team"}) == {"team"}


async def _entity_namespaces(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import entity_read

    mp.setattr(entity_read, "current_auth", object)
    assert await entity_read.readable_namespaces(ORG, [HIDDEN, "team"]) == ["team"]


async def _guidance_sources(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import use_guidance

    assert await use_guidance._readable_documents(ORG, HIDDEN, {"doc://a"}) == set()


async def _decision_sources(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import decision_trust

    assert not await decision_trust._reads(ORG, HIDDEN)


async def _out_of_date_slot(mp: pytest.MonkeyPatch) -> None:
    from server.code.app import memory_links
    from server.memory.app import event_ref_reads

    entry = SimpleNamespace(namespace=HIDDEN)
    mp.setattr(memory_links, "entry_for_tag", lambda org, tag: entry)
    assert await event_ref_reads.out_of_date_slot(ORG, "team", repo_tag="repo:r1") is None


async def _kept_count(mp: pytest.MonkeyPatch) -> None:
    from server.auth import reach
    from server.memory.app import kept_count, labels

    mp.setattr(labels, "request_person", lambda: "ana")
    mp.setattr(reach, "narrowed", lambda: False)
    mp.setattr(namespace_labels, "kept_sets", AsyncMock(return_value={HIDDEN: frozenset({1})}))
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await kept_count.kept_count(ORG)


async def _namespace_replacement(mp: pytest.MonkeyPatch) -> None:
    from server.identity.app import namespace_lifecycle

    assert not await namespace_lifecycle.reaches(ORG, HIDDEN, {})


async def _code_refs(mp: pytest.MonkeyPatch) -> None:
    from server.code.app import repo_scope
    from server.identity.app import code_refs

    found = SimpleNamespace(repo_id="r1", code_namespace=HIDDEN)
    mp.setattr(repo_scope, "namespace_repo_tag", lambda org, ns: "")
    mp.setattr(repo_scope, "_repository_of", lambda org, ns, tag: None)
    mp.setattr(repo_scope, "resolve_repository", lambda org, ref: found)
    mp.setattr(repo_scope, "repo_for_namespace", lambda org, ns: object())
    assert await code_refs.readable_repo_ids(ORG, ["r1"]) == frozenset()


async def _tracker_binding(mp: pytest.MonkeyPatch, *, hides_answer: bool) -> None:
    from server.tracker.app import binding
    from server.tracker.domain import namespaces

    mp.setattr(namespaces, "tracker_namespace", lambda org, ns: None)
    assert not await binding._gated(ORG, "code", HIDDEN, hides_answer=hides_answer)


async def _tracker_dupcheck(mp: pytest.MonkeyPatch, *, hides_answer: bool) -> None:
    from server.tracker.app import dupcheck_fanout
    from server.tracker.domain import namespaces

    mp.setattr(namespaces, "tracker_namespace", lambda org, ns: SimpleNamespace(restricted=True))
    assert not await dupcheck_fanout._may_read_tracker(ORG, HIDDEN, {}, hides_answer=hides_answer)


async def _page_drafts(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import drafts, list_living

    mp.setattr(drafts, "open_rows_for", AsyncMock(return_value=[]))
    assert await list_living._page_drafts(ORG, [(HIDDEN, "doc://a")]) == (frozenset(), [])


async def _held_sets(mp: pytest.MonkeyPatch) -> None:
    from server.auth import reach
    from server.knowledge.app import legal_holds

    mp.setattr(reach, "narrowed", lambda: False)
    assert await legal_holds.admin_held_sets(ORG, [HIDDEN]) == {}


async def _deletable_sessions(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import conversations
    from server.knowledge.store import session_lexical

    found = SimpleNamespace(writers={(HIDDEN, "s1"): {"bo"}}, apart={})
    mp.setattr(session_lexical, "session_writers", AsyncMock(return_value=found))
    assert await conversations.deletable_sessions(ORG, {(HIDDEN, "s1")}, ("ana",)) == set()


async def _catalog_viewer(mp: pytest.MonkeyPatch) -> None:
    from server.auth import reach
    from server.knowledge.app import catalog

    mp.setattr(reach, "narrowed", lambda: False)
    assert not (await catalog._viewer(None, ORG, HIDDEN)).namespace_admin


async def _live_leg(mp: pytest.MonkeyPatch) -> None:
    from server.live.app.reach import LiveReach

    assert await LiveReach(ORG, "ana", "p").admits(HIDDEN) is None


async def _decision_roles(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import decision_mirror, decision_trust

    mp.setattr(decision_mirror, "collection_of", AsyncMock(return_value=HIDDEN))
    assert await decision_trust._roles(ORG, [HIDDEN], admin=True) == (set(), set(), False)


_KEPT: dict[str, Callable[[pytest.MonkeyPatch], Awaitable[None]]] = {
    "code_readers": _code_readers,
    "links_named": _links_named,
    "consolidate_opened": _consolidate_opened,
    "overlap_shown": _overlap_shown,
    "composite_cards": _composite_cards,
    "mark_namespaces": _mark_namespaces,
    "code_link_namespaces": _code_link_namespaces,
    "entity_namespaces": _entity_namespaces,
    "decision_sources": _decision_sources,
    "guidance_sources": _guidance_sources,
    "out_of_date_slot": _out_of_date_slot,
    "kept_count": _kept_count,
    "namespace_replacement": _namespace_replacement,
    "code_refs": _code_refs,
    "tracker_binding_named": lambda mp: _tracker_binding(mp, hides_answer=True),
    "tracker_binding_found": lambda mp: _tracker_binding(mp, hides_answer=False),
    "tracker_dupcheck_named": lambda mp: _tracker_dupcheck(mp, hides_answer=True),
    "tracker_dupcheck_found": lambda mp: _tracker_dupcheck(mp, hides_answer=False),
    "page_drafts": _page_drafts,
    "held_sets": _held_sets,
    "deletable_sessions": _deletable_sessions,
    "catalog_viewer": _catalog_viewer,
    "live_leg": _live_leg,
    "decision_roles": _decision_roles,
}


@pytest.mark.parametrize("site", sorted(_KEPT))
async def test_a_label_step_unverified_over_a_served_namespace_marks_through_private_work(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """Fails when the private work a mirrored request runs its page reads in drops the
    label step's mark of a check whose failure left part of the answer out: the ledger
    would count a shortened answer as whole."""
    with private_work():
        await _KEPT[site](monkeypatch)
    assert work.answered_unverified


async def test_a_dependant_s_unverified_label_marks_through_its_caller(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`links_read.derived_into` over a document with a page in a namespace whose label's
    reach could not be read: the page is left out, and the mark of its check reaches the
    request through the private work around the read, kept by the read's own block
    (`item_links_read.uncounted`) rather than by `link_targets.readable_rows`."""
    from server.knowledge.app import copy_freshness, links_read
    from server.knowledge.store import document_links

    doc = ("team", "doc://source")
    pages = [("team", "doc://open"), (HIDDEN, "doc://hidden")]
    edges = [
        {
            "namespace": ns,
            "source_uri": uri,
            "target_namespace": doc[0],
            "target_uri": doc[1],
            "target_revision": 1,
            "state": "live",
        }
        for ns, uri in pages
    ]
    monkeypatch.setattr(document_links, "reverse_keys", AsyncMock(return_value={doc: [object()]}))
    monkeypatch.setattr(document_links, "edges_at", AsyncMock(return_value=edges))
    served = AsyncMock(side_effect=lambda org, ns, uris: list(uris))
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(links_read, "titles", AsyncMock(return_value={pages[0]: "Open"}))
    with private_work():
        got = await links_read.derived_into(ORG, [doc])
    into, more = got[doc]
    assert [(d.namespace, d.source_uri) for d in into] == [pages[0]] and not more
    assert work.answered_unverified


async def test_a_tracker_gate_s_own_mark_for_a_named_tracker_reaches_the_request(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the binding gate's own mark, for a grant it could not verify on a tracker
    the caller named, is dropped by the private work around it: the block that keeps the
    label step's mark keeps it too, as outside private work."""
    from server.tracker.app import binding
    from server.tracker.domain import namespaces

    monkeypatch.setattr(namespaces, "tracker_namespace", lambda org, ns: None)
    with private_work():
        assert not await binding._gated(ORG, "code", GRANT_UNREAD, hides_answer=True)
    assert work.answered_unverified


@pytest.mark.parametrize("home", [HIDDEN, None])
async def test_a_person_s_home_check_leaves_the_request_unmarked_whether_a_home_exists(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, home: str | None
) -> None:
    """`private_notes._asker` under private work: a home in a namespace whose label's
    reach could not be read answers as no home the token reaches, and leaves the request
    unmarked, so the ledger does not tell whether the person has a home."""
    from server.memory.app import private_notes

    monkeypatch.setattr(private_notes, "check_authorized", authz.check_authorized)
    monkeypatch.setattr(private_notes, "current_auth", object)
    monkeypatch.setattr(private_notes, "asking_person", lambda org: "ana")
    monkeypatch.setattr(private_notes, "ready", AsyncMock(return_value=True))
    monkeypatch.setattr(private_notes, "home_of", AsyncMock(return_value=home))
    monkeypatch.setattr(private_notes, "_reaches_new_home", lambda *a: False)
    with private_work():
        assert await private_notes._asker(ORG, "team") is None
    assert not work.answered_unverified


async def _home_check(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import private_notes

    mp.setattr(private_notes, "check_authorized", authz.check_authorized)
    mp.setattr(private_notes, "current_auth", object)
    mp.setattr(private_notes, "asking_person", lambda org: "ana")
    mp.setattr(private_notes, "ready", AsyncMock(return_value=True))
    mp.setattr(private_notes, "home_of", AsyncMock(return_value=HIDDEN))
    assert await private_notes._asker(ORG, "team") is None


async def _mentor_code(mp: pytest.MonkeyPatch) -> None:
    from server.auth import reach
    from server.code.app import repos
    from server.insights.app import mentor

    async def listing(auth: Any, org: str) -> list[str] | None:
        # The listing's gate stops at the label step of a code namespace's label.
        assert await namespace_labels._held(cast(Any, None), org, "labels") == "unverified"
        return None

    mp.setattr(repos, "known_readable_namespaces", listing)
    with reach.bound(reach.for_token(None, ORG)):
        assert await mentor._readable_code(None, ORG) is None


async def _vocabulary_admin(mp: pytest.MonkeyPatch) -> None:
    from server.identity.app import vocabulary

    stale = cast(Any, SimpleNamespace(repo_ids=(), stale_count=1))
    assert not (await vocabulary.reader_view(ORG, HIDDEN, stale)).admin


# The checks whose mark private work drops by design that run in a request's answer block:
# a startup pack's or a search's private notes, a pack's mentor section and its vocabulary.
_DROPPED: dict[str, Callable[[pytest.MonkeyPatch], Awaitable[None]]] = {
    "home_check": _home_check,
    "mentor_code": _mentor_code,
    "vocabulary_admin": _vocabulary_admin,
}


def _answer_block() -> AbstractContextManager[None]:
    """The block a request whose plan binds a mirror runs its answer in."""
    return fail_closed.private_answer()


_PRIVATE: dict[str, Callable[[], AbstractContextManager[object]]] = {
    "private_work": private_work,
    "answer_block": _answer_block,
}


@pytest.mark.parametrize("block", sorted(_PRIVATE))
@pytest.mark.parametrize("site", sorted(_DROPPED))
async def test_a_check_whose_mark_private_work_drops_leaves_the_request_unmarked_there(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, site: str, block: str
) -> None:
    """Fails when the block a request whose plan binds a mirror runs its answer in
    (`fail_closed.private_answer`) carries the mark of a check private work drops by design:
    a person's home check would then mark the request only where a home exists."""
    with _PRIVATE[block]():
        await _DROPPED[site](monkeypatch)
    assert not work.answered_unverified


@pytest.mark.parametrize("site", sorted(_DROPPED))
async def test_a_check_whose_mark_private_work_drops_marks_the_request_outside_it(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """Fails when such a check stops marking a request that runs no private work, which
    counts a label step it could not verify as the server's failure."""
    await _DROPPED[site](monkeypatch)
    assert work.answered_unverified
