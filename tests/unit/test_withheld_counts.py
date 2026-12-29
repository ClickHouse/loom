"""How an answer that reports coverage counts the copies its ranked statements withheld
(`copy_freshness.counted_rows`): the counted statement selects the withheld term as the
columns `held` and `stale` and reads twice its rows; the rows served are the ones the
statement sent as it is would return; every ranking counts the held copies ranked ahead
of the last row it serves, a keyword ranking those that score at least the last hit of
the page it serves, and one from postings, which never ranks such a copy, ranks them from
their text beside the ranking; and a request that counts nothing, or withholds nothing,
sends that statement unchanged.

A defect these fail on: a count that reaches past the served head, a held row served, a
crowded head served short instead of read again, a stale copy counted as unverified, a
statement whose text changes when nothing is counted, a count read after the ranking
instead of beside it, a count left running when its ranking fails or failing the page
it counts for, a count taken outside a tally, and a counted statement, or one sent after
it on the same parameters, that reads the copies of a source withheld for an
acknowledgement."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import struct
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import copy_freshness, coverage_tally, lexical_leg, search
from server.knowledge.app.copy_freshness import (
    Withheld,
    count_held,
    counted_rows,
    served_and_held,
)
from server.knowledge.domain.assigned_source import assigned_uri, counted_columns, stale_column
from server.knowledge.store import lexical, source_candidates
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH

ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"
THREE = "33333333-3333-4333-8333-333333333333"
HELD = Withheld(pairs=frozenset({("team", ONE), ("team", TWO)}), stale=frozenset({("team", TWO)}))
# HELD, and the copies of THREE withheld for an acknowledgement.
ACKED = dataclasses.replace(HELD, held_copies=frozenset({("team", THREE)}))


def _row(uri: str, *, held: bool = False, stale: bool = False) -> dict[str, Any]:
    return {"namespace": "team", "source_uri": uri, "held": int(held), "stale": int(stale)}


def _copy(source_id: str, n: int) -> str:
    return assigned_uri(source_id, f"page-{n}")


def test_the_first_unheld_rows_are_served_and_only_held_rows_ahead_counted() -> None:
    rows = [
        _row("a"),
        _row(_copy(ONE, 1), held=True),
        _row(_copy(TWO, 1), held=True, stale=True),
        _row("b"),
        _row(_copy(ONE, 2), held=True),
        _row("c"),
    ]
    got = served_and_held(rows, 2)
    assert [r["source_uri"] for r in got.rows] == ["a", "b"]
    assert got.held == rows[1:3]
    assert not got.short
    with coverage_tally.collect() as tally:
        count_held([*got.held, *got.held])
    assert tally.counts() == {"stale_copy": 1, "unverified_copy": 1}


def test_a_head_crowded_by_held_rows_is_short_only_when_more_may_follow() -> None:
    crowded = [_row(_copy(ONE, n), held=True) for n in range(3)] + [_row("a")]
    assert served_and_held(crowded, 2).short
    assert not served_and_held(crowded[1:], 2).short


async def test_nothing_is_counted_without_an_open_tally() -> None:
    sent: list[Any] = []

    async def read(terms: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        sent.append(terms)
        return [_row("a")]

    assert await counted_rows(HELD, {}, 1, read) == [_row("a")]
    assert sent == [None]


async def test_nothing_withheld_sends_the_statement_as_it_is() -> None:
    sent: list[Any] = []

    async def read(terms: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        sent.append(terms)
        return []

    with coverage_tally.collect() as tally:
        await counted_rows(Withheld(), {}, 3, read)
    assert sent == [None] and tally.counts() == {}


async def test_the_counted_read_serves_what_the_plain_read_would() -> None:
    """One table, read both ways: the counted read's served rows equal the plain read's,
    and only its held rows are counted."""
    table = [
        _row("a"),
        _row(_copy(ONE, 1), held=True),
        _row("b"),
        _row(_copy(TWO, 1), held=True, stale=True),
        _row("c"),
    ]
    window = 2
    sent: list[Any] = []

    async def read(terms: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        sent.append(terms)
        if terms is None:
            return [r for r in table if not r["held"]][:window]
        return table[: window * 2]

    with coverage_tally.collect() as tally:
        params: dict[str, Any] = {}
        got = await counted_rows(HELD, params, window, read)
    plain = await read(None)
    assert got == plain
    assert tally.counts() == {"unverified_copy": 1}
    assert sent[0] is not None and len(sent) == 2
    assert "wh_pairs" in params and "wh_stale" in params


async def test_a_crowded_head_is_read_again_as_it_is() -> None:
    held_rows = [_row(_copy(ONE, n), held=True) for n in range(4)]
    sent: list[Any] = []

    async def read(terms: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        sent.append(terms)
        return [_row("x"), _row("y")] if terms is None else held_rows

    with coverage_tally.collect() as tally:
        got = await counted_rows(HELD, {}, 2, read)
    assert [r["source_uri"] for r in got] == ["x", "y"]
    assert sent[1] is None and len(sent) == 2
    assert tally.counts() == {"unverified_copy": 4}


def test_the_held_columns_are_the_withheld_terms_positive_form() -> None:
    plain: dict[str, Any] = {}
    term = HELD.sql(plain)
    counted: dict[str, Any] = {}
    held, stale, audience = HELD.held_sql(counted)
    assert term == f"NOT ({held})"
    assert "wh_stale" in stale and counted["wh_stale"] == [("team", TWO)]
    assert {k: v for k, v in counted.items() if k != "wh_stale"} == plain
    assert audience == ""
    assert Withheld(pairs=frozenset({("team", ONE)})).held_sql({})[1] == "0"


def test_the_columns_and_limit_change_only_for_a_counted_statement() -> None:
    assert counted_columns(None) == ("", "")
    assert counted_columns(("h", "s", "")) == (", h AS held, s AS stale", " * 2")
    assert stale_column("s", "") == (", s AS stale", "")


async def test_the_ranking_counts_its_copies_and_is_unchanged_otherwise() -> None:
    ch = RecordingCH(strict=False)
    params = {"org": "acme", "toks": ["deploy"], "idfs": [1.0], "avgdl": 3.0}
    await lexical.ranked(ch, ["org = {org:String}"], dict(params), window=5)
    await lexical.ranked(
        ch,
        ["org = {org:String}"],
        dict(params),
        window=5,
        counted=counted_columns(("h1", "s1", "")),
    )
    plain, counted = (" ".join(call.sql.split()) for call in ch.calls)
    assert " AS held" not in plain and "* 2" not in plain
    assert "lexical_bits, h1 AS held, s1 AS stale FROM" in counted
    assert "LIMIT {window:UInt32} * 2" in counted
    assert plain == counted.replace(", h1 AS held, s1 AS stale", "").replace(" * 2", "")


def test_the_date_order_counts_its_copies_and_is_unchanged_otherwise() -> None:
    params = {"org": "acme", "toks": ["deploy"]}
    plain, _ = source_candidates.recent_statement(["org = {org:String}"], params, page_k=4)
    counted, _ = source_candidates.recent_statement(
        ["org = {org:String}"], params, page_k=4, held=("h1", "s1", "")
    )
    assert "h1 AS held, s1 AS stale" in counted and "LIMIT {page_k:UInt32} * 2" in counted
    assert " AS held" not in plain


def _query(top_k: int = 2) -> search.HybridSearchQuery:
    return search.HybridSearchQuery(
        org="acme", namespaces=("team",), embedding_model="m", query_vec=[0.0, 1.0], top_k=top_k
    )


def _hit(uri: str, *, held: bool = False) -> dict[str, Any]:
    return {
        **_row(uri, held=held),
        "chunk_idx": 0,
        "doc_version": 1,
        "content": "",
        "context": "",
        "tags": [],
        "distance": 0.1,
    }


async def test_the_vector_scan_counts_its_copies_under_a_tally(monkeypatch: Any) -> None:
    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> Withheld:
        return HELD

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    ranked = [_hit("a"), _hit(_copy(ONE, 1), held=True), _hit("b")]
    ch = RecordingCH(strict=False).on("FROM loom.chunk_ivf", ranked).on("AS held", ranked)
    with coverage_tally.collect() as tally:
        hits = await search._scan(_query(), ch)
    assert [h.source_uri for h in hits] == ["a", "b"]
    assert tally.counts() == {"unverified_copy": 1}
    # The copy's ranking and the read of its ranked rows both read the withheld copy.
    ranking, read = ch.calls
    assert "FROM loom.chunk_ivf" in ranking.sql and " AS held" in read.sql
    assert "NOT (" not in ranking.sql and "NOT (" not in read.sql

    ch = RecordingCH(strict=False)
    await search._scan(_query(), ch)
    [plain] = ch.calls
    assert "NOT (" in plain.sql and " AS held" not in plain.sql


def _postings(ch: RecordingCH, held: Withheld) -> lexical_leg._Postings:
    q = dataclasses.replace(_query(), tokens=["deploy"], idfs=[1.0], avgdl=3.0)
    scope = ["org = {org:String}"]
    common = {"org": "acme"}
    return lexical_leg._Postings(q, ch, scope, common, {}, bool(held), held=held, scope=scope)


def _page(*scores: float) -> lexical_leg.LexicalPage:
    return lexical_leg.LexicalPage(
        [lexical_leg._unread_hit(("team", f"d{n}", 0, 1), s, 0.0) for n, s in enumerate(scores)]
    )


def _scored_row(uri: str, score: float, *, held: bool = False, stale: bool = False) -> dict:
    bits = struct.unpack("<Q", struct.pack("<d", score))[0]
    return {
        **_row(uri, held=held, stale=stale),
        "chunk_idx": 0,
        "doc_version": 1,
        "lexical": score,
        "lexical_bits": bits,
    }


async def test_the_withheld_copies_of_a_postings_ranking_are_ranked_from_their_text() -> None:
    """The postings never rank a withheld copy: one statement ranks the copies the held
    term names from their text, selecting `stale` over the ranking's first window, every
    row it reads being held; those that score at least the page's last hit are counted,
    or every one when the page is short."""
    rows = [
        _scored_row(_copy(ONE, 1), 3.0, held=True),
        _scored_row(_copy(TWO, 1), 2.0, held=True, stale=True),
        _scored_row(_copy(ONE, 2), 0.5, held=True),
    ]
    ch = RecordingCH(strict=False).on("AS stale", rows)
    held = await lexical_leg._held_rows(_postings(ch, HELD))
    [statement] = ch.calls
    sql = " ".join(statement.sql.split())
    assert "startsWith(source_uri, {wh_prefix:String})" in sql
    assert "AS stale" in sql and "AS held" not in sql
    assert sql.endswith("LIMIT {window:UInt32}")
    with coverage_tally.collect() as tally:
        lexical_leg._count_ahead(_query(), held, _page(4.0, 1.0))
    assert tally.counts() == {"unverified_copy": 1, "stale_copy": 1}
    with coverage_tally.collect() as tally:
        lexical_leg._count_ahead(_query(), held, _page(4.0))
    assert tally.counts() == {"unverified_copy": 2, "stale_copy": 1}


def _ranked_postings_beside(
    monkeypatch: pytest.MonkeyPatch, held: Withheld, page: Any, held_rows: Any
) -> RecordingCH:
    ch = RecordingCH(strict=True)

    async def reads(q: Any, ch: Any, pruned: Any) -> lexical_leg._Postings:
        return _postings(ch, held)

    monkeypatch.setattr(lexical_leg, "_postings_reads", reads)
    monkeypatch.setattr(lexical_leg, "_ranked_postings", page)
    monkeypatch.setattr(lexical_leg, "_held_rows", held_rows)
    return ch


async def test_a_postings_page_ranks_its_withheld_copies_beside_the_ranking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count's statement runs while the ranking does: the ranking here waits for it
    to start, so a count read after the page never gets there."""
    started = asyncio.Event()

    async def page(reads: Any) -> lexical_leg.LexicalPage:
        await asyncio.wait_for(started.wait(), 5)
        return _page(4.0, 1.0)

    async def held_rows(reads: Any) -> list[dict[str, Any]]:
        started.set()
        return [_scored_row(_copy(ONE, 1), 3.0, held=True), _scored_row(_copy(ONE, 2), 0.5)]

    ch = _ranked_postings_beside(monkeypatch, HELD, page, held_rows)
    with coverage_tally.collect() as tally:
        got = await lexical_leg._postings_page(_query(), ch)
        assert tally.counts() == {}, "counted against the page `rank` serves"
        lexical_leg._count_ahead(_query(), got.held, got)
    assert [hit.lexical_score for hit in got.hits] == [4.0, 1.0]
    assert tally.counts() == {"unverified_copy": 1}


