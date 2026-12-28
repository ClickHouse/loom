"""`insights.query`'s named document sets: how a statement's references are read, the
statement an answer reports and digests, the checks and their order, the two forms a
set travels in, the caps and the deadline of their resolution, the form probe, the
health finding and the ledger. CH-free: every read is a stub."""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pydantic
import pytest

from server.core import scan_slots
from server.core.errors import (
    AnalysisUnavailableError,
    DocSetRefusedError,
    LimitExceededError,
    OverloadedError,
    ValidationError,
)
from server.insights.api.models_analysis import InsightsQueryInput, InsightsQueryOutput
from server.insights.app import analysis as app
from server.insights.app import doc_sets
from server.insights.domain import analysis as boundary
from server.insights.domain import doc_sets as domain
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.app import doc_set_resolve as resolver
from server.knowledge.app.coverage_sources import SourcesUnread
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.docset import DocSetRow
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, home
from server.knowledge.store import source_rules as rules_store
from server.observability import problems
from server.observability.event_args import project_args, project_result, text_digest
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time

SECRETS = (bytes(range(32)), "pw")


def _row(uri: str = "https://example.com/a", **fields: Any) -> DocSetRow:
    base: dict[str, Any] = {
        "source_uri": uri,
        "title": "A",
        "tags": ("incident",),
        "source_link": "",
        "dated_at": 1_700_000_000,
        "created_at": None,
    }
    return DocSetRow(**(base | fields))


def _query(sql: str, sets: dict[str, Any] | None = None) -> InsightsQueryInput:
    return InsightsQueryInput(org="acme", namespace="ns", sql=sql, doc_sets=sets)


def _returns(value: Any) -> Callable[..., Any]:
    async def fn(*_: Any, **__: Any) -> Any:
        return value

    return fn


# --- what a statement reads -----------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "names"),
    [
        ("SELECT count() FROM docs_oom", {"oom"}),
        ("select * from docs_a join docs_b using (source_uri)", {"a", "b"}),
        ("SELECT * FROM\n  docs_a", {"a"}),
        ("SELECT * FROM t WHERE source_uri IN (SELECT source_uri FROM docs_a)", {"a"}),
        ("SELECT * FROM `docs_a`", {"a"}),
        ('SELECT * FROM "docs_a"', {"a"}),
        ("WITH docs_a AS (SELECT 1 AS x) SELECT * FROM docs_a", {"a"}),
        # an alias, a column, a CTE's own name: no table read
        ("SELECT 1 AS docs_a", set()),
        ("WITH docs_a AS (SELECT 1) SELECT * FROM t", set()),
        # literals and comments
        ("SELECT 'FROM docs_a'", set()),
        ("SELECT 'it''s FROM docs_a'", set()),
        ("SELECT 'a\\' FROM docs_a'", set()),
        ("SELECT $$FROM docs_a$$, $x$JOIN docs_b$x$", set()),
        ("SELECT 1 -- FROM docs_a\n", set()),
        ("SELECT 1 # FROM docs_a\n", set()),
        ("SELECT 1 /* JOIN\n docs_a */", set()),
        # another table: qualified, longer, joined to a word, or another case
        ("SELECT * FROM loom.docs_a", set()),
        ("SELECT * FROM docs_a.x", set()),
        ("SELECT * FROMdocs_a", set()),
        ("SELECT x_from docs_a", set()),
        ("SELECT * FROM docs_A", set()),
        ("SELECT * FROM `docs_a", set()),
        # a literal or a comment left open runs to the end
        ("SELECT 'FROM docs_a", set()),
        ("SELECT 1 /* FROM docs_a", set()),
        ("SELECT $x$ FROM docs_a", set()),
        ("SELECT * FROM docs_a WHERE title = 'it\\", {"a"}),
    ],
)
def test_a_statement_reads_the_sets_named_after_from_or_join(sql: str, names: set[str]) -> None:
    assert domain.referenced_sets(sql) == names


@pytest.mark.parametrize(
    ("sql", "may"),
    [
        # the table, however it is named
        ("SELECT title FROM documents", True),
        ("SELECT title FROM loom.documents", True),
        ("SELECT title FROM `documents`", True),
        ('SELECT title FROM "Documents"', True),
        ("SELECT count() FROM memory, documents", True),
        ("SELECT 1 FROM memory WHERE source_uri IN documents", True),
        # an alias or a column
        ("SELECT count() AS documents FROM memory", True),
        # an escape, which can spell any name
        ("SELECT title FROM `\\x64ocuments`", True),
        ("SELECT count() FROM memory WHERE key = 'a\\d'", True),
        # forms ClickHouse lexes otherwise than a scan of quotes and comments would: Unicode
        # quotes, which open a literal or a name, and `$` inside a bare word
        ("SELECT \u2018--\u2019 AS x, title FROM documents", True),
        ("SELECT 1 AS \u201ca'\u201d, title FROM documents WHERE 'b' = 'b'", True),
        ("SELECT 1 AS a$t$, title FROM documents WHERE a$t$ = 1", True),
        # a literal, a comment or a longer name, which a statement may hold in vain
        ("SELECT count() FROM memory WHERE namespace = 'documents'", True),
        ("SELECT count() FROM memory -- documents\n", True),
        ("SELECT count() AS documents_seen FROM docs_documents", True),
        # no spelling of the name
        ("SELECT count() FROM memory", False),
        ("SELECT title FROM docs_a JOIN analysis_agent_events USING (namespace)", False),
        ("SELECT 'docu' || 'ments' AS name FROM memory", False),
    ],
)
def test_a_statement_may_read_the_documents_table_when_its_text_names_it(
    sql: str, may: bool
) -> None:
    assert domain.may_read_documents(sql) is may


# Statements of about 20,000 characters, the most `sql` takes, that open a literal,
# a comment or a quoted name again and again and never close one.
_UNCLOSED = {
    "quote": "'\\" * 10_000,
    "comment": "/*a" * 6_666,
    "backtick": "`\\" * 10_000,
    "double quote": '"\\' * 10_000,
    "heredoc": "".join(f"$t{n}$ " for n in range(3_000)),
}


@pytest.mark.parametrize("opener", sorted(_UNCLOSED))
def test_a_statement_of_unclosed_literals_is_read_in_linear_time(opener: str) -> None:
    # Fails when each opener whose literal or comment never closes scans the rest of the
    # statement again: about a second for 20,000 characters, on the event loop.
    started = time.perf_counter()
    domain.referenced_sets(_UNCLOSED[opener])
    assert time.perf_counter() - started < 0.2


def test_no_allowlisted_table_can_be_shadowed_by_a_set() -> None:
    assert not [t.name for t in boundary.TABLES if t.name.startswith(domain.TABLE_PREFIX)]


# --- the statement an answer reports --------------------------------------------------


def test_without_sets_the_statement_is_the_sql_and_its_digest_unchanged() -> None:
    sql = "SELECT count() FROM loom.documents"
    assert doc_sets.statement_of(sql, {}) == sql
    assert text_digest(doc_sets.statement_of(sql, {})) == text_digest(sql)


