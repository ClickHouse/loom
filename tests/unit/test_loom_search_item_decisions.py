"""loom_search's memory leg folds in the home namespace's per-item decisions
(`server.memory.app.loom_search.item_decisions.with_item_decisions`): those its mirror holds
whose governing item's list admits the caller, served under the home namespace's name with
`access: per_item`.

A defect these fail on: a per-item decision served to a caller its item's list does not
admit, one that names the mirror it lives in (its namespace, its citation, its quote's
read or a `memory.get` call), one that serves the quote or check flags of a statement made
in another item, and a pass that runs with no mirror the namespace's reads may take or for
a request served no mirrored copy.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_work
from server.core.label_scope import ItemRef
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.api.models_trust import CheckFlagOut
from server.memory.app import decision_mirror
from server.memory.app.decision_trust import TrustFields
from server.memory.app.loom_search import item_decisions
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.domain.lineage import citation_prefix
from server.observability import degradations

MIRROR = "acl-0123456789abcdef01234567"
BASE = MemorySearchInput(org="acme", namespace="eng", query="who hires contractors")
ITEM = "slack://T0123/C0456/1700000000.000100#source-1"
OTHER = "slack://T0123/C0789/1700000500.000100#source-1"
P, Q = "decision:p~1111111111111111", "decision:q~1111111111111111"


def _hit(key: str, sim: float, ns: str = "") -> _MemorySearchHit:
    return stamp_row_tags(
        _MemorySearchHit(
            memory_key=key,
            memory_type="decision",
            content_excerpt=f"text of {key}",
            distance=1 - sim,
            similarity=sim,
            rank_score=sim,
            namespace=ns,
        ),
        (),
    )


def _mined(key: str, sim: float, item: str, quoted_in: str) -> _MemorySearchHit:
    """A decision as the mirror's search serves it: citing `item` there, with an outcome
    quote said in `quoted_in`, a `memory.get` call and an explanation naming the mirror."""
    h = _hit(key, sim, MIRROR)
    h.source_resource_id = f"{citation_prefix(MIRROR, item)}Hiring"
    h.next = f'memory.get {{"namespace": "{MIRROR}", "memory_key": "{key}"}}'
    h.explanation = f"fact hit from namespace {MIRROR}"
    h._quote = TrustFields(origin="chat", quote_source=(MIRROR, quoted_in))
    h.score_components["foreign"] = 1.0
    return h


def _output(hits: list[_MemorySearchHit]) -> MemorySearchOutput:
    out = MemorySearchOutput(results=hits, embedding_model="fake")
    out._settled_input = BASE
    return out


async def _ready(value: Any) -> Any:
    return value


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The home namespace's mirror, its decisions as its search ranks them (key -> its
    governing item), whether the mirror holds a decision record, whether the request may be
    served a copy, the plans prepared and the items the caller's lists admit."""
    world: dict[str, Any] = {
        "mirror": MIRROR,
        "holds": True,
        "prepared": 0,
        "serves": True,
        "found": [_mined(P, 0.9, OTHER, OTHER), _mined(Q, 0.8, ITEM, ITEM)],
        "items": {P: OTHER, Q: ITEM},
        "open": {ITEM},
        "searched": [],
        "fail": None,
        "registry_fail": None,
    }

    async def item_mirror(org: str, collection: str) -> str:
        if world["registry_fail"] is not None:
            raise world["registry_fail"]
        return str(world["mirror"])

    async def search(mem_input: Any, namespace: str, checked: Any = None, **kw: Any) -> Any:
        world["searched"].append((namespace, mem_input.top_k, kw.get("dropped")))
        if world["fail"] is not None:
            raise world["fail"]
        return _output([h.model_copy(deep=True) for h in world["found"][: mem_input.top_k]]), BASE

    async def records(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        assert namespace == MIRROR
        return [
            SimpleNamespace(
                memory_key=k,
                record_json=json.dumps({"scope": "C1", "origin_item": world["items"][k]}),
            )
            for k in keys
        ]

    async def holds(org: str, namespace: str, **_: Any) -> bool:
        assert namespace == MIRROR
        return bool(world["holds"])

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        assert namespaces == ["eng"]
        world["prepared"] += 1
        return SimpleNamespace(marked=True, failed=False, unread=False)

    async def admitted_copies(p: Any, namespace: str, copies: list[tuple[str, str]]) -> list[Any]:
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": uri})
            for m, uri in copies
            if uri in world["open"]
        ]

    monkeypatch.setattr(
        decision_mirror.source_access, "serves_copies", lambda names: world["serves"]
    )
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "active_decision_records", records)
    monkeypatch.setattr(decision_mirror, "any_decision_record", holds)
    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(item_decisions, "search_repo_decisions", search)
    return world


