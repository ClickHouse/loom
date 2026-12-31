"""The gate's label step marks the answer the server's when it could not read the caller's
reach on a label's namespace (`namespace_labels._held`). A check over a namespace the
caller is served, whose failure leaves part of the answer out, keeps that mark through
the private work a request with a mirror runs its page reads in
(`fail_closed.keeping_unverified`). A check over the namespace of a row a read found
past rows the caller may not read leaves it dropped there, so the request's mark never
depends on whether such a row exists."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, namespace_labels
from server.core import request_work
from server.core.diagnostics import private_work

ORG = "acme"
# The namespace whose label's reach could not be read.
HIDDEN = "hidden"


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Iterator[request_work.RequestWork]:
    """A request whose every check of `HIDDEN` stops at a label step that could not read
    the caller's reach on the label's namespace, and admits any other namespace."""
    monkeypatch.setattr(namespace_labels, "_caller_reads", AsyncMock(return_value=None))

    async def check(*a: Any, **k: Any) -> None:
        namespace = k.get("namespace", a[3] if len(a) > 3 else "")
        if namespace != HIDDEN:
            return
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


async def _mark_namespaces(mp: pytest.MonkeyPatch, *, auth: object) -> None:
    from server.knowledge.app import marks_read

    mp.setattr(marks_read, "current_auth", lambda: auth)
    assert await marks_read._namespace_reader(ORG)([HIDDEN, "team"]) == ["team"]


async def _code_link_namespaces(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import code_link_reads

    assert await code_link_reads.readable_namespaces(ORG, {HIDDEN, "team"}) == {"team"}


async def _entity_namespaces(mp: pytest.MonkeyPatch) -> None:
    from server.memory.app import entity_read

    mp.setattr(entity_read, "current_auth", object)
    assert await entity_read.readable_namespaces(ORG, [HIDDEN, "team"]) == ["team"]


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
    "mark_namespaces_gate": lambda mp: _mark_namespaces(mp, auth=object()),
    "mark_namespaces_auth_off": lambda mp: _mark_namespaces(mp, auth=None),
    "code_link_namespaces": _code_link_namespaces,
    "entity_namespaces": _entity_namespaces,
    "decision_sources": _decision_sources,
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


@pytest.mark.parametrize("hidden_row", [True, False])
async def test_a_found_row_check_leaves_the_request_unmarked_whether_the_row_exists(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, hidden_row: bool
) -> None:
    """`link_targets.readable_rows` over rows a read found: a row in a namespace whose
    label's reach could not be read answers as no row, and leaves the request unmarked
    under private work, so neither tells whether such a row exists."""
    from server.knowledge.app import copy_freshness, link_targets

    served = AsyncMock(side_effect=lambda org, ns, uris: list(uris))
    monkeypatch.setattr(copy_freshness, "served", served)
    found = {("team", "doc://a"), *([(HIDDEN, "doc://b")] if hidden_row else [])}
    with private_work():
        got = await link_targets.readable_rows(ORG, found)
    assert got == {("team", "doc://a")}
    assert not work.answered_unverified
