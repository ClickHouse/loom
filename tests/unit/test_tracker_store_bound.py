"""On a binding on Loom's store, a reader's statement that selects items by ref, by release
version or by component reads only those items: it carries a bound, which `rewrite`
renders into the projection as the items' addresses or the facet value's driving set.
Only the list statements named here read a whole projection, no reader that follows an
item's links reads the `edges` projection (those take the items' own links), and no
reader searches the text of every item: the similar legs and their vocabulary, the error
names, the open issues that name a function and the change requests that state a cause
read nothing there. The embedding and links workers' reads, which do, never run on such a
binding, and a duplicate check's vector leg embeds nothing and reads no vector there. A
duplicate check of a request the binding refuses answers before any leg and reads nothing."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from server.core.field_classes import Declaration
from server.observability import degradations
from server.settings import settings
from server.tracker.app import registry_sources
from server.tracker.domain import store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.sources import DbSource
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl
from tests.unit._field_class_world import classed_world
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


async def test_build_history_uses_the_spelling_of_the_bound_store(monkeypatch) -> None:
    spec = store_loom.filled(
        store_loom.StoreSpec.model_validate(
            {
                "read_namespaces": ["team"],
                "tables": {
                    "version_history": {"family": "change", "columns": {"repo": "item:container"}}
                },
            }
        )
    )
    tl.bind(monkeypatch, tl.loom_row(spec=spec))
    tl.reach(monkeypatch, {"team": True})
    gate = tl.install(monkeypatch, tl.LoomGate())
    source = TrackerSource(tl.ORG, tl.NAMESPACE)
    await source.builds_naming(tl.ORG, tl.NAMESPACE, "abc1234", repo="Acme/Widgets")
    await source.builds_after(tl.ORG, tl.NAMESPACE, datetime(2026, 9, 1), repo="Acme/Widgets")
    assert [s.params["repo"] for s in gate.statements] == [tl.REPO, tl.REPO]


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
    from server.tracker.app.similar import handle_tracker_similar
    from server.tracker.app.source import tracker_source

    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True})
    registry_sources.reset_for_tests()  # registered by another process: not seen here yet
    gate = _Registering(finds_at=1)
    tl.install(monkeypatch, gate)
    _searching(monkeypatch)
    try:
        out = await handle_tracker_similar(
            TrackerSimilarInput(org=tl.ORG, namespace=tl.NAMESPACE, text="widget crash")
        )
        assert out.legs == {"search": "empty"}
        assert gate.look_ups == 1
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


DRAFT = {"title": "widget crash on save", "body": "it crashes"}
PASSED_AT = datetime(2026, 9, 1)
# The rows a scan of the tracker's vector index answers for the binding's namespace.
INDEXED = [
    {
        "kind": "issue",
        "number": n,
        "source_id": f"{tl.REPO}#{n}",
        "component": "",
        "is_open": True,
        "created_at": PASSED_AT,
        "distance": n / 1000,
    }
    for n in range(101, 107)
]


def _changed_since(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One item of the binding changed since the embedding pass's cursor, for the statement
    that reads by it."""
    if "since" not in params:
        return []
    return [{"source_id": REF, "title": "widget hangs", "body": "on save", "updated_at": PASSED_AT}]


@dataclass
class _Registering(tl.LoomGate):
    """A gate whose registry another process writes: each refresh is counted in `look_ups`,
    and from refresh `finds_at` on (never while it is 0) this process's snapshot holds the
    binding on Loom's store."""

    finds_at: int = 0
    look_ups: int = 0

    async def refresh_sources(self) -> None:
        self.look_ups += 1
        if self.finds_at and self.look_ups >= self.finds_at:
            registry_sources.reset_for_tests([tl.loom_row(spec=SPEC)])


class _Index:
    """The tracker's vector index: a scan answers `rows`; each call's name and each row
    written is kept."""

    def __init__(self, rows: Sequence[dict[str, Any]]) -> None:
        self.rows = list(rows)
        self.calls: list[str] = []
        self.inserted: list[dict[str, Any]] = []

    async def nearest(self, org: str, ns: str, **scan: Any) -> list[dict[str, Any]]:
        self.calls.append("nearest")
        return list(self.rows)

    async def stored_vector(self, org: str, ns: str, kind: str, number: int) -> None:
        self.calls.append("stored_vector")

    async def namespace_stats(self, org: str, ns: str) -> dict[str, Any]:
        self.calls.append("namespace_stats")
        return {"live": len(self.rows), "dead": 0, "last_updated": None, "dims": []}

    async def stored_digests(
        self, org: str, ns: str, kind: str, numbers: list[int]
    ) -> dict[tuple[str, int], tuple[str, str]]:
        self.calls.append("stored_digests")
        return {}

    async def insert_rows(self, rows: list[dict[str, Any]]) -> None:
        self.calls.append("insert_rows")
        self.inserted.extend(rows)