def test_each_set_heads_the_statement_in_name_order_with_its_sent_fields() -> None:
    specs = {
        "b": DocSetSpec(tags=["incident"]),
        "a": DocSetSpec(
            contains="naïve\nline */ -- x",
            since=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        ),
    }
    statement = doc_sets.statement_of("SELECT 1", specs)
    lines = statement.split("\n")
    assert lines[0] == (
        '-- doc_set a: {"contains":"na\\u00efve\\nline */ -- x","since":"2026-01-02T03:04:05Z"}'
    )
    assert lines[1] == '-- doc_set b: {"tags":["incident"]}'
    assert lines[2:] == ["SELECT 1"]
    assert statement.isascii()


def test_the_same_sets_give_the_same_statement_whatever_their_order_or_time_zone() -> None:
    from datetime import timedelta, timezone

    east = timezone(timedelta(hours=2))
    one = {"a": DocSetSpec(since=datetime(2026, 1, 2, 5, tzinfo=east)), "b": DocSetSpec()}
    two = {"b": DocSetSpec(), "a": DocSetSpec(since=datetime(2026, 1, 2, 3, tzinfo=UTC))}
    assert doc_sets.statement_of("SELECT 1", one) == doc_sets.statement_of("SELECT 1", two)


def test_a_set_of_defaults_heads_the_statement_with_no_fields() -> None:
    assert doc_sets.statement_of("SELECT 1", {"all": DocSetSpec()}).startswith(
        "-- doc_set all: {}\n"
    )


def test_two_statements_that_differ_only_in_a_set_differ_in_statement_and_digest() -> None:
    sql = "SELECT count() FROM docs_a"
    one = doc_sets.statement_of(sql, {"a": DocSetSpec(contains="out of memory")})
    two = doc_sets.statement_of(sql, {"a": DocSetSpec(contains="out of disk")})
    assert one != two and text_digest(one) != text_digest(two)


# --- the request's checks -------------------------------------------------------------


@pytest.mark.parametrize("name", ["A", "1a", "a-b", "docs a", "", "a" * 32])
def test_a_set_name_outside_its_pattern_is_refused(name: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        _query("SELECT 1", {name: {}})


def test_more_sets_than_the_wire_bound_are_refused() -> None:
    with pytest.raises(pydantic.ValidationError):
        _query("SELECT 1", {f"s{i}": {} for i in range(33)})


def test_a_set_field_the_spec_does_not_know_is_refused() -> None:
    with pytest.raises(pydantic.ValidationError):
        _query("SELECT count() FROM docs_a", {"a": {"text": "x"}})


def test_more_sets_than_the_setting_are_refused_before_the_statement_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "insights_doc_sets_max", 2)
    with pytest.raises(LimitExceededError) as caught:
        doc_sets.checked(_query("SELECT 1", {"a": {}, "b": {}, "c": {}}))
    assert caught.value.extra["field"] == "doc_sets"
    assert caught.value.extra["setting"] == "insights_doc_sets_max"


def test_a_set_the_statement_reads_but_does_not_name_is_refused_first() -> None:
    sql = "SELECT count() FROM docs_b"
    with pytest.raises(DocSetRefusedError) as caught:
        doc_sets.checked(_query(sql, {"a": {}}))
    assert caught.value.extra == {"reason": "doc_set_unsupplied", "name": "b"}


def test_a_set_the_statement_never_reads_is_refused() -> None:
    with pytest.raises(DocSetRefusedError) as caught:
        doc_sets.checked(_query("SELECT count() FROM docs_a", {"a": {}, "z": {}}))
    assert caught.value.extra == {"reason": "doc_set_unreferenced", "name": "z"}


def test_checked_sets_come_in_name_order() -> None:
    sql = "SELECT * FROM docs_b JOIN docs_a USING (source_uri)"
    assert list(doc_sets.checked(_query(sql, {"b": {}, "a": {}}))) == ["a", "b"]


_CTE = "WITH docs_a AS (SELECT 1 AS x) SELECT x FROM docs_a"


@pytest.mark.parametrize(
    "sql", ["SELECT count() AS docs_n FROM documents", _CTE, "SELECT * FROM docs_x"]
)
def test_a_statement_without_sets_is_judged_as_before(sql: str) -> None:
    assert doc_sets.checked(_query(sql)) == {}


def test_with_sets_sent_a_cte_read_as_a_set_is_refused_as_unsupplied() -> None:
    with pytest.raises(DocSetRefusedError) as caught:
        doc_sets.checked(_query(_CTE, {"b": {}}))
    assert caught.value.extra == {"reason": "doc_set_unsupplied", "name": "a"}
    assert "rename" in str(caught.value)


def _checked(spec: DocSetSpec | None = None, chosen: Any = None) -> resolver.Checked:
    """Set `a` of `spec` as `check` answers it, with the source selection `chosen`."""
    specs = {"a": spec or DocSetSpec()}
    (checked,) = asyncio.run(resolver.check("acme", "ns", specs)).values()
    return checked._replace(chosen=chosen)


@pytest.mark.parametrize("query", ["!?", "-- //"])
def test_a_set_query_with_no_letter_or_digit_is_refused(query: str) -> None:
    with pytest.raises(DocSetRefusedError) as caught:
        _checked(DocSetSpec(query=query))
    assert caught.value.extra == {"reason": "doc_set_no_word", "name": "a"}


@pytest.mark.parametrize(
    ("query", "words"), [("UI", ["ui"]), ("a b", ["a", "b"]), ("CI build", ["build"])]
)
def test_a_set_query_matches_the_words_a_search_by_date_matches(
    query: str, words: list[str]
) -> None:
    # Fails when a set reads a query's words otherwise than `knowledge.search` with
    # `order: "recent"`, which matches a short word when the query holds no longer one.
    checked = _checked(DocSetSpec(query=query))
    assert checked.words == words
    assert resolver._query("ns", checked, top_k=10).tokens == words


def test_a_set_whose_until_precedes_its_since_is_refused() -> None:
    spec = DocSetSpec(
        since=datetime(2026, 2, 1, tzinfo=UTC), until=datetime(2026, 1, 1, tzinfo=UTC)
    )
    with pytest.raises(ValidationError) as caught:
        _checked(spec)
    assert caught.value.extra["name"] == "a"


