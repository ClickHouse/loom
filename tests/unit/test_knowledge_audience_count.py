"""How a search under an audience counts the chunks of the namespaces the caller reads
and the audience does not: its ranked statements read those namespaces beside its own
(`HybridSearchQuery.audience_withheld`), select their rows as held and `aud_held`, serve
none of them, and count each document ranked ahead of the last row they serve under
`audience` alone; a postings ranking leaves them to the count beside it, which ranks
them from their text; the keyword leg ranks each once and counts against the page it
serves; the vector leg ranks them in a read of their own, through their vector index
where the request may read it, and counts those at or nearer than its page's last hit; a
search of several passes counts them once, against the page its passes serve together;
the shadow rows the audience withheld for their label are ranked beside the vector leg's
page, or beside the page of a search by words alone or by date, which runs no vector
leg, by its own order; a statement that does not rank (`search._where`) never reads
them; and a count that fails, runs past the wait once the page is read or is not sent
for want of a free pool slot, cut namespaces past the cap or in a named set, or an
active mirrored or observed source in the namespaces a search reads for an audience,
whose copies no count covers, mark the tally. Under an assistant answer's token the
answer's cut is ranked the same way beside the page and counted into the answer alone,
by a request of the answer's org and token alone, by the vector leg and by the legs
ranked by words or by date, a literal search's included; beside it, the rows the token's
label check leaves out for a label set naming a namespace of that cut are judged for the
asker and counted into the answer alone under `label`, none for a cut that names no
label set; a count of it that is not sent, fails or runs past the wait counts and marks
nothing. Each leg of a fused search ranks those against the page the search serves, not
its wider pool, and the word leg ranks one page for them, not the two it ranks for its
own page; a deeper fetch counts none of them again, and the counts beside the legs of
one search build the token's scope of the cut and the scope judged for the asker once
each. That count runs apart from the request: a cut whose label set carries items leaves
the op's reply, its coverage block and per-item entry, and what the request noted as
they were without it, and one whose check could not verify counts nothing and leaves the
answer verified.

A defect these fail on: a row of a cut namespace served, a cut namespace bound in an
unranked read or a postings ranking, a postings ranking that takes a key set for them, a
cut namespace ranked by both keyword rankings or counted against a part's own page, an
audience-held copy counted under a copy reason too, a row past the served head counted,
the cut read reading text or under the request's query tag, a pass counted against its
own short page or a shallower fetch, a count made before the passes end, a failed count
that fails the page or leaves the leg reading as counted, a failed label count that
drops the cut's count or the reverse, a page that waits for the label scope only the
label count reads, a slow cut read the page waits for without end or one sent into a
full pool, a failed count named for copies it never held, a copy of a cut namespace left
out of its count, mirrored registrations asked again by each search of one answer, a
native withheld document counted, the rewrite leg ranking the cut, a search by words or
by date that counts none of the answer's cut, a row labelled with the answer's cut
served, uncounted or counted for an asker who does not read its label or whose token's
gate check of it could not verify, a fused leg's count of the answer ranked against its
pool, a word leg's count of more rows than its page holds, a leg's count that builds a
label scope another leg's count built, a deeper fetch that counts the answer again, a
search by words or by date that leaves the rows its audience withheld for their label
uncounted, counts one the caller cannot read or one past its page, or a fused search
that ranks them twice, or cut namespaces past the cap or in a named set or mirrored
copies lost to the audience dropped without a mark."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import struct
from datetime import datetime
from typing import Any

import pytest

from server.auth import context, fail_closed, fanout, namespace_labels, reach
from server.auth.fanout import AudienceCut
from server.auth.jwt import AuthInfo
from server.core import label_scope, per_item_scope, request_work
from server.core.ch import current_query_tag, query_tag
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    copy_freshness,
    coverage_tally,
    knowledge_search,
    lexical_leg,
    search,
    source_access,
    vector_index_read,
)
from server.knowledge.app.copy_freshness import Withheld, count_held
from server.knowledge.domain.assigned_source import assigned_uri, counted_columns, stale_column
from server.observability import degradations
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH
from tests.unit.fusion_fake import DEFAULT_FUSION

ONE = "11111111-1111-4111-8111-111111111111"
CUT = Withheld(audience=frozenset({"s", "j"}))


def _query(**kw: Any) -> search.HybridSearchQuery:
    return search.HybridSearchQuery(
        org="acme",
        namespaces=("k",),
        embedding_model="m",
        query_vec=[0.0, 1.0],
        top_k=2,
        **kw,
    )


def _hit(ns: str, uri: str, *, held: bool = False, aud: bool = False) -> dict[str, Any]:
    return {
        "namespace": ns,
        "source_uri": uri,
        "held": int(held or aud),
        "stale": 0,
        "aud_held": int(aud),
        "chunk_idx": 0,
        "doc_version": 1,
        "content": "",
        "context": "",
        "tags": [],
        "distance": 0.1,
    }


def _nothing_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> Withheld:
        return Withheld()

    monkeypatch.setattr(copy_freshness, "withheld", withheld)


def test_the_cut_namespaces_are_one_bound_term_left_out_and_selected() -> None:
    plain: dict[str, Any] = {}
    assert CUT.sql(plain) == "NOT has({aud_wh:Array(String)}, namespace)"
    # Each cut namespace's derived shadow is cut with it.
    assert plain == {"aud_wh": ["j", "j~derived", "s", "s~derived"]}
    assert CUT.hides_address("s~derived", "kb/a.md", tags=())
    counted: dict[str, Any] = {}
    held, stale, audience = CUT.held_sql(counted)
    assert held == audience == "has({aud_wh:Array(String)}, namespace)"
    assert stale == "0" and counted == plain
    assert CUT and CUT.hides_address("s", "doc/1", tags=())
    assert not CUT.hides_address("k", "doc/1", tags=())


def test_a_cut_beside_withheld_copies_holds_both_from_one_params_dict() -> None:
    both = Withheld(pairs=frozenset({("k", ONE)}), audience=frozenset({"s"}))
    params: dict[str, Any] = {}
    term = both.sql(params)
    counted: dict[str, Any] = {}
    held, _stale, audience = both.held_sql(counted)
    assert term.endswith(" AND NOT has({aud_wh:Array(String)}, namespace)")
    assert held.endswith(") OR has({aud_wh:Array(String)}, namespace)")
    assert audience == "has({aud_wh:Array(String)}, namespace)"
    assert counted == params and params["aud_wh"] == ["s", "s~derived"]


def test_only_a_statement_of_an_audience_selects_aud_held() -> None:
    assert counted_columns(("h", "s", "a")) == (", h AS held, s AS stale, a AS aud_held", " * 2")
    assert stale_column("s", "a") == (", s AS stale, a AS aud_held", "")
    assert stale_column("s", "") == (", s AS stale", "")


def test_a_row_of_a_cut_namespace_is_counted_under_audience_alone() -> None:
    copy = assigned_uri(ONE, "page-1")
    rows = [
        {"namespace": "s", "source_uri": copy, "held": 1, "stale": 1, "aud_held": 1},
        {"namespace": "s", "source_uri": copy, "held": 1, "stale": 1, "aud_held": 1},
        {"namespace": "k", "source_uri": copy, "held": 1, "stale": 1, "aud_held": 0},
    ]
    with coverage_tally.collect() as tally:
        count_held(rows)
    assert tally.counts() == {"audience": 1, "stale_copy": 1}


async def test_a_native_withhold_beside_a_cut_holds_both_and_counts_the_cut_alone() -> None:
    """A native source's withheld documents and the cut namespaces are both left out and
    both held; only the cut's rows are counted, a native one under no reason."""
    both = Withheld(org="acme", tagged=frozenset({("k", "source:wiki")}), audience=frozenset({"s"}))
    params: dict[str, Any] = {}
    term = both.sql(params)
    assert term.startswith("NOT (namespace, source_uri) IN (SELECT")
    assert term.endswith(" AND NOT has({aud_wh:Array(String)}, namespace)")
    held, _stale, audience = both.held_sql({})
    assert held.endswith(") OR has({aud_wh:Array(String)}, namespace)") and audience
    copy = assigned_uri(ONE, "page-1")
    rows = [
        {"namespace": "k", "source_uri": "doc/1", "held": 1, "stale": 0, "aud_held": 0},
        {"namespace": "s", "source_uri": "doc/2", "held": 1, "stale": 0, "aud_held": 1},
        {"namespace": "k", "source_uri": copy, "held": 1, "stale": 0, "aud_held": 0},
    ]
    with coverage_tally.collect() as tally:
        count_held(rows)
    assert tally.counts() == {"audience": 1, "unverified_copy": 1}


async def test_a_ranked_scope_reads_the_cut_namespaces_and_an_unranked_one_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nothing_withheld(monkeypatch)
    q = _query(audience_withheld=("s",))
    _scope, params, held = await search._held_where(q, RecordingCH())
    assert params["nss"] == ["k", "s"] and held.audience == {"s"}
    where, params = await search._where(q, RecordingCH())
    assert params["nss"] == ["k"] and "aud_wh" not in params
    assert not any("aud_wh" in term for term in where)
    _scope, params, held = await search._held_where(q, RecordingCH(), other_models=True)
    assert params["nss"] == ["k"] and not held