class _Embedder:
    """An embedder that keeps each text it is given."""

    model_name, dim = "fake-ngram-8", 8

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.texts.append(text)
        return [0.25] * self.dim

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.5] * self.dim for _ in texts]


class _Cursor:
    """The embedding pass's cursor, `at` for every kind (None where the pass never ran),
    keeping each read."""

    def __init__(self, at: datetime | None) -> None:
        self.at = at
        self.reads: list[str] = []

    async def get(self, org: str, ns: str, kind: str) -> datetime | None:
        self.reads.append(kind)
        return self.at


@dataclass
class _VectorWorld:
    """A binding on Loom's store, beside what the vector leg of a binding on an external
    database reads and writes: the index, the embedder and the pass's cursor. `fits` keeps
    the `(org, namespace)` of each read of the fit, which a check makes once its legs have
    answered."""

    gate: tl.LoomGate
    index: _Index
    embedder: _Embedder
    cursor: _Cursor
    notes: list[str] = field(default_factory=list)
    fits: list[tuple[str, str]] = field(default_factory=list)

    def reached(self) -> list[Any]:
        """Each call of the index, each text embedded, each cursor read, each row written."""
        return [*self.index.calls, *self.embedder.texts, *self.cursor.reads, *self.index.inserted]

    async def check(self, issue_number: int = 0, *, related_prs: bool = True) -> dict[str, Any]:
        """The duplicate check of `DRAFT`, filed as the item `issue_number` when one is
        given, with its clock readings left out: each leg's `ms`, and the values of
        `query.timings_ms`, whose keys stay, where the reply's `query` holds them. The
        request's notes are kept in `notes`. Every background catch-up is awaited first, so
        the calls kept are all the calls made. `related_prs` off leaves the related change
        request search out: a check addresses a namespace the snapshot lacks as a code
        namespace, and that search then runs over it."""
        from server.tracker.api.models import TrackerDuplicateCheckInput
        from server.tracker.app import dupcheck
        from server.tracker.app import similar as tsim

        degradations.begin()
        out = await dupcheck.handle_tracker_duplicate_check(
            TrackerDuplicateCheckInput(
                org=tl.ORG,
                namespace=tl.NAMESPACE,
                issue_number=issue_number,
                related_prs=related_prs,
                **DRAFT,
            )
        )
        await asyncio.gather(*tsim._BACKGROUND)
        self.notes = degradations.current()
        reply = out.model_dump()
        if "timings_ms" in reply["query"]:
            reply["query"]["timings_ms"] = sorted(reply["query"]["timings_ms"])
        for row in reply["leg_status"]:
            del row["ms"]
        return reply


def _vector_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    views: Mapping[str, bool | None] = {"team": True},
    rows: Sequence[dict[str, Any]] = (),
    cursor: datetime | None = None,
    hidden: Sequence[Declaration] = (),
    binding: DbSource | None = None,
    classified: Sequence[str] = (),
    respond: tl.Respond = _changed_since,
) -> _VectorWorld:
    """The default binding, or `binding`, read by a caller with the view verdicts `views`
    (and, with `hidden`, declared field classes the request reads none of), under a
    duplicate check with its vector leg on, no fit, and the judge and the rerank off: the
    index holds `rows`, the embedding pass left `cursor`, the directory classifies the
    tracker namespaces `classified` restricted, and `respond` answers the statements."""
    from server.tracker.app import dupcheck, embed_index
    from server.tracker.app import similar as tsim

    # a fresh rows cache too: each world sends its own statements
    tl.bind(monkeypatch, *([binding] if binding is not None else []))
    tl.reach(monkeypatch, views)
    if hidden:
        classed_world(monkeypatch, hidden)
    world = _VectorWorld(
        tl.install(monkeypatch, tl.LoomGate(respond=respond, restricted=set(classified))),
        _Index(rows),
        _Embedder(),
        _Cursor(cursor),
    )

    async def no_fit(org: str, ns: str) -> None:
        world.fits.append((org, ns))

    async def embed_many(emb: _Embedder, texts: list[str]) -> list[list[float]]:
        return await emb.embed_many(texts)

    monkeypatch.setattr(tsim, "_embed_repo", lambda: world.index)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: world.embedder)
    monkeypatch.setattr(embed_index, "embed_many", embed_many)
    monkeypatch.setattr(embed_index, "cursor_state", lambda code_repo=None: world.cursor)
    monkeypatch.setattr(dupcheck, "cached_fit", no_fit)
    monkeypatch.setattr(settings, "tracker_similar_vector_leg", True)
    monkeypatch.setattr(settings, "tracker_dupcheck_judge_enabled", False)
    monkeypatch.setattr(settings, "tracker_dupcheck_rerank_enabled", False)
    return world