async def test_a_count_that_fails_leaves_the_postings_page_served_and_noted() -> None:
    """The count's statement failing counts nothing, names the gap in `degraded` and
    still serves the ranked page; it is sent so that a cut stops it in the store."""
    from server.core.ch import _stops_when_cut_var

    seen: list[bool] = []

    class Failing(RecordingCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            seen.append(_stops_when_cut_var.get())
            raise ConnectionError("store down")

    degradations.begin()
    assert await lexical_leg._held_rows(_postings(Failing(strict=False), HELD)) == []
    assert seen == [True]
    assert any("withheld_copies_uncounted" in n for n in degradations.current())


async def test_a_ranking_that_fails_stops_the_count_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def page(reads: Any) -> lexical_leg.LexicalPage:
        await started.wait()
        raise ConnectionError("ranking failed")

    async def held_rows(reads: Any) -> list[dict[str, Any]]:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return []

    ch = _ranked_postings_beside(monkeypatch, HELD, page, held_rows)
    with coverage_tally.collect(), pytest.raises(ConnectionError, match="ranking failed"):
        await lexical_leg._postings_page(_query(), ch)
    assert stopped.is_set()


async def test_a_postings_page_counts_nothing_without_a_tally_or_a_withheld_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def page(reads: Any) -> lexical_leg.LexicalPage:
        return _page(4.0)

    async def held_rows(reads: Any) -> list[dict[str, Any]]:
        raise AssertionError("no count is read")

    ch = _ranked_postings_beside(monkeypatch, HELD, page, held_rows)
    await lexical_leg._postings_page(_query(), ch)
    ch = _ranked_postings_beside(monkeypatch, Withheld(), page, held_rows)
    with coverage_tally.collect() as tally:
        await lexical_leg._postings_page(_query(), ch)
    assert tally.counts() == {} and ch.calls == []


async def test_a_text_ranking_counts_only_the_copies_ahead_of_its_last_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The text ranking reads twice the page: a held copy that ranks inside that window
    but below the page's last hit is not counted, as the postings ranking does not
    count it."""

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> Withheld:
        return HELD

    async def page(ch: Any, plan: Any, **kw: Any) -> lexical_leg.LexicalPage:
        return _page(*[kw["scores"][key] for key in kw["head"]])

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(lexical_leg, "_page", page)
    ranking = [
        _scored_row("a", 5.0),
        _scored_row(_copy(ONE, 1), 4.5, held=True),
        _scored_row("b", 4.0),
        _scored_row("c", 3.0),
        _scored_row(_copy(TWO, 1), 2.0, held=True, stale=True),
        _scored_row("d", 1.0),
    ]
    ch = RecordingCH(strict=False).on("AS held", ranking)
    q = dataclasses.replace(_query(top_k=2), tokens=["deploy"], idfs=[1.0], avgdl=3.0)
    with coverage_tally.collect() as tally:
        got = await lexical_leg._text_page(q, ch)
        lexical_leg._count_ahead(_query(), got.held, got)
    assert [hit.lexical_score for hit in got.hits] == [5.0, 4.0]
    assert tally.counts() == {"unverified_copy": 1}


def _withheld_as(monkeypatch: pytest.MonkeyPatch, held: Withheld) -> None:
    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> Withheld:
        return held

    monkeypatch.setattr(copy_freshness, "withheld", withheld)


def _leaves_out_the_acked_copies(statement: Any) -> None:
    """The statement's WHERE leaves THREE's copies out, and binds the copies past the
    bound as the withheld term does."""
    assert "{wh_acked:Array(Tuple(String, String))}" in statement.sql
    assert statement.params["wh_acked"] == [("team", THREE)]
    assert statement.params["wh_pairs"] == sorted(HELD.pairs)


async def test_the_date_order_leaves_the_copies_withheld_for_an_acknowledgement_out_of_its_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the counted order statement of a search by date reads the copies of a
    source withheld for an acknowledgement: its `held` column does not name them, so the
    statement would serve them."""
    _withheld_as(monkeypatch, ACKED)
    ch = RecordingCH(strict=False)
    q = dataclasses.replace(_query(), tokens=["deploy"])
    with coverage_tally.collect():
        await search.recent_order(q, ch=ch)
    [counted] = [call for call in ch.calls if " AS held" in call.sql]
    _leaves_out_the_acked_copies(counted)


async def test_a_text_rankings_tie_group_leaves_out_the_copies_withheld_for_an_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the tie group statement, sent with the ranking's WHERE on the dict the
    counted ranking bound its terms in, serves the copies of a source withheld for an
    acknowledgement: a parameter the counted terms bound again would drop them from its
    WHERE."""

    async def page(ch: Any, plan: Any, **kw: Any) -> lexical_leg.LexicalPage:
        await kw["group"]()
        return _page(5.0)

    _withheld_as(monkeypatch, ACKED)
    monkeypatch.setattr(lexical_leg, "_page", page)
    ranking = [_scored_row("a", 5.0), _scored_row(_copy(ONE, 1), 4.5, held=True)]
    ch = RecordingCH(strict=False).on("AS held", ranking)
    q = dataclasses.replace(_query(top_k=1), tokens=["deploy"], idfs=[1.0], avgdl=3.0)
    with coverage_tally.collect():
        await lexical_leg._text_page(q, ch)
    counted, tied = (call for call in ch.calls if "AS held" in call.sql or "bits" in call.params)
    _leaves_out_the_acked_copies(counted)
    _leaves_out_the_acked_copies(tied)


def _reads_counted(node: ast.AST) -> bool:
    """Whether `node` names `copy_freshness.counted_read` or `copy_freshness.counted_rows`."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr in {"counted_read", "counted_rows"}
        and isinstance(node.value, ast.Name)
        and node.value.id == "copy_freshness"
    )


def test_every_counted_read_leaves_out_the_copies_withheld_for_an_acknowledgement() -> None:
    """Fails when a function that hands a statement to `counted_read` or `counted_rows`
    does not take the counted WHERE from `Withheld.counted_where`: its counted statement
    would read, and serve, the copies of a source withheld for an acknowledgement, which
    `held_sql` does not name as held."""
    app = Path(copy_freshness.__file__).parent
    readers: dict[str, set[str]] = {}
    for path in sorted(app.glob("*.py")):
        if path.name == "copy_freshness.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                called = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
                if any(_reads_counted(n) for n in ast.walk(node)):
                    readers[f"{path.name}:{node.name}"] = called
    assert set(readers) == {
        "search.py:_scanned",
        "search.py:recent_order",
        "lexical_leg.py:_text_page",
    }
    assert all("counted_where" in called for called in readers.values())
