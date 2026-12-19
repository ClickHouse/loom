"""How an answer that reports coverage counts the copies its ranked statements withheld
(`copy_freshness.counted_rows`): the counted statement selects the withheld term as the
columns `held` and `stale` and reads twice its rows; the rows served are the ones the
statement sent as it is would return; a ranking from postings, which never ranks such a
copy, counts the copies ranked from their text ahead of its last hit; and a request that
counts nothing, or withholds nothing, sends that statement unchanged.

A defect these fail on: a count that reaches past the served head, a held row served, a
crowded head served short instead of read again, a stale copy counted as unverified, a
statement whose text changes when nothing is counted, and a count taken outside a
tally."""

from __future__ import annotations

import dataclasses
from typing import Any

from server.knowledge.app import copy_freshness, coverage_tally, lexical_leg, search
from server.knowledge.app.copy_freshness import Withheld, counted_rows, served_and_held
from server.knowledge.domain.assigned_source import assigned_uri, counted_columns
from server.knowledge.store import lexical, source_candidates
from tests.unit.ch_fake import RecordingCH

ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"
HELD = Withheld(pairs=frozenset({("team", ONE), ("team", TWO)}), stale=frozenset({("team", TWO)}))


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
    assert got.held == {
        "stale_copy": frozenset({("team", _copy(TWO, 1))}),
        "unverified_copy": frozenset({("team", _copy(ONE, 1))}),
    }
    assert not got.short


def test_a_head_crowded_by_held_rows_is_short_only_when_more_may_follow() -> None:
    crowded = [_row(_copy(ONE, n), held=True) for n in range(3)] + [_row("a")]
    assert served_and_held(crowded, 2).short
    assert not served_and_held(crowded[1:], 2).short


async def test_nothing_is_counted_without_an_open_tally() -> None:
    sent: list[Any] = []

    async def read(terms: tuple[str, str] | None) -> list[dict[str, Any]]:
        sent.append(terms)
        return [_row("a")]

    assert await counted_rows(HELD, {}, 1, read) == [_row("a")]
    assert sent == [None]


async def test_nothing_withheld_sends_the_statement_as_it_is() -> None:
    sent: list[Any] = []

    async def read(terms: tuple[str, str] | None) -> list[dict[str, Any]]:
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

    async def read(terms: tuple[str, str] | None) -> list[dict[str, Any]]:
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

    async def read(terms: tuple[str, str] | None) -> list[dict[str, Any]]:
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
    held, stale = HELD.held_sql(counted)
    assert term == f"NOT ({held})"
    assert "wh_stale" in stale and counted["wh_stale"] == [("team", TWO)]
    assert {k: v for k, v in counted.items() if k != "wh_stale"} == plain
    assert Withheld(pairs=frozenset({("team", ONE)})).held_sql({})[1] == "0"


def test_the_columns_and_limit_change_only_for_a_counted_statement() -> None:
    assert counted_columns(None) == ("", "")
    assert counted_columns(("h", "s")) == (", h AS held, s AS stale", " * 2")


async def test_the_ranking_counts_its_copies_and_is_unchanged_otherwise() -> None:
    ch = RecordingCH(strict=False)
    params = {"org": "acme", "toks": ["deploy"], "idfs": [1.0], "avgdl": 3.0}
    await lexical.ranked(ch, ["org = {org:String}"], dict(params), window=5)
    await lexical.ranked(ch, ["org = {org:String}"], dict(params), window=5, held=("h1", "s1"))
    plain, counted = (" ".join(call.sql.split()) for call in ch.calls)
    assert " AS held" not in plain and "* 2" not in plain
    assert "lexical_bits, h1 AS held, s1 AS stale FROM" in counted
    assert "LIMIT {window:UInt32} * 2" in counted
    assert plain == counted.replace(", h1 AS held, s1 AS stale", "").replace(" * 2", "")


def test_the_date_order_counts_its_copies_and_is_unchanged_otherwise() -> None:
    params = {"org": "acme", "toks": ["deploy"]}
    plain, _ = source_candidates.recent_statement(["org = {org:String}"], params, page_k=4)
    counted, _ = source_candidates.recent_statement(
        ["org = {org:String}"], params, page_k=4, held=("h1", "s1")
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
    ch = RecordingCH(strict=False).on(
        "AS held", [_hit("a"), _hit(_copy(ONE, 1), held=True), _hit("b")]
    )
    with coverage_tally.collect() as tally:
        hits = await search._scan(_query(), ch)
    assert [h.source_uri for h in hits] == ["a", "b"]
    assert tally.counts() == {"unverified_copy": 1}
    [statement] = ch.calls
    assert "NOT (" not in statement.sql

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


async def test_a_postings_page_counts_the_copies_its_ranking_left_out() -> None:
    """The postings never rank a withheld copy: it is ranked from its text, and counted
    when it scores at least the page's last hit, or whatever it scores when the page is
    short."""
    rows = [
        {**_row(_copy(ONE, 1), held=True), "lexical": 3.0},
        {**_row(_copy(TWO, 1), held=True, stale=True), "lexical": 2.0},
        {**_row(_copy(ONE, 2), held=True), "lexical": 0.5},
    ]
    ch = RecordingCH(strict=False).on("AS held", rows)
    reads = _postings(ch, HELD)
    with coverage_tally.collect() as tally:
        await lexical_leg._count_held(reads, _page(4.0, 1.0))
    assert tally.counts() == {"unverified_copy": 1, "stale_copy": 1}
    [statement] = ch.calls
    sql = " ".join(statement.sql.split())
    assert "startsWith(source_uri, {wh_prefix:String})" in sql
    assert "AS held" in sql and "LIMIT {window:UInt32} * 2" in sql
    with coverage_tally.collect() as tally:
        await lexical_leg._count_held(reads, _page(4.0))
    assert tally.counts() == {"unverified_copy": 2, "stale_copy": 1}


async def test_a_postings_page_counts_nothing_without_a_tally_or_a_withheld_copy() -> None:
    ch = RecordingCH(strict=True)
    await lexical_leg._count_held(_postings(ch, HELD), _page())
    with coverage_tally.collect():
        await lexical_leg._count_held(_postings(ch, Withheld()), _page())
    assert ch.calls == []