async def test_a_duplicate_check_s_vector_leg_answers_not_computed_and_embeds_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No pass embeds a binding on Loom's store: the vector leg of its duplicate check
    answers `not_computed`, and for that answer the draft is not embedded, the catch-up
    does not run, the pass's cursor is not read and no row of the index is read or
    written."""
    world = _vector_world(monkeypatch)
    reply = await world.check()
    assert reply["legs"] == {
        "fields": "served",
        "lexical": "empty",
        "frames": "skipped",
        "mentions": "skipped",
        "vector": "not_computed",
    }
    vector = next(row for row in reply["leg_status"] if row["name"] == "vector")
    assert (vector["status"], vector["reason"]) == ("skipped", "not_computed")
    query = reply["query"]
    assert query["legs_top"] == {}
    assert not {"fresh_items", "fresh_left_to_pass", "fresh_pending"} & set(query)
    assert not {"vector_query", "vector_scan", "vector_catch_up"} & set(query["timings_ms"])
    assert world.reached() == []
    # the duplicate map's read is the request's one statement: the leg sends none
    assert [s.tag for s in world.gate.statements] == ["duplicate_gold"]
    # what the request reads of the binding is built once, for the check and the map
    assert len(world.gate.scopes) == 1


def _unavailable(reason: str, message: str) -> dict[str, Any]:
    """The whole reply of a duplicate check whose tracker cannot serve, as
    `_VectorWorld.check` gives it: no item, no query, and every leg down under `reason`
    and its `message`."""
    from server.tracker.api.models import TrackerDuplicateCheckOutput
    from server.tracker.app import dupcheck_answer

    return {
        **TrackerDuplicateCheckOutput().model_dump(),
        "epistemic": "unavailable",
        "tracker_unavailable": True,
        "thresholds": dupcheck_answer.thresholds(),
        "legs": {
            "fields": "tracker_unavailable",
            "frames": "tracker_unavailable",
            "lexical": "tracker_unavailable",
            "mentions": "tracker_unavailable",
            "vector": "tracker_unavailable",
        },
        "leg_status": [
            {
                "name": name,
                "status": "degraded",
                "reason": reason,
                "message": message,
                "retried": False,
                "cause": reason,
                "namespace": tl.NAMESPACE,
            }
            for name in ("lexical", "frames", "mentions", "vector", "fix_path")
        ],
    }


@pytest.mark.parametrize(
    ("binding", "classified", "reason", "message"),
    [
        pytest.param(
            tl.loom_row(restricted=True),
            [tl.NAMESPACE],
            "unavailable",
            "the tracker source did not answer",
            id="no_audience",
        ),
        pytest.param(
            tl.loom_row(raw_spec='{"read_namespaces": []}'),
            [],
            "unavailable",
            "the tracker source did not answer",
            id="spec_does_not_parse",
        ),
        # restricted by its configuration alone: the directory does not classify it so
        pytest.param(
            tl.loom_row(restricted=True),
            [],
            "unconfigured",
            "the tracker namespace is not configured to serve this read",
            id="classification_disagrees",
        ),
    ],
)
async def test_a_binding_admission_refuses_is_answered_unavailable_before_any_leg(
    monkeypatch: pytest.MonkeyPatch,
    binding: DbSource,
    classified: list[str],
    reason: str,
    message: str,
) -> None:
    """A duplicate check asks what the request reads of the binding before its legs, and
    that admits the binding: one admission refuses answers as a tracker that cannot serve,
    every leg down under the reason and message of its refusal. The vector leg admits the
    binding as a read does, so asked alone it raises the refusal and answers nothing. In
    both, no fit is read, nothing is embedded and no row or cursor of the index is read or
    written."""
    from server.tracker.api.models import TrackerDuplicateCheckInput
    from server.tracker.app import similar as tsim

    world = _vector_world(
        monkeypatch, binding=binding, classified=classified, rows=INDEXED, cursor=PASSED_AT
    )
    assert await world.check() == _unavailable(reason, message)
    assert world.notes == []
    draft = TrackerDuplicateCheckInput(org=tl.ORG, namespace=tl.NAMESPACE, **DRAFT)
    status: dict[str, str] = {}
    with pytest.raises(TrackerUnavailable):
        await tsim._similar_vector_leg(
            TrackerSource(tl.ORG, tl.NAMESPACE), draft, None, None, ["issue"], None, status, {}
        )
    assert status == {}
    assert world.reached() == [] and world.fits == []
    assert world.gate.statements == [] and world.gate.scopes == []


def _filed(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The filed issue `REF`, which carries an upstream embedding, for the statement that
    reads an issue's own fields; for every other statement, what `_changed_since` answers."""
    if "has_embedding" in sql and "'issue' AS kind" in sql:
        return [
            {
                "kind": "issue",
                "source_id": REF,
                "title": "widget hangs",
                "body": "on save",
                "created_at": PASSED_AT,
                "has_embedding": 1,
            }
        ]
    return _changed_since(sql, params)


