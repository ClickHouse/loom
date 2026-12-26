"""A tracker binding on Loom's store, over the documents, facets and links of a code host's
items (`tests/fixtures/tracker_store_corpus.py`), read in process against the suite's
ClickHouse.

The binding is added with `tracker.source.add` and only `store_spec.read_namespaces` beside
a release table, with no external database. `tracker.item`, `.links`, `.release` and
`.answer` then answer from the store: items with their facets, the strong links between
them in contract form (a moved item's link followed through its alias, a lead link no
edge), and release blockers from a facet; a moved item keeps its id. What each caller
reads is its own reach: a namespace it does not view, or that a narrowed audience does not
read, gives no item and no edge, a restricted read namespace's items reach only a
restricted tracker namespace whose audience names their repository, a derived shadow's
item only a reader whose label scope holds its set, a reader a field class is hidden from
in a read namespace it views is served no item, and another org's caller reads the binding
as a namespace nobody configured.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from tests.fixtures import tracker_store_corpus as tsc
from tests.fixtures.tracker_store_corpus import Corpus
from tests.fixtures.tracker_store_corpus import store_loom_corpus as store_loom_corpus
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required")]

NOBODY = "tracker-nobody-configured"
RELEASE = {
    "release_items": {
        "family": "issue",
        "explode": "release",
        "columns": {
            "release_version": "explode",
            "issue_number": "item:number",
            "issue_repo": "item:container",
            "status": "facet:release_status",
            "issue_state": "facet:state|upper",
            "fix_version": "facet:fix_version",
            "updated_at": "item:updated_at",
        },
    }
}


# A source profile whose one facet rule gives the field `customer` the class `customer_id`.
CLASSED = {
    "facets": [
        {
            "id": "customer",
            "field": "customer",
            "type": "keyword",
            "field_class": "customer_id",
            "rule": {
                "kind": "label_map",
                "entries": [{"match": ["cust-acme"], "value": "ACME-7"}],
            },
        }
    ]
}


@dataclass(frozen=True)
class Bound:
    corpus: Corpus
    name: str
    # the standard tracker namespace, and a restricted one whose audience is `REPOS[1]`
    public: str
    private: str
    spec: Any


@pytest.fixture
async def bound(store_loom_corpus: Corpus, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bound]:
    """The corpus bound to a standard and a restricted tracker namespace, added with the
    auth off (the dev posture) on a fleet that runs this build."""
    from server.auth import machines
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_add
    from server.tracker.store.source import reset_cache_for_tests

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)
    corpus = store_loom_corpus
    suffix = secrets.token_hex(3)
    name, public, private = f"code{suffix}", f"tracker-{suffix}", f"tracker-{suffix}-vault"
    set_current_auth(None)
    async with _in_process.stores():
        out = await handle_tracker_source_add(
            TrackerSourceAddInput(
                org=corpus.org,
                name=name,
                store="loom",
                store_spec={"read_namespaces": corpus.read_namespaces, "tables": RELEASE},
                namespaces=[
                    TrackerSourceNamespaceSpec(namespace=public, repos=list(tsc.REPOS)),
                    TrackerSourceNamespaceSpec(
                        namespace=private,
                        repos=list(tsc.REPOS),
                        restricted=True,
                        audience={"containers": [tsc.REPOS[1]]},
                    ),
                ],
            )
        )
        try:
            yield Bound(corpus, name, public, private, out.store_spec)
        finally:
            set_current_auth(None)
            registered = registry_sources.find(corpus.org, name)
            if registered is not None:
                await registry_sources.deactivate_source(registered)
            reset_cache_for_tests()


@contextmanager
def _as(
    corpus: Corpus,
    *namespaces: str,
    holds_shadow: bool = False,
    subject: str | None = None,
    admin: bool = False,
) -> Iterator[None]:
    """Run as `subject` (a reader of its own when None), a viewer of `namespaces` or with
    `admin` their admin, whose label scope reads the shadow's label set when
    `holds_shadow`; no shadow otherwise."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.operations.base import Role

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = holds_shadow and targets is not None and corpus.a in targets
        shadows = {corpus.shadow: (tsc.SHADOW_SET,)} if held else {}
        return LabelScope(targets=targets, shadows=shadows)

    previous = label_scope._loader
    label_scope.install(load)
    set_current_auth(
        AuthInfo(
            subject=subject or f"reader-{secrets.token_hex(3)}@example.com",
            org=corpus.org,
            namespaces=tuple(namespaces),
            roles=(Role.ADMIN if admin else Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(None)
        label_scope._loader = previous


async def _items(org: str, namespace: str, numbers: list[int]) -> Any:
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    return await handlers.handle_tracker_item(
        TrackerItemInput(org=org, namespace=namespace, numbers=numbers)
    )


async def _edges(org: str, namespace: str, *numbers: int) -> set[tuple[str, str, str, str]]:
    """(src_ref, rel_type, dst_ref, direction) of every edge of `numbers`' items."""
    from server.tracker.store.source import TrackerSource

    refs = [tsc.ref(n) for n in numbers]
    rows = await TrackerSource(org, namespace).edges_from(org, namespace, refs)
    return {(e["src_ref"], e["rel_type"], e["dst_ref"], e["direction"]) for e in rows}


async def test_ops_answer_from_the_store_without_external_registration(bound: Bound) -> None:
    from server.tracker.api.models import TrackerAnswerInput, TrackerLinksInput, TrackerReleaseInput
    from server.tracker.app import handlers
    from server.tracker.domain import store_loom
    from server.tracker.domain.item_ids import item_id

    org, ns = bound.corpus.org, bound.public
    # the add stored the code host's defaults beside the release table
    assert bound.spec.kinds == store_loom.GITHUB_FAMILIES
    assert bound.spec.columns == store_loom.GITHUB_COLUMNS
    out = await _items(org, ns, [2, 42, tsc.MOVED, tsc.HIDDEN])
    assert not out.tracker_unavailable and out.unknown == []
    by_number = {i["number"]: i for i in out.items}
    assert by_number[2]["title"] == tsc.title(2)  # the `#<number> ` prefix dropped
    assert by_number[2]["tracker"]["fixed_by"] == [42]
    assert by_number[42]["kind"] == "pr" and by_number[42]["is_merged"]
    assert by_number[42]["tracker"]["fixes"] == [2]
    # the moved issue's fix names its earlier address, which its alias follows
    assert by_number[tsc.MOVED]["tracker"]["fixed_by"] == [tsc.MOVED_FIX]

    from server.tracker.store.source import TrackerSource

    source = TrackerSource(org, ns)
    # an item's id is its host id's, read from the document's materialized column
    ids = {
        r["source_id"]: str(r["id"])
        for r in await source._item_rows("ids", [tsc.ref(2), tsc.ref(42)])
    }
    assert ids == {
        tsc.ref(2): str(item_id("issue", tsc.host_id(2))),
        tsc.ref(42): str(item_id("change", tsc.host_id(42))),
    }
    assert await source.issue_text(org, ns, tsc.HIDDEN) == f"{tsc.title(tsc.HIDDEN)}\n"

    links = await handlers.handle_tracker_links(
        TrackerLinksInput(org=org, namespace=ns, issue_number=2)
    )
    # no pass computes candidates over Loom's store; the record's own links still serve
    assert (links.items, links.verdict) == ([], "not_computed")
    assert links.record == {"status": "served", "numbers": [42]}

    release = await handlers.handle_tracker_release(
        TrackerReleaseInput(org=org, namespace=ns, version="1.1")
    )
    assert not release.tracker_unavailable
    active = sorted(int(b["ref"].split("#")[1]) for b in release.blockers if b["active"])
    # every fourth issue carries the release, and every third is closed
    blocking = [n for n in tsc.ISSUES if n % 4 == 0 and n % 3 != 0]
    assert active == sorted([*blocking, tsc.UNREAD])
    assert release.active_blockers == len(active)

    answer = await handlers.handle_tracker_answer(
        TrackerAnswerInput(org=org, namespace=ns, anchors={"numbers": [2]})
    )
    assert tsc.title(2) in answer.model_dump_json()


async def test_a_moved_issue_keeps_its_id(bound: Bound, ch_client: Any) -> None:
    """An item's id is its host id's, so the issue the host moves keeps it: read at its new
    address it has the id it had before, nothing reads at the earlier one, and the change
    request that fixes it at the earlier address reaches it through the `moved` alias."""
    from server.tracker.domain.item_ids import item_id
    from server.tracker.store.source import TrackerSource

    org, ns = bound.corpus.org, bound.public
    issue, to, fix = 7, 207, 47

    async def ids(n: int) -> list[str]:
        return [str(r["id"]) for r in await TrackerSource(org, ns)._item_rows("ids", [tsc.ref(n)])]

    before = await ids(issue)
    assert before == [str(item_id("issue", tsc.host_id(issue)))]
    tsc.insert(ch_client, tsc.moved_rows(bound.corpus, issue, to))
    assert await ids(to) == before and await ids(issue) == []
    out = await _items(org, ns, [to])
    assert [i["tracker"]["fixed_by"] for i in out.items] == [[fix]]


async def test_the_edges_are_the_strong_links_in_contract_form(bound: Bound) -> None:
    org, ns = bound.corpus.org, bound.public
    assert await _edges(org, ns, 1, 3, 43) == {
        (tsc.ref(1), "fixes", tsc.ref(41), "in"),
        # issue 5's lead link to issue 1 is no edge
        (tsc.ref(1), "duplicate_of", tsc.ref(3), "in"),
        (tsc.ref(3), "duplicate_of", tsc.ref(1), "out"),
        (tsc.ref(3), "fixes", tsc.ref(43), "in"),
        (tsc.ref(43), "fixes", tsc.ref(3), "out"),
        (tsc.ref(43), "backport_of", tsc.ref(63), "in"),
    }


async def test_a_reader_reads_only_the_namespaces_it_views(bound: Bound) -> None:
    corpus = bound.corpus
    org, ns = corpus.org, bound.public
    unread = (tsc.ref(tsc.NAMES_UNREAD), "duplicate_of", tsc.ref(tsc.UNREAD), "in")
    with _as(corpus, ns, corpus.a, corpus.b, corpus.c):
        assert unread in await _edges(org, ns, tsc.NAMES_UNREAD)
        out = await _items(org, ns, [tsc.NAMES_UNREAD, tsc.UNREAD])
        assert out.unknown == []
    with _as(corpus, ns, corpus.a, corpus.b):
        # the item `c` holds is unknown, and the link it states is no edge
        assert unread not in await _edges(org, ns, tsc.NAMES_UNREAD)
        out = await _items(org, ns, [tsc.NAMES_UNREAD, tsc.UNREAD])
        assert out.unknown == [tsc.UNREAD]
        assert corpus.canary not in out.model_dump_json()
    with _as(corpus, ns, corpus.a):
        out = await _items(org, ns, [2, 1])
        assert [i["number"] for i in out.items] == [2] and out.unknown == [1]


async def test_a_narrowed_audience_reads_only_its_namespaces(
    bound: Bound, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegated token that views every read namespace, narrowed to an audience that
    reads `a` and `b` alone, reads nothing of `c`: its item is unknown, the link it states
    is no edge, and no answer holds its text."""
    from server.auth import reach

    corpus = bound.corpus
    org, ns = corpus.org, bound.public
    readable = frozenset({ns, corpus.a, corpus.b})

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return readable

    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    audience = reach.Audience("group", name="triage", sent="group:triage")
    narrowed = reach.Reach(org=org, mode="delegated", person="dana", audience=audience)
    unread = (tsc.ref(tsc.NAMES_UNREAD), "duplicate_of", tsc.ref(tsc.UNREAD), "in")
    with _as(corpus, ns, corpus.a, corpus.b, corpus.c), reach.bound(narrowed):
        out = await _items(org, ns, [tsc.NAMES_UNREAD, tsc.UNREAD])
        edges = await _edges(org, ns, tsc.NAMES_UNREAD)
        assert corpus.c in reach.withheld_namespaces()
    assert [i["number"] for i in out.items] == [tsc.NAMES_UNREAD]
    assert out.unknown == [tsc.UNREAD]
    assert unread not in edges
    for answer in (out.model_dump_json(), json.dumps(sorted(edges))):
        assert corpus.canary not in answer and tsc.title(tsc.UNREAD) not in answer


async def test_a_shadow_item_reaches_only_a_holder_of_its_label_set(bound: Bound) -> None:
    corpus = bound.corpus
    org, ns = corpus.org, bound.public
    with _as(corpus, ns, corpus.a, holds_shadow=True):
        out = await _items(org, ns, [tsc.DERIVED])
        assert [i["number"] for i in out.items] == [tsc.DERIVED]
    with _as(corpus, ns, corpus.a):
        out = await _items(org, ns, [tsc.DERIVED])
        assert out.items == [] and out.unknown == [tsc.DERIVED]


async def test_a_restricted_read_namespace_serves_only_its_audience(
    bound: Bound, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`b`, which the directory classifies restricted, holds private items: a standard
    tracker namespace never serves them, a restricted one whose audience names their
    repository does, to a caller who reads `b`. The directory's classification is given,
    as its own suite reads it."""
    from server.identity.app import namespace_classification

    corpus = bound.corpus
    restricted = {corpus.b, bound.private}

    async def is_restricted(org: str, namespace: str) -> bool:
        return namespace in restricted

    monkeypatch.setattr(namespace_classification, "is_restricted", is_restricted)
    standard = await _items(corpus.org, bound.public, [1, 2])
    assert [i["number"] for i in standard.items] == [2] and standard.unknown == [1]
    # issue 1's fix is in `b` too: a standard namespace sees no edge of it
    assert await _edges(corpus.org, bound.public, 41) == set()
    private = await _items(corpus.org, bound.private, [1, 2])
    assert sorted(i["number"] for i in private.items) == [1, 2]
    assert (tsc.ref(1), "fixes", tsc.ref(41), "in") in await _edges(corpus.org, bound.private, 1)


async def test_a_reader_a_field_class_is_hidden_from_is_served_no_item(
    bound: Bound, ch_client: Any
) -> None:
    """A source of `a` classes a facet field. A viewer of `a` whose grant there leaves the
    class out is served no item of the binding, whichever read namespace holds it, and no
    title; once a grant on `a` lists the class the same reader reads the items; a reader
    who views `b` alone reads its items throughout.

    A defect this fails on: a read that serves a row of the binding to a request the class
    is hidden from, a refusal that reaches a reader who does not view the declaring
    namespace, and a grant's class the read does not honour."""
    from server.identity.api.models_grants import GrantsCreateInput
    from server.identity.app import grants
    from server.knowledge.app import field_masking, source_profile
    from server.knowledge.domain.source_profile import SourceProfile
    from server.knowledge.store import sources as sources_store
    from tests.integration._sources import seed_source

    corpus = bound.corpus
    org, ns = corpus.org, bound.public
    reader = f"reader-{secrets.token_hex(3)}@example.com"
    seed_source(ch_client, org, corpus.a, "tickets")
    src = await sources_store.get_source(org, corpus.a, "tickets")
    assert src is not None
    with _as(corpus, corpus.a, subject="owner@example.com", admin=True):
        await source_profile.apply(src, SourceProfile.model_validate(CLASSED))
    with _as(corpus, ns, corpus.a, subject=reader):
        masking = await field_masking.masking_for(org, [corpus.a])
        assert masking.hidden == {corpus.a: {"customer": "customer_id"}}
        out = await _items(org, ns, [2])
    assert out.tracker_unavailable and out.items == []
    assert tsc.title(2) not in out.model_dump_json()
    assert corpus.canary not in out.model_dump_json()
    with _as(corpus, ns, corpus.b):
        out = await _items(org, ns, [1])
        assert [i["number"] for i in out.items] == [1] and not out.tracker_unavailable
    with _as(corpus, corpus.a, subject="owner@example.com", admin=True):
        await grants.handle_grants_create(
            GrantsCreateInput(
                org=org,
                namespace=corpus.a,
                subject=reader,
                role="viewer",
                field_classes=["customer_id"],
            )
        )
    with _as(corpus, ns, corpus.a, subject=reader):
        out = await _items(org, ns, [2])
    assert not out.tracker_unavailable
    assert [(i["number"], i["title"]) for i in out.items] == [(2, tsc.title(2))]
    with _as(corpus, ns, corpus.b):
        out = await _items(org, ns, [1])
        assert [i["number"] for i in out.items] == [1]


async def test_another_orgs_caller_reads_the_binding_as_one_nobody_configured(
    bound: Bound,
) -> None:
    from server.core.errors import LoomServerError

    other = unique_org("tracker-loom-other")

    async def answer(ns: str) -> tuple[str, ...]:
        try:
            out = await _items(other, ns, [2])
        except LoomServerError as e:
            detail = e.to_detail()
            return ("refused", detail["code"], detail["message"].replace(ns, "NS"))
        return ("answered", out.model_dump_json().replace(ns, "NS"))

    assert await answer(bound.public) == await answer(NOBODY)
    assert tsc.title(2) not in json.dumps(await answer(bound.public))