async def test_a_counted_scan_serves_none_of_the_cut_and_counts_its_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A counted scan (the literal leg's) reads the cut namespace in the statements that
    rank its page, the copy's ranking and the read of the ranked rows: the cut rows
    ranked before the last served row are counted once each, under `audience`; one
    ranked after it is not."""
    _nothing_withheld(monkeypatch)
    ranked = [
        _hit("k", "a"),
        _hit("s", "doc/1", aud=True),
        _hit("s", "doc/1", aud=True),
        _hit("k", "b"),
        _hit("s", "doc/2", aud=True),
        _hit("k", "c"),
    ]
    ch = RecordingCH(strict=False).on("FROM loom.chunk_ivf", ranked).on("AS held", ranked)
    with coverage_tally.collect() as tally:
        hits = await search._scan(_query(audience_withheld=("s",)), ch)
    assert [(h.namespace, h.source_uri) for h in hits] == [("k", "a"), ("k", "b")]
    assert tally.counts() == {"audience": 1}
    ranking, read = ch.calls
    assert "FROM loom.chunk_ivf" in ranking.sql
    assert "has({aud_wh:Array(String)}, namespace) AS aud_held" in " ".join(read.sql.split())
    for statement in (ranking, read):
        assert "NOT has(" not in statement.sql
        assert statement.params["nss"] == ["k", "s"]
        assert statement.params["aud_wh"] == ["s", "s~derived"]


async def test_a_short_page_counts_every_cut_row_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nothing_withheld(monkeypatch)
    ranked = [_hit("s", "doc/1", aud=True), _hit("k", "a"), _hit("j", "doc/9", aud=True)]
    ch = RecordingCH(strict=False).on("FROM loom.chunk_ivf", ranked).on("AS held", ranked)
    with coverage_tally.collect() as tally:
        hits = await search._scan(_query(audience_withheld=("s", "j")), ch)
    assert [h.source_uri for h in hits] == ["a"]
    assert tally.counts() == {"audience": 2}


def _row(ns: str, uri: str, distance: float) -> dict[str, Any]:
    return {
        "namespace": ns,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "distance": distance,
    }


async def test_the_cut_scan_reads_no_text_and_ranks_the_cut_alone() -> None:
    tags: list[str] = []

    class Tagged(RecordingCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            tags.append(current_query_tag())
            return await super().query_all(sql, params, **kw)

    # The tag filter is on a column the copy does not carry: the copy rows of the keys
    # it selects are ranked, once they are counted.
    ch = (
        Tagged(strict=False)
        .on("count() AS n", [{"n": 1}])
        .on("FROM loom.chunk_ivf", [_row("s", "doc/1", 0.2)])
        .on("FROM loom.chunks", [_row("s", "doc/1", 0.2)])
    )
    q = _query(audience_withheld=("s", "j"), tags=["policy"])
    with query_tag("knowledge.search req-1"):
        [hit] = await search._cut_nearest(q, ch)
        assert current_query_tag() == "knowledge.search req-1", "the step ends with the read"
    assert (hit.namespace, hit.source_uri, hit.distance, hit.content) == ("s", "doc/1", 0.2, "")
    _count, ranking, read = ch.calls
    assert "FROM loom.chunk_ivf" in ranking.sql and ranking.params["n"] >= 2
    columns, _, _where = " ".join(read.sql.split()).partition(" FROM loom.chunks ")
    assert "content" not in columns
    for statement in ch.calls:
        assert statement.params["nss"] == ["j", "s"]
        assert "aud_wh" not in statement.params, "every row of it is counted, none served"
        assert any("policy" in str(v) for v in statement.params.values()), "the filters"
    assert tags == ["knowledge.search req-1 audience_count"] * 3, "its cost is told apart"


class _CutFails:
    """The vector leg's scans: the page's answers one row, the cut read's fails, or waits
    until it is cancelled with `slow`, which it then records."""

    def __init__(self, *, slow: bool = False) -> None:
        self.slow = slow
        self.stopped = False

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "k" in params["nss"]:
            return [{**_hit("k", "a"), "distance": 0.1}]
        if not self.slow:
            raise ConnectionError("store down")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stopped = True
            raise
        return []


async def test_the_cut_read_names_the_vector_leg_and_leaves_the_pages_tier(
    settings_override: Any,
) -> None:
    """Fails when the cut read's statements stop naming the vector leg, whose CPU they
    spend, or when its slow statement makes the page's reads cold: it ranks nothing the
    answer serves."""
    from server.core import leg_work
    from server.knowledge.app import vector_index_read

    settings_override(vector_cold_read_ms=150)
    legs: list[str] = []

    class Timed:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            legs.append(leg_work.comment_word().rpartition(":")[0])
            page = "k" in params["nss"]
            leg_work.note({"elapsed_ns": (10 if page else 500) * 1_000_000})
            return [{**_hit("k", "a"), "distance": 0.1}] if page else []

    with vector_index_read.reporting() as report:
        await search.hybrid_search(_query(audience_withheld=("s",)), ch=Timed())
    assert legs and set(legs) == {"leg:knowledge_vector"}
    assert report.tier() == "warm"


async def test_a_cut_read_that_fails_leaves_the_page_and_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nothing_withheld(monkeypatch)
    degradations.begin()
    with coverage_tally.collect() as tally:
        page = await search.hybrid_search(_query(audience_withheld=("s",)), ch=_CutFails())
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a")]
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == ["knowledge: audience_uncounted (ConnectionError)"]


async def test_a_cut_read_still_running_after_the_wait_is_stopped_and_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page waits `COUNT_WAIT_S` at most once it is read: the cut read still running
    then is cancelled, which stops its statements, and the page is served."""
    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    ch = _CutFails(slow=True)
    degradations.begin()
    with coverage_tally.collect() as tally:
        page = await search.hybrid_search(_query(audience_withheld=("s",)), ch=ch)
    assert ch.stopped and [(h.namespace, h.source_uri) for h in page] == [("k", "a")]
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == ["knowledge: audience_uncounted (TimeoutError)"]


@pytest.mark.parametrize(
    ("narrowed", "reads_mirrors", "asked"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_a_read_for_an_audience_asks_about_mirrored_copies_once_an_answer(
    monkeypatch: pytest.MonkeyPatch, narrowed: bool, reads_mirrors: bool, asked: bool
) -> None:
    """Only a read for an audience by a caller whose own read would read mirrored copies
    asks, and an answer of several searches asks about each namespace once; nothing
    without an open tally."""
    monkeypatch.setattr(source_access.reach, "narrowed", lambda: narrowed)
    monkeypatch.setattr(source_access, "_reads_mirrors", lambda auth, nss: reads_mirrors)
    with coverage_tally.collect():
        assert source_access.audience_mirrors_unasked(["s", "k"]) == (["k", "s"] if asked else [])
        wider = source_access.audience_mirrors_unasked(["k", "p", "s"])
        assert wider == (["p"] if asked else []), "the namespaces asked are not asked again"
    assert source_access.audience_mirrors_unasked(["k"]) == [], "no open tally: nothing to mark"


def test_a_per_item_scope_that_serves_no_mirrored_copy_asks_about_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's own read under that scope serves no mirrored copy, so the audience
    cost it none."""
    monkeypatch.setattr(source_access.reach, "narrowed", lambda: True)
    monkeypatch.setattr(source_access, "_reads_mirrors", lambda auth, nss: True)
    scope = per_item_scope.PerItemScope(per_item_scope.Items.NONE, per_item_scope.Rows.ADMITTED)
    with per_item_scope.bound(scope), coverage_tally.collect():
        assert source_access.audience_mirrors_unasked(["k", "s"]) == []


@pytest.mark.parametrize("held", [True, False])
async def test_an_active_per_item_source_an_audience_cost_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """A read for an audience reads no mirrored copy, and no count covers them: an active
    mirrored or observed source in the namespaces asked marks the tally, with no note,
    since nothing failed. The read asks only whether one exists."""
    read: list[list[str]] = []

    async def holds_active_sources(
        org: str, namespaces: list[str], *, workers: bool, observed: bool
    ) -> bool:
        assert observed  # an observed source's copies are lost to an audience too
        read.append(namespaces)
        return held

    monkeypatch.setattr(source_access.store, "holds_active_sources", holds_active_sources)
    degradations.begin()
    with coverage_tally.collect() as tally:
        await source_access.note_audience_mirrors("acme", ["k", "s"])
    assert read == [["k", "s"]]
    assert tally.audience_uncounted is held and tally.counts() == {}
    assert degradations.current() == []


async def test_the_mirrored_registrations_are_asked_once_and_stop_at_the_first() -> None:
    from server.knowledge.store import source_access as source_access_store

    ch = RecordingCH(strict=False).on("FROM loom.knowledge_sources", [{"held": 1}])
    assert not await source_access_store.holds_active_sources("acme", [], ch=ch)
    assert ch.calls == []
    assert await source_access_store.holds_active_sources("acme", ["s", "k", "s"], ch=ch)
    [statement] = ch.calls
    sql = " ".join(statement.sql.split())
    assert "FINAL" in sql and "access = 'mirrored'" in sql and sql.endswith("LIMIT 1")
    assert statement.params == {"org": "acme", "names": ["k", "s"]}


async def test_a_count_beside_a_page_is_bounded_and_never_fails_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count starts with the page and only when the pool has a slot for each of its
    statements; one not sent, one that fails and one still running after the wait,
    which is stopped, leave the page served, noted and the tally marked; a page that
    raises stops the count."""
    started, stopped = asyncio.Event(), asyncio.Event()

    async def page() -> str:
        await asyncio.wait_for(started.wait(), 5)
        return "page"

    async def count() -> int:
        started.set()
        return 3

    async def failing() -> int:
        raise ConnectionError("store down")

    async def slow() -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise
        return 0

    def beside(count: Any, *, slots: int = 2) -> Any:
        return coverage_tally.count_beside(page(), count, provider="knowledge", slots=slots)

    def noted() -> list[str]:
        return [n.split(" (")[0] for n in degradations.current()]

    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    with coverage_tally.collect() as tally:
        assert await beside(count) == ("page", 3), "the page waits for its count to start"
    assert not tally.audience_uncounted and degradations.current() == []
    for broken in (failing, slow):
        started.set()
        degradations.begin()
        with coverage_tally.collect() as tally:
            assert await beside(broken) == ("page", None)
        assert tally.audience_uncounted and noted() == ["knowledge: audience_uncounted"]
    assert stopped.is_set()
    rooms: list[int] = []

    def no_room(slots: int) -> bool:
        rooms.append(slots)
        return False

    monkeypatch.setattr(coverage_tally, "pool_has_room", no_room)
    degradations.begin()
    with coverage_tally.collect() as tally:
        assert await beside(failing, slots=3) == ("page", None)
    assert rooms == [3] and tally.audience_uncounted
    assert degradations.current() == [
        "knowledge: audience_uncounted (no 3 free ClickHouse pool slots)"
    ]
    monkeypatch.setattr(coverage_tally, "pool_has_room", lambda slots: True)
    stopped.clear()

    async def raising() -> str:
        await asyncio.sleep(0)
        raise ConnectionError("page failed")

    with pytest.raises(ConnectionError, match="page failed"):
        await coverage_tally.count_beside(raising(), slow, provider="knowledge", slots=1)
    assert stopped.is_set()


async def test_a_count_that_asks_the_pool_itself_is_started_on_a_full_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `slots` None the count asks the pool itself, once it knows what it sends
    (`coverage_tally.no_room`): `count_beside` asks for nothing and starts it on a full
    pool. A count that finds nothing to send answers with no note; one refused by the pool
    is named once, marks the tally and leaves the page served. Fails when `count_beside`
    asks the pool for a count that asks it itself, or names a refusal twice."""
    rooms: list[int] = []

    def no_room(slots: int) -> bool:
        rooms.append(slots)
        return False

    async def page() -> str:
        return "page"

    async def nothing() -> int:
        return 0

    async def refused() -> int | None:
        return None if coverage_tally.no_room("knowledge", 1) else 1

    monkeypatch.setattr(coverage_tally, "pool_has_room", no_room)
    degradations.begin()
    with coverage_tally.collect() as tally:
        counted = await coverage_tally.count_beside(
            page(), nothing, provider="knowledge", slots=None
        )
    assert counted == ("page", 0) and rooms == []
    assert not tally.audience_uncounted and degradations.current() == []
    with coverage_tally.collect() as tally:
        counted = await coverage_tally.count_beside(
            page(), refused, provider="knowledge", slots=None
        )
    assert counted == ("page", None) and rooms == [1] and tally.audience_uncounted
    assert degradations.current() == [
        "knowledge: audience_uncounted (no 1 free ClickHouse pool slots)"
    ]
    # With no provider, a count of the answer's cut, a refusal is named nowhere.
    degradations.begin()
    with coverage_tally.collect() as tally:
        assert coverage_tally.no_room(None, 2)
    assert rooms == [1, 2] and not tally.audience_uncounted and degradations.current() == []


@pytest.mark.parametrize(
    ("unheld", "over", "slots"),
    [
        # A page of 125 rows reads its 135 candidate keys in three keyed reads, in the
        # graph read and in the one scan of the copy one namespace takes.
        ({}, {}, 3 + 3),
        # Removals on a cut namespace form two more groups, which a short page sends to
        # the rest of their candidates in up to eight keyed reads each.
        ({"s": ("acme/private",)}, {}, 3 + 16 + 3),
        # A filter puts every leg in one group, whose short page reads up to eight at once.
        ({"s": ("acme/private",)}, {"tags": ["policy"]}, 8 + 3),
    ],
    ids=["plain", "removals", "filtered"],
)
async def test_a_full_pool_sends_no_cut_read_and_serves_the_page(
    monkeypatch: pytest.MonkeyPatch,
    unheld: dict[str, tuple[str, ...]],
    over: dict[str, Any],
    slots: int,
) -> None:
    """The cut read asks for a slot for each statement it can send at once, by what the
    request shows before its plan: the keyed reads of the ranking of the copy, and those
    of the groups of graph legs it can form; with no room it is not sent, and the page is
    served."""
    from server.core import label_scope

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        held = {ns: entries for ns, entries in unheld.items() if ns in targets}
        return label_scope.LabelScope(targets=tuple(sorted(targets)), unheld=held)

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", scope)
    rooms: list[int] = []

    def no_room(slots: int) -> bool:
        rooms.append(slots)
        return False

    monkeypatch.setattr(coverage_tally, "pool_has_room", no_room)
    hit = {**_hit("k", "a"), "distance": 0.1}
    ch = (
        RecordingCH(strict=False)
        .on("SELECT count() AS n", [{"n": 1}])
        .on("FROM loom.chunk_ivf", [hit])
        .on("FROM loom.chunks", [hit])
    )
    degradations.begin()
    with coverage_tally.collect() as tally:
        q = dataclasses.replace(_query(audience_withheld=("s",), **over), top_k=125)
        page = await search.hybrid_search(q, ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a")]
    # The page's copy ranking and the read of its ranked rows, after the count of the keys
    # it ranks under a filter on a column the copy lacks.
    assert [statement.params["nss"] for statement in ch.calls] == [["k"]] * (3 if over else 2)
    assert rooms == [slots] and tally.audience_uncounted


def test_the_cut_rows_at_or_nearer_than_the_last_hit_are_counted() -> None:
    page = [-0.1, -0.3]
    cut = [(("s", "doc/1"), -0.05), (("s", "doc/1"), -0.2), (("s", "doc/2"), -0.3)]
    cut.append((("j", "doc/9"), -0.31))
    with coverage_tally.collect() as tally:
        coverage_tally.rank_withheld("semantic", ("k",), cut, page, 2)
    assert tally.withheld == {"audience": {("s", "doc/1"), ("s", "doc/2")}}
    with coverage_tally.collect() as tally:
        coverage_tally.rank_withheld("semantic", ("k",), cut, page, 3)
    assert tally.counts() == {"audience": 3}, "a short page counts every cut row"


class _Scans:
    """The two scans of the vector leg, the page's and the cut read's, each answered
    from the rows here of the namespaces it binds, nearest first: a copy's ranking its
    first `n`, and the read of the ranked rows those at its keys."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = [{**_hit(r["namespace"], r["source_uri"]), **r} for r in rows]

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        found = sorted(
            (r for r in self.rows if r["namespace"] in params["nss"]), key=lambda r: r["distance"]
        )
        if "keys" in params:
            keys = {tuple(key) for key in params["keys"]}
            return [
                r
                for r in found
                if (r["namespace"], r["source_uri"], r["chunk_idx"], r["doc_version"]) in keys
            ]
        return found[: params["n"]]


async def test_a_search_of_two_passes_counts_the_cut_once_against_their_merged_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The private pass serves a page of one, short of the page, so on its own every
    cut chunk it read would count; the public pass fills the page, and only the cut
    chunks at or nearer than the merged page's last hit are counted, after both."""
    _nothing_withheld(monkeypatch)
    ch = _Scans(
        _row("k", "a", 0.1),
        _row("p", "b", 0.2),
        _row("p", "c", 0.4),
        _row("s", "doc/1", 0.15),
        _row("s", "doc/2", 0.3),
    )
    q = _query(audience_withheld=("s",))
    with coverage_tally.collect() as alone:
        await search.hybrid_search(q, ch=ch)
    assert alone.counts() == {"audience": 2}, "a short page counts every cut chunk"
    with coverage_tally.collect() as tally:
        with coverage_tally.passes():
            await search.hybrid_search(q, ch=ch)
            await search.hybrid_search(dataclasses.replace(q, namespaces=("p",)), ch=ch)
            assert tally.counts() == {}, "nothing is counted before the passes end"
    # The merged page is a (0.1) and b (0.2): doc/2 (0.3) is past it.
    assert tally.withheld == {"audience": {("s", "doc/1")}}


def test_a_deeper_page_of_the_same_namespaces_replaces_the_shallower_one() -> None:
    """A deeper fetch of a pass serves its page alone: the shallower page's floor does
    not count what the deeper one served; a pass that raises counts nothing."""
    cut = [(("s", "doc/1"), 2.0), (("s", "doc/2"), 0.5)]
    with coverage_tally.collect() as tally:
        with coverage_tally.passes():
            coverage_tally.rank_withheld("lexical", ("k",), cut, [3.0, 1.0], 2)
            coverage_tally.rank_withheld("lexical", ("k",), cut, [3.0], 2)
    assert tally.counts() == {"audience": 2}, "the deeper page is short"
    with coverage_tally.collect() as tally:
        with pytest.raises(LookupError), coverage_tally.passes():
            coverage_tally.rank_withheld("lexical", ("k",), cut, [3.0], 2)
            raise LookupError
    assert tally.counts() == {}


def test_a_leg_counts_what_its_passes_withheld_for_each_reason_apart() -> None:
    """Fails when a leg's ranking under `label` replaces its ranking under `audience` of
    the same namespaces, or is counted under the other's reason."""
    cut = [(("s", "doc/1"), 2.0), (("s", "doc/2"), 0.5)]
    labelled = [(("k~derived", "doc/3"), 1.5)]
    with coverage_tally.collect() as tally:
        with coverage_tally.passes():
            coverage_tally.rank_withheld("semantic", ("k",), cut, [3.0, 1.0], 2)
            coverage_tally.rank_withheld(
                "semantic", ("k",), labelled, [3.0, 1.0], 2, reason="label"
            )
    assert tally.withheld == {"audience": {("s", "doc/1")}, "label": {("k~derived", "doc/3")}}


async def test_a_knowledge_search_counts_what_its_passes_withheld_once_they_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search's passes run inside one count (`_run_search`): the private pass's own
    short page would count every cut candidate, the merged page only the nearer one. The
    mirrored registrations are asked about beside the search: the embedding here waits
    for that read to start."""
    from server.core import ch as ch_mod

    asking = asyncio.Event()

    class Embedder:
        model_name = "m"

        async def embed(self, text: str) -> list[float]:
            await asyncio.wait_for(asking.wait(), 5)
            return [0.5]

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return names

    async def passes(input: Any, namespaces: list[str], run: Any, **_kw: Any) -> Any:
        cut = [(("s", "doc/1"), -0.15), (("s", "doc/2"), -0.5)]
        coverage_tally.rank_withheld("semantic", ("k",), cut, [-0.1], 2)
        assert coverage_tally.withheld() == {}
        coverage_tally.rank_withheld("semantic", ("p",), cut, [-0.2, -0.4], 2)
        return []

    mirrors: list[list[str]] = []

    async def note_audience_mirrors(org: str, namespaces: list[str]) -> None:
        mirrors.append(namespaces)
        asking.set()

    monkeypatch.setattr(knowledge_search, "get_embedder", Embedder)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)
    monkeypatch.setattr(knowledge_search, "_search_private_first", passes)
    monkeypatch.setattr(knowledge_search, "audience_mirrors_unasked", list)
    monkeypatch.setattr(knowledge_search, "note_audience_mirrors", note_audience_mirrors)
    monkeypatch.setattr(ch_mod, "get_client", RecordingCH)
    out = await knowledge_search.handle_knowledge_search(
        KnowledgeSearchInput(
            org="acme",
            namespace="k",
            namespaces=["k", "p"],
            query="renewal",
            search_mode="semantic",
            coverage="full",
        )
    )
    assert out.coverage is not None and out.coverage.withheld == {"audience": 1}
    assert mirrors == [["k", "p"]], "asked beside the embedding, over the namespaces read"


@pytest.mark.parametrize("slow", [False, True])
async def test_a_postings_count_of_the_cut_that_fails_leaves_the_page_and_its_copies(
    monkeypatch: pytest.MonkeyPatch, slow: bool
) -> None:
    """The cut namespaces' count is a statement of its own beside the ranking: one that
    fails, or still runs after the wait and is stopped, leaves the page served with the
    copies it held, is noted and marks the tally, and no copy count is named for it."""
    stopped = asyncio.Event()

    class Failing(RecordingCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if not slow:
                raise ConnectionError("store down")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
            return []

    copy = {"namespace": "k", "source_uri": assigned_uri(ONE, "p"), "stale": 0, "lexical": 2.0}

    async def reads(q: Any, ch: Any, pruned: Any) -> lexical_leg._Postings:
        scope, common = ["org = {org:String}"], {"org": "acme"}
        copies = Withheld(pairs=frozenset({("k", ONE)}))
        return lexical_leg._Postings(q, Failing(), scope, common, {}, True, held=copies)

    async def ranked(reads: Any) -> lexical_leg.LexicalPage:
        return _page("k", 4.0, 1.0)

    async def held_rows(reads: Any) -> list[dict[str, Any]]:
        return [copy]

    monkeypatch.setattr(lexical_leg, "_postings_reads", reads)
    monkeypatch.setattr(lexical_leg, "_ranked_postings", ranked)
    monkeypatch.setattr(lexical_leg, "_held_rows", held_rows)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    with coverage_tally.collect() as tally:
        page = await lexical_leg._postings_page(_keyword(audience_withheld=("s",)), RecordingCH())
    assert [hit.lexical_score for hit in page.hits] == [4.0, 1.0] and page.held == [copy]
    assert tally.audience_uncounted and stopped.is_set() is slow
    assert [n.split(" (")[0] for n in degradations.current()] == ["knowledge: audience_uncounted"]


def _keyword(**kw: Any) -> search.HybridSearchQuery:
    return dataclasses.replace(_query(**kw), tokens=["deploy"], idfs=[1.0], avgdl=3.0)


def _held_row(ns: str, uri: str, score: float) -> dict[str, Any]:
    return {"namespace": ns, "source_uri": uri, "stale": 0, "aud_held": 1, "lexical": score}


def _page(ns: str, *scores: float, held: list[dict[str, Any]] | None = None) -> Any:
    hits = [lexical_leg._unread_hit((ns, f"d{n}", 0, 1), s, 0.0) for n, s in enumerate(scores)]
    return lexical_leg.LexicalPage(hits, held=held or [])


async def test_a_postings_ranking_leaves_the_cut_namespaces_to_its_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ranking reads the namespace it serves alone, so with no filter and no held
    copy it takes no key set; the count beside it ranks the cut namespace alone from its
    text, under the request's query tag with a step of its own, and the rows ahead of the page
    are counted."""
    _nothing_withheld(monkeypatch)
    rows = [_held_row("s", "doc/1", 3.0), _held_row("s", "doc/2", 0.5)]
    tags: list[str] = []

    class Tagged(RecordingCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            tags.append(current_query_tag())
            return await super().query_all(sql, params, **kw)

    ch = Tagged(strict=False).on("AS aud_held", rows)
    reads = await lexical_leg._postings_reads(_keyword(audience_withheld=("s",)), ch, ())
    assert not reads.narrowed and reads.key_set == ()
    assert reads.params["nss"] == ["k"] and "aud_wh" not in reads.params
    assert not any("aud_wh" in term for term in reads.where)
    with query_tag("knowledge.search req-1"):
        held = await lexical_leg._cut_rows(reads)
        assert current_query_tag() == "knowledge.search req-1", "the step ends with the read"
    [statement] = ch.calls
    assert statement.params["nss"] == ["s"]
    assert statement.params["aud_wh"] == ["s", "s~derived"]
    assert "has({aud_wh:Array(String)}, namespace) AS aud_held" in statement.sql
    assert tags == ["knowledge.search req-1 audience_count"], "its cost is told apart in the log"
    with coverage_tally.collect() as tally:
        lexical_leg._count_ahead(_keyword(audience_withheld=("s",)), held, _page("k", 4.0, 1.0))
    assert tally.withheld == {"audience": {("s", "doc/1")}}


async def test_with_both_rankings_each_cut_namespace_is_ranked_once_against_the_merged_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The postings ranking alone ranks the cut namespace, and its held rows are counted
    against the page `rank` serves: doc/2 scores above the postings part's last hit but
    below the merged page's, which it would not have reached."""
    asked: dict[str, tuple[str, ...]] = {}

    async def posted(ch: Any, *, org: str, namespaces: list[str], embedding_model: str) -> Any:
        return frozenset({"k"})

    async def pruned(ch: Any, *, org: str, namespaces: list[str], embedding_model: str) -> Any:
        return frozenset()

    async def postings_page(q: search.HybridSearchQuery, ch: Any, pruned: Any = ()) -> Any:
        asked["postings"] = q.audience_withheld
        return _page(
            "k", 4.0, 1.0, held=[_held_row("s", "doc/1", 4.5), _held_row("s", "doc/2", 2.0)]
        )

    async def text_page(q: search.HybridSearchQuery, ch: Any) -> Any:
        asked["text"] = q.audience_withheld
        return _page("t", 5.0, 3.0)

    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", posted)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "pruned_namespaces", pruned)
    monkeypatch.setattr(lexical_leg, "_postings_page", postings_page)
    monkeypatch.setattr(lexical_leg, "_text_page", text_page)
    q = _keyword(audience_withheld=("s",))
    with coverage_tally.collect() as tally:
        page = await lexical_leg.rank(
            dataclasses.replace(q, namespaces=("k", "t")), ch=RecordingCH()
        )
    assert asked == {"postings": ("s",), "text": ()}
    assert [hit.lexical_score for hit in page.hits] == [5.0, 4.0]
    assert tally.withheld == {"audience": {("s", "doc/1")}}


def test_cut_namespaces_past_the_cap_mark_the_tally() -> None:
    """The ones past the cap are neither read nor counted: the leg cannot say what it
    lost there."""

    def built(cut: AudienceCut) -> coverage_tally.Tally:
        input = KnowledgeSearchInput(org="acme", namespace="k", query="renewal")
        with coverage_tally.collect() as tally:
            knowledge_search._namespaces_search(
                input,
                None,
                [],
                10,
                knowledge_search._Dropped(),
                audience_cut=cut,
                rewrite_vec=[],
                fusion=DEFAULT_FUSION,
            )
        return tally

    assert built(AudienceCut(("s",), uncounted=True)).audience_uncounted
    assert not built(AudienceCut(("s",))).audience_uncounted


async def test_an_all_mine_search_takes_its_cut_namespaces_from_its_one_fan_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved: list[tuple[Any, ...]] = []

    async def resolve_fanout(org: str, cap: int, kinds: str) -> fanout.Fanout:
        resolved.append((org, cap, kinds))
        cut = AudienceCut(("j", "s"), uncounted=True)
        return fanout.Fanout(org=org, namespaces=("k", "p"), cap=cap, audience_cut=cut)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve_fanout)
    input = KnowledgeSearchInput(org="acme", namespace="k", query="renewal")
    request = await knowledge_search.resolve_search(input)
    assert request.namespaces == ("k", "p") and request.audience_cut == AudienceCut(
        ("j", "s"), True
    )
    assert len(resolved) == 1


@pytest.mark.parametrize("lost", [True, False])
async def test_a_named_set_counts_no_name_the_audience_cut_and_says_so(
    monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """A named set is checked name by name before any search reads it, so it holds no
    name the audience cut, and no read counts one: its fan-out, read whatever scope a
    leg asks for, marks the cut uncounted whenever the request lost a namespace."""
    monkeypatch.setattr(fanout.reach, "audience_cut", lambda: lost)
    with fanout.named_scope("acme", ["k", "p"]):
        fanned = await fanout.fanout_to_search("acme", "this", cap=5)
    assert fanned is not None and fanned.split("k").read == ["k", "p"]
    assert fanned.audience_cut == AudienceCut(uncounted=lost)
    assert await fanout.fanout_to_search("acme", "this") is None


def test_the_rewrite_leg_reads_no_cut_namespace() -> None:
    """The vector leg beside it counts them: a rewrite leg that ranked them too would
    hand its ranking over in the vector leg's place."""
    rewritten = search.rewrite_query(
        _query(audience_withheld=("s",), counts_labels=True, rewrite_vec=[1.0, 0.0])
    )
    assert rewritten.audience_withheld == () and rewritten.query_vec == [1.0, 0.0]
    assert not rewritten.counts_labels


class _Labelled:
    """The vector leg's statements over `k`, a shadow of whose namespace (`k`'s unless
    named) holds a set the audience withheld and none the request reads: the page's answer
    two hits; the scan of the withheld rows two more, the nearer ahead of the page's last
    hit, or fails, or waits until it is cancelled with `slow`, which it then records."""

    def __init__(
        self, *, fails: bool = False, slow: bool = False, shadow: str = "k~derived"
    ) -> None:
        self.fails = fails
        self.slow = slow
        self.stopped = False
        self.shadow = shadow
        self.counted: list[tuple[str, dict[str, Any], str]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if params.get("nss") == [self.shadow]:
            self.counted.append((sql, params, current_query_tag()))
            if self.slow:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.stopped = True
                    raise
            if self.fails:
                raise ConnectionError("store down")
            return [_row(self.shadow, "doc/w1", 0.2), _row(self.shadow, "doc/w2", 0.9)]
        return [{**_hit("k", "a"), "distance": 0.1}, {**_hit("k", "b"), "distance": 0.3}]


def _withheld_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(sorted(targets))
        withhold = {"k~derived": (7,)} if "k" in names else {}
        return LabelScope(targets=names, withhold=withhold)

    monkeypatch.setattr(label_scope, "scope", scope)


async def test_the_vector_leg_counts_the_rows_withheld_for_their_label_in_a_scan_of_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rows of `k`'s shadow the audience withheld for their label are
    served, read with their text, under the request's own scope or tag, counted past the
    page's last hit, under `audience`, or not at all, when they leave the answer reading
    uncounted once counted, or when a search that counts nothing reads them."""
    _nothing_withheld(monkeypatch)
    _withheld_scope(monkeypatch)
    ch = _Labelled()
    with coverage_tally.collect() as tally, query_tag("knowledge.search req-1"):
        tally.labels_taken.add("k~derived")
        page = await search.hybrid_search(_query(counts_labels=True), ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    assert tally.withheld == {"label": {("k~derived", "doc/w1")}}
    assert not tally.audience_uncounted
    [(sql, params, tag)] = ch.counted
    columns, _, where = " ".join(sql.split()).partition(" FROM loom.chunks ")
    assert "content" not in columns and "label_set_id IN {ls_l0:Array(UInt64)}" in where
    assert (params["ls_s0"], params["ls_l0"]) == ("k~derived", [7])
    assert tag == "knowledge.search req-1 audience_count"
    ch = _Labelled()
    with coverage_tally.collect() as tally:
        await search.hybrid_search(_query(), ch=ch)
    assert ch.counted == [] and tally.counts() == {}


async def test_the_shadow_of_a_cut_namespace_is_counted_beside_its_cut_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rows the audience withheld for their label in the shadow of a namespace it cut
    are scanned beside that namespace's own read, each in a count of its own that asks for
    a pool slot for each of its statements, and each read counts under its own reason.
    Fails when the shadow of a cut namespace goes uncounted, a count asks for the slots of
    the other's read, or a chunk is counted under both `audience` and `label`."""

    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(sorted(targets))
        return LabelScope(targets=names, withhold={"s~derived": (7,)} if "s" in names else {})

    async def cut_nearest(q: search.HybridSearchQuery, ch: Any) -> list[search.ChunkHit]:
        return [search.cut_hit(_row("s", f"doc/{d}", d), d) for d in (0.2, 0.9)]

    async def cut_slots(q: search.HybridSearchQuery) -> int:
        return 5

    rooms: list[int] = []

    def room(slots: int) -> bool:
        rooms.append(slots)
        return True

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(search, "_cut_nearest", cut_nearest)
    monkeypatch.setattr(search, "_cut_slots", cut_slots)
    monkeypatch.setattr(coverage_tally, "pool_has_room", room)
    ch = _Labelled(shadow="s~derived")
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("s~derived")
        q = _query(audience_withheld=("s",), counts_labels=True)
        page = await search.hybrid_search(q, ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    # The cut read's five slots, then the label scan's one.
    assert len(ch.counted) == 1 and rooms == [5, 1]
    # The page's last hit is at 0.3: the cut chunk and the shadow chunk at 0.2 count.
    assert tally.withheld == {
        "audience": {("s", "doc/0.2")},
        "label": {("s~derived", "doc/w1")},
    }
    assert not tally.audience_uncounted


@pytest.mark.parametrize(
    ("cut", "shadows", "slots"),
    [
        # Eight keyed reads for each scan of a page of 500 rows, whose methods the
        # namespaces fill, and as many for each shadow the request reads.
        (("s",), [], 8),
        (("s", "t"), [], 16),
        (("s",), ["s~derived"], 16),
        (("s", "t", "u"), ["s~derived", "t~derived"], 32),
        # Past them the count sends no more at once.
        (("s", "t"), [f"n{i}~derived" for i in range(3)], 32),
        (("s", "t"), [f"n{i}~derived" for i in range(20)], 32),
    ],
)
async def test_the_cut_read_reserves_slots_for_the_shadows_it_reads(
    monkeypatch: pytest.MonkeyPatch, cut: tuple[str, ...], shadows: list[str], slots: int
) -> None:
    """Fails when the cut read asks the pool for the statements of shadows the request
    does not read, or for more than half a pool of the default size: at a page of 500 rows
    no such count is ever sent, and the answer for an audience is short of one."""
    from server.settings import Settings

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets)))

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(label_scope, "reads_shadows", lambda _scope, _targets: shadows)
    assert (
        await search._cut_slots(dataclasses.replace(_query(audience_withheld=cut), top_k=500))
        == slots
    )
    assert slots <= Settings.model_fields["ch_pool_maxsize"].default // 2


async def test_each_cut_read_keeps_its_own_query_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of a deep page over many namespaces has more statements in
    flight than `_cut_slots` asks the pool for, or loses one that waited."""
    flying = most = 0

    class Counted:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            nonlocal flying, most
            flying += 1
            most = max(most, flying)
            await asyncio.sleep(0)
            flying -= 1
            return [params["number"]]

    sent = 3 * search._CUT_AT_ONCE

    async def merged(_q: Any, ch: Any, *_: Any) -> tuple[list[Any], None, dict[str, Any]]:
        pages = await asyncio.gather(
            *(ch.query_all("SELECT {number:UInt32}", params={"number": i}) for i in range(sent))
        )
        assert pages == [[i] for i in range(sent)]
        return [sum(map(len, pages))], None, {}

    async def plan(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(vector_index_read, "plan", plan)
    monkeypatch.setattr(search, "_merged", merged)
    client = Counted()
    query = _query(audience_withheld=("s",))
    assert await search._cut_nearest(query, client) == [sent]
    assert most == search._CUT_AT_ONCE

    # Two counts on the same client each have their own limit.
    both = await asyncio.gather(*(search._cut_nearest(query, client) for _ in range(2)))
    assert both == [[sent], [sent]]
    assert most == 2 * search._CUT_AT_ONCE


async def test_a_label_count_that_fails_leaves_the_page_and_its_shadow_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _nothing_withheld(monkeypatch)
    _withheld_scope(monkeypatch)
    degradations.begin()
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        page = await search.hybrid_search(_query(counts_labels=True), ch=_Labelled(fails=True))
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == ["knowledge: audience_uncounted (ConnectionError)"]


@pytest.mark.parametrize(
    ("broken", "slow", "counted"),
    [
        ("label", False, {"audience": {("s", "doc/1")}}),
        ("label", True, {"audience": {("s", "doc/1")}}),
        ("cut", False, {"label": {("k~derived", "doc/w1")}}),
    ],
)
async def test_the_cut_and_the_label_counts_stand_apart(
    monkeypatch: pytest.MonkeyPatch, broken: str, slow: bool, counted: dict[str, Any]
) -> None:
    """Fails when a scan of the rows withheld for their label that fails or runs past the
    wait drops the count of the namespaces the audience cut beside it, or a cut read that
    fails drops the label count: each is a count of its own, and the one left uncounted
    marks the tally."""
    _nothing_withheld(monkeypatch)
    _withheld_scope(monkeypatch)

    async def cut_nearest(q: search.HybridSearchQuery, ch: Any) -> list[search.ChunkHit]:
        if broken == "cut":
            raise ConnectionError("store down")
        return [search.cut_hit(_row("s", f"doc/{i}", d), d) for i, d in ((1, 0.2), (2, 0.9))]

    monkeypatch.setattr(search, "_cut_nearest", cut_nearest)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.05)
    ch = _Labelled(fails=broken == "label" and not slow, slow=slow)
    degradations.begin()
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        q = _query(audience_withheld=("s",), counts_labels=True)
        page = await search.hybrid_search(q, ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    assert ch.stopped is slow
    # The page's last hit is at 0.3: doc/1 and doc/w1 are nearer, doc/2 and doc/w2 not.
    assert tally.withheld == counted and tally.audience_uncounted
    reason = "TimeoutError" if slow else "ConnectionError"
    assert degradations.current() == [f"knowledge: audience_uncounted ({reason})"]


async def test_the_page_does_not_wait_for_the_label_scope_of_the_cut_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the vector page starts only once the label scope of its namespaces and
    of those the audience cut is loaded, which only the count of the rows withheld for
    their label reads: here that load waits for the page's statement."""
    paged = asyncio.Event()

    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(sorted(targets))
        if "s" in names:
            await asyncio.wait_for(paged.wait(), 5)
        return LabelScope(targets=names, withhold={"k~derived": (7,)} if "k" in names else {})

    class Paged(_Labelled):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if params.get("nss") == ["k"]:
                paged.set()
            return await super().query_all(sql, params, **kw)

    async def cut_slots(q: search.HybridSearchQuery) -> int:
        return 1

    async def cut_nearest(q: search.HybridSearchQuery, ch: Any) -> list[search.ChunkHit]:
        return []

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(search, "_cut_slots", cut_slots)
    monkeypatch.setattr(search, "_cut_nearest", cut_nearest)
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        q = _query(audience_withheld=("s",), counts_labels=True)
        await search.hybrid_search(q, ch=Paged())
    assert tally.counts() == {"label": 1} and tally.withheld["label"] == {("k~derived", "doc/w1")}
    assert not tally.audience_uncounted


@pytest.mark.parametrize("brute_force", [False, True])
async def test_the_label_count_reads_full_precision_when_the_page_scans_exact(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any, brute_force: bool
) -> None:
    """Fails when a search that asks for the exact scan of every namespace counts the rows
    withheld for their label codes first, which can miss a row its page's exact scan
    ranks, or when another search stops counting them codes first where the codes apply."""
    from server.core.vectors import codes_state

    settings_override(vector_search_quantized_codes=True)
    monkeypatch.setattr(codes_state, "codes_apply", lambda *_: True)
    _withheld_scope(monkeypatch)
    ch = _Labelled()
    q = _query(counts_labels=True, brute_force=brute_force)
    await search._label_withheld(
        q, "knowledge_vector", functools.partial(search._nearest_ranked, ch)
    )
    [(sql, _params, _tag)] = ch.counted
    assert ("vector_search_use_quantized_codes = 1" in sql) is not brute_force


class _Directory:
    def __init__(self, kinds: dict[str, str]) -> None:
        self.kinds = kinds
        self.asked: list[list[str]] = []

    async def fanout_namespaces(
        self, org: str, namespaces: list[str], kinds: str | None = None
    ) -> list[str]:
        self.asked.append(list(namespaces))
        wanted = (kinds or "memory").split(",")
        return [ns for ns in namespaces if self.kinds[ns] in wanted]


async def test_the_fan_out_names_the_cut_namespaces_of_its_kinds_up_to_its_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only names the gate noted, none the caller's fan-out reads, of the kinds the
    search spans, sorted and cut at the cap, which says it cut; none under no audience."""
    directory = _Directory({"s": "collection", "j": "collection", "m": "memory", "z": "memory"})
    monkeypatch.setattr(fanout, "directory", lambda: directory)
    monkeypatch.setattr(fanout.reach, "narrowed", lambda: True)
    monkeypatch.setattr(
        fanout.reach, "withheld_namespaces", lambda: frozenset({"s", "j", "m", "k"})
    )
    got = await fanout._audience_cut("acme", ["k"], "collection,memory", 10)
    assert got == AudienceCut(("j", "m", "s")) and directory.asked == [["j", "m", "s"]]
    assert await fanout._audience_cut("acme", ["k"], None, 10) == AudienceCut(("m",))
    capped = await fanout._audience_cut("acme", ["k"], "collection,memory", 2)
    assert capped == AudienceCut(("j", "m"), uncounted=True)
    monkeypatch.setattr(fanout.reach, "narrowed", lambda: False)
    directory.asked.clear()
    assert await fanout._audience_cut("acme", ["k"], "collection", 10) == AudienceCut()
    assert directory.asked == []


@pytest.fixture
def answer_cut() -> coverage_tally.AnswerCut:
    """An assistant answer's cut, `s` and `j`, which a search of the answer's token reads
    (`HybridSearchQuery.answer_cut`)."""
    return coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))


def _carrying(cut: coverage_tally.AnswerCut, **kw: Any) -> search.HybridSearchQuery:
    """The query of a search knowledge.search makes with the answer's token: its legs
    count the answer's cut (`knowledge_search._namespaces_search`)."""
    return _query(answer_cut=cut.names, **kw)


async def test_the_answers_cut_is_ranked_beside_the_page_and_counted_into_the_answer_alone(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut
) -> None:
    """A search an answer's tool call makes reads only the answer's set: the answer's cut
    is ranked in a read of its own beside the page, and the documents at or nearer than
    the page's last hit are counted into the answer's cut, never into the search's tally
    or notes; a short page counts every one it ranked. Fails when a chunk of the cut is
    served or counted where the search's reply would show it."""
    _nothing_withheld(monkeypatch)
    rows = (
        _row("k", "a", 0.1),
        _row("k", "b", 0.3),
        _row("s", "doc/1", 0.2),
        _row("s", "doc/2", 0.3),
        _row("j", "doc/9", 0.5),
    )
    degradations.begin()
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        page = await search.hybrid_search(_carrying(answer_cut), ch=_Scans(*rows))
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    # The page's last hit is b (0.3): doc/1 and doc/2 are at or nearer, doc/9 past it.
    assert answer_cut.found == {("s", "doc/1"), ("s", "doc/2")}
    assert tally.counts() == {} and not tally.audience_uncounted
    assert degradations.current() == []
    # A page of a alone is short: doc/9 counts too, ranked among the cut's nearest two.
    short = coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))
    with coverage_tally.carrying(short), coverage_tally.collect():
        await search.hybrid_search(_carrying(short), ch=_Scans(rows[0], rows[2], rows[4]))
    assert short.found == {("s", "doc/1"), ("j", "doc/9")}


def test_a_shadow_chunk_of_the_answers_cut_counts_for_its_target() -> None:
    """A cut namespace's readable shadow is ranked with it (`_shadow_scan`), its chunks
    named by the shadow: each counts for the namespace the cut names, and a shadow of a
    namespace outside the cut counts for none."""
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    held = [(("s~derived", "doc/3"), -0.1), (("p~derived", "doc/4"), -0.1)]
    with coverage_tally.carrying(cut):
        coverage_tally.rank_withheld("semantic", ("k",), held, [], 2, carried=True)
    assert cut.found == {("s~derived", "doc/3")}


async def test_a_search_of_two_passes_counts_the_answers_cut_against_their_merged_page(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut
) -> None:
    """The private pass's page of one is short, so on its own every chunk of the cut it
    ranked would count; the public pass fills the page, and only the chunk at or nearer
    than the merged page's last hit is counted, once both end."""
    _nothing_withheld(monkeypatch)
    ch = _Scans(
        _row("k", "a", 0.1),
        _row("p", "b", 0.2),
        _row("p", "c", 0.4),
        _row("s", "doc/1", 0.15),
        _row("s", "doc/2", 0.3),
    )
    q = _carrying(answer_cut)
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        with coverage_tally.passes():
            await search.hybrid_search(q, ch=ch)
            await search.hybrid_search(dataclasses.replace(q, namespaces=("p",)), ch=ch)
            assert answer_cut.found == set(), "nothing is counted before the passes end"
    assert answer_cut.found == {("s", "doc/1")} and tally.counts() == {}


async def test_the_rewrite_leg_reads_none_of_the_answers_cut(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut
) -> None:
    """The rewrite leg runs beside the vector leg, which counts the answer's cut: its own
    statements bind none of it, so the cut is counted once, against the vector leg's
    page. Fails when the rewrite leg ranks the cut too, whose ranking would replace the
    vector leg's in a search of several passes."""
    _nothing_withheld(monkeypatch)
    read: list[list[str]] = []

    class Scans(_Scans):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            read.append(sorted(params["nss"]))
            return await super().query_all(sql, params, **kw)

    q = _carrying(answer_cut, rewrite_vec=[1.0, 0.0])
    assert search.rewrite_query(q).answer_cut == ()
    ch = Scans(_row("k", "a", 0.1), _row("s", "doc/1", 0.2))
    with coverage_tally.carrying(answer_cut), coverage_tally.collect():
        rewritten = await search.rewrite_search(q, ch=ch)
    assert [(h.namespace, h.source_uri) for h in rewritten] == [("k", "a")]
    assert answer_cut.found == set() and all("s" not in nss for nss in read)


@pytest.mark.parametrize("broken", ["no_room", "fails", "slow", "unplanned"])
async def test_a_count_of_the_answers_cut_not_sent_or_not_finished_counts_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, broken: str
) -> None:
    """A count of the answer's cut sent into a full pool is not sent, and one that fails,
    whose statements cannot be planned, or that is still running after the wait is
    stopped: the page is served, nothing is counted, and neither the tally nor the
    request's notes say anything of it."""

    async def unplanned(q: search.HybridSearchQuery) -> int:
        raise ConnectionError("the label scope cannot be read")

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(search, "pool_has_room", lambda slots: broken != "no_room")
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    if broken == "unplanned":
        monkeypatch.setattr(search, "_cut_slots", unplanned)
    ch = _CutFails(slow=broken == "slow")
    degradations.begin()
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        page = await search.hybrid_search(_carrying(answer_cut), ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a")]
    assert answer_cut.found == set() and tally.counts() == {}
    assert not tally.audience_uncounted and degradations.current() == []
    assert ch.stopped is (broken == "slow")


@pytest.mark.parametrize(
    "other",
    [
        coverage_tally.AnswerCut("acme", "another-token", ("s",)),
        coverage_tally.AnswerCut("other-org", "ans-1", ("s",)),
    ],
    ids=["another token", "another org"],
)
async def test_a_request_of_another_token_or_org_reads_none_of_the_answers_cut(
    monkeypatch: pytest.MonkeyPatch, other: coverage_tally.AnswerCut
) -> None:
    """A cut held for the answer's token in its org is read by no request made with another
    token, nor by one of another org made with that token's id: the reply is the one
    without the cut, and no statement binds the cut."""
    ItemSets(monkeypatch)
    plain = await _replied(monkeypatch, None)
    read: list[list[str]] = []
    assert await _replied(monkeypatch, other, read=read) == plain
    assert other.found == set() and read and all("s" not in nss for nss in read)


# ---- a count of the answer's cut runs apart from its request

# The shadow of a namespace of the answer's cut whose label set 9 carries items, and the
# document of that set the caller's per-item check admits.
CUT_SHADOW = "s~derived"
CUT_DOC = per_item_scope.left_out_key("acl-" + "a" * 24, "https://docs.example.com/p")
# The caller, an answer's token, whose tool call reads for a group.
ANSWER_TOKEN = AuthInfo(
    subject="alice",
    org="acme",
    namespaces=("k",),
    roles=(Role.VIEWER,),
    is_service_account=False,
    token_id="ans-1",
)
GROUP = reach.Reach(org="acme", audience=reach.Audience("group", "g", "group:g"))


class ItemSets:
    """The request's label scope loader (`namespace_labels.request_scope`) over stores
    faked here. The namespaces of the answer's cut hold a shadow with a label set that
    carries items, which the caller's per-item check admits and the scope leaves out of
    reads of the caller's rows: loading it spends every item row a memo may load, checks
    its items through a mirror, which marks the request a mirrored read unless the check
    serves none of its rows (`source_access.prepare`), checks a label namespace the
    audience does not read, which the gate notes withheld, and, with `unverified`, one
    whose grant could not be read. The page's namespaces hold none, and each scope of them
    records how many item rows its memo had loaded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, unverified: bool = False) -> None:
        self.unverified = unverified
        self.loaded_before: list[int] = []
        monkeypatch.setattr(namespace_labels, "_removals", self._removals)
        monkeypatch.setattr(namespace_labels, "_scope", self._scope)
        monkeypatch.setattr(namespace_labels, "_with_shadows", self._with_shadows)
        monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)

    async def _removals(self, org: str) -> Any:
        return namespace_labels._Removals(())

    async def _scope(self, auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets, org=org)

    async def _with_shadows(self, org: str, found: LabelScope, **_: Any) -> LabelScope:
        memo = namespace_labels._memo()
        if "s" not in (found.targets or ()):
            self.loaded_before.append(memo.loaded)
            return found
        memo.loaded = label_scope.LABEL_ITEM_ROWS_LOADED_MAX
        if not per_item_scope.current().checks_rows:
            request_work.mark_mirrored()
        reach.note_withheld("hr", "labelled_namespace")
        if self.unverified:
            fail_closed.note_answered_unverified()
        return dataclasses.replace(
            found,
            shadows={CUT_SHADOW: (9,)},
            per_item={CUT_SHADOW: frozenset({9})},
            left_out=frozenset({CUT_DOC}),
            withhold={CUT_SHADOW: (9,)},
        )


@pytest.fixture
def item_sets(monkeypatch: pytest.MonkeyPatch) -> ItemSets:
    return ItemSets(monkeypatch)


async def _replied(
    monkeypatch: pytest.MonkeyPatch,
    cut: coverage_tally.AnswerCut | None,
    *,
    read: list[list[str]] | None = None,
    bound: list[Any] | None = None,
    store: Any = None,
    tags: list[str] | None = None,
    mirrors: bool = True,
    **sent: Any,
) -> tuple[Any, ...]:
    """knowledge.search's reply to the answer's token for the group, which reads `k`, sent
    `include_per_item: true` and `sent`, with `cut` held around it as the answer's tool
    call holds it: the reply whole, coverage block included, the per-item entry the
    transport adds to it, and what the request noted beside: whether its answer is
    verified, the label sets its reads let in, the namespaces its audience cut, and the
    item rows its memo loaded, and whether it read a mirror. `read`: the namespaces each
    vector statement binds, appended; `bound`: the parameters of every statement; `tags`:
    the query tag of every statement; `store`: the statements' answers in place of the
    vector leg's rows here; `mirrors`: whether it asks, beside the search, if its
    namespaces hold mirrored copies the audience cost."""
    from server.core import ch as ch_mod

    class Embedder:
        model_name = "m"

        async def embed(self, text: str) -> list[float]:
            return [0.0, 1.0]

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return names

    async def one_pass(input: Any, namespaces: list[str], search: Any, **_kw: Any) -> Any:
        return await search(namespaces)

    class Store(_Scans):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if bound is not None:
                bound.append(params)
            if tags is not None:
                tags.append(current_query_tag())
            if params and "nss" in params and ("n" in params or "keys" in params):
                if read is not None:
                    read.append(sorted(params["nss"]))
                return await super().query_all(sql, params, **kw)
            return []

    async def nothing_withheld(org: str, namespaces: Any, **_: Any) -> Withheld:
        return Withheld()

    async def group_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"k"})

    async def no_mirrors(org: str, namespaces: list[str]) -> None:
        return None

    if store is None:
        store = Store(_row("k", "a", 0.1), _row("k", "b", 0.3), _row("s", "doc/1", 0.2))
    monkeypatch.setattr(copy_freshness, "withheld", nothing_withheld)
    monkeypatch.setattr(reach, "_namespaces", group_reads)
    monkeypatch.setattr(knowledge_search, "get_embedder", Embedder)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)
    monkeypatch.setattr(knowledge_search, "_search_private_first", one_pass)
    unasked = list if mirrors else lambda names: []
    monkeypatch.setattr(knowledge_search, "audience_mirrors_unasked", unasked)
    monkeypatch.setattr(knowledge_search, "note_audience_mirrors", no_mirrors)
    monkeypatch.setattr(ch_mod, "get_client", lambda: store)
    context.set_current_auth(ANSWER_TOKEN)
    request_work.begin()
    degradations.begin()
    per_item_scope.bind(PerItemScope(Items.ADMITTED, Rows.ADMITTED, counts=True))
    with (
        reach.bound(GROUP),
        request_work.collect_served() as served,
        coverage_tally.carrying(cut),
        per_item_scope.counting(),
    ):
        out = await knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(
                **{
                    "org": "acme",
                    "namespace": "k",
                    "query": "renewal",
                    "search_mode": "semantic",
                    "coverage": "full",
                    "include_per_item": True,
                    **sent,
                }
            )
        )
        noted = (reach.withheld_namespaces(), served.admitted)
    return (
        out.model_dump(mode="json"),
        per_item_scope.applied_entry(),
        fail_closed.answered_unverified(),
        noted,
        namespace_labels._memo().loaded,
        request_work.mirror_marked(),
    )


async def test_a_count_of_the_answers_cut_leaves_the_knowledge_search_reply_as_it_was(
    monkeypatch: pytest.MonkeyPatch, item_sets: ItemSets
) -> None:
    """The answer's cut holds a label set that carries items: its count loads the set's
    scope, spends every item row a memo may load, checks the set's items, checks a label
    namespace the group does not read and leaves the set's document out. None of it
    reaches the reply, its coverage block or per-item entry, the request's record of what
    it let in, cut or read through a mirror, or the item rows the request's own reads may
    load; the candidate ranked onto the page is counted into the answer's cut alone. Fails
    when the count shares the request's label scopes, item memo, reach or per-item scope."""
    plain = await _replied(monkeypatch, None)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    held = await _replied(monkeypatch, cut)
    assert cut.found == {("s", "doc/1")}, "the count ran"
    assert held == plain
    reply, entry, unverified, (withheld, admitted), loaded, mirrored = held
    assert [hit["namespace"] for hit in reply["results"]] == ["k", "k"]
    [leg] = reply["coverage"]["legs"]
    assert leg["state"] == "searched" and reply["coverage"]["withheld"] == {}
    assert entry is not None and entry.left_out == 0 and not unverified
    assert withheld == frozenset() and CUT_SHADOW not in admitted and loaded == 0
    assert not mirrored
    assert item_sets.loaded_before and set(item_sets.loaded_before) == {0}


async def test_a_count_apart_keeps_its_degradation_notes_to_itself() -> None:
    """A note the count takes, an unread mirror for one, stays inside it: the request's
    `degraded` names nothing of a read its reply does not carry. Fails when the
    count notes into the request's degradations."""
    degradations.begin()

    async def read() -> int:
        degradations.partial("knowledge", "mirror_unread")
        return 1

    assert await coverage_tally.apart(read()) == 1
    assert degradations.current() == []


def _binds(params: Any, name: str) -> bool:
    """Whether a statement's parameters bind the namespace `name`, alone or in a list."""
    values = params.values() if isinstance(params, dict) else ()
    return any(
        v == name or (isinstance(v, (list, tuple, set, frozenset)) and name in v) for v in values
    )


def _worded(ns: str, uri: str, dated_at: str, score: float) -> dict[str, Any]:
    """A chunk a search by date or by words reads: its key, its document's date and its
    score, with the columns its hit is built from."""
    bits = struct.unpack("<Q", struct.pack("<d", score))[0]
    return {
        **_hit(ns, uri),
        "revision": 1,
        "dated_at": dated_at,
        "lexical": score,
        "lexical_bits": bits,
        "content": f"renewal terms of {uri}",
    }


# The documents of `k`, enough to fill the rows a leg asks for a page of two, and the
# cut's in `s`: doc/1 is newer and scores higher than every one of them but `a`, so it
# ranks onto the page; doc/2 is older and scores lower than all of them.
WORDED = (
    _worded("k", "a", "2024-03-10 09:00:00", 9.0),
    *(
        _worded("k", uri, f"2024-03-0{day} 09:00:00", day)
        for uri, day in zip("bcdef", (8, 7, 6, 5, 4), strict=True)
    ),
    _worded("s", "doc/1", "2024-03-09 09:00:00", 8.5),
    _worded("s", "doc/2", "2024-02-01 09:00:00", 1.0),
)


class _Worded:
    """The statements of a search by date or by words over the chunks here, each
    answered from those of the namespaces it binds: an order statement by date
    (`page_k`) the newest first, from its position on where it continues a page (`c_*`),
    a ranking from the text (`window`) the best scored first, and a keyed read (`keys`)
    those at its keys. A row that carries a
    `label_set_id` answers only a statement that binds that set (`ls_l*`), as the label
    condition reads it. Every statement's text, parameters and query tag are kept in
    `sent` and `tags`."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.tags: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        params = params or {}
        self.sent.append((sql, params))
        self.tags.append(current_query_tag())
        names = params.get("nss") or ()
        sets = {
            i for k, v in params.items() if k.startswith("ls_l") and isinstance(v, list) for i in v
        }
        found = [
            r
            for r in self.rows
            if r["namespace"] in names and r.get("label_set_id") in {None, *sets}
        ]
        if "page_k" in params:
            if "c_ns" in params:
                after = tuple(params[k] for k in ("c_at", "c_ns", "c_uri", "c_version"))
                found = [r for r in found if _position(r) < after]
            return sorted(found, key=lambda r: r["dated_at"], reverse=True)[: params["page_k"]]
        if "window" in params:
            return sorted(found, key=lambda r: -r["lexical"])[: params["window"]]
        if "keys" in params:
            keys = {tuple(key)[:4] for key in params["keys"]}
            return [r for r in found if search.key_of(_as_hit(r)) in keys]
        return []


def _position(row: dict[str, Any]) -> tuple[Any, ...]:
    """A row's position in the order by date: its date, namespace, address and version."""
    at = datetime.fromisoformat(row["dated_at"])
    return (at, row["namespace"], row["source_uri"], row["doc_version"])


def _as_hit(row: dict[str, Any]) -> search.ChunkHit:
    return search.ChunkHit(
        row["namespace"], row["source_uri"], row["chunk_idx"], "", [], 0.0, row["doc_version"]
    )


def _by_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search by words ranks every namespace from its text, under warm statistics."""
    from server.knowledge.app import search_legs

    async def stats(ch: Any, **_: Any) -> tuple[float, list[float]]:
        return 3.0, [1.0]

    async def posted(ch: Any, **_: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(search_legs.knowledge_bm25, "lexical_stats", stats)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", posted)


def _cut_statements(store: _Worded, name: str) -> list[tuple[str, dict[str, Any]]]:
    return [(sql, params) for sql, params in store.sent if _binds(params, name)]


@pytest.mark.parametrize(
    "sent",
    [{"search_mode": "lexical", "top_k": 2}, {"order": "recent", "top_k": 2}],
    ids=["lexical", "recent"],
)
async def test_a_document_search_by_words_or_by_date_counts_the_answers_cut_beside_its_page(
    monkeypatch: pytest.MonkeyPatch, item_sets: ItemSets, sent: dict[str, str]
) -> None:
    """A search by words alone (`search_mode: lexical`) or by date (`order: recent`, which
    serves it as lexical) ranks the answer's cut in a statement of its own beside its
    page, as the vector leg does: the cut's document that ranks onto the page is counted
    into the answer alone, the one past it is not, and the reply is the one with no cut.
    Fails when a search with no vector leg leaves the cut uncounted, or serves or names it
    in its reply."""
    _by_words(monkeypatch)
    plain = await _replied(monkeypatch, None, store=_Worded(*WORDED), **sent)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    store = _Worded(*WORDED)
    held = await _replied(monkeypatch, cut, store=store, **sent)
    assert [hit["source_uri"] for hit in held[0]["results"]] == ["a", "b"]
    assert cut.found == {("s", "doc/1")} and cut.labelled == set()
    assert held == plain
    [(sql, params)] = _cut_statements(store, "s")
    assert "content," not in sql, "the count reads no text"


async def test_an_identifier_search_by_date_counts_the_cut_document_that_holds_it(
    monkeypatch: pytest.MonkeyPatch, item_sets: ItemSets
) -> None:
    """The latest mention of an identifier, looked up with `contains` set to it and
    `order: "recent"`, as the assistant is told to find a latest mention, and with
    `contains_whole`, as it is told to search an identifier, matches the cut's documents
    by the same literal, whole: the cut document newer than the page's last is counted
    into the answer alone, and the reply is the one with no cut. Fails when a literal
    search by date leaves the cut uncounted or ranks it without the literal."""
    lookup = {"query": "INC-4471", "contains": "INC-4471", "contains_whole": True, "top_k": 2}
    sent = {**lookup, "order": "recent"}
    plain = await _replied(monkeypatch, None, store=_Worded(*WORDED), **sent)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    store = _Worded(*WORDED)
    held = await _replied(monkeypatch, cut, store=store, **sent)
    assert cut.found == {("s", "doc/1")} and held == plain
    [(sql, params)] = _cut_statements(store, "s")
    [(page_sql, page_params)] = [(q, p) for q, p in store.sent if "page_k" in p and _binds(p, "k")]
    assert params["needle"] == page_params["needle"] == "INC-4471"
    assert sql.count("{needle:String}") == page_sql.count("{needle:String}") >= 1


@pytest.mark.parametrize(
    ("sent", "automatic"),
    [(True, False), ("own", False), (False, False), (True, True)],
    ids=["true", "own", "false", "true, clamped"],
)
async def test_a_count_apart_reads_the_per_item_rows_its_request_serves(
    sent: per_item_scope.Sent, automatic: bool
) -> None:
    """The count reads under the scope the request's `include_per_item` resolves to, its
    items, rows and limits, so it reads no per-item row the request leaves out; it checks
    items as a read that serves none, which marks no mirrored read
    (`PerItemScope.checks_rows`), and runs no item check only to count what it leaves out,
    which no answer carries (`namespace_labels._counts_items`). Fails when the count reads
    every row the item check admits whatever the request serves, or checks items to count
    for a request that serves none."""
    facts = per_item_scope.RequestFacts(
        op="knowledge.search", transport="http", automatic=automatic
    )
    request = per_item_scope.resolve(per_item_scope.CensusClass.READ, sent, facts)
    assert bool(request.clamp) is automatic

    async def read() -> tuple[PerItemScope, bool]:
        return per_item_scope.current(), namespace_labels._counts_items(Rows.OWN)

    per_item_scope.bind(request)
    seen = await coverage_tally.apart(read())
    assert seen == (dataclasses.replace(request, counts=False, checks_rows=True), False)
    assert per_item_scope.current() is request
    assert namespace_labels._counts_items(Rows.OWN) is (sent is not True)


async def test_a_count_of_the_answers_cut_that_could_not_verify_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate check of the count that could not verify leaves the request's answer
    verified, and the count, which may have missed rows, counts nothing."""
    ItemSets(monkeypatch, unverified=True)
    plain = await _replied(monkeypatch, None)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    assert await _replied(monkeypatch, cut) == plain
    assert cut.found == set() and plain[2] is False


# ---- rows of the answer's set labelled with a namespace of its cut


def _labelled_for_asker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A label scope of `k` that withholds `k`'s shadow set 7 only where it is judged for
    an answer's asker whose cut holds `s` (`namespace_labels.judged_for_asker`)."""

    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(sorted(targets))
        judged = namespace_labels._asker_cut.get() or frozenset()
        withhold = {"k~derived": (7,)} if "k" in names and "s" in judged else {}
        return LabelScope(targets=names, withhold=withhold)

    monkeypatch.setattr(label_scope, "scope", scope)


async def test_the_vector_leg_counts_the_rows_labelled_with_the_answers_cut_into_the_answer(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut
) -> None:
    """A shadow row of a namespace the answer reads whose label set names a namespace of
    the answer's cut is left out by the token's label check: the vector leg scans those
    rows beside its page, in a count of its own judged for the asker, and the row at or
    nearer than the page's last hit is counted into the answer alone under `label`, never
    into the search's tally or notes. Fails when such a row is served, counted where the
    search's reply would show it, counted past the page, or not counted."""

    async def no_cut(q: search.HybridSearchQuery, ch: Any) -> list[search.ChunkHit]:
        return []

    _nothing_withheld(monkeypatch)
    _labelled_for_asker(monkeypatch)
    monkeypatch.setattr(search, "_cut_nearest", no_cut)
    ch = _Labelled()
    degradations.begin()
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        with query_tag("knowledge.search req-1"):
            page = await search.hybrid_search(_carrying(answer_cut), ch=ch)
    assert [(h.namespace, h.source_uri) for h in page] == [("k", "a"), ("k", "b")]
    # The page's last hit is at 0.3: doc/w1 (0.2) counts, doc/w2 (0.9) does not.
    assert answer_cut.labelled == {("k~derived", "doc/w1")} and answer_cut.found == set()
    assert tally.counts() == {} and not tally.audience_uncounted
    assert degradations.current() == []
    [(sql, params, tag)] = ch.counted
    columns, _, _where = " ".join(sql.split()).partition(" FROM loom.chunks ")
    assert "content" not in columns and params["ls_l0"] == [7]
    assert tag == "knowledge.search req-1 audience_count"


@pytest.mark.parametrize("leg", ["lexical", "recent"])
async def test_a_search_by_words_or_by_date_counts_the_rows_labelled_with_the_answers_cut(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, leg: str
) -> None:
    """The legs ranked by words or by date count the same rows beside their page, each by
    its own order: doc/w1 scores higher and is newer than the page's last hit, doc/w2
    neither. Fails when either leg leaves them uncounted or counts them into the search's
    own tally."""
    rows = (
        *WORDED,
        _worded("k~derived", "doc/w1", "2024-03-09 12:00:00", 8.7),
        _worded("k~derived", "doc/w2", "2024-01-01 09:00:00", 0.5),
    )
    _nothing_withheld(monkeypatch)
    _labelled_for_asker(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    store = _Worded(*rows)
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        if leg == "lexical":
            hits = await search.lexical_search(_keyword(answer_cut=answer_cut.names), ch=store)
        else:
            q = _query(answer_cut=answer_cut.names, recent=True, tokens=["renewal"])
            hits = (await search.recent_page(q, ch=store)).hits
    assert [(h.namespace, h.source_uri) for h in hits] == [("k", "a"), ("k", "b")]
    assert answer_cut.labelled == {("k~derived", "doc/w1")}
    assert answer_cut.found == {("s", "doc/1")}, "the cut's own count stands beside it"
    assert tally.counts() == {}


@pytest.mark.parametrize("fused", [False, True], ids=["alone", "fused"])
async def test_the_word_legs_counts_of_the_answer_rank_no_more_than_the_page(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, fused: bool
) -> None:
    """The word leg ranks two pages to order a tie group at its cut, but its counts of the
    answer rank one page, as the vector and date counts do: of four documents of the cut
    and four rows labelled with it, each scoring above the page's last hit, the two of
    each that would have filled a page of two are counted, by a word search alone and by
    a fused one's word leg (`page_k`). Fails when the word leg counts more than its page
    could have served."""
    at = "2024-03-09 09:00:00"
    cut_rows = (
        *(_worded("s", f"doc/{n}", at, 9.9 - n / 10) for n in range(1, 5)),
        *(_worded("k~derived", f"doc/w{n}", at, 9.85 - n / 10) for n in range(1, 5)),
    )
    _nothing_withheld(monkeypatch)
    _labelled_for_asker(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    store = _Worded(*WORDED, *cut_rows)
    q = _keyword(answer_cut=answer_cut.names)
    if fused:
        q = dataclasses.replace(q, top_k=20, page_k=2, rows_after_fusion=True)
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        hits = await search.lexical_search(q, ch=store)
    assert [h.source_uri for h in hits][:2] == ["a", "b"]
    assert answer_cut.found == {("s", "doc/1"), ("s", "doc/2")}
    assert answer_cut.labelled == {("k~derived", "doc/w1"), ("k~derived", "doc/w2")}
    assert tally.counts() == {}
    windows = [p["window"] for _sql, p in store.sent if "window" in p and not _binds(p, "k")]
    assert windows == [2, 2], "each count ranks a page"


async def _no_postings(ch: Any, **_: Any) -> frozenset[str]:
    return frozenset()


class _LabelWorld:
    """The request's label scope loader over stores faked here, `_with_shadows` itself
    run: `k`'s shadow holds set 7, labelled with `k` and `hr`. The answer's token reads
    `k` alone, as the group does, so the gate refuses `hr` and the set is read by no
    request of the answer."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.auth import authz
        from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets

        held = {"k~derived": ShadowSets((ShadowSet(7, ("k#0", "hr#0")),))}

        async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
            return {s: held.get(s, ShadowSets()) for s in shadows}

        async def row_reach(org: str, name: str, role: Any = None) -> bool:
            return name == "k"

        async def facts(org: str, names: Any) -> dict[str, Any]:
            return {n: NamespaceLabelFacts() for n in names}

        async def removals(org: str) -> Any:
            return namespace_labels._Removals(())

        async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
            return LabelScope(targets=targets, org=org)

        monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(namespace_labels, "facts", facts)
        monkeypatch.setattr(namespace_labels, "_removals", removals)
        monkeypatch.setattr(namespace_labels, "_scope", plain)
        monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)


class _ShadowScans(_Scans):
    """`_replied`'s vector scans over the rows here, and the scan of `k`'s shadow rows,
    which answers two, doc/w1 nearer than the page's last hit and doc/w2 past it."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        super().__init__(*rows)
        self.shadow_scans = 0

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if params and params.get("nss") == ["k~derived"]:
            self.shadow_scans += 1
            return [_row("k~derived", "doc/w1", 0.2), _row("k~derived", "doc/w2", 0.9)]
        if params and "nss" in params and ("n" in params or "keys" in params):
            return await super().query_all(sql, params, **kw)
        return []


@pytest.mark.parametrize(
    ("cut_names", "labelled"),
    [(("hr",), {("k~derived", "doc/w1")}), (("finance",), set())],
    ids=["the asker reads the label", "the asker does not"],
)
async def test_a_row_labelled_with_a_namespace_of_the_answers_cut_is_counted_into_the_answer(
    monkeypatch: pytest.MonkeyPatch, cut_names: tuple[str, ...], labelled: set[Any]
) -> None:
    """A row of `k`, which the group reads, labelled with `hr` too: the answer's token
    cannot read `hr`, so its label check leaves the row out, and the request's own count
    sees nothing withheld. Where the answer's cut holds `hr`, a namespace the asker reads
    and the group does not, the count judged for the asker counts the row into the answer
    alone under `label`; where it does not, the asker cannot read the row, and nothing is
    counted. Either way the knowledge.search reply is the one with no cut. Fails when the
    row reaches the reply or its coverage, when the asker is not told of a row it reads, or
    when one it cannot read is counted."""
    _LabelWorld(monkeypatch)
    # Enough rows of `k` to fill the rows the vector leg asks for a page of two.
    rows = tuple(
        _row("k", uri, d) for uri, d in zip("abcdef", (0.1, 0.3, 0.4, 0.5, 0.6, 0.7), strict=True)
    )
    plain = await _replied(monkeypatch, None, store=_ShadowScans(*rows), top_k=2)
    cut = coverage_tally.AnswerCut("acme", "ans-1", cut_names)
    store = _ShadowScans(*rows)
    held = await _replied(monkeypatch, cut, store=store, top_k=2)
    assert cut.labelled == labelled and cut.found == set()
    assert held == plain
    reply = held[0]
    assert [hit["source_uri"] for hit in reply["results"]] == ["a", "b"]
    assert reply["coverage"]["withheld"] == {}
    assert store.shadow_scans == len(labelled), "a set no one judged withheld is not read"


async def test_a_row_labelled_with_the_answers_cut_whose_gate_check_cannot_verify_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count judged for the asker asks the gate of `hr` again, in checks of its own
    (`namespace_labels.judged_for_asker`), and that check cannot be verified, while the
    request's own check of `hr` is a refusal it verified: the row labelled with `hr` is
    counted for no one, the reply is the one with no cut, and the request's answer stays
    verified. Fails when a check the count could not verify counts a row, or marks the
    request's answer unverified."""
    from server.auth import authz

    _LabelWorld(monkeypatch)

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        if name == "hr" and namespace_labels._asker_cut.get() is not None:
            return None
        return name == "k"

    monkeypatch.setattr(authz, "row_reach", row_reach)
    rows = tuple(
        _row("k", uri, d) for uri, d in zip("abcdef", (0.1, 0.3, 0.4, 0.5, 0.6, 0.7), strict=True)
    )
    plain = await _replied(monkeypatch, None, store=_ShadowScans(*rows), top_k=2)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("hr",))
    store = _ShadowScans(*rows)
    held = await _replied(monkeypatch, cut, store=store, top_k=2)
    assert cut.labelled == set() and cut.found == set()
    assert held == plain and held[2] is False, "the answer stays verified"


class _NearestScans(_Scans):
    """`_Scans`, and a count's scan of shadow rows (`search._nearest_keys`), which binds
    its limit as `top_k`: the rows here of the namespaces it binds, nearest first."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "n" in params or "keys" in params:
            return await super().query_all(sql, params, **kw)
        found = sorted(
            (r for r in self.rows if r["namespace"] in params["nss"]), key=lambda r: r["distance"]
        )
        return found[: params["top_k"]]


@pytest.mark.parametrize("leg", ["semantic", "lexical"])
async def test_a_fused_legs_counts_of_the_answer_rank_against_the_page_and_not_its_pool(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, leg: str
) -> None:
    """Each leg of a fused search reads twenty rows for a page of two
    (`search_legs.fused_rows`). Beside it, the counts of the answer's cut and of the rows
    labelled with it rank against the page the search serves (`page_k`): doc/1 and doc/w1,
    ahead of the leg's second row, count; doc/2 and doc/w2, past it, do not, though
    against the leg's pool, short of its twenty rows, every one would. Fails when a fused
    leg counts for the answer what it ranks past the page."""
    _nothing_withheld(monkeypatch)
    _labelled_for_asker(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    if leg == "semantic":
        store: Any = _NearestScans(
            _row("k", "a", 0.1),
            _row("k", "b", 0.3),
            _row("k", "c", 0.5),
            _row("s", "doc/1", 0.2),
            _row("s", "doc/2", 0.4),
            _row("k~derived", "doc/w1", 0.2),
            _row("k~derived", "doc/w2", 0.4),
        )
        plain = _carrying(answer_cut)
    else:
        store = _Worded(
            *WORDED,
            _worded("k~derived", "doc/w1", "2024-03-09 12:00:00", 8.7),
            _worded("k~derived", "doc/w2", "2024-03-07 12:00:00", 7.5),
        )
        plain = _keyword(answer_cut=answer_cut.names)
    run = search.hybrid_search if leg == "semantic" else search.lexical_search
    counted = {}
    for page_k in (2, 0):
        cut = coverage_tally.AnswerCut("acme", "ans-1", answer_cut.names)
        q = dataclasses.replace(plain, top_k=20, page_k=page_k, rows_after_fusion=True)
        with coverage_tally.carrying(cut), coverage_tally.collect() as tally:
            await run(q, ch=store)
        assert tally.counts() == {}
        counted[page_k] = (cut.found, cut.labelled)
    assert counted[2] == ({("s", "doc/1")}, {("k~derived", "doc/w1")})
    pool = ({("s", "doc/1"), ("s", "doc/2")}, {("k~derived", "doc/w1"), ("k~derived", "doc/w2")})
    assert counted[0] == pool, "against the leg's pool alone, every one counts"


class _BothScans(_NearestScans):
    """`_NearestScans`, and a ranking from the text (`window`) as `_Worded` answers it."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "window" in params:
            return await _Worded(*self.rows).query_all(sql, params, **kw)
        return await super().query_all(sql, params, **kw)


def _both_store() -> _BothScans:
    """The chunks of `WORDED`, each with a distance too: the cut's doc/1 is nearer and
    scores higher than the page's second hit, doc/2 neither; `k`'s shadow rows doc/w1 and
    doc/w2 likewise."""
    rows = [
        {**row, "distance": distance}
        for row, distance in zip(WORDED, (0.1, 0.3, 0.5, 0.6, 0.7, 0.8, 0.2, 0.9), strict=True)
    ]
    return _BothScans(
        *rows,
        {**_worded("k~derived", "doc/w1", "2024-03-09 12:00:00", 8.7), "distance": 0.2},
        {**_worded("k~derived", "doc/w2", "2024-01-01 09:00:00", 0.5), "distance": 0.9},
    )


def _fused_answer_query(cut: coverage_tally.AnswerCut) -> search.HybridSearchQuery:
    """The query of each leg of a fused search for a page of two under `cut`."""
    q = _keyword(answer_cut=cut.names)
    return dataclasses.replace(q, top_k=20, page_k=2, rows_after_fusion=True)


async def test_the_counts_beside_a_fused_searchs_legs_build_each_label_scope_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vector and word legs of a fused search each count, apart from the request and
    at once, the answer's cut and the rows labelled with it. Under `counts_share_scopes`,
    which `knowledge.search` binds around its legs, the token's own scope over the cut is
    built once between the two cut counts and the scope judged for the asker once between
    the two label counts; without it each count builds its own. Either way each leg counts
    the same rows. Fails when a leg's count builds a scope the other leg's count built."""
    built: list[tuple[frozenset[str] | None, tuple[str, ...]]] = []

    async def with_shadows(org: str, scope: LabelScope, **_: Any) -> LabelScope:
        judged = namespace_labels._asker_cut.get()
        built.append((judged, tuple(scope.targets or ())))
        await asyncio.sleep(0.01)  # the other leg's count asks while this one builds
        labelled = scope.targets == ("k",) and "s" in (judged or ())
        return dataclasses.replace(scope, withhold={"k~derived": (7,)} if labelled else {})

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets, org=org)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: ANSWER_TOKEN)
    store = _both_store()
    cut_names = frozenset({"s", "j"})
    for shared in (True, False):
        built.clear()
        cut = coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))
        q = _fused_answer_query(cut)
        block = namespace_labels.counts_share_scopes() if shared else contextlib.nullcontext()
        with coverage_tally.carrying(cut), coverage_tally.collect() as tally, block:
            await asyncio.gather(
                search.hybrid_search(q, ch=store), search.lexical_search(q, ch=store)
            )
        assert cut.found == {("s", "doc/1")} and cut.labelled == {("k~derived", "doc/w1")}
        assert tally.counts() == {}
        counts = 1 if shared else 2
        assert built.count((None, ("j", "s"))) == counts, "the token's scope of the cut"
        assert built.count((cut_names, ("k",))) == counts, "the scope judged for the asker"


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "unreadable"])
async def test_the_cut_counts_of_a_fused_search_whose_cut_label_state_is_unread_count_nothing(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    """Through the request's label scope loader over stores faked here, the vector and word
    legs of a fused search count the answer's cut at once, under `counts_share_scopes`, and
    take the token's scope over the cut in turn: where the label state of the cut's
    shadows can be read, each counts doc/1; where it cannot, the scope serves no shadow row
    and says so (`LabelScope.shadows_unread`) with no check noted unverified, and neither
    count counts, the one that took the scope from the memo too, and the request's answer
    stays verified. Fails when a count whose scope may have missed the cut's shadow rows
    counts what the rest of the cut holds."""
    from server.auth.namespace_labels import ShadowSets

    cut_shadows = {"s~derived", "j~derived"}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        if not readable and cut_shadows.intersection(shadows):
            raise namespace_labels.LabelStateUnavailable()
        return {s: ShadowSets() for s in shadows}

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets, org=org)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    _nothing_withheld(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: ANSWER_TOKEN)
    request_work.begin()
    store = _both_store()
    found: list[set[Any]] = []
    for leg in (search.hybrid_search, search.lexical_search):
        # Each leg's count alone, then both at once beside one another.
        cut = coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))
        with coverage_tally.carrying(cut), coverage_tally.collect() as tally:
            with namespace_labels.counts_share_scopes():
                await leg(_fused_answer_query(cut), ch=store)
        assert tally.counts() == {}
        found.append(cut.found)
    both = coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))
    with coverage_tally.carrying(both), coverage_tally.collect() as tally:
        q = _fused_answer_query(both)
        with namespace_labels.counts_share_scopes():
            await asyncio.gather(
                search.hybrid_search(q, ch=store), search.lexical_search(q, ch=store)
            )
    assert tally.counts() == {}
    counted = {("s", "doc/1")} if readable else set()
    assert found == [counted, counted] and both.found == counted
    assert not fail_closed.answered_unverified()


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_a_fused_search_tells_its_legs_the_page_it_serves(
    monkeypatch: pytest.MonkeyPatch, mode: Any
) -> None:
    """The legs of a fused search, vector and keys or vector, words and keys, read
    `fused_rows` of a page of two and carry the page (`page_k`), which their counts of
    the answer rank against. Fails when a fused leg's query loses the page it serves."""
    from server.knowledge.app import search_legs

    seen: list[search.HybridSearchQuery] = []

    async def leg(q: search.HybridSearchQuery, **_: Any) -> list[Any]:
        seen.append(q)
        return []

    async def stats(ch: Any, **_: Any) -> tuple[float, list[float]]:
        return 3.0, [1.0]

    for name in ("hybrid_search", "lexical_search", "keys_search", "literal_scan"):
        monkeypatch.setattr(search, name, leg)
    monkeypatch.setattr(search, "rewrite_search", leg)
    monkeypatch.setattr(search_legs.knowledge_bm25, "lexical_stats", stats)
    monkeypatch.setattr(search_legs.ch, "get_client", lambda: None)
    q = dataclasses.replace(_keyword(), keys=("eng-12",))
    await search_legs.collect(q, mode, fusion=DEFAULT_FUSION)
    assert seen and {(s.top_k, s.page_k) for s in seen} == {(20, 2)}


async def test_a_deeper_fetch_counts_none_of_the_answers_cut_again(
    monkeypatch: pytest.MonkeyPatch, item_sets: ItemSets
) -> None:
    """A search that leaves stale rows out of a full page fetches again, twice as deep
    (`pg_serving.served_search`): its leading rows are those the first fetch counted the
    answer's cut against, so it sends no count of its own. Fails when the deeper fetch
    reads the cut again, or counts it against its deeper page."""
    from server.knowledge.app import pg_serving

    async def deeper(org: str, fetch: Any, k: int, *, by_date: bool = False) -> Any:
        await fetch(k)
        return await fetch(2 * k), 0

    once: list[Any] = []
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    await _replied(monkeypatch, cut, bound=once)
    monkeypatch.setattr(pg_serving, "served_search", deeper)
    twice: list[Any] = []
    again = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    await _replied(monkeypatch, again, bound=twice)

    def reads(bound: list[Any], name: str) -> int:
        return sum(_binds(params, name) for params in bound)

    assert reads(twice, "k") > reads(once, "k"), "the search fetched twice"
    assert reads(twice, "s") == reads(once, "s") > 0
    assert again.found == cut.found == {("s", "doc/1")}


class _CountsFail:
    """`inner`'s statements, but those of a count beside the page, which bind a namespace
    of the answer's cut or `k`'s shadow, fail, or with `slow` wait until they are
    cancelled, which they then record."""

    def __init__(self, inner: Any, *, slow: bool = False) -> None:
        self.inner = inner
        self.slow = slow
        self.sent = 0
        self.stopped = False

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if _binds(params, "s") or _binds(params, "k~derived"):
            self.sent += 1
            if not self.slow:
                raise ConnectionError("store down")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.stopped = True
                raise
        return await self.inner.query_all(sql, params, **kw)


@pytest.mark.parametrize("broken", ["no_room", "fails", "slow"])
@pytest.mark.parametrize("leg", ["semantic", "lexical", "recent"])
async def test_a_count_of_the_answer_beside_any_leg_not_sent_or_not_finished_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, leg: str, broken: str
) -> None:
    """The counts beside a leg ranked by vector, by words or by date, of the answer's cut
    and of the rows labelled with it, are not sent into a full pool, and those that fail
    or are still running after the wait are stopped: the page is served, nothing is
    counted into the answer, and neither the tally nor the request's notes say anything of
    it. Fails when a count not sent or not finished fails the page, counts, or marks the
    search's own reply."""
    _nothing_withheld(monkeypatch)
    _labelled_for_asker(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    monkeypatch.setattr(search, "pool_has_room", lambda slots: broken != "no_room")
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    if leg == "semantic":
        inner: Any = _NearestScans(
            _row("k", "a", 0.1),
            _row("k", "b", 0.3),
            _row("s", "doc/1", 0.2),
            _row("k~derived", "doc/w1", 0.2),
        )
    else:
        inner = _Worded(*WORDED, _worded("k~derived", "doc/w1", "2024-03-09 12:00:00", 8.7))
    store = _CountsFail(inner, slow=broken == "slow")
    degradations.begin()
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        if leg == "semantic":
            hits = await search.hybrid_search(_carrying(answer_cut), ch=store)
        elif leg == "lexical":
            hits = await search.lexical_search(_keyword(answer_cut=answer_cut.names), ch=store)
        else:
            q = _query(answer_cut=answer_cut.names, recent=True, tokens=["renewal"])
            hits = (await search.recent_page(q, ch=store)).hits
    assert [(h.namespace, h.source_uri) for h in hits] == [("k", "a"), ("k", "b")]
    assert answer_cut.found == set() and answer_cut.labelled == set()
    assert tally.counts() == {} and not tally.audience_uncounted
    assert degradations.current() == []
    assert (store.sent > 0) is (broken != "no_room")
    assert store.stopped is (broken == "slow")


# ---- rows a search by words or by date withheld for their label


class _WithheldSets:
    """The request's label scope loader (`namespace_labels.request_scope`) over stores
    faked here, which notes each scope a read takes as the loader does: `k`'s shadow holds
    set 7, whose every entry the caller holds and the group does not, so the group
    withholds it (`LabelScope.withhold`), unless `withheld` is False, and set 8, which
    names a namespace the caller does not read, so no scope of the request names it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, withheld: bool = True) -> None:
        self.withhold: dict[str, tuple[int, ...]] = {"k~derived": (7,)} if withheld else {}
        monkeypatch.setattr(namespace_labels, "_removals", self._removals)
        monkeypatch.setattr(namespace_labels, "_scope", self._scope)
        monkeypatch.setattr(namespace_labels, "_with_shadows", self._with_shadows)
        monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)

    async def _removals(self, org: str) -> Any:
        return namespace_labels._Removals(())

    async def _scope(self, auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets, org=org)

    async def _with_shadows(self, org: str, found: LabelScope, **_: Any) -> LabelScope:
        if "k" not in (found.targets or ()):
            return found
        return dataclasses.replace(found, withhold=self.withhold)


# `k`'s shadow rows: doc/w1 of set 7 scores higher and is newer than the page's last row,
# doc/w2 of set 7 neither, and doc/x1 of set 8, which the caller cannot read, both.
SHADOW_WORDED = (
    {**_worded("k~derived", "doc/w1", "2024-03-09 12:00:00", 8.7), "label_set_id": 7},
    {**_worded("k~derived", "doc/w2", "2024-01-01 09:00:00", 0.5), "label_set_id": 7},
    {**_worded("k~derived", "doc/x1", "2024-03-09 18:00:00", 8.9), "label_set_id": 8},
)
WORDS_OR_DATE = pytest.mark.parametrize(
    "sent",
    [{"search_mode": "lexical", "top_k": 2}, {"order": "recent", "top_k": 2}],
    ids=["lexical", "recent"],
)


@WORDS_OR_DATE
async def test_a_search_by_words_or_by_date_counts_the_rows_its_audience_withheld_for_their_label(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any]
) -> None:
    """A search by words alone or by date runs no vector leg: beside its page it ranks, by
    its own order, the shadow rows the group withheld for their label, as the vector leg
    scans them, and the one ranked onto the page is counted under `withheld.label`, so the
    leg reads searched. The row of a set the caller cannot read is in no statement. Fails
    when such a search leaves those rows uncounted and its leg partial for the audience,
    serves one, counts one past the page or one the caller cannot read, or reads their
    text."""
    _by_words(monkeypatch)
    _WithheldSets(monkeypatch)
    store = _Worded(*WORDED, *SHADOW_WORDED)
    reply = (await _replied(monkeypatch, None, store=store, **sent))[0]
    assert [hit["source_uri"] for hit in reply["results"]] == ["a", "b"]
    [leg] = reply["coverage"]["legs"]
    assert leg["state"] == "searched" and reply["coverage"]["withheld"] == {"label": 1}
    [(sql, params)] = _cut_statements(store, "k~derived")
    assert params["ls_l0"] == [7] and "content," not in sql


async def _word_or_date_page(leg: str, store: Any, **kw: Any) -> list[search.ChunkHit]:
    """The page of a search of `k` by words (`lexical`) or by date (`recent`), with `kw`
    set on its query."""
    if leg == "lexical":
        return await search.lexical_search(_keyword(**kw), ch=store)
    q = _query(recent=True, tokens=["renewal"], **kw)
    return (await search.recent_page(q, ch=store)).hits


@pytest.mark.parametrize("leg", ["lexical", "recent"])
async def test_a_word_or_date_leg_counts_the_withheld_rows_ranked_onto_its_page(
    monkeypatch: pytest.MonkeyPatch, leg: str
) -> None:
    """The count is a statement of its own beside the page, under the request's query tag
    with a step of its own: of `k`'s shadow rows, doc/w1, ahead of the page's last row, is
    counted under `label` and settles the shadow, doc/w2, past it, is not, and doc/x1, of a
    set the caller cannot read, is not read. A search that counts nothing sends no such
    statement. Fails when a leg ranked by words or by date counts none of them, counts one
    past its page or one the caller cannot read, or spends the count under the request's
    own tag."""
    _nothing_withheld(monkeypatch)
    _withheld_scope(monkeypatch)
    monkeypatch.setattr(lexical_leg.knowledge_bm25, "postings_namespaces", _no_postings)
    store = _Worded(*WORDED, *SHADOW_WORDED)
    with coverage_tally.collect() as tally, query_tag("knowledge.search req-1"):
        tally.labels_taken.add("k~derived")
        hits = await _word_or_date_page(leg, store, counts_labels=True)
    assert [(h.namespace, h.source_uri) for h in hits] == [("k", "a"), ("k", "b")]
    assert tally.withheld == {"label": {("k~derived", "doc/w1")}}
    assert not tally.audience_uncounted
    [tag] = [
        tag for (_, p), tag in zip(store.sent, store.tags, strict=True) if _binds(p, "k~derived")
    ]
    assert tag == "knowledge.search req-1 audience_count"
    store = _Worded(*WORDED, *SHADOW_WORDED)
    with coverage_tally.collect() as tally:
        await _word_or_date_page(leg, store)
    assert _cut_statements(store, "k~derived") == [] and tally.counts() == {}


@pytest.mark.parametrize("broken", ["no_room", "fails", "slow"])
@WORDS_OR_DATE
async def test_a_label_count_of_a_word_or_date_search_not_sent_or_not_finished_leaves_it_partial(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any], broken: str
) -> None:
    """The count beside a search by words or by date is not sent into a full pool, and
    one that fails or is still running after the wait is stopped: the page is served, the
    count is noted for the answer's `degraded` and the leg reads partial for the audience,
    never a zero count. Fails when a count not sent or not finished fails the page or
    reads as counted."""
    _by_words(monkeypatch)
    _WithheldSets(monkeypatch)
    monkeypatch.setattr(coverage_tally, "pool_has_room", lambda slots: broken != "no_room")
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    store = _CountsFail(_Worded(*WORDED, *SHADOW_WORDED), slow=broken == "slow")
    reply = (await _replied(monkeypatch, None, store=store, mirrors=False, **sent))[0]
    assert [hit["source_uri"] for hit in reply["results"]] == ["a", "b"]
    [leg] = reply["coverage"]["legs"]
    assert (leg["state"], leg["reason"]) == ("partial", "audience")
    assert reply["coverage"]["withheld"] == {}
    assert store.sent == (0 if broken == "no_room" else 1)
    assert store.stopped is (broken == "slow")
    [note] = degradations.current()
    assert note.split(" (")[0] == "knowledge: audience_uncounted"
    assert ("no 1 free ClickHouse pool slots" in note) is (broken == "no_room")


@pytest.mark.parametrize(
    "sent",
    [
        {"search_mode": "lexical", "top_k": 2},
        {"order": "recent", "top_k": 2},
        {"search_mode": "semantic", "top_k": 2},
    ],
    ids=["lexical", "recent", "semantic"],
)
async def test_a_label_count_with_no_set_withheld_asks_the_pool_for_no_slot(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any]
) -> None:
    """A search by words, by date or by vector whose audience withholds no label set the
    caller holds loads the label scope beside its page and, finding no set withheld,
    settles nothing, sends no statement under the `audience_count` step and asks the pool
    for no slot: on a full pool, with no other count beside it, its leg reads searched, as
    a search that counts nothing reads. Fails when the count asks for a slot before it
    knows a set is withheld, sends a statement for none, or does not run."""
    _by_words(monkeypatch)
    _WithheldSets(monkeypatch, withheld=False)
    rooms: list[int] = []

    def no_room(slots: int) -> bool:
        rooms.append(slots)
        return False

    monkeypatch.setattr(coverage_tally, "pool_has_room", no_room)
    monkeypatch.setattr(search, "pool_has_room", no_room)
    settled: list[frozenset[str]] = []
    labels_counted = coverage_tally.labels_counted

    def noted(shadows: Any) -> None:
        settled.append(frozenset(shadows))
        labels_counted(shadows)

    monkeypatch.setattr(coverage_tally, "labels_counted", noted)
    tags: list[str] = []
    semantic = sent.get("search_mode") == "semantic"
    store = None if semantic else _Worded(*WORDED, *SHADOW_WORDED)
    reply = (await _replied(monkeypatch, None, tags=tags, store=store, mirrors=False, **sent))[0]
    assert [hit["source_uri"] for hit in reply["results"]] == ["a", "b"]
    [leg] = reply["coverage"]["legs"]
    assert leg["state"] == "searched" and reply["coverage"]["withheld"] == {}
    assert settled == [frozenset()], "the count ran"
    sent_tags = tags if store is None else store.tags
    assert sent_tags, "the page's statements are recorded"
    assert not any("audience_count" in tag.split() for tag in sent_tags)
    assert rooms == [] and degradations.current() == []


async def test_a_later_page_by_date_counts_the_withheld_rows_from_its_cursor_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later page by date counts the rows withheld for their label from its position on,
    as its page reads: doc/w3, older than the position and newer than the page's last row,
    is counted, and doc/w1, newer than the position, which the page before counted, is
    not. Fails when the count of a later page reads past its cursor."""
    _nothing_withheld(monkeypatch)
    _withheld_scope(monkeypatch)
    older = {**_worded("k~derived", "doc/w3", "2024-03-06 12:00:00", 0.4), "label_set_id": 7}
    store = _Worded(*WORDED, *SHADOW_WORDED, older)
    after = (datetime(2024, 3, 8, 9, 0), "k", "b", 1)
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        hits = await _word_or_date_page("recent", store, counts_labels=True, after=after)
    assert [(h.namespace, h.source_uri) for h in hits] == [("k", "c"), ("k", "d")]
    assert tally.withheld == {"label": {("k~derived", "doc/w3")}}
    assert not tally.audience_uncounted
    [(_sql, params)] = _cut_statements(store, "k~derived")
    assert (params["c_at"], params["c_ns"], params["c_uri"]) == after[:3]


async def test_a_hybrid_search_counts_the_rows_withheld_for_their_label_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fused search ranks the rows withheld for their label in one statement, beside its
    vector leg; its word leg sends none. Fails when a fused search ranks them twice or not
    at all."""
    _by_words(monkeypatch)
    _WithheldSets(monkeypatch)
    bound: list[Any] = []
    reply = (await _replied(monkeypatch, None, bound=bound, search_mode="hybrid"))[0]
    assert [hit["source_uri"] for hit in reply["results"]] == ["a", "b"]
    labelled = [
        params
        for params in bound
        if any(k.startswith("ls_l") and v == [7] for k, v in (params or {}).items())
    ]
    assert len(labelled) == 1


async def test_a_fused_search_leaves_the_label_count_to_its_vector_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fused search counts the rows withheld for their label once, beside its vector
    leg; its word leg, which counts them in a search by words alone, leaves them. Fails
    when a fused search ranks them twice or a search by words alone not at all."""
    from server.core import ch as ch_mod
    from server.knowledge.app import search_legs

    asked: dict[str, bool] = {}

    def leg(name: str) -> Any:
        async def run(q: search.HybridSearchQuery, **_: Any) -> list[search.ChunkHit]:
            asked[name] = q.counts_labels
            return []

        return run

    async def stats(ch: Any, **_: Any) -> tuple[float, list[float]]:
        return 3.0, [1.0]

    monkeypatch.setattr(ch_mod, "get_client", RecordingCH)
    monkeypatch.setattr(search_legs.knowledge_bm25, "lexical_stats", stats)
    for name in (
        "hybrid_search",
        "lexical_search",
        "keys_search",
        "literal_scan",
        "rewrite_search",
    ):
        monkeypatch.setattr(search, name, leg(name))
    q = _keyword(counts_labels=True)
    await search_legs.collect(q, "hybrid", fusion=DEFAULT_FUSION)
    assert asked["hybrid_search"] and not asked["lexical_search"]
    asked.clear()
    await search_legs.collect(q, "lexical", fusion=DEFAULT_FUSION)
    assert asked == {"lexical_search": True}