def test_a_call_reads_its_sources_once_and_a_set_refusal_names_the_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki = KnowledgeSource(org="acme", namespace="ns", name="wiki", kind="wiki", source_id="w")
    drive = dataclasses.replace(
        wiki, name="drive", kind="drive", source_id="d", access=MIRRORED_ACCESS
    )
    reads: list[list[str]] = []

    async def selectable_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        reads.append(namespaces)
        return [wiki, drive]

    async def live_mirrors(org: str, namespaces: list[str]) -> dict[str, str]:
        reads.append(namespaces)
        return {"ns": "mirror-1"}

    async def no_key_kinds(org: str) -> list[Any]:
        return []

    monkeypatch.setattr(
        resolver.source_filter.store, "selectable_sources_in", selectable_sources_in
    )
    monkeypatch.setattr(resolver.source_filter.mirrors, "live_mirrors", live_mirrors)
    monkeypatch.setattr(rules_store, "declared_key_kinds", no_key_kinds)
    specs = {
        "a": DocSetSpec(sources=["wiki"]),
        "b": DocSetSpec(kinds=["wiki"]),
        "c": DocSetSpec(),
        "d": DocSetSpec(sources=["drive"]),
    }
    checked = asyncio.run(resolver.check("acme", "ns", specs))
    # The sources, then the mirror of the mirrored one, once for every set.
    assert reads == [["ns"], ["ns"]]
    assert [c.chosen.homes if c.chosen else None for c in checked.values()] == [
        (home(wiki),),
        (home(wiki),),
        None,
        (("mirror-1", "source-id:d"),),
    ]
    bad = {"a": DocSetSpec(sources=["wiki"]), "b": DocSetSpec(sources=["wikk"])}
    with pytest.raises(ValidationError) as unknown:
        asyncio.run(resolver.check("acme", "ns", bad))
    extra = unknown.value.extra
    assert (extra["reason"], extra["field"], extra["index"], extra["name"]) == (
        "unknown_source",
        "sources",
        0,
        "b",
    )
    monkeypatch.setattr(settings, "search_sources_max", 1)
    with pytest.raises(LimitExceededError) as many:
        asyncio.run(resolver.check("acme", "ns", {"z": DocSetSpec(kinds=["a", "b"])}))
    assert (many.value.extra["field"], many.value.extra["name"]) == ("kinds", "z")


