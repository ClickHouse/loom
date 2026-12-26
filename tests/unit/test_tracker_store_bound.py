"""On a binding on Loom's store, a reader's statement that selects items by ref, by release
version or by component reads only those items: it carries a bound, which `rewrite`
renders into the projection as the items' addresses or the facet value's driving set.
Only the list statements named here read a whole projection, no reader that follows an
item's links reads the `edges` projection (those take the items' own links), and no
reader searches the text of every item: the similar legs and their vocabulary, the error
names, the open issues that name a function and the change requests that state a cause
read nothing there. The embedding and links workers' reads, which do, never run on such a
binding."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from server.settings import settings
from server.tracker.domain import store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl
from tests.unit._tracker_statements import CALLS, READER_CALLS

REF = f"{tl.REPO}#7"
SPEC = store_loom.filled(
    store_loom.StoreSpec.model_validate(
        {
            "read_namespaces": ["team"],
            "columns": {**store_loom.GITHUB_COLUMNS, "primary_component": "component"},
            "tables": {
                "release_items": {
                    "family": "issue",
                    "explode": "release",
                    "columns": {
                        "release_version": "explode",
                        "issue_number": "item:number",
                        "issue_repo": "item:container",
                        "status": "facet:release_status",
                        "issue_state": "facet:state|upper",
                    },
                }
            },
        }
    )
)
# The statements that read a whole item projection: lists that name no item (the embedding
# and links workers' among them), and the vector leg, which ranks every other item against
# the one it names.
WHOLE = {
    "backport_wanted",
    "backports_of",
    "changelog",
    "component_dirs",
    "count:github_issues",
    "count:github_prs",
    "duplicate_gold",
    "duplicate_negatives",
    "embed_items",
    "embed_keys",
    "embed_upstream",
    "fingerprint_issues",
    "flaky",
    "link_issues",
    "link_pr_candidates",
    "links_totals",
    "links_vocab",
    "person_issues",
    "person_merged",
    "pr_outcomes",
    "prs_prefix",
    "prs_touching",
    "prs_touching_paths",
    "severity_board",
    "similar_vector",
    "window_prs",
}
# The readers that follow an item's links, with arguments that name an item of the binding.
EDGE_READERS: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {
    "edges_from": (([REF],), {}),
    "duplicates_of": ((), {"number": 7}),
    "fix_prs_of_issue": ((7,), {}),
    "fix_prs_of_issues": (([(tl.REPO, 7)],), {}),
    "release_blockers_with_fixes": ((), {"version": "26.1"}),
}
# The readers that search item text, each of which would scan every item's body.
TEXT_SEARCHES = (
    "cause_statements",
    "error_name_codes",
    "open_issues_naming",
    "similar_frames",
    "similar_lexical",
    "token_stats",
)
_BY_REFS = re.compile(r"source_id IN \{refs:Array\(String\)\}")
_NOT_BY_REFS = re.compile(r"NOT IN \{refs:Array\(String\)\}")
_BY_VALUE = re.compile(r"(release_version = \{v:String\}|primary_component = \{component:String\})")
_DOCUMENTS = "FROM loom.documents FINAL"


def _addresses(params: dict[str, Any]) -> list[str]:
    """The item addresses a statement's refs bound names, of every family it reads."""
    return [a for k, v in params.items() if k.startswith("lg_") and k.endswith("_bound") for a in v]


