"""A search's facet conditions: their SQL terms (`docset.facet_sql`), their values in the
stored form (`facet_counts.canonical_values`, `range_column`, `range_bound`), their
resolution against the fields the sources in scope declare (`facet_reads.predicates`,
`count_fields`, `resolve`) and their wire bounds. A defect these fail on: a term that
compares a range on the wrong column or type, parameter names that move with the order a
request lists its fields in, a value matched in a spelling no item stores, a range over a
text field or a field of two types, an unknown field matched against nothing instead of
refused, a refusal that lists every declared field, a failed read of the declared fields
that answers a search unfiltered, a source list whose unread fields read as none
declared, a default field of a source's kind read as undeclared, and a wire bound past
which a request is still read."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pydantic
import pytest

from server.core.errors import BackendUnavailableError, ScopeTooLargeError, ValidationError
from server.knowledge.api.models_facets import FACET_FILTER_FIELDS_MAX, FacetRange
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import coverage_sources, facet_reads, sources
from server.knowledge.domain import facets
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate, docset_sql, facet_sql
from server.knowledge.domain.facet_counts import (
    DeclaredField,
    canonical_values,
    range_bound,
    range_column,
)
from server.knowledge.store import source_rules
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

KNOWN = {
    "component": DeclaredField(frozenset({"keyword"})),
    "points": DeclaredField(frozenset({"number"})),
    "opened": DeclaredField(frozenset({"datetime"})),
    "release": DeclaredField(frozenset({"version"})),
    "mixed": DeclaredField(frozenset({"keyword", "number"})),
    # Two sources list the enum's values, one of them in its own spelling.
    "severity": DeclaredField(frozenset({"enum"}), frozenset({"High", "HIGH", "Low"})),
}


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def test_a_value_set_is_one_key_range_read_of_the_live_facet_rows() -> None:
    (term,), params = facet_sql([FacetPredicate("component", values=("A", "B"))])
    assert _flat(term) == (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.document_facets "
        "FINAL WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND "
        "field = {fct0_f:String} AND removed = 0 AND value IN {fct0_v:Array(String)})"
    )
    assert params == {"fct0_f": "component", "fct0_v": ["A", "B"]}


@pytest.mark.parametrize(
    ("pred", "terms", "bound"),
    [
        (
            FacetPredicate("points", column="value_number", types=("number",), lo=4.0, hi=8.0),
            ["value_number >= {fct0_lo:Float64}", "value_number <= {fct0_hi:Float64}"],
            {"fct0_lo": 4.0, "fct0_hi": 8.0},
        ),
        (
            FacetPredicate(
                "opened",
                column="value_time",
                types=("datetime",),
                lo=datetime(2026, 1, 5, 10, 0, 0, 250_000, tzinfo=UTC),
            ),
            ["value_time >= {fct0_lo:DateTime64(3, 'UTC')}"],
            {"fct0_lo": "2026-01-05 10:00:00.250"},
        ),
        (
            FacetPredicate("release", column="value_version", types=("version",), hi=(26, 10)),
            ["value_version <= {fct0_hi:Array(UInt32)}"],
            {"fct0_hi": [26, 10]},
        ),
        (
            FacetPredicate(
                "release", column="value_version", types=("version",), hi=(26, 10), hi_strict=True
            ),
            ["value_version < {fct0_hi:Array(UInt32)}"],
            {"fct0_hi": [26, 10]},
        ),
    ],
)
def test_a_range_compares_its_typed_column_within_its_type(
    pred: FacetPredicate, terms: list[str], bound: dict[str, Any]
) -> None:
    (term,), params = facet_sql([pred])
    assert "toString(value_type) IN {fct0_t:Array(String)}" in term
    for t in terms:
        assert t in term
    assert "value IN" not in term
    assert params == {"fct0_f": pred.field, "fct0_t": list(pred.types), **bound}


def test_a_negated_condition_keeps_the_items_holding_no_match() -> None:
    (term,), _ = facet_sql([FacetPredicate("component", values=("A",), negate=True)])
    assert term.startswith("(namespace, source_uri) NOT IN (SELECT")


def test_a_condition_with_no_value_keeps_the_items_holding_any_value() -> None:
    (held,), params = facet_sql([FacetPredicate("ttr")])
    (missing,), _ = facet_sql([FacetPredicate("ttr", negate=True)])
    assert held.startswith("(namespace, source_uri) IN (") and "value" not in held
    assert held.endswith("field = {fct0_f:String} AND removed = 0)")
    assert missing.startswith("(namespace, source_uri) NOT IN (")
    assert params == {"fct0_f": "ttr"}


def test_a_condition_with_types_reads_only_the_values_of_those_types() -> None:
    (held,), params = facet_sql([FacetPredicate("ttr", types=("duration",))])
    assert held.endswith(
        "field = {fct0_f:String} AND removed = 0 AND toString(value_type) IN {fct0_t:Array(String)})"
    )
    assert params == {"fct0_f": "ttr", "fct0_t": ["duration"]}
    (one_of,), params = facet_sql([FacetPredicate("component", values=("A",), types=("keyword",))])
    assert one_of.endswith(
        "toString(value_type) IN {fct0_t:Array(String)} AND value IN {fct0_v:Array(String)})"
    )
    assert params == {"fct0_f": "component", "fct0_t": ["keyword"], "fct0_v": ["A"]}


def test_parameter_names_do_not_move_with_the_order_fields_are_listed_in() -> None:
    a = FacetPredicate("component", values=("A",))
    b = FacetPredicate("points", column="value_number", types=("number",), lo=1.0)
    assert facet_sql([a, b]) == facet_sql([b, a])
    assert facet_sql([b, a])[1]["fct0_f"] == "component"


def test_the_facet_terms_follow_the_literal_terms() -> None:
    where, params = docset_sql(
        DocSetFilter(contains="checkout", facets=(FacetPredicate("component", values=("A",)),))
    )
    assert "loom.document_facets" in where[-1]
    assert not any("loom.document_facets" in t for t in where[:-1])
    assert params["fct0_v"] == ["A"]


def test_a_value_is_matched_in_its_stored_spelling_under_every_declared_type() -> None:
    assert canonical_values("points", KNOWN["points"], [4, "4.0"]) == ("4",)
    # A text that parses as both types matches either spelling.
    assert canonical_values("mixed", KNOWN["mixed"], ["7", "A"]) == ("7", "A")
    # A boolean is never read as a number.
    with pytest.raises(ValidationError) as refused:
        canonical_values("points", KNOWN["points"], [True])
    assert refused.value.extra == {
        "reason": "facet_value_invalid",
        "field": "points",
        "types": ["number"],
    }


def test_an_enum_value_matches_each_declared_spelling_and_refuses_one_none_lists() -> None:
    # Without regard to case, as a write stores it: in each spelling a source lists.
    assert canonical_values("severity", KNOWN["severity"], ["high", " Low "]) == (
        "HIGH",
        "High",
        "Low",
    )
    with pytest.raises(ValidationError) as unknown:
        canonical_values("severity", KNOWN["severity"], ["hgih"])
    assert unknown.value.extra == {
        "reason": "facet_value_invalid",
        "field": "severity",
        "types": ["enum"],
    }
    # An enum beside a keyword keeps the text as typed too.
    both = DeclaredField(frozenset({"enum", "keyword"}), frozenset({"High"}))
    assert canonical_values("severity", both, ["high"]) == ("High", "high")


def test_a_filter_value_reads_as_a_write_reads_the_same_metadata_value() -> None:
    # One conversion (`facets.scalar_text`) serves both, so a filter matches what a
    # source's metadata value wrote: `true` for a boolean, never 1.
    for value in (True, 3, 2.5, "A"):
        (written,) = facets._texts({"v": value}, "v")
        assert canonical_values("component", KNOWN["component"], [value]) == (written,)


def test_a_range_refuses_a_field_of_two_types_and_a_text_field() -> None:
    assert range_column("points", KNOWN["points"].types) == ("value_number", ("number",))
    with pytest.raises(ValidationError) as conflict:
        range_column("mixed", KNOWN["mixed"].types)
    assert conflict.value.extra["reason"] == "facet_type_conflict"
    assert conflict.value.extra["types"] == ["keyword", "number"]
    # The fixes a request can make: select the sources the declared types come from.
    assert "narrow sources, kinds or the namespaces" in conflict.value.message
    with pytest.raises(ValidationError) as text:
        range_column("component", KNOWN["component"].types)
    assert text.value.extra["reason"] == "facet_range_type"


def test_a_bound_is_read_as_its_type() -> None:
    assert range_bound("points", "number", 4) == 4.0
    assert range_bound("release", "version", "26.10") == (26, 10)
    # A naive UTC instant, as the facet rows store it.
    assert range_bound("opened", "datetime", "2026-01-05T12:00:00.250+02:00") == datetime(
        2026, 1, 5, 10, 0, 0, 250_000
    )
    with pytest.raises(ValidationError) as refused:
        range_bound("points", "number", "many")
    assert refused.value.extra["reason"] == "facet_value_invalid"


def test_conditions_resolve_to_predicates_by_field() -> None:
    got = facet_reads.predicates(
        {"points": FacetRange(gte=4), "component": ["A", "B"], "release": "26.10"}, KNOWN
    )
    assert [p.field for p in got] == ["component", "points", "release"]
    assert got[0].values == ("A", "B")
    assert (got[1].column, got[1].lo, got[1].hi) == ("value_number", 4.0, None)
    assert got[2].values == ("26.10",)


def test_an_unknown_field_refuses_naming_at_most_fifty_declared_fields() -> None:
    known = {f"f{i:03d}": DeclaredField(frozenset({"keyword"})) for i in range(60)}
    with pytest.raises(ValidationError) as refused:
        facet_reads.predicates({"nope": "x"}, known)
    extra = refused.value.extra
    assert extra["reason"] == "unknown_facet" and extra["field"] == "nope"
    assert extra["declared"] == sorted(known)[:50]
    assert extra["declared_more"] == 10
    assert "and 10 more" in refused.value.message
    with pytest.raises(ValidationError) as none:
        facet_reads.predicates({"nope": "x"}, {})
    assert none.value.message == "unknown facet 'nope': the sources in scope declare no facets"


def test_counted_fields_are_bounded_by_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_max_fields", 2)
    assert facet_reads.count_fields(["points", "component", "points"], KNOWN) == (
        "points",
        "component",
    )
    with pytest.raises(ValidationError) as limited:
        facet_reads.count_fields(["points", "component", "opened"], KNOWN)
    assert limited.value.extra == {
        "reason": "limit_exceeded",
        "setting": "knowledge_facet_count_max_fields",
        "limit": 2,
        "count": 3,
    }
    with pytest.raises(ValidationError) as unknown:
        facet_reads.count_fields(["nope"], KNOWN)
    assert unknown.value.extra["reason"] == "unknown_facet"


async def test_resolve_reads_the_declared_fields_once_and_serves_values_at_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[list[tuple[str, str, str]]] = []

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {} if kinds else {("eng", "tickets"): "sid-1"}

    async def declared(org: str, sources: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        reads.append(list(sources))
        return dict(KNOWN), False

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", declared)
    monkeypatch.setattr(settings, "knowledge_facet_count_max_values", 20)
    assert (
        await facet_reads.resolve("acme", ["eng"], None, None, 500, home="eng")
        == facet_reads.FacetAsk()
    )
    assert reads == []
    ask = await facet_reads.resolve(
        "acme", ["eng"], {"component": "A", "severity": "low"}, ["points"], 500, home="eng"
    )
    assert reads == [[("eng", "tickets", "sid-1")]]
    assert ask.filters == (
        FacetPredicate("component", values=("A",)),
        FacetPredicate("severity", values=("Low",)),
    )
    assert (ask.count_fields, ask.count_values) == (("points",), 20)
    (applied,) = ask.applied
    assert (applied.field, applied.requested, applied.served) == ("facet_values", 500, 20)
    assert applied.setting == "knowledge_facet_count_max_values"


async def test_a_source_filter_reads_the_declared_fields_of_its_sources_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tickets` declares `points` a number and `notes` a keyword. Fails when a search
    that selects `tickets` reads the fields of every source of its namespaces, which
    refuses its range over `points` as a type conflict it cannot clear."""
    reads: list[list[tuple[str, str, str]]] = []
    points = {"tickets": "number", "notes": "keyword"}

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {} if kinds else {("eng", "tickets"): "sid-1", ("eng", "notes"): "sid-2"}

    async def declared(org: str, sources: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        reads.append(sorted(sources))
        types = frozenset(points[name] for _, name, _ in sources)
        return {"points": DeclaredField(types)}, False

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", declared)
    ranged = {"points": FacetRange(gte=3)}
    with pytest.raises(ValidationError) as conflict:
        await facet_reads.resolve("acme", ["eng"], ranged, None, None, home="eng")
    assert conflict.value.extra["reason"] == "facet_type_conflict"
    ask = await facet_reads.resolve(
        "acme", ["eng"], ranged, None, None, home="eng", sources={("eng", "tickets")}
    )
    assert [(p.field, p.column, p.lo) for p in ask.filters] == [("points", "value_number", 3.0)]
    assert reads == [
        [("eng", "notes", "sid-2"), ("eng", "tickets", "sid-1")],
        [("eng", "tickets", "sid-1")],
    ]
    # A filter that selects no source declares nothing, read from no rule.
    assert await facet_reads.declared("acme", ["eng"], sources=set()) == {}
    assert len(reads) == 2


async def test_a_search_resolves_its_facets_once_over_the_sources_it_selects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the facets a caller compiled before its sections read (`compile_facets`,
    as `search.query` does) are resolved again by the search, or resolved over other
    sources than the ones its filter selected."""
    from server.knowledge.app import knowledge_search
    from server.knowledge.app.knowledge_search import SearchScope
    from server.knowledge.app.source_filter import SourceSelection
    from server.knowledge.domain.sources import KnowledgeSource

    tickets = KnowledgeSource(
        org="acme", namespace="eng", name="tickets", kind="tracker", source_id="sid-1"
    )
    scope = SearchScope(("eng", "team"), (), SourceSelection.of([tickets]))
    resolved: list[tuple[list[str], Any]] = []

    async def resolve(
        org: str, namespaces: Any, facets: Any, fields: Any, values: Any, **kw: Any
    ) -> facet_reads.FacetAsk:
        resolved.append((list(namespaces), kw["sources"]))
        return facet_reads.FacetAsk(count_fields=tuple(fields))

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return scope

    monkeypatch.setattr(facet_reads, "resolve", resolve)
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    sent = KnowledgeSearchInput(
        org="acme", namespace="eng", query="q", sources=["tickets"], facet_counts=["component"]
    )
    await knowledge_search.compile_facets(sent, scope=scope)
    request = await knowledge_search.resolve_search(sent)
    assert resolved == [(["eng", "team"], frozenset({("eng", "tickets")}))]
    assert request.facets.count_fields == ("component",)


async def test_a_failed_read_of_the_declared_fields_refuses_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of the declared fields that fails or is past its bound refuses the search,
    never answers it unfiltered: fails when either is caught and read as no field
    declared, which drops the filter unsaid."""

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {} if kinds else {("eng", "tickets"): "sid-1"}

    async def down(org: str, sources: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        raise BackendUnavailableError("down")

    async def over(org: str, namespaces: Any, **_: Any) -> dict[tuple[str, str], str]:
        raise coverage_sources.SourcesOverBound()

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", down)
    with pytest.raises(BackendUnavailableError):
        await facet_reads.resolve("acme", ["eng"], {"component": "A"}, None, None, home="eng")
    monkeypatch.setattr(coverage_sources, "live_sources", over)
    with pytest.raises(ScopeTooLargeError) as refused:
        await facet_reads.resolve("acme", ["eng"], None, ["component"], None, home="eng")
    assert refused.value.status_code == 422 and refused.value.extra == {"field": "facets"}


async def test_the_declared_fields_carry_the_values_their_enum_rules_list() -> None:
    ch = RecordingCH().on(
        "FROM loom.knowledge_source_rules",
        [
            {"field": "severity", "types": ["enum", "keyword"], "enum_values": ["High", "Low"]},
            {"field": "component", "types": ["keyword"], "enum_values": []},
        ],
    )
    found, cut = await source_rules.declared_facets(
        "acme",
        [("eng", "tickets", "sid-1")],
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == {
        "severity": DeclaredField(frozenset({"enum", "keyword"}), frozenset({"High", "Low"})),
        "component": DeclaredField(frozenset({"keyword"})),
    }
    assert not cut
    # The values of an enum rule alone, read from the rule row without decoding it.
    (st,) = ch.statements("FROM loom.knowledge_source_rules")
    assert (
        "groupUniqArrayArrayIf(JSONExtract(value, 'values', 'Array(String)'), "
        "JSONExtractString(value, 'type') = 'enum')"
    ) in st.sql


async def test_a_source_declares_the_default_fields_of_its_kind_its_own_rules_leave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`repos` and `forks` are github sources, whose kind ships default facet rules;
    `forks` fills `state` with an enum rule of its own, and `tickets` is of a kind that
    ships none. Fails when a filter or a count over a default field refuses as unknown,
    when a default is declared over a field a source's own rule fills, or when the rules
    of a source of another kind are read for it."""
    sources = {("eng", "repos"): "sid-r", ("eng", "forks"): "sid-f", ("eng", "tickets"): "sid-t"}
    kind_of = {"repos": "github", "forks": "github", "tickets": "tracker"}
    read: list[list[tuple[str, str, str]]] = []

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {k: sid for k, sid in sources.items() if not kinds or kind_of[k[1]] in kinds}

    async def declared(org: str, srcs: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        forks = any(name == "forks" for _, name, _ in srcs)
        return (
            {"state": DeclaredField(frozenset({"enum"}), frozenset({"Open"}))} if forks else {}
        ), False

    async def rule_keys(org: str, srcs: Any, **_: Any) -> dict[Any, Any]:
        read.append(sorted(srcs))
        return {("eng", "forks", "sid-f"): (frozenset({"my_state"}), frozenset({"state"}))}

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", declared)
    monkeypatch.setattr(source_rules, "facet_rule_keys", rule_keys)
    found = await facet_reads.declared("acme", ["eng"])
    assert {field: d.types for field, d in found.items()} == {
        "state": {"enum", "keyword"},
        "merged_at": {"datetime"},
        "base_ref": {"keyword"},
        "head_ref": {"keyword"},
        "merge_commit": {"keyword"},
    }
    assert read == [[("eng", "forks", "sid-f"), ("eng", "repos", "sid-r")]]
    ask = await facet_reads.resolve(
        "acme", ["eng"], {"base_ref": "main"}, ["state", "merged_at", "base_ref"], None, home="eng"
    )
    assert ask.filters == (FacetPredicate("base_ref", values=("main",)),)
    assert ask.count_fields == ("state", "merged_at", "base_ref")
    # The source's own rule states `state`; the defaults it leaves are declared as theirs.
    forks = await facet_reads.declared("acme", ["eng"], sources={("eng", "forks")})
    assert (forks["state"].types, forks["merged_at"].types) == (
        frozenset({"enum"}),
        frozenset({"datetime"}),
    )
    # A source of a kind that ships no defaults declares none and reads no rule for them.
    assert await facet_reads.declared("acme", ["eng"], sources={("eng", "tickets")}) == {}
    assert len(read) == 3


async def test_the_facet_rule_keys_of_each_source_are_read_from_their_rows() -> None:
    ch = RecordingCH().on(
        "FROM loom.knowledge_source_rules",
        [
            {
                "namespace": "eng",
                "source_name": "repos",
                "source_id": "sid-r",
                "rule_ids": ["p_facet_my_state", "p_facet_later"],
                "fields": ["state", ""],
            }
        ],
    )
    found = await source_rules.facet_rule_keys(
        "acme",
        [("eng", "repos", "sid-r"), ("eng", "forks", "sid-f")],
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == {
        ("eng", "repos", "sid-r"): (frozenset({"my_state", "later"}), frozenset({"state"}))
    }
    (st,) = ch.statements("FROM loom.knowledge_source_rules")
    assert "GROUP BY namespace, source_name, source_id" in st.sql
    assert (st.params["kind"], st.params["limit"]) == ("facet", 2)


async def test_the_source_list_names_the_declared_fields_and_null_when_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def declared(org: str, namespaces: Any) -> dict[str, DeclaredField]:
        return {"severity": KNOWN["severity"], "mixed": KNOWN["mixed"]}

    async def unread(org: str, namespaces: Any) -> dict[str, DeclaredField]:
        raise ConnectionError("cut off")

    monkeypatch.setattr(facet_reads, "declared", declared)
    found = await sources._facet_fields("acme", "eng")
    assert [(f.field, f.types) for f in found or ()] == [
        ("mixed", ["keyword", "number"]),
        ("severity", ["enum"]),
    ]
    # A failed read is null and noted, never an empty list that reads as none declared.
    monkeypatch.setattr(facet_reads, "declared", unread)
    degradations.begin()
    assert await sources._facet_fields("acme", "eng") is None
    assert "knowledge.source.list: facets_unread (ConnectionError)" in degradations.current()


async def test_a_search_that_selects_nothing_resolves_its_facets_without_the_declared_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search whose source filter selects no item reads no declared field: it keeps no
    condition, and each asked field, named once, counts empty in a value list of its own,
    with the field bound and the value ceiling still applied. Fails when such a search
    reads the facet rules, refuses a field as undeclared, or its empty counts share one
    list."""
    from server.knowledge.app import knowledge_search, search
    from server.knowledge.app.knowledge_search import SearchScope
    from server.knowledge.app.source_filter import SourceSelection

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("a search that reads nothing reads no declared field")

    monkeypatch.setattr(coverage_sources, "live_sources", unread)
    monkeypatch.setattr(settings, "knowledge_facet_count_max_values", 20)
    sent = KnowledgeSearchInput(
        org="acme",
        namespace="eng",
        query="",
        kinds=["tracker"],
        facets={"nope": "x"},
        facet_counts=["component", "points", "component"],
        facet_values=500,
    )
    await knowledge_search.compile_facets(sent, scope=SearchScope((), (), SourceSelection.of([])))
    ask = sent._facets
    assert ask is not None
    assert (ask.filters, ask.count_fields, ask.count_values) == ((), ("component", "points"), 20)
    assert [a.field for a in ask.applied] == ["facet_values"]
    nothing = search.HybridSearchQuery(
        org="acme", namespaces=(), embedding_model="m", query_vec=[], top_k=1
    )
    counts = (await facet_reads.counts(nothing, ask, None)).counts
    assert set(counts) == {"component", "points"}
    assert all((c.values, c.other_count, c.missing) == ([], 0, 0) for c in counts.values())
    assert counts["component"].values is not counts["points"].values
    monkeypatch.setattr(settings, "knowledge_facet_count_max_fields", 1)
    with pytest.raises(ValidationError) as limited:
        await facet_reads.resolve(
            "acme", [], None, ["component", "points"], None, home="eng", selects_nothing=True
        )
    assert limited.value.extra["reason"] == "limit_exceeded"


def test_the_wire_refuses_a_range_without_a_bound_and_stops_at_too_many_fields() -> None:
    base = {"org": "acme", "namespace": "eng", "query": "q"}
    with pytest.raises(pydantic.ValidationError):
        KnowledgeSearchInput.model_validate({**base, "facets": {"points": {}}})
    many = {f"f{i}": "x" for i in range(FACET_FILTER_FIELDS_MAX + 1)}
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSearchInput.model_validate({**base, "facets": many})
    assert [e["type"] for e in refused.value.errors()] == ["too_long"]
    # A field name outside the pattern, and a text value no type is read as instead.
    with pytest.raises(pydantic.ValidationError):
        KnowledgeSearchInput.model_validate({**base, "facets": {"Bad Name": "x"}})
    got = KnowledgeSearchInput.model_validate({**base, "facets": {"flag": True, "n": 1}})
    assert got.facets == {"flag": True, "n": 1}
    assert type(got.facets["flag"]) is bool and type(got.facets["n"]) is int