def test_a_set_keeps_the_chunks_that_hold_its_query_under_a_key_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wiki`'s profile declares the key kind `error_code`. Fails when a set that sends it
    reads it as a kind no source has, keeps a source that does not declare it, or does
    not keep its reads to the chunks holding its query's terms under it, as
    `knowledge.search` does; when the declared kinds are read again for each set; or when
    a set that sends it with no query is not refused with its name."""
    wiki = KnowledgeSource(org="acme", namespace="ns", name="wiki", kind="gdrive", source_id="w")
    docs = dataclasses.replace(wiki, name="docs", source_id="d")
    read: list[str] = []

    async def selectable_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [wiki, docs]

    async def declared(org: str) -> list[Any]:
        read.append(org)
        return [("ns", "wiki", "w", ["error_code"])]

    monkeypatch.setattr(
        resolver.source_filter.store, "selectable_sources_in", selectable_sources_in
    )
    monkeypatch.setattr(rules_store, "declared_key_kinds", declared)
    specs = {
        "a": DocSetSpec(query="error 62", kinds=["error_code"]),
        "b": DocSetSpec(query="62", kinds=["gdrive", "error_code"]),
        "c": DocSetSpec(query="62", kinds=["gdrive"]),
    }
    a, b, c = asyncio.run(resolver.check("acme", "ns", specs)).values()
    assert a.chosen is not None and b.chosen is not None and c.chosen is not None
    assert ([s.name for s in a.chosen.sources], a.chosen.key_kinds) == (["wiki"], ("error_code",))
    assert a.kind_keys == ("error_code:62", "error_code:error")
    assert resolver._query("ns", a, top_k=10).kind_keys == a.kind_keys
    assert ([s.name for s in b.chosen.sources], b.kind_keys) == (["wiki"], ("error_code:62",))
    assert ([s.name for s in c.chosen.sources], c.kind_keys) == (["wiki", "docs"], ())
    assert read == ["acme"]
    with pytest.raises(ValidationError) as caught:
        asyncio.run(resolver.check("acme", "ns", {"z": DocSetSpec(kinds=["error_code"])}))
    extra = caught.value.extra
    assert (extra["reason"], extra["field"], extra["name"]) == (
        "key_kind_needs_query",
        "kinds",
        "z",
    )


def test_a_set_filters_by_the_facets_its_sources_declare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wiki` declares `points` a number and `docs` a keyword. Fails when a set's
    `facets` do not reach its reads as `knowledge.search`'s predicates, are checked
    against other fields than those the namespace's sources, or the ones the set
    selects, declare, are read again for a second set of one selection, or a facet the
    set cannot apply is not refused with its name before any document is read."""
    from server.knowledge.app import coverage_sources
    from server.knowledge.domain.docset import FacetPredicate
    from server.knowledge.domain.facet_counts import DeclaredField

    wiki = KnowledgeSource(org="acme", namespace="ns", name="wiki", kind="wiki", source_id="w")
    docs = dataclasses.replace(wiki, name="docs", source_id="d")
    points = {"wiki": "number", "docs": "keyword"}
    reads: list[list[str]] = []

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {} if kinds else {("ns", "wiki"): "w", ("ns", "docs"): "d"}

    async def declared_facets(
        org: str, sources: Any, **_: Any
    ) -> tuple[dict[str, DeclaredField], bool]:
        names = sorted(name for _, name, _ in sources)
        reads.append(names)
        types = frozenset(points[n] for n in names)
        return {
            "component": DeclaredField(frozenset({"keyword"})),
            "points": DeclaredField(types),
        }, False

    monkeypatch.setattr(
        resolver.source_filter.store, "selectable_sources_in", _returns([wiki, docs])
    )
    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(rules_store, "declared_facets", declared_facets)
    specs = {
        "a": DocSetSpec(facets={"component": "A"}),
        "b": DocSetSpec(sources=["wiki"], facets={"points": {"gte": 3}}),
        "c": DocSetSpec(facets={"component": ["B", "A"]}),
    }
    a, b, c = asyncio.run(resolver.check("acme", "ns", specs)).values()
    # The namespace's sources once for the sets that select none, the wiki's for `b`.
    assert reads == [["docs", "wiki"], ["wiki"]]
    assert resolver._query("ns", a, top_k=10).docset.facets == (
        FacetPredicate("component", values=("A",)),
    )
    assert c.facets == (FacetPredicate("component", values=("A", "B")),)
    (ranged,) = resolver._query("ns", b, top_k=10).docset.facets
    assert (ranged.field, ranged.column, ranged.lo, ranged.hi) == (
        "points",
        "value_number",
        3.0,
        None,
    )
    # The sent facets head the statement with the set's other fields.
    assert doc_sets.statement_of("SELECT 1", {"b": specs["b"]}).startswith(
        '-- doc_set b: {"facets":{"points":{"gte":3}},"sources":["wiki"]}\n'
    )
    # Over both sources `points` has two types, so a range over it is refused, by name.
    with pytest.raises(ValidationError) as conflict:
        asyncio.run(resolver.check("acme", "ns", {"z": DocSetSpec(facets={"points": {"gte": 3}})}))
    assert (conflict.value.extra["reason"], conflict.value.extra["name"]) == (
        "facet_type_conflict",
        "z",
    )
    with pytest.raises(ValidationError) as unknown:
        asyncio.run(resolver.check("acme", "ns", {"y": DocSetSpec(facets={"nope": "x"})}))
    assert (unknown.value.extra["reason"], unknown.value.extra["name"]) == ("unknown_facet", "y")


# --- the two forms --------------------------------------------------------------------


def test_the_parameter_form_unrolls_its_parameter_before_the_callers_statement() -> None:
    sql = boundary.wrap_statement("SELECT count() FROM docs_a", 10, ctes=[domain.param_cte("a")])
    head, body = sql.split("\n", 1)
    assert head == (
        "WITH docs_a AS (SELECT t.1 AS source_uri, t.2 AS title, t.3 AS tags, "
        "t.4 AS source_link, t.5 AS dated_at, t.6 AS created_at FROM (SELECT arrayJoin("
        "{docs_a:Array(Tuple(String, String, Array(String), String, Nullable(DateTime), "
        "Nullable(DateTime)))}) AS t))"
    )
    assert body == "SELECT * FROM (\nSELECT count() FROM docs_a\n) LIMIT 11"


def test_a_statement_with_no_set_is_wrapped_with_no_with() -> None:
    assert boundary.wrap_statement("SELECT 1;", 5) == "SELECT * FROM (\nSELECT 1\n) LIMIT 6"


def test_an_external_line_holds_the_six_columns_with_epoch_times() -> None:
    line = domain.external_line(_row(title="ünïcode", created_at=1_600_000_000))
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    assert json.loads(line) == {
        "source_uri": "https://example.com/a",
        "title": "ünïcode",
        "tags": ["incident"],
        "source_link": "",
        "dated_at": 1_700_000_000,
        "created_at": 1_600_000_000,
    }
    assert [name for name, _ in domain.DOC_SET_COLUMNS] == list(json.loads(line))


def test_a_parameter_row_follows_the_column_order() -> None:
    assert domain.param_value(_row()) == (
        "https://example.com/a",
        "A",
        ["incident"],
        "",
        1_700_000_000,
        None,
    )


def test_every_set_has_an_equal_share_of_the_request_bytes() -> None:
    assert domain.set_byte_share(8) == 8 * 2**20
    assert domain.set_byte_share(32) * 32 <= domain.DOC_SETS_MAX_BYTES
    assert domain.set_byte_share(0) == domain.DOC_SETS_MAX_BYTES


def _resolved(
    *sets: tuple[str, list[DocSetRow]],
    encode: resolver.Encode = lambda r: (0, r),
    **flags: Any,
) -> resolver.Resolved:
    collected = {}
    for name, rows in sets:
        out = resolver.Collected(rows={r.source_uri: encode(r)[1] for r in rows}, ms=3)
        for key, value in flags.get(name, {}).items():
            setattr(out, key, value)
        collected[name] = out
    return resolver.Resolved(collected, [], {}, mirror_unread=False)


def _stub_resolution(
    monkeypatch: pytest.MonkeyPatch, resolved: resolver.Resolved, seen: dict[str, Any]
) -> None:
    async def check(org: str, namespace: str, specs: dict[str, DocSetSpec]) -> dict[str, Any]:
        seen["checked"] = list(specs)
        return {name: f"checked {name}" for name in specs}

    async def resolve(org: str, namespace: str, checked: Any, **caps: Any) -> resolver.Resolved:
        seen.update(caps, sets=dict(checked))
        return resolved

    monkeypatch.setattr(resolver, "check", check)
    monkeypatch.setattr(resolver, "resolve", resolve)


def test_the_parameter_form_caps_a_set_and_sends_one_parameter_a_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    resolved = _resolved(("a", [_row()]), ("b", []), encode=doc_sets.param_encoded)
    _stub_resolution(monkeypatch, resolved, seen)
    monkeypatch.setattr(settings, "insights_doc_set_max_documents", 50_000)
    specs = {"a": DocSetSpec(), "b": DocSetSpec()}
    sets = asyncio.run(doc_sets.resolve("acme", "ns", specs, form="parameter"))
    assert seen["cap"] == domain.PARAM_MAX_DOCUMENTS
    assert seen["byte_cap"] == 100_000
    assert seen["encode"] is doc_sets.param_encoded
    assert seen["checked"] == ["a", "b"]
    assert seen["sets"] == {"a": "checked a", "b": "checked b"}
    assert sets.params == {"docs_a": [domain.param_value(_row())], "docs_b": []}
    assert sets.ctes == (domain.param_cte("a"), domain.param_cte("b"))
    assert sets.external is None
    assert [(r.name, r.documents, r.form) for r in sets.reports] == [
        ("a", 1, "parameter"),
        ("b", 0, "parameter"),
    ]


def test_the_external_form_sends_one_table_a_set(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    rows = [_row(), _row("https://example.com/b")]
    resolved = _resolved(("a", rows), ("b", []), encode=doc_sets.external_encoded)
    _stub_resolution(monkeypatch, resolved, seen)
    monkeypatch.setattr(settings, "insights_doc_set_max_documents", 10_000)
    specs = {"a": DocSetSpec(), "b": DocSetSpec()}
    sets = asyncio.run(doc_sets.resolve("acme", "ns", specs, form="external"))
    assert seen["cap"] == 10_000
    assert seen["byte_cap"] == domain.DOC_SETS_MAX_BYTES // 2
    assert seen["encode"] is doc_sets.external_encoded
    assert sets.params is None and sets.ctes == ()
    assert sets.external is not None
    files = {f.file_name: f for f in sets.external.files}
    assert list(files) == ["docs_a", "docs_b"]
    assert files["docs_a"].data == b"".join(domain.external_line(r) for r in rows)
    assert files["docs_b"].data == b""
    assert {(f.fmt, f.structure) for f in files.values()} == {
        ("JSONEachRow", domain.DOC_SET_STRUCTURE)
    }


def test_a_cut_set_reports_why() -> None:
    sets = _resolved(
        ("a", [_row()]), ("b", []), ("c", []), b={"more": True}, c={"cut_off": True, "more": True}
    )
    reports = {n: doc_sets._report(n, out, "external") for n, out in sets.sets.items()}
    assert reports["a"].truncated is False and reports["a"].cut is None
    assert reports["b"].truncated and reports["b"].cut is not None
    assert reports["b"].cut.reason == "cap"
    assert reports["c"].cut is not None and reports["c"].cut.reason == "deadline"


# --- resolution: caps, bytes, the deadline --------------------------------------------


def _kept(hidden: Sequence[str] = ()) -> Callable[..., Any]:
    async def kept_at(org: str, pairs: Any) -> list[tuple[str, str]]:
        return [(namespace, uri) for namespace, uri in pairs if uri not in hidden]

    return kept_at


def _metadata(monkeypatch: pytest.MonkeyPatch, hidden: Sequence[str] = (), **rows: Any) -> None:
    async def set_members(org: str, addresses: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
        found = []
        for namespace, uri in addresses:
            row = rows.get(uri, {})
            if row is None:
                continue
            found.append(
                {
                    "namespace": namespace,
                    "source_uri": uri,
                    "title": "T",
                    "tags": ["incident"],
                    "source_link": "",
                    "created": "",
                }
                | row
            )
        return found

    monkeypatch.setattr(resolver.copy_freshness, "kept_at", _kept(hidden))
    monkeypatch.setattr(resolver.documents, "set_members", set_members)


def _member(uri: str, at: datetime | None = None, namespace: str = "ns") -> Any:
    return resolver._Member(namespace, uri, 1, 1, at, (namespace, uri))


def _reads(cap: int = 100, byte_cap: int = 10**9, **fields: Any) -> resolver._Reads:
    plan = SimpleNamespace(marked=False, discovery_sources={}, failed=False, unread=False)
    base: dict[str, Any] = {
        "org": "acme",
        "query": SimpleNamespace(namespaces=("ns",)),
        "plan": plan,
        "cap": cap,
        "byte_cap": byte_cap,
        "encode": lambda r: (10, r),
        "by_creation": False,
    }
    return resolver._Reads(**(base | fields))


def test_a_set_keeps_the_first_version_of_each_document_up_to_its_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _metadata(monkeypatch)
    out = resolver.Collected()
    versions = [_member("u1"), _member("u1"), _member("u2"), _member("u3")]
    assert asyncio.run(_reads(cap=2)._keep(versions, out, mirrored=False)) is False
    assert list(out.rows) == ["u1", "u2"]
    assert out.more and out.bytes == 20 and out.from_mirrors == 0


def test_a_set_stops_at_its_share_of_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _metadata(monkeypatch)
    out = resolver.Collected()
    versions = [_member(f"u{i}") for i in range(5)]
    assert asyncio.run(_reads(byte_cap=25)._keep(versions, out, mirrored=False)) is False
    assert len(out.rows) == 2 and out.more and out.bytes == 20


def test_a_member_is_what_its_document_row_says_and_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = "2020-09-13T12:26:40Z"
    _metadata(
        monkeypatch,
        hidden=["u-held"],
        u1={
            "title": "x" * 600,
            "tags": ["incident", "source-id:00000000-0000-0000-0000-000000000001"],
            "source_link": "https://example.com/u1",
            "created": created,
        },
        gone=None,
    )
    out = resolver.Collected()
    at = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    versions = [_member("u1", at), _member("gone"), _member("u-held")]
    assert asyncio.run(_reads()._keep(versions, out, mirrored=True)) is True
    (member,) = out.rows.values()
    assert member.title == "x" * resolver.TITLE_CHARS
    assert member.dated_at == 1_700_000_000
    assert member.created_at == 1_600_000_000
    assert member.source_link == "https://example.com/u1"
    assert member.tags == ("incident",)
    assert out.from_mirrors == 1
    # read and never read again: a member whose row is gone; a withheld copy is not
    # marked read
    assert out.seen == {"u1", "gone"}


def test_a_set_by_creation_leaves_out_and_counts_a_document_with_no_creation_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _metadata(monkeypatch, u2={"created": "2020-09-13T12:26:40Z"})
    out = resolver.Collected()
    versions = [_member("u1"), _member("u2")]
    asyncio.run(_reads(by_creation=True)._keep(versions, out, mirrored=False))
    assert list(out.rows) == ["u2"] and out.no_created_at == {"u1"}


@dataclasses.dataclass(frozen=True)
class _Q:
    namespaces: tuple[str, ...] = ("ns",)
    after: Any = None


def _order_rows(*uris: str) -> list[dict[str, Any]]:
    return [
        {
            "namespace": "ns",
            "source_uri": uri,
            "revision": 1,
            "doc_version": 1,
            "dated_at": "2026-01-01T00:00:00Z",
        }
        for uri in uris
    ]


def test_the_own_pass_pages_to_the_end_of_the_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _metadata(monkeypatch)
    monkeypatch.setattr(resolver.pg, "enabled", lambda: False)
    pages = {None: (["u1", "u2"], "p1"), "p1": (["u3"], None)}
    asked: list[Any] = []

    async def recent_order(q: _Q) -> Any:
        asked.append(q.after)
        uris, cut_at = pages[q.after]
        return SimpleNamespace(rows=_order_rows(*uris), cut_at=cut_at)

    monkeypatch.setattr(resolver.search, "recent_order", recent_order)
    out = resolver.Collected()
    assert asyncio.run(_reads(query=_Q())._own(out)) is True
    assert asked == [None, "p1"]
    assert list(out.rows) == ["u1", "u2", "u3"]


def test_the_own_pass_stops_reading_once_the_set_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    _metadata(monkeypatch)
    monkeypatch.setattr(resolver.pg, "enabled", lambda: False)
    asked: list[Any] = []

    async def recent_order(q: _Q) -> Any:
        asked.append(q.after)
        return SimpleNamespace(rows=_order_rows("u1", "u2", "u3"), cut_at="next")

    monkeypatch.setattr(resolver.search, "recent_order", recent_order)
    out = resolver.Collected()
    assert asyncio.run(_reads(query=_Q(), cap=2)._own(out)) is False
    assert asked == [None] and out.more


def test_the_mirror_pass_adds_unread_copies_and_flags_a_full_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _metadata(monkeypatch)
    seen: dict[str, Any] = {}

    async def discover(plan: Any, q: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        kwargs["filled"]["recent"] = object()
        copy = "acl-1/https://example.com/m#2"
        return {
            "recent": [
                SimpleNamespace(
                    namespace="ns",
                    candidate={
                        "namespace": "acl-1",
                        "source_uri": copy,
                        "dated_at": "2026-01-01T00:00:00Z",
                    },
                )
            ]
        }

    monkeypatch.setattr(resolver.source_search, "discover", discover)
    out = resolver.Collected()
    out.seen.add("own")
    asyncio.run(_reads(cap=10)._mirrored(out))
    assert seen["legs"] == ("recent",)
    assert seen["limit"] == 11
    assert seen["ordinary"] == {("ns", "own")}
    assert list(out.rows) == ["acl-1/https://example.com/m"]
    assert out.from_mirrors == 1 and out.more


class _Fill:
    def __init__(
        self,
        rows: int,
        then: Callable[[], Any] | None = None,
        encode: resolver.Encode = lambda r: (1, r),
    ) -> None:
        self.rows, self.then, self.cancelled, self.encode = rows, then, False, encode

    async def fill(self, out: resolver.Collected) -> None:
        for i in range(self.rows):
            out.rows[f"u{i}"] = self.encode(_row(f"u{i}"))[1]
        try:
            if self.then is not None:
                await self.then()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _stub_plan(monkeypatch: pytest.MonkeyPatch, fills: dict[str, Any]) -> None:
    plan = SimpleNamespace(searched_sources={}, failed=False, unread=False, marked=False)
    monkeypatch.setattr(resolver.source_access, "prepare", _returns(plan))

    async def beside(work: Any, org: str, namespaces: Any, **_: Any) -> Any:
        return await work, []

    monkeypatch.setattr(resolver.coverage_sources, "beside", beside)
    monkeypatch.setattr(
        resolver, "_reads", lambda org, namespace, checked, *rest: fills[checked.asked.query]
    )


def _resolve(specs: dict[str, str], timeout_s: float = 5.0) -> resolver.Resolved:
    return asyncio.run(
        resolver.resolve(
            "acme",
            "ns",
            {name: _checked(DocSetSpec(query=q)) for name, q in specs.items()},
            cap=100,
            byte_cap=10**6,
            encode=lambda r: (1, r),
            timeout_s=timeout_s,
        )
    )


def test_the_coverage_lists_the_sources_the_sets_select_when_every_set_filters_by_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the source states judge sets that each filter by source by a source none
    selects, or judge a set that reads every source by the selected ones alone."""
    wiki = KnowledgeSource(org="acme", namespace="ns", name="wiki", kind="wiki", source_id="w")
    drive = dataclasses.replace(wiki, name="drive", kind="drive", source_id="d")
    plan = SimpleNamespace(searched_sources={}, failed=False, unread=False, marked=False)
    monkeypatch.setattr(resolver.source_access, "prepare", _returns(plan))
    monkeypatch.setattr(resolver, "_reads", lambda *_: None)
    judged: list[Any] = []

    async def beside(work: Any, org: str, namespaces: Any, **kw: Any) -> Any:
        judged.append(kw["selection"])
        return await work, []

    monkeypatch.setattr(resolver.coverage_sources, "beside", beside)

    def resolve(*chosen: SourceSelection | None) -> None:
        checked = {f"s{i}": _checked(chosen=c) for i, c in enumerate(chosen)}
        asyncio.run(
            resolver.resolve(
                "acme", "ns", checked, cap=1, byte_cap=1, encode=lambda r: (1, r), timeout_s=1
            )
        )

    resolve(SourceSelection.of([wiki]), SourceSelection.of([drive]))
    resolve(SourceSelection.of([wiki]), None)
    assert judged[0].sources == (wiki, drive) and judged[1] is None