async def test_the_vector_leg_answers_not_computed_for_a_filed_item_and_reads_no_vector_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With an item number the item's own fields are read, and the vector leg answers
    `not_computed`: no statement of the upstream-embedding readers is sent, the item's
    stored vector is not read, its text is not embedded, and no row or cursor of the index
    is read or written."""
    world = _vector_world(monkeypatch, rows=INDEXED, cursor=PASSED_AT, respond=_filed)
    reply = await world.check(issue_number=7)
    assert (reply["query"]["number"], reply["query"]["known"]) == (7, True)
    assert reply["legs"]["vector"] == "not_computed"
    assert world.reached() == []
    assert not {"embed_upstream", "similar_vector"} & {s.tag for s in world.gate.statements}


HIDDEN = Declaration("team", "contact", "contact", "facet:plans/r1")
# The refusal of a read where a field class is hidden, cut at a note's bound.
HIDDEN_NOTE = (
    "tracker: field_class_not_granted (a tracker read does not mask field values, and "
    "namespace 'team' has a field of the class 'contact', which this request does not read "
    "there; read its items with )"
)


@pytest.mark.parametrize(
    ("world_of", "issue_number", "switches", "reason", "message", "notes"),
    [
        pytest.param(
            {"hidden": [HIDDEN]},
            0,
            {},
            "unavailable",
            "the tracker source did not answer",
            [HIDDEN_NOTE],
            id="a_field_class_is_hidden",
        ),
        pytest.param(
            {"hidden": [HIDDEN]},
            7,
            {},
            "unavailable",
            "the tracker source did not answer",
            [HIDDEN_NOTE],
            id="a_field_class_is_hidden_from_a_filed_item",
        ),
        pytest.param(
            {"views": {"team": None}},
            0,
            {},
            "unavailable",
            "the tracker source did not answer",
            [],
            id="a_grant_that_could_not_be_verified",
        ),
        pytest.param(
            {},
            0,
            {"tracker_live_serve": False},
            "unconfigured",
            "the tracker namespace is not configured to serve this read",
            [],
            id="tracker_reads_off",
        ),
        pytest.param(
            {},
            0,
            {"auth_required": True},
            "unavailable",
            "the tracker source did not answer",
            [],
            id="no_signed_in_caller_where_auth_is_required",
        ),
    ],
)
async def test_a_duplicate_check_the_binding_refuses_answers_as_a_tracker_that_cannot_serve_before_any_leg(
    monkeypatch: pytest.MonkeyPatch,
    world_of: dict[str, Any],
    issue_number: int,
    switches: dict[str, bool],
    reason: str,
    message: str,
    notes: list[str],
) -> None:
    """A duplicate check asks what the request reads of the binding before its legs: a
    request the binding refuses is answered as for a tracker that cannot serve, whatever
    its draft holds, with every leg down under the reason of the refusal. For that answer
    no statement is sent, no scope is built, no fit is read, nothing is embedded and no
    row or cursor of the index is read or written."""
    world = _vector_world(monkeypatch, rows=INDEXED, cursor=PASSED_AT, **world_of)
    # after the world is built: building it turns tracker reads on and required auth off
    for name, value in switches.items():
        monkeypatch.setattr(settings, name, value)
    assert await world.check(issue_number=issue_number) == _unavailable(reason, message)
    assert world.reached() == [] and world.fits == []
    assert world.gate.statements == [] and world.gate.scopes == []
    assert world.notes == notes


@pytest.mark.parametrize(
    ("finds_at", "views"),
    [
        pytest.param(0, {"team": True}, id="registered_nowhere"),
        pytest.param(2, {"team": True}, id="registered_after_the_look_up"),
        pytest.param(
            2,
            {"team": None},
            id="registered_after_the_look_up_under_a_grant_that_could_not_be_verified",
        ),
    ],
)
async def test_a_duplicate_check_binds_its_source_once_and_answers_the_refusal_of_that_bind(
    monkeypatch: pytest.MonkeyPatch, finds_at: int, views: dict[str, bool | None]
) -> None:
    """A duplicate check of a namespace its source's look-up does not find answers as for a
    tracker that cannot serve, every leg down as not configured, after that one look-up,
    also where a binding of the namespace is registered after it. For that answer no fit is
    read, its tracker source sends no statement, no scope is built, nothing is embedded and
    no row or cursor of the index is read or written."""
    world = _vector_world(monkeypatch, views=views, rows=INDEXED, cursor=PASSED_AT)
    registry_sources.reset_for_tests()  # this process's snapshot lacks the namespace
    gate = _Registering(respond=_changed_since, finds_at=finds_at)
    world.gate = tl.install(monkeypatch, gate)
    try:
        reply = await world.check(related_prs=False)
    finally:
        registry_sources.reset_for_tests()
    assert reply == _unavailable(
        "unconfigured", "the tracker namespace is not configured to serve this read"
    )
    assert gate.look_ups == 1
    assert world.reached() == [] and world.fits == []
    assert gate.statements == [] and gate.scopes == []
    assert world.notes == []


async def test_a_duplicate_check_over_a_read_scope_that_cannot_be_read_answers_under_the_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A state the read scope could not read refuses the check as any refusal of the
    binding does, before any leg, and every leg is down under the reason of the read that
    failed: here the directory read of a read namespace, past its time budget."""
    from server.identity.app import namespace_classification

    world = _vector_world(monkeypatch, rows=INDEXED, cursor=PASSED_AT)

    async def timed_out(org: str, namespace: str) -> bool:
        raise TimeoutError

    monkeypatch.setattr(namespace_classification, "is_restricted", timed_out)
    assert await world.check() == _unavailable("timeout", "the read ran past its time budget")
    assert world.reached() == [] and world.fits == []
    assert world.gate.statements == [] and world.gate.scopes == []
    assert world.notes == []