def _items(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A row for each statement that names refs or a release, so a reader's next
    statement runs."""
    refs = params.get("refs") or ([] if "v" not in params else [REF])
    return [
        {"source_id": r, "sid": r, "id": "00000000-0000-0000-0000-000000000007", "number": 7}
        for r in refs[:1]
    ]


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> tl.LoomGate:
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True})
    edge = {
        "src_kind": "github_issue",
        "src_ref": REF,
        "rel_type": "fixes",
        "dst_kind": "github_pr",
        "dst_ref": f"{tl.REPO}#9",
        "direction": "in",
        "observed_at": datetime(2026, 9, 1),
    }
    return tl.install(monkeypatch, tl.LoomGate(respond=_items, edge_rows=[edge]))


async def _run(reader: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    with contextlib.suppress(TrackerUnavailable):
        source = TrackerSource(tl.ORG, tl.NAMESPACE)
        await getattr(source, reader)(tl.ORG, tl.NAMESPACE, *args, **kwargs)


async def _run_all() -> None:
    for reader, (args, kwargs) in [*CALLS, *EDGE_READERS.items()]:
        await _run(reader, args, kwargs)


async def test_a_statement_that_names_its_items_reads_only_them(gate) -> None:
    await _run_all()
    unbound = set()
    for s in gate.statements:
        if _BY_REFS.search(s.sql) and not _NOT_BY_REFS.search(s.sql):
            if not _addresses(s.params):
                unbound.add(s.tag)
        elif _BY_VALUE.search(s.sql) and _DOCUMENTS in s.sql and "lg_bv" not in s.params:
            unbound.add(s.tag)
    assert unbound == set()
    assert {"items_issues", "issue_text", "release", "open_issues"} <= {
        s.tag for s in gate.statements if _addresses(s.params) or "lg_bv" in s.params
    }


async def test_only_the_named_list_statements_read_a_whole_projection(gate) -> None:
    await _run_all()
    whole = {
        s.tag
        for s in gate.statements
        if _DOCUMENTS in s.sql and not _addresses(s.params) and "lg_bv" not in s.params
    }
    assert whole <= WHOLE, sorted(whole - WHOLE)


@pytest.mark.parametrize("reader", sorted(EDGE_READERS))
async def test_a_reader_that_follows_links_reads_the_items_own(gate, reader: str) -> None:
    await _run(reader, *EDGE_READERS[reader])
    assert gate.edge_calls, reader
    assert not any("FROM loom.item_links" in s.sql for s in gate.statements), reader


def _bound_parts(gate: tl.LoomGate, tag: str) -> list[int]:
    """The number of refs each `tag` statement's bound names, smallest first: each names
    the addresses of the one family it reads."""
    return sorted(len(_addresses(s.params)) for s in gate.statements if s.tag == tag)


def _bound_rows(keep: Callable[[str], bool]) -> tl.Respond:
    """A row for each item a statement's bound names whose ref `keep` keeps, of the
    family the statement reads: what the bound projection answers."""

    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        family = "issue" if "'issue' AS" in sql else "change"
        kind = "issue" if family == "issue" else "pr"
        rows = []
        for address in _addresses(params):
            found = store_loom.ref_of_address(SPEC, address)
            if found is not None and found[0] == family and keep(ref := found[1]):
                n = int(ref.rpartition("#")[2])
                rows.append({"kind": kind, "source_id": ref, "number": n, "pr_number": n})
        return rows

    return respond


async def test_far_ends_past_a_bound_s_size_are_read_in_bound_parts(gate) -> None:
    """An issue fixed by more changes than one bound names reads them in parts, each
    bound, never the whole projection, and answers every part's changes."""
    many = store_loom.BOUND_REFS_MAX + 10
    gate.edge_rows = [
        {**gate.edge_rows[0], "dst_ref": f"{tl.REPO}#{1000 + n}"} for n in range(many)
    ]
    gate.respond = _bound_rows(lambda ref: True)
    source = TrackerSource(tl.ORG, tl.NAMESPACE)
    fixes = await source.fix_prs_of_issues(tl.ORG, tl.NAMESPACE, [(tl.REPO, 7)])
    assert _bound_parts(gate, "issue_fixes") == [10, store_loom.BOUND_REFS_MAX]
    assert sorted(p["pr_number"] for p in fixes[(tl.REPO, 7)]) == list(range(1000, 1000 + many))


async def test_numbers_over_many_repositories_are_read_in_bound_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """64 numbers over 16 repositories name more refs than one bound: the issue and the
    change reads each run in bound parts that name every ref, never the whole projection,
    and the answer holds the rows of every part."""
    repos = [f"acme/widgets{r:02d}" for r in range(16)]
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC, repos=repos))
    tl.reach(monkeypatch, {"team": True})
    # one issue per repository, numbered after it, so each number has one row
    held = {f"{repo}#{i + 1}" for i, repo in enumerate(repos)}
    gate = tl.install(monkeypatch, tl.LoomGate(respond=_bound_rows(held.__contains__)))
    numbers = list(range(1, 65))
    rows = await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, numbers)
    for tag in ("items_issues", "items_prs"):
        parts = _bound_parts(gate, tag)
        assert sum(parts) == len(repos) * len(numbers), tag
        assert max(parts) <= store_loom.BOUND_REFS_MAX, tag
    assert {n: r["repo"] for n, r in rows.items()} == {i + 1: repo for i, repo in enumerate(repos)}