def test_a_set_past_the_deadline_keeps_what_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    slow = _Fill(2, lambda: asyncio.sleep(60))
    _stub_plan(monkeypatch, {"fast words": _Fill(3), "slow words": slow})
    resolved = _resolve({"fast": "fast words", "slow": "slow words"}, timeout_s=0.2)
    assert not resolved.sets["fast"].cut_off and len(resolved.sets["fast"].rows) == 3
    assert resolved.sets["slow"].cut_off and len(resolved.sets["slow"].rows) == 2
    assert slow.cancelled
    coverage = resolved.coverage()
    assert not coverage.complete
    (leg,) = coverage.legs
    # Both sets hold u0 and u1: the leg counts each document once.
    assert (leg.state, leg.reason, leg.hits) == ("cut_off", "deadline", 3)


def test_a_set_still_resolving_at_the_resolve_timeout_setting_joins_the_statement_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`insights_doc_set_resolve_timeout_s` is the time the sets of one statement have. A
    set that holds two documents and reads for 3 s more is cut at a timeout of 2 s: it
    joins the statement with those two, `truncated` with `cut.reason: "deadline"`, beside
    the set that finished, and the coverage names the deadline. At 4 s it finishes and
    nothing is flagged. The loop and the resolver's clock run on a manual clock
    (`idle_time`), so each wait ends at its own time and none is slept."""
    specs = {"fast": DocSetSpec(query="fast words"), "slow": DocSetSpec(query="slow words")}

    def resolved(timeout_s: float) -> tuple[doc_sets.Sets, _Fill]:
        monkeypatch.setattr(settings, "insights_doc_set_resolve_timeout_s", timeout_s)
        slow = _Fill(2, lambda: asyncio.sleep(3.0), doc_sets.external_encoded)
        fast = _Fill(3, encode=doc_sets.external_encoded)
        _stub_plan(monkeypatch, {"fast words": fast, "slow words": slow})
        clock = ManualClock(t=1000.0)
        monkeypatch.setattr(resolver, "time", clock)
        with asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
            return runner.run(doc_sets.resolve("acme", "ns", specs, form="external")), slow

    def reported(sets: doc_sets.Sets) -> dict[str, tuple[int, bool, str | None, int]]:
        return {
            r.name: (r.documents, r.truncated, r.cut.reason if r.cut else None, r.resolve_ms)
            for r in sets.reports
        }

    sets, slow = resolved(2.0)
    assert reported(sets) == {"fast": (3, False, None, 0), "slow": (2, True, "deadline", 2000)}
    assert slow.cancelled and sets.external is not None
    files = {f.file_name: f.data for f in sets.external.files}
    assert files["docs_slow"] == b"".join(domain.external_line(_row(f"u{i}")) for i in range(2))
    (leg,) = sets.coverage.legs
    assert (sets.coverage.complete, leg.state, leg.reason) == (False, "cut_off", "deadline")

    sets, slow = resolved(4.0)
    assert reported(sets) == {"fast": (3, False, None, 0), "slow": (2, False, None, 3000)}
    assert not slow.cancelled
    (leg,) = sets.coverage.legs
    assert (leg.state, leg.reason) == ("searched", None)


def test_a_set_that_raises_fails_the_call_and_stops_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse() -> None:
        raise ValidationError("refused")

    slow = _Fill(0, lambda: asyncio.sleep(60))
    _stub_plan(monkeypatch, {"bad words": _Fill(0, refuse), "slow words": slow})
    with pytest.raises(ValidationError, match="refused"):
        _resolve({"bad": "bad words", "slow": "slow words"})
    assert slow.cancelled


def test_every_set_that_raised_has_its_error_read() -> None:
    # Fails when a second set that raised in the same wait leaves its error unread, which
    # asyncio logs once the task is collected.
    async def refuse(n: int) -> None:
        raise ValidationError(f"refused {n}")

    reported: list[dict[str, Any]] = []

    async def run() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, c: reported.append(c))
        tasks = {f"s{n}": asyncio.create_task(refuse(n)) for n in range(2)}
        await asyncio.sleep(0)
        with pytest.raises(ValidationError, match="refused 0"):
            await resolver._within(tasks, {n: resolver.Collected() for n in tasks}, 5.0)
        del tasks
        gc.collect()

    asyncio.run(run())
    assert reported == []


class _Account:
    """A set's reads that note the scan slot account they count on."""

    def __init__(self) -> None:
        self.accounts: list[Any] = []

    async def fill(self, out: resolver.Collected) -> None:
        self.accounts.append(scan_slots.ACCOUNT.get())