def _fold(base: MemorySearchOutput, query: MemorySearchInput = BASE) -> MemorySearchOutput:
    return asyncio.run(item_decisions.with_item_decisions(query, _ready(base)))


def test_only_admitted_per_item_decisions_join_under_the_home_namespace(
    mirror: dict[str, Any],
) -> None:
    """Fails when a refused decision joins, or a joined one names the mirror: its
    namespace, its citation, its quote's read, a `memory.get` call or its explanation."""
    base = _output([_hit("decision:a", 0.85, "eng")])
    out = _fold(base)
    assert mirror["searched"] == [(MIRROR, BASE.top_k, decision_mirror.DROPPED)]
    rows = [(h.memory_key, h.namespace, h.access) for h in out.results]
    assert rows == [("decision:a", "eng", ""), (Q, "eng", "per_item")]
    assert out.candidates_total == base.candidates_total + 1
    joined = out.results[1]
    served = ITEM.rpartition("#")[0]
    assert "foreign" not in joined.score_components
    assert joined.source_resource_id == f"{citation_prefix('eng', served)}Hiring"
    assert joined._quote.quote_source == ("eng", served)
    assert joined.next == "" and "namespace eng" in joined.explanation
    assert MIRROR not in out.model_dump_json()


def test_admitted_decisions_answer_an_abstained_section_on_their_own_calibration(
    mirror: dict[str, Any],
) -> None:
    """Fails when a section serving an admitted decision still abstains, or is calibrated
    on the mirror's ranking, whose best decision (P) the caller may not read."""
    base = _output([])
    base.abstain, base.abstain_code, base.retrieval_risk = True, "no_match", "abstain"
    out = _fold(base)
    assert [h.memory_key for h in out.results] == [Q]
    assert (out.abstain, out.abstain_code) == (False, "")
    assert out.retrieval_risk != "abstain" and out.retrieval_confidence > 0
    assert "top_similarity=0.80, margin=0.80" in out.calibration_explanation
    mirror["found"] = [_mined(Q, 0.1, ITEM, ITEM)]
    weak = _fold(base)
    assert [h.memory_key for h in weak.results] == [Q] and weak.abstain


def test_a_refused_near_duplicate_does_not_keep_the_admitted_decision_from_answering(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the mirror's search abstains on the margin between a refused decision (P)
    and the admitted one beside it (Q), and the fold then serves the caller nothing: a
    decision the caller may not read changes what they are served."""
    import server.memory.app.search as msearch
    from server.memory.app.loom_search import repo_decisions

    async def abstained(inp: MemorySearchInput) -> MemorySearchOutput:
        hits = [_mined(P, 0.81, OTHER, OTHER), _mined(Q, 0.80, ITEM, ITEM)]
        out = MemorySearchOutput(results=hits[: inp.top_k], embedding_model="fake")
        out.abstain, out.abstain_code, out.retrieval_risk = (
            True,
            "low_calibrated_confidence",
            "abstain",
        )
        out._settled_input = inp
        return out

    monkeypatch.setattr(msearch, "handle_memory_search", abstained)
    monkeypatch.setattr(
        item_decisions, "search_repo_decisions", repo_decisions.search_repo_decisions
    )
    base = _output([])
    base.abstain, base.abstain_code, base.retrieval_risk = True, "no_match", "abstain"
    out = _fold(base)
    assert [(h.memory_key, h.access) for h in out.results] == [(Q, "per_item")]
    assert not out.abstain and "top_similarity=0.80, margin=0.80" in out.calibration_explanation


def test_no_decision_merged_from_the_mirror_is_recorded_as_exposed(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision the section serves from the mirror (Q) is recorded in the
    exposure ledger, under the namespace, whose admins read the ledger's counts and whom
    Q's item list may leave out, or under the mirror, or a refused one (P) is recorded."""
    from server.memory.app import exposure_ledger

    exposed: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        exposure_ledger,
        "record_exposure",
        lambda **row: exposed.append((row["namespace"], row["keys"])),
    )
    out = _fold(_output([_hit("decision:a", 0.85, "eng")]))
    assert Q in [h.memory_key for h in out.results] and exposed == []