async def test_a_duplicate_check_over_field_classes_that_cannot_be_read_answers_under_the_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field class declarations that cannot be read refuse the check as every other state
    the read scope could not read does, before any leg: every leg is down under the reason
    of the read that failed, and no note of a class not granted is left."""
    from server.knowledge.app import field_masking

    world = _vector_world(monkeypatch, rows=INDEXED, cursor=PASSED_AT)

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    assert await world.check() == _unavailable(
        "upstream_5xx", "the tracker source answered with a server error (HTTP 503)"
    )
    assert world.reached() == [] and world.fits == []
    assert world.gate.statements == [] and world.gate.scopes == []
    assert world.notes == []


async def test_a_duplicate_check_over_a_binding_with_no_repository_builds_its_read_scope_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A binding with no repository holds no item to read: a reader's duplicate check of a
    draft is served with no statement sent. What the request reads of the binding is built
    once, and the fit is read once, for the answer."""
    world = _vector_world(monkeypatch, binding=tl.loom_row(repos=()))
    reply = await world.check()
    assert reply["tracker_unavailable"] is False
    assert len(world.gate.scopes) == 1
    assert world.gate.statements == []
    assert world.reached() == []
    assert world.fits == [(tl.ORG, tl.NAMESPACE)]


@pytest.mark.parametrize(
    ("world_of", "statements", "notes"),
    [
        pytest.param(
            {"rows": INDEXED, "cursor": PASSED_AT},
            ["duplicate_gold"],
            [],
            id="reads_the_namespace",
        ),
        pytest.param(
            {"views": {}, "rows": INDEXED}, ["duplicate_gold"], [], id="reads_no_namespace"
        ),
    ],
)
async def test_the_vector_leg_answers_every_request_alike_over_an_index_the_external_database_left(
    monkeypatch: pytest.MonkeyPatch,
    world_of: dict[str, Any],
    statements: list[str],
    notes: list[str],
) -> None:
    """Over vectors of the tracker namespace and a cursor of the pass that the index holds,
    the whole reply is the one a binding with no vector and no cursor gives a reader of its
    namespace, whatever the request reads, and nothing is embedded, read from the index or
    the cursor, or written."""
    plain = await _vector_world(monkeypatch).check()
    world = _vector_world(monkeypatch, **world_of)
    assert await world.check() == plain
    assert world.reached() == []
    assert [s.tag for s in world.gate.statements] == statements
    assert world.notes == notes