def test_every_set_of_a_call_counts_on_one_scan_slot_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when each set claims a scan slot of its own under the Postgres authority, so
    # one call holds as many of the org's slots as it has sets.
    monkeypatch.setattr(resolver.pg, "enabled", lambda: True)
    fills = {f"words {n}": _Account() for n in range(3)}
    _stub_plan(monkeypatch, fills)
    _resolve({f"s{n}": f"words {n}" for n in range(3)})
    accounts = [a for f in fills.values() for a in f.accounts]
    assert len(accounts) == 3 and accounts[0] is not None
    assert all(a is accounts[0] for a in accounts)


class _LongPages:
    """An order that lists 50,000 documents with long addresses for each set, told apart
    by its `uri_prefix`, a page of `_PAGE` at a time, and counts the pages each set read."""

    PREFIX = "https://example.com/" + "p" * 400 + "/s"

    def __init__(self) -> None:
        self.pages: dict[str, int] = {}

    async def recent_order(self, q: Any) -> Any:
        (prefix,) = q.uri_prefixes
        page = 0 if q.after is None else int(q.after)
        self.pages[prefix] = self.pages.get(prefix, 0) + 1
        rows = _order_rows(*(f"{prefix}{page * resolver._PAGE + i}" for i in range(resolver._PAGE)))
        return SimpleNamespace(rows=rows, cut_at=str(page + 1) if page < 49 else None)

    @staticmethod
    async def set_members(org: str, addresses: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "namespace": namespace,
                "source_uri": uri,
                "title": "t" * 600,
                "tags": ["incident"],
                "source_link": uri,
                "created": "",
            }
            for namespace, uri in addresses
        ]