def test_a_marked_section_credits_recall_for_its_own_rows_and_none_from_the_mirror(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the memory section of a request marked as reading the namespace's mirror
    credits recall for the decision it serves from the mirror (Q) or for one the mirror's
    search ranked (P), or credits none for the namespace's own row served beside them,
    which is credited while the request is marked, as any search's rows are. Both searches
    are the real memory.search."""
    from server.memory.app.loom_search import repo_decisions
    from server.memory.app.search import handle_memory_search, telemetry
    from server.memory.domain.search_types import SearchHit
    from tests.unit.memory_search_fakes import install_search_fakes

    def stored(key: str, sim: float) -> SearchHit:
        return SearchHit(
            memory_key=key,
            memory_type="decision",
            content_excerpt=f"text of {key}",
            distance=1 - sim,
            rank_score=sim,
        )

    fakes = install_search_fakes(monkeypatch)
    fakes.hits_by_ns["eng"] = [stored("decision:a", 0.85)]
    fakes.hits_by_ns[MIRROR] = [stored(P, 0.9), stored(Q, 0.8)]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        # As a plan that binds the namespace's mirrored source marks the request.
        assert request_work.mark_mirrored()
        return SimpleNamespace(marked=True, failed=False, unread=False)

    async def closes_the_loop(inp: Any) -> Any:
        return SimpleNamespace(credited=True, disclosure=None)

    credited: list[tuple[str, list[str], bool]] = []

    def credit(inp: Any, hits: list[Any]) -> None:
        keys = [h.memory_key for h in hits]
        credited.append((inp.namespace, keys, request_work.mirror_marked()))

    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(
        item_decisions, "search_repo_decisions", repo_decisions.search_repo_decisions
    )
    monkeypatch.setattr(telemetry, "_recall_credit_decision", closes_the_loop)
    monkeypatch.setattr(telemetry, "_schedule_recall_credit", credit)

    async def section() -> MemorySearchOutput:
        with request_work.bind(request_work.RequestWork()):
            # Marked before the home search starts, as by the request's knowledge leg, so
            # its credit is written while the request is marked.
            assert request_work.mark_mirrored()
            return await item_decisions.with_item_decisions(BASE, handle_memory_search(BASE))

    out = asyncio.run(section())
    assert [(h.memory_key, h.access) for h in out.results] == [
        ("decision:a", ""),
        (Q, "per_item"),
    ]
    assert credited == [("eng", ["decision:a"], True)]


def test_each_admitted_decision_is_noted_as_a_read_of_its_item(mirror: dict[str, Any]) -> None:
    """Fails when a per-item decision the section serves leaves the run's record without its
    governing item, so what the reader writes from it reaches the namespace's readers that
    item's list does not admit, or when a refused one (P) is noted."""
    with request_work.collect_served() as served:
        _fold(_output([_hit("decision:a", 0.85, "eng")]))
    assert served.items == {ItemRef(MIRROR, ITEM)}


@pytest.mark.parametrize(
    ("quoted_in", "kept"),
    [(ITEM, True), (OTHER, False), (None, False)],
    ids=["governing_item", "another_item", "no_quote_read"],
)
def test_a_quote_and_its_check_flags_are_served_only_when_said_in_the_governing_item(
    mirror: dict[str, Any], quoted_in: str | None, kept: bool
) -> None:
    """Fails when a decision's quote is read through a document its admission did not
    check, or it keeps the check flags that carry that statement's words and its
    recording's times, or flags with no quote read to say where they were said."""
    flag = CheckFlagOut(
        category="number",
        text="four",
        field="quote",
        quote_index=0,
        char_start=0,
        char_end=4,
        said_at=datetime(2026, 1, 1, 9, 30),
        offset_text="0:05 into the recording",
    )
    hit = _mined(Q, 0.8, ITEM, quoted_in or ITEM)
    hit.check_flags = [flag]
    if quoted_in is None:
        hit._quote = None
    mirror["found"] = [hit]
    (joined,) = _fold(_output([])).results
    assert (joined._quote is not None, joined.check_flags) == (kept, [flag] if kept else [])


def test_a_refused_decision_never_takes_an_admitted_one_s_place(mirror: dict[str, Any]) -> None:
    """Fails when the section's `top_k` is applied before admission."""
    query = BASE.model_copy(update={"top_k": 1})
    out = _fold(_output([]), query)
    assert [h.memory_key for h in out.results] == [Q]
    assert [top_k for _ns, top_k, _d in mirror["searched"]] == [1, 4]


def test_nothing_is_searched_for_a_request_served_no_copy_or_with_no_mirror(
    mirror: dict[str, Any],
) -> None:
    base = _output([_hit("decision:a", 0.85, "eng")])
    mirror["serves"] = False
    assert _fold(base) is base
    mirror["serves"], mirror["mirror"] = True, ""
    assert _fold(base) is base
    assert mirror["searched"] == []
    mirror["mirror"], mirror["open"] = MIRROR, set()
    assert _fold(base) is base


@pytest.mark.parametrize(
    ("namespace", "merged", "visible"),
    [(MIRROR, True, False), ("eng", True, True), ("eng", False, True)],
)
def test_only_a_private_ranking_keeps_its_notes_out_of_the_answer(
    monkeypatch: pytest.MonkeyPatch, namespace: str, merged: bool, visible: bool
) -> None:
    """A search can check owners before a caller's access list has admitted a result."""
    from server.memory.app.search import handler

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        degradations.partial("decision_people", "owners_unjudged", TimeoutError())
        return _output([_hit(P, 0.8, inp.namespace)])

    monkeypatch.setattr(handler, "_memory_search", search)
    inp = BASE.model_copy(update={"namespace": namespace})
    inp._merged_into_parent = merged

    async def run() -> None:
        with degradations.scoped():
            out = await handler.handle_memory_search(inp)
            assert len(out.results) == 1
            assert not degradations.keepable()
            expected = ["decision_people: owners_unjudged (TimeoutError)"] if visible else []
            assert degradations.current() == expected
        with degradations.scoped():
            degradations.partial("memory.search", "home_unread")
            await handler.handle_memory_search(inp)
            assert degradations.current() == ["memory.search: home_unread", *expected]

    asyncio.run(run())


@pytest.mark.parametrize("supplement", [None, P, Q])
def test_a_supplemental_match_does_not_change_a_vector_warning(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch, supplement: str | None
) -> None:
    """An independent lookup may still find a decision after the main vector pass failed."""
    from server.memory.app.loom_search import repo_decisions
    from server.memory.app.search import handler

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        out = _output([h for h in mirror["found"] if h.memory_key == supplement])
        out._looked.failed.append(inp.namespace)
        degradations.partial("clickhouse", "vector_leg_empty")
        return out

    monkeypatch.setattr(handler, "_memory_search", search)
    monkeypatch.setattr(
        item_decisions, "search_repo_decisions", repo_decisions.search_repo_decisions
    )
    with degradations.scoped():
        out = _fold(_output([]))
        assert [h.memory_key for h in out.results] == ([Q] if supplement == Q else [])
        assert not degradations.keepable()
        assert degradations.current() == ["loom_search: item_decisions_dropped (vector_leg_empty)"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_clean_mirror_ranking_is_cacheable_and_a_failed_search_still_reports_it(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Only the private candidate notes are isolated. The search reports a failed pass."""
    from server.memory.app.loom_search import repo_decisions
    from server.memory.app.search import handler

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        if fails:
            degradations.partial("decision_people", "owners_unjudged")
            raise TimeoutError
        return _output([_hit(P, 0.8, inp.namespace)])

    monkeypatch.setattr(handler, "_memory_search", search)

    async def run() -> None:
        with degradations.scoped():
            out = await repo_decisions.search_repo_decisions(
                BASE, MIRROR, dropped=decision_mirror.DROPPED, abstains=False
            )
            if fails:
                assert out == "dropped"
                assert degradations.current() == [
                    "loom_search: item_decisions_dropped (TimeoutError)"
                ]
            else:
                assert isinstance(out, tuple)
                assert degradations.keepable()

    asyncio.run(run())


def test_a_mirror_holding_no_decision_is_not_searched_but_its_plan_is_prepared(
    mirror: dict[str, Any],
) -> None:
    """Fails when a namespace whose mirror no decision was mined into pays the mirror's
    search on every first page, or when the probe replaces the plan, whose `mirrored` mark
    would then tell a caller whether the mirror holds a decision."""
    mirror["holds"] = False
    base = _output([_hit("decision:a", 0.85, "eng")])
    assert _fold(base) is base
    assert mirror["searched"] == [] and mirror["prepared"] == 1


@pytest.mark.parametrize("failing", ["fail", "registry_fail"], ids=["search", "mirror_read"])
def test_a_failed_pass_serves_the_home_section_and_notes_it(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Fails when a failed mirror search, or a failed read of which mirror the namespace's
    per-item decisions live in, fails the memory section instead of serving it alone."""
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda provider, effect, e: noted.append(effect))
    mirror[failing] = RuntimeError("mirror read failed")
    base = _output([_hit("decision:a", 0.85, "eng")])
    assert _fold(base) is base
    assert noted == [decision_mirror.DROPPED]


def test_a_failed_home_search_stops_the_pass_and_propagates(
    mirror: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kw: Any) -> Any:
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            stopped.set()

    async def failing() -> MemorySearchOutput:
        await started.wait()
        raise RuntimeError("home search failed")

    monkeypatch.setattr(item_decisions, "search_repo_decisions", slow)
    with pytest.raises(RuntimeError, match="home search failed"):
        asyncio.run(item_decisions.with_item_decisions(BASE, failing()))
    assert stopped.is_set()