def _searching(monkeypatch: pytest.MonkeyPatch, *hits: dict[str, Any]) -> None:
    """Loom's search, answering `hits` in its knowledge section."""
    from server.memory.api.models_loom_search import SearchOutput
    from server.memory.app.loom_search import handler

    async def handle_search(request: Any) -> SearchOutput:
        return SearchOutput.model_construct(knowledge={"results": list(hits)}, coverage=None)

    monkeypatch.setattr(handler, "handle_search", handle_search)


async def test_similar_items_come_from_loom_s_search_alone(
    monkeypatch: pytest.MonkeyPatch, gate
) -> None:
    """No worker indexes a binding on Loom's store, and the tracker's text legs would scan
    every body: `tracker.similar` answers from Loom's search alone, and its every read of
    the documents (the query item, its hits) is bound to the items it names."""
    from server.tracker.api.models import TrackerSimilarInput
    from server.tracker.app.similar import handle_tracker_similar

    _searching(monkeypatch, {"source_uri": f"github://{tl.REPO}/issues/9", "namespace": "team"})
    out = await handle_tracker_similar(
        TrackerSimilarInput(org=tl.ORG, namespace=tl.NAMESPACE, text="widget crash", issue_number=7)
    )
    assert set(out.legs) == {"search"} and not out.tracker_unavailable
    read = [s for s in gate.statements if _DOCUMENTS in s.sql]
    assert {s.tag for s in read} == {"similar_item_issue", "similar_item_pr", "similar_mentions"}
    assert all(_addresses(s.params) for s in read)


async def test_similar_items_answer_unavailable_with_tracker_reads_off(
    monkeypatch: pytest.MonkeyPatch, gate
) -> None:
    """The kill switch holds for a binding on Loom's store as for any: every leg answers
    `tracker_unavailable`, and nothing is read."""
    from server.tracker.api.models import TrackerSimilarInput
    from server.tracker.app.similar import handle_tracker_similar

    monkeypatch.setattr(settings, "tracker_live_serve", False)
    out = await handle_tracker_similar(
        TrackerSimilarInput(org=tl.ORG, namespace=tl.NAMESPACE, text="widget crash", issue_number=7)
    )
    assert out.items == [] and out.tracker_unavailable
    assert out.legs and set(out.legs.values()) == {"tracker_unavailable"}
    assert gate.statements == [] and gate.edge_calls == []


async def test_a_binding_another_process_registered_is_read_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing from this process's snapshot, the binding is looked up after the refresh a
    read's admission makes: `tracker.similar`, and the store check `tracker.links` makes,
    see it as a binding on Loom's store, whose similar items are Loom's search's, with no
    read of the tracker's own."""
    from server.tracker.api.models import TrackerSimilarInput
    from server.tracker.app import registry_sources
    from server.tracker.app.similar import handle_tracker_similar
    from server.tracker.app.source import tracker_source

    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True})
    registry_sources.reset_for_tests()  # registered by another process: not seen here yet

    class _Refreshing(tl.LoomGate):
        async def refresh_sources(self) -> None:
            registry_sources.reset_for_tests([tl.loom_row(spec=SPEC)])

    gate = tl.install(monkeypatch, _Refreshing())
    _searching(monkeypatch)
    try:
        out = await handle_tracker_similar(
            TrackerSimilarInput(org=tl.ORG, namespace=tl.NAMESPACE, text="widget crash")
        )
        assert out.legs == {"search": "empty"}
        assert gate.statements == [] and gate.edge_calls == []
        registry_sources.reset_for_tests()
        assert await tracker_source(tl.ORG, tl.NAMESPACE).reads_loom()
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.parametrize("reader", TEXT_SEARCHES)
async def test_a_reader_that_searches_item_text_reads_nothing(gate, reader: str) -> None:
    args, kwargs = READER_CALLS[reader]
    source = TrackerSource(tl.ORG, tl.NAMESPACE)
    assert not await getattr(source, reader)(tl.ORG, tl.NAMESPACE, *args, **kwargs)
    assert gate.statements == [], reader