def _long_resolution(monkeypatch: pytest.MonkeyPatch, sets: int, cap: int) -> tuple[Any, Any]:
    order = _LongPages()
    plan = SimpleNamespace(
        marked=False, discovery_sources={}, searched_sources={}, failed=False, unread=False
    )

    async def beside(work: Any, org: str, namespaces: Any, **_: Any) -> Any:
        return await work, []

    monkeypatch.setattr(resolver.source_access, "prepare", _returns(plan))
    monkeypatch.setattr(resolver.coverage_sources, "beside", beside)
    monkeypatch.setattr(resolver.search, "recent_order", order.recent_order)
    monkeypatch.setattr(resolver.documents, "set_members", order.set_members)
    monkeypatch.setattr(resolver.copy_freshness, "kept_at", _kept())
    monkeypatch.setattr(resolver.pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "insights_doc_set_max_documents", cap)
    specs = {f"s{i}": DocSetSpec(uri_prefix=[f"{_LongPages.PREFIX}{i}/"]) for i in range(sets)}
    return asyncio.run(doc_sets.resolve("acme", "ns", specs, form="external")), order


def test_the_sets_of_one_call_hold_at_most_the_request_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved, order = _long_resolution(monkeypatch, sets=32, cap=50_000)
    assert resolved.external is not None
    sent = sum(len(f.data) for f in resolved.external.files)
    assert sent <= domain.DOC_SETS_MAX_BYTES
    share = domain.set_byte_share(32)
    for report, table in zip(resolved.reports, resolved.external.files, strict=True):
        assert report.truncated and report.cut is not None and report.cut.reason == "cap"
        assert 0 < report.documents < 50_000 and len(table.data) <= share
        # The set stopped in the page that passed its share: no later page was read.
        prefix = f"{_LongPages.PREFIX}{report.name.removeprefix('s')}/"
        assert order.pages[prefix] == report.documents // resolver._PAGE + 1


def test_a_lone_set_of_the_same_documents_stops_at_its_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved, order = _long_resolution(monkeypatch, sets=1, cap=1_500)
    (report,) = resolved.reports
    assert report.documents == 1_500 and report.cut is not None and report.cut.reason == "cap"
    assert resolved.external is not None
    assert len(resolved.external.files[0].data) < domain.DOC_SETS_MAX_BYTES
    assert list(order.pages.values()) == [2]


def test_a_set_that_selects_no_source_here_reads_nothing() -> None:
    checked = _checked(chosen=SimpleNamespace(homes=()))
    assert resolver._reads("acme", "ns", checked, cast(Any, None), 1, 1, lambda r: (1, r)) is None


@pytest.mark.parametrize(("cap", "top_k"), [(100, 101), (999, 1_000), (50_000, 1_000)])
def test_a_set_reads_a_page_of_at_most_one_more_than_its_cap(cap: int, top_k: int) -> None:
    reads = resolver._reads("acme", "ns", _checked(), cast(Any, None), cap, 1, lambda r: (1, r))
    assert reads is not None and reads.query.top_k == top_k == min(resolver._PAGE, cap + 1)


def test_a_set_reads_as_a_search_ordered_by_date_reads_its_filters() -> None:
    listing = resolver._query("ns", _checked(), top_k=resolver._PAGE)
    assert listing.list_all and listing.recent and listing.top_k == resolver._PAGE
    assert (listing.namespaces, listing.include_hidden) == (("ns",), False)

    literal_spec = DocSetSpec(contains="x-ab-12", contains_whole=True, tags=["t"])
    literal = resolver._query("ns", _checked(literal_spec), top_k=10)
    assert not literal.list_all and literal.tags == ["t"]
    assert (literal.docset.contains, literal.docset.contains_whole) == ("x-ab-12", True)

    since = datetime(2026, 1, 1, tzinfo=UTC)
    spec = DocSetSpec(query="disk full", match="all", date="created", since=since)
    homes = (("ns", "source:wiki"),)
    chosen = SimpleNamespace(homes=homes, namespaces=frozenset({"ns"}))
    words = resolver._query("ns", _checked(spec, chosen), top_k=10)
    assert words.tokens == ["disk", "full"] and words.every_token == ["disk", "full"]
    assert words.created is not None and words.dated is None
    assert words.source_homes == homes and not words.list_all


# --- coverage -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "mirror_unread", "sources", "leg"),
    [
        ({}, False, [], ("searched", None)),
        ({"cut_off": True}, True, [], ("cut_off", "deadline")),
        ({}, True, [], ("partial", "reach_unverified")),
        ({"more": True}, False, [], ("partial", "hits")),
        ({}, False, SourcesUnread(RuntimeError("x")), ("partial", "sources_unread")),
    ],
)
def test_the_documents_leg_says_what_the_sets_left_out(
    flags: dict[str, Any], mirror_unread: bool, sources: Any, leg: tuple[str, str | None]
) -> None:
    out = resolver.Collected(rows={"u": _row("u")})
    for key, value in flags.items():
        setattr(out, key, value)
    coverage = resolver.Resolved({"a": out}, sources, {}, mirror_unread).coverage()
    (got,) = coverage.legs
    assert (got.state, got.reason) == leg
    assert coverage.complete is (leg[0] == "searched")


def test_withheld_copies_and_documents_with_no_creation_time_are_counted() -> None:
    # Fails when a document two sets leave out is counted once for each, as the leg's hits
    # and the withheld copies are not.
    sets = {
        "a": resolver.Collected(no_created_at={"u1", "u2"}),
        "b": resolver.Collected(no_created_at={"u1"}),
    }
    coverage = resolver.Resolved(sets, [], {"stale_copy": 3}, False).coverage()
    assert not coverage.complete
    dumped = coverage.model_dump(exclude_none=True)
    assert dumped["withheld"]["stale_copy"] == 3
    assert dumped["trimmed"]["no_created_at"] == 2


# --- the call -------------------------------------------------------------------------


class _NoLease:
    def __init__(self, *_: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: Any) -> None:
        return None


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    monkeypatch.setattr(app, "_loaded", SECRETS)
    monkeypatch.setattr(app, "_setting_names", boundary.SettingNames("SQL_"))
    monkeypatch.setattr(app, "_ready", True)
    monkeypatch.setattr(app, "_problem", "")
    monkeypatch.setattr(app, "_running", {})
    monkeypatch.setattr(app, "_doc_set_form", "external")
    monkeypatch.setattr(app, "lease", _NoLease)
    sent: dict[str, Any] = {}

    async def run(sql: str, **kwargs: Any) -> Any:
        sent.update(kwargs, sql=sql)
        return ["n"], ["UInt64"], [(1,)]

    monkeypatch.setattr(app.store, "run_statement", run)
    return sent


def test_a_call_without_sets_runs_and_answers_as_the_sql_alone(ready: dict[str, Any]) -> None:
    sql = "SELECT count() FROM loom.documents"
    out = asyncio.run(app.handle_insights_query(_query(sql)))
    assert ready["sql"].startswith(f"SELECT * FROM (\n{sql}\n) LIMIT ")
    assert ready["params"] is None and ready["external_data"] is None
    assert out.sql_digest == text_digest(sql)
    assert (out.doc_sets, out.statement, out.coverage) == ([], "", None)


def test_a_call_with_sets_reports_them_and_digests_the_statement(
    ready: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    resolved = _resolved(("oom", [_row()]), encode=doc_sets.external_encoded)
    _stub_resolution(monkeypatch, resolved, seen)
    sql = "SELECT count() FROM docs_oom"
    out = asyncio.run(
        app.handle_insights_query(_query(sql, {"oom": {"contains": "out of memory"}}))
    )
    statement = '-- doc_set oom: {"contains":"out of memory"}\n' + sql
    assert out.statement == statement
    assert out.sql_digest == text_digest(statement)
    assert statement in ready["sql"] and ready["params"] is None
    assert ready["external_data"].files[0].file_name == "docs_oom"
    (report,) = out.doc_sets
    assert (report.name, report.documents, report.form) == ("oom", 1, "external")
    assert out.coverage is not None and out.coverage.complete


def test_a_call_with_sets_is_refused_before_the_form_is_known(ready: dict[str, Any]) -> None:
    app_query = _query("SELECT count() FROM docs_a", {"a": {}})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(app, "_doc_set_form", None)
        with pytest.raises(OverloadedError) as busy:
            asyncio.run(app.handle_insights_query(app_query))
        assert busy.value.extra["retry_after_s"] == 5
        mp.setattr(app, "_doc_set_form", "none")
        with pytest.raises(AnalysisUnavailableError, match="analysis_doc_sets_unavailable") as off:
            asyncio.run(app.handle_insights_query(app_query))
        # The agent reads what to do, not how this deployment runs.
        assert not {"replica", "ClickHouse"} & set(str(off.value).split())
    assert "sql" not in ready


def test_a_refused_set_sends_no_statement(ready: dict[str, Any]) -> None:
    with pytest.raises(DocSetRefusedError):
        asyncio.run(app.handle_insights_query(_query("SELECT 1", {"a": {}})))
    assert "sql" not in ready


# --- the form probe and health --------------------------------------------------------


def _probe(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[str]:
    tried: list[str] = []

    async def count(form: str, **_: Any) -> int:
        tried.append(form)
        answer = answers[form]
        if isinstance(answer, BaseException):
            raise answer
        return int(answer)

    monkeypatch.setattr(app, "_loaded", SECRETS)
    monkeypatch.setattr(app, "_setting_names", boundary.SettingNames("SQL_"))
    monkeypatch.setattr(app.store, "count_doc_set_probe", count)
    return tried


@pytest.mark.parametrize(
    ("answers", "form", "tried"),
    [
        ({"external": 1}, "external", ["external"]),
        (
            {"external": RuntimeError("Code: 164. DB::Exception: READONLY"), "parameter": 1},
            "parameter",
            ["external", "parameter"],
        ),
        (
            {
                "external": RuntimeError("Code: 497. DB::Exception: ACCESS_DENIED"),
                "parameter": RuntimeError("Code: 62. DB::Exception: Syntax error"),
            },
            "none",
            ["external", "parameter"],
        ),
    ],
)
def test_the_probe_takes_the_first_form_the_analyst_reads(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], form: str, tried: list[str]
) -> None:
    calls = _probe(monkeypatch, answers)
    monkeypatch.setattr(app, "_doc_set_form", None)
    asyncio.run(app._probe_doc_set_form())
    assert app.doc_set_form() == form and calls == tried


def test_a_probe_with_no_answer_keeps_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    _probe(monkeypatch, {"external": TimeoutError()})
    monkeypatch.setattr(app, "_doc_set_form", "parameter")
    asyncio.run(app._probe_doc_set_form())
    assert app.doc_set_form() == "parameter"


def test_health_warns_when_the_analyst_reads_no_set() -> None:
    state = problems.HealthState(analysis_ok=True, analysis_doc_set_form="none")
    (problem,) = problems._analysis_problems(None, state)
    assert (problem.code, problem.severity) == ("analysis_doc_sets_unavailable", "warn")
    for form in ("external", "parameter", ""):
        state = problems.HealthState(analysis_ok=True, analysis_doc_set_form=form)
        assert problems._analysis_problems(None, state) == []


# --- the ledger -----------------------------------------------------------------------


def test_the_ledger_keeps_each_sets_counts_and_flags() -> None:
    sets = _resolved(("a", [_row()]), ("b", []), b={"more": True})
    reports = [doc_sets._report(n, out, "parameter") for n, out in sets.sets.items()]
    output = InsightsQueryOutput(doc_sets=reports, statement="-- doc_set a: {}\nSELECT 1")
    row = project_result(output, op_name="insights.query")
    assert json.loads(row["out_doc_sets"]) == [
        {
            "name": "a",
            "documents": 1,
            "from_mirrors": 0,
            "form": "parameter",
            "truncated": False,
            "cut": None,
            "resolve_ms": 3,
        },
        {
            "name": "b",
            "documents": 0,
            "from_mirrors": 0,
            "form": "parameter",
            "truncated": True,
            "cut": "cap",
            "resolve_ms": 3,
        },
    ]
    assert not any("SELECT" in value for value in row.values())
    unplaced = project_result(output, op_name="insights.query", names=False)
    assert all("name" not in entry for entry in json.loads(unplaced["out_doc_sets"]))
    assert "out_doc_sets" not in project_result(InsightsQueryOutput(), op_name="insights.query")


def test_the_ledger_records_no_set_field_of_the_request() -> None:
    body = _query("SELECT count() FROM docs_a", {"a": {"contains": "secret words"}})
    args = project_args(body.model_dump(), None)
    assert "doc_sets" not in args and "secret words" not in json.dumps(args)
