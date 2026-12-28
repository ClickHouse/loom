"""A tracker binding on Loom's store, in its pure parts: the spec it stores and the defaults
it fills, the addresses its templates name, the contract report it gives, and the rewrite
of a reader's statement onto the projections, which names every value only as a bound
parameter and fails closed on a table it does not project."""

from __future__ import annotations

import dataclasses
import json
import re

import pytest
from pydantic import ValidationError

from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import NumberedItems
from server.tracker.domain import store_loom
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.contract import CONTRACT_RELATIONS
from server.tracker.domain.mapping import MappingError, stub_sql
from server.tracker.domain.scope import ReadScope
from server.tracker.domain.store_loom import ItemBound, StoreSpec

DB = store_loom.LOOM_STORE_DB


def _spec(**raw: object) -> StoreSpec:
    return store_loom.filled(StoreSpec.model_validate({"read_namespaces": ["team"], **raw}))


RELEASES = _spec(
    tables={
        "release_items": {
            "family": "issue",
            "explode": "release",
            "columns": {
                "release_version": "explode",
                "issue_number": "item:number",
                "issue_repo": "item:container",
                "issue_state": "facet:state|lower",
                "status": "facet:release_status",
            },
        }
    }
)


BOARD = "github://acme/projects/7"
# release membership as a code host's boards hold it: a board for each release, the status
# and a fix version on each item's `member_of` link to the board
BOARD_COLUMNS = {
    "release_version": "target",
    "issue_number": "item:number",
    "issue_repo": "item:container",
    "status": "link:status",
    "issue_state": "facet:state|upper",
    "fix_version": "link:field.F_fix",
}
BOARDS = _spec(
    tables={
        "release_items": {
            "family": "issue",
            "explode_links": "member_of",
            "targets": {BOARD: "1.2", "github://acme/projects/8": "1.3"},
            "columns": BOARD_COLUMNS,
        }
    }
)


def _links_table(**over: object) -> dict[str, object]:
    """The `tables` of a spec whose `release_items` reads board links, with `over`."""
    table = {
        "family": "issue",
        "explode_links": "member_of",
        "targets": {BOARD: "1.2"},
        "columns": BOARD_COLUMNS,
    }
    return {"release_items": {**table, **over}}


def _scope(spec: StoreSpec, repos: tuple[str, ...] = ("acme/widgets",)) -> ReadScope:
    prefixes = {f: store_loom.address_prefixes(fs.address, repos) for f, fs in spec.kinds.items()}
    return ReadScope(
        digest="d",
        namespaces=("team",),
        label_sql="namespace = {lgs_t0:String}",
        prefixes=prefixes,
        params={"lgs_t0": "team", **store_loom.read_params(spec, prefixes)},
    )


@pytest.fixture(autouse=True)
def _fresh() -> None:
    store_loom.reset_for_tests()


# --- the spec ----------------------------------------------------------------------


def test_a_spec_naming_only_its_namespaces_reads_the_github_kind() -> None:
    spec = store_loom.default_spec(["team"])
    assert {f: (s.kind, s.address) for f, s in spec.kinds.items()} == {
        "issue": ("github", "github://{container}/issues/{number}"),
        "change": ("github", "github://{container}/pull/{number}"),
    }
    assert spec.columns == dict(store_loom.GITHUB_COLUMNS)
    assert spec.relations == {r: r for r in CONTRACT_RELATIONS}
    assert spec.tables == {}


def test_an_explicit_empty_map_is_kept_and_another_kind_gets_no_github_columns() -> None:
    assert _spec(columns={}, relations={}).columns == {}
    other = _spec(kinds={"issue": {"kind": "tickets", "address": "tickets://{container}/{number}"}})
    assert other.columns == {}
    assert set(other.kinds) == {"issue"}


def test_the_stored_spec_round_trips_and_a_bad_one_parses_to_none() -> None:
    spec = store_loom.default_spec(["team", "ops"])
    assert store_loom.parse_spec(spec.stored) == spec
    assert store_loom.parse_spec("") is None
    assert store_loom.parse_spec("{") is None
    assert store_loom.parse_spec('{"read_namespaces": []}') is None
    # a stored spec without its defaults is read filled
    narrowed = spec.model_copy(update={"read_namespaces": ["team"]})
    assert store_loom.parse_spec('{"read_namespaces":["team"]}') == narrowed
    # a copy renders its own stored text, never the one its original rendered
    assert narrowed.stored == store_loom.default_spec(["team"]).stored != spec.stored
    assert store_loom.spec_digest(narrowed) != store_loom.spec_digest(spec)


@pytest.mark.parametrize(
    "address",
    [
        "github://{container}/issues",  # no number
        "github://{container}/{container}/{number}",  # two containers
        "github://{number}/{container}",  # does not end with the number
        "{container}/issues/{number}",  # no scheme
        "github://{container}/is'sues/{number}",  # a quote
        "github://{container}/is sues/{number}",  # a space
    ],
)
def test_an_address_template_outside_the_form_is_refused(address: str) -> None:
    with pytest.raises(ValidationError):
        _spec(kinds={"issue": {"kind": "github", "address": address}})


@pytest.mark.parametrize(
    "raw",
    [
        {"read_namespaces": []},
        {"read_namespaces": ["team", "team"]},
        {"read_namespaces": ["Team Space"]},
        {"read_namespaces": ["team"], "columns": {"title": "title"}},  # a core column
        {"read_namespaces": ["team"], "columns": {"no_such_column": "x"}},
        {"read_namespaces": ["team"], "columns": {"state": "Not A Field"}},
        {"read_namespaces": ["team"], "relations": {"fixes": "Fixes Now"}},
        {
            "read_namespaces": ["team"],
            "kinds": {"epic": {"kind": "github", "address": "a://{container}/{number}"}},
        },
        {"read_namespaces": ["team"], "tables": {"github_issues": {"family": "issue"}}},
        {"read_namespaces": ["team"], "tables": {"edges": {"family": "issue"}}},
        {"read_namespaces": ["team"], "tables": {"qa_bugs": {"family": "issue"}}},
        {
            "read_namespaces": ["team"],
            "tables": {"release_items": {"family": "issue", "columns": {"nope": "facet:x"}}},
        },
        {
            "read_namespaces": ["team"],
            "tables": {"release_items": {"family": "issue", "columns": {"status": "sql:1"}}},
        },
        {
            "read_namespaces": ["team"],
            "tables": {"release_items": {"family": "issue", "columns": {"status": "item:nope"}}},
        },
        {  # an explode source with no explode field
            "read_namespaces": ["team"],
            "tables": {"release_items": {"family": "issue", "columns": {"status": "explode"}}},
        },
        {  # an explode field no column reads
            "read_namespaces": ["team"],
            "tables": {"release_items": {"family": "issue", "explode": "release"}},
        },
        {  # items of a family the spec does not read
            "read_namespaces": ["team"],
            "kinds": {
                "issue": {"kind": "github", "address": "github://{container}/issues/{number}"}
            },
            "tables": {"checks": {"family": "change", "columns": {"head_ref": "item:base_branch"}}},
        },
        {"read_namespaces": ["team"], "unknown": 1},
    ],
)
def test_a_spec_outside_the_form_is_refused(raw: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StoreSpec.model_validate(raw)


def test_a_link_table_stores_each_target_as_a_link_stores_it() -> None:
    """A board names its owner lower-cased, and an entity address takes its canonical
    form: what a link to it stores and the projection compares with."""
    spec = _spec(
        tables=_links_table(targets={"github://Acme/projects/7": "1.2", "entity:Release/1.3": "x"})
    )
    table = spec.tables["release_items"]
    assert table.targets == {BOARD: "1.2", "entity:release/1.3": "x"}
    assert store_loom.parse_spec(spec.stored) == spec
    assert store_loom.reads_links(spec) and not store_loom.reads_links(RELEASES)
    assert store_loom.link_attributes(table) == ("field.F_fix", "status")


def test_a_spec_with_no_link_table_stores_no_link_field() -> None:
    """A table that sets neither `explode_links` nor `targets` is stored as before both
    existed, so a build that reads no link table reads it, and its digest stays."""
    stored = json.loads(RELEASES.stored)["tables"]["release_items"]
    assert set(stored) == {"family", "explode", "columns"}
    assert "explode_links" in json.loads(BOARDS.stored)["tables"]["release_items"]


@pytest.mark.parametrize(
    ("over", "says"),
    [
        # a link to an item is an edge, and the address of a page names an item too
        ({"targets": {"github://acme/widgets/issues/7": "1.2"}}, "not the address of a board"),
        ({"targets": {"https://example.com/board": "1.2"}}, "not the address of a board"),
        ({"targets": {BOARD: "1.2", "github://ACME/projects/7": "1.3"}}, "named before it"),
        ({"targets": {BOARD: " "}}, "a value of 1 to"),
        ({"targets": {BOARD: "v" * (store_loom.TARGET_VALUE_CHARS + 1)}}, "a value of 1 to"),
        ({"targets": {}}, "explode_links needs targets"),
        ({"explode_links": None}, "explode_links needs a target or link source"),
        (
            {"columns": {"issue_number": "item:number"}},
            "explode_links needs a target or link source",
        ),
        (
            {"explode": "release", "columns": {**BOARD_COLUMNS, "status": "explode"}},
            "not both",
        ),
        ({"columns": {"status": "link:Status"}}, "is not a source"),
        ({"columns": {"status": "link:field."}}, "is not a source"),
        ({"explode_links": "Member Of"}, "String should match pattern"),
    ],
)
def test_a_link_table_outside_the_form_is_refused(over: dict[str, object], says: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(says)):
        _spec(tables=_links_table(**over))


def test_targets_without_explode_links_are_refused() -> None:
    raw = {
        "family": "issue",
        "explode": "release",
        "targets": {BOARD: "1.2"},
        "columns": {"release_version": "explode"},
    }
    with pytest.raises(ValidationError, match="explode_links needs targets and vice versa"):
        _spec(tables={"release_items": raw})


def test_two_edge_types_of_one_relation_are_refused() -> None:
    """A link reads back as one edge type, so the second type would get no edges."""
    raw = {"read_namespaces": ["team"], "relations": {"fixes": "relates", "caused_by": "relates"}}
    with pytest.raises(ValidationError, match="'fixes' and 'caused_by' both read relation"):
        StoreSpec.model_validate(raw)


def test_the_derivable_tables_leave_out_the_item_link_view_and_restricted_ones() -> None:
    """Not an item table, a link table, the moved items' table, the cross-source view, the
    private build history or a restricted-only table."""
    assert "release_items" in store_loom.DERIVABLE
    left_out = (
        "github_issues",
        "github_prs",
        "edges",
        "rel_instance_mentions",
        "item_aliases",
        "qa_bugs",
        "version_history_private",
        "slack_incidents",
    )
    for table in left_out:
        assert table not in store_loom.DERIVABLE


# --- addresses -----------------------------------------------------------------------


def test_a_ref_and_its_address_name_each_other() -> None:
    spec = store_loom.default_spec(["team"])
    issue = spec.kinds["issue"].address
    assert store_loom.address_of(issue, "acme/widgets#07") == "github://acme/widgets/issues/7"
    assert store_loom.address_of(issue, "acme/widgets") is None
    assert store_loom.address_of(issue, "acme/widgets#x") is None
    assert store_loom.ref_of_address(spec, "github://acme/widgets/pull/9") == (
        "change",
        "acme/widgets#9",
    )
    assert store_loom.ref_of_address(spec, "github://acme/widgets/issues/9/comments") is None
    assert store_loom.ref_of_address(spec, "https://example.com/acme/widgets/issues/9") is None
    pattern = store_loom.address_regex(issue)
    m = re.fullmatch(pattern, "github://acme/widgets/issues/12")
    assert m is not None and m.groups() == ("acme/widgets", "12")
    assert store_loom.address_prefixes(issue, ["acme/widgets", "acme/tools"]) == (
        "github://acme/widgets/issues/",
        "github://acme/tools/issues/",
    )


def test_a_container_is_spelled_as_its_kind_spells_it_in_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The github kind lower-cases a repository in its addresses (`KindSpec.numbered`);
    another kind's containers, and an external source's (no spec), are kept as given."""
    spec = store_loom.default_spec(["team"])
    assert store_loom.spelled(spec, "Acme/Widgets#7") == "acme/widgets#7"
    other = _spec(kinds={"issue": {"kind": "tickets", "address": "tickets://{container}/{number}"}})
    assert store_loom.spelled(other, "Acme/Widgets") == "Acme/Widgets"
    assert store_loom.spelled(None, "Acme/Widgets") == "Acme/Widgets"
    # the kind says how it spells a container, not the tracker
    github = kinds.spec("github")
    assert github is not None and github.numbered is not None
    kept = dataclasses.replace(github, numbered=NumberedItems(root=github.numbered.root))
    monkeypatch.setattr(kinds, "spec", lambda kind: kept if kind == "github" else None)
    assert store_loom.spelled(spec, "Acme/Widgets#7") == "Acme/Widgets#7"


# --- the report ----------------------------------------------------------------------


def test_the_report_provides_the_projected_tables_and_holds_only_their_real_columns() -> None:
    report = store_loom.report(RELEASES)
    assert report.mode == "loom" and report.ok
    assert report.database == DB
    for table in ("github_issues", "github_prs", "edges", "release_items"):
        assert report.provides(table)
    assert not report.provides("qa_bugs")
    assert "qa_bugs" in report.stubbed
    assert report.has_column("github_issues", "title")
    assert report.has_column("github_prs", "is_merged")  # from the state facet
    assert report.has_column("github_prs", "base_branch")
    assert not report.has_column("github_issues", "labels")  # no facet holds it
    assert report.has_column("release_items", "status")
    assert not report.has_column("release_items", "fix_version")
    assert store_loom.report(BOARDS).has_column("release_items", "fix_version")
    without_state = store_loom.report(_spec(columns={}))
    assert not without_state.has_column("github_prs", "is_merged")
    assert not without_state.provides("release_items")


# --- the rewrite ---------------------------------------------------------------------


def test_referenced_reads_the_named_columns_and_every_column_for_a_star() -> None:
    sql = f"SELECT p.title, count(*) AS n FROM {DB}.github_prs AS p WHERE is_merged = 1"
    assert store_loom.referenced(sql, "github_prs") == {"title", "is_merged"}
    assert store_loom.referenced(f"SELECT * FROM {DB}.github_prs", "github_prs") == set(
        COLUMNS_READ["github_prs"]
    )
    # a column name inside a longer word is not read
    assert "number" not in store_loom.referenced("SELECT pr_number FROM t", "github_issues")


def test_a_rewrite_leaves_no_store_reference_and_stubs_an_unprojected_table() -> None:
    sql = (
        f"SELECT i.title, b.bug_id FROM {DB}.github_issues FINAL AS i"
        f" LEFT JOIN {DB}.qa_bugs AS b ON 1"
    )
    out, extra = store_loom.rewrite(sql, RELEASES, _scope(RELEASES))
    assert f"{DB}." not in out
    assert stub_sql("qa_bugs") in out
    assert "FROM loom.documents FINAL" in out
    assert extra == {}


def test_a_statement_on_a_table_outside_the_contract_fails_closed() -> None:
    with pytest.raises(MappingError, match="does not project"):
        store_loom.rewrite(f"SELECT 1 FROM {DB}.system_tables", RELEASES, _scope(RELEASES))


def test_every_value_is_a_bound_parameter() -> None:
    """Names and values a caller or the spec chooses never reach the statement's text."""
    spec = _spec(
        read_namespaces=["zzns-one"],
        kinds={
            "issue": {"kind": "zzkind", "address": "zzscheme://{container}/zzi/{number}"},
            "change": {"kind": "zzkind", "address": "zzscheme://{container}/zzc/{number}"},
        },
        columns={"state": "zzstate", "merged_at": "zzmerged"},
        relations={"fixes": "zzfixes"},
        tables={
            "release_items": {
                "family": "issue",
                "explode": "zzrelease",
                "columns": {"release_version": "explode", "status": "facet:zzstatus"},
            },
            "release_health_snapshot": {
                "family": "issue",
                "explode_links": "zzmember",
                "targets": {"github://zzowner/projects/7": "zzversion"},
                "columns": {"release_version": "target", "computed_at": "link:zzat"},
            },
        },
    )
    scope = _scope(spec, ("zzorg/zzrepo",))
    reads = [
        (f"SELECT * FROM {DB}.github_issues FINAL", ItemBound(refs=("zzorg/zzrepo#4",))),
        (f"SELECT * FROM {DB}.github_prs FINAL", None),
        (f"SELECT * FROM {DB}.edges", None),
        (f"SELECT * FROM {DB}.release_items", ItemBound(facet=("release_version", ("zz9",)))),
        (f"SELECT * FROM {DB}.release_health_snapshot", None),
    ]
    for sql, bound in reads:
        out, extra = store_loom.rewrite(sql, spec, scope, bound)
        assert "zz" not in out, out
        assert all(f"{{{k}:" in out for k in extra)
    assert "zzfixes" in scope.params["lg_rel_names"]


def test_a_refs_bound_names_a_table_s_family_addresses_and_a_larger_one_is_refused() -> None:
    spec = store_loom.default_spec(["team"])
    scope = _scope(spec)
    sql = f"SELECT source_id, title FROM {DB}.github_issues FINAL"
    out, extra = store_loom.rewrite(sql, spec, scope, ItemBound(refs=("acme/widgets#3", "bad")))
    assert extra == {"lg_issue_bound": ["github://acme/widgets/issues/3"]}
    assert "{lg_issue_bound:Array(String)}" in out
    both = f"{sql} UNION ALL SELECT source_id, title FROM {DB}.github_prs FINAL"
    out, extra = store_loom.rewrite(both, spec, scope, ItemBound(refs=("acme/widgets#3",)))
    assert extra == {
        "lg_issue_bound": ["github://acme/widgets/issues/3"],
        "lg_change_bound": ["github://acme/widgets/pull/3"],
    }
    many = tuple(f"acme/widgets#{i}" for i in range(store_loom.BOUND_REFS_MAX + 1))
    with pytest.raises(ValueError, match="at most"):
        store_loom.rewrite(sql, spec, scope, ItemBound(refs=many))


def test_a_facet_bound_applies_only_where_one_text_facet_holds_the_column() -> None:
    scope = _scope(RELEASES)
    sql = f"SELECT issue_number FROM {DB}.release_items WHERE release_version = {{v:String}}"
    out, extra = store_loom.rewrite(
        sql, RELEASES, scope, ItemBound(facet=("release_version", ("1.2", "1.2")))
    )
    assert extra == {"lg_bf": "release", "lg_bv": ["1.2"]}
    assert "{lg_bv:Array(String)}" in out
    # a case-changed source compares other than its stored text: no bound
    lowered = f"SELECT issue_number FROM {DB}.release_items WHERE issue_state = 'open'"
    _, extra = store_loom.rewrite(
        lowered, RELEASES, scope, ItemBound(facet=("issue_state", ("open",)))
    )
    assert extra == {}
    # a column no facet holds: no bound
    issues = f"SELECT number FROM {DB}.github_issues FINAL WHERE primary_component = 'x'"
    out, extra = store_loom.rewrite(
        issues, RELEASES, scope, ItemBound(facet=("primary_component", ("x",)))
    )
    assert extra == {} and "lg_bf" not in out


def test_a_projection_reads_its_facets_once_and_a_bound_one_by_item() -> None:
    """Every facet column comes from one read; a bound read takes it from the item-keyed
    table, where the field-keyed one would read each field whole."""
    spec = store_loom.default_spec(["team"])
    scope = _scope(spec)
    sql = f"SELECT state, base_branch, merged_at, is_merged FROM {DB}.github_prs FINAL"
    whole, _ = store_loom.rewrite(sql, spec, scope)
    assert whole.count("FROM loom.document_facets FINAL") == 1
    assert "document_facet_items" not in whole
    bound, _ = store_loom.rewrite(sql, spec, scope, ItemBound(refs=("acme/widgets#1",)))
    assert bound.count("FROM loom.document_facet_items FINAL") == 1
    assert "FROM loom.document_facets FINAL" not in bound
    by_value, _ = store_loom.rewrite(
        f"SELECT issue_number FROM {DB}.release_items WHERE status = 'x'",
        RELEASES,
        _scope(RELEASES),
        ItemBound(facet=("release_version", ("1.2",))),
    )
    # the items holding the value, by the field-keyed table's (field, value) key, the one
    # set the document and facet reads both take; their facets by item
    driving = (
        "FROM loom.document_facets FINAL WHERE org = {lg_org:String}"
        " AND namespace IN {lg_ns_all:Array(String)} AND field = {lg_bf:String}"
    )
    assert by_value.count("FROM loom.document_facets FINAL") == by_value.count(driving) == 2
    assert by_value.count("FROM loom.document_facet_items FINAL") == 1


def test_a_link_table_joins_its_items_to_their_live_links_to_its_targets() -> None:
    """One row per strong link of the relation from an item the caller reads to a
    target, read under the edges' rule for the link and its owner; the items are read by
    key, only those a link of the relation to a target starts from."""
    scope = _scope(BOARDS)
    assert {k: v for k, v in scope.params.items() if k.startswith(("lg_release", "lg_a"))} == {
        "lg_release_items_rel": "member_of",
        "lg_release_items_tk": [BOARD, "github://acme/projects/8"],
        "lg_release_items_tv": ["1.2", "1.3"],
        "lg_a0": "field.F_fix",
        "lg_a1": "status",
    }
    sql = (
        "SELECT release_version, issue_number, status, issue_state, fix_version"
        f" FROM {DB}.release_items WHERE release_version = {{v:String}}"
    )
    out, extra = store_loom.rewrite(
        sql, BOARDS, scope, ItemBound(facet=("release_version", ("1.2",)))
    )
    assert extra == {}  # no facet holds the version: the links bound the read
    assert "transform(lk.to_address, {lg_release_items_tk:Array(String)}," in out
    assert "lk.attributes[{lg_a1:String}] AS String) AS `status`" in out
    assert "lk.attributes[{lg_a0:String}] AS String) AS `fix_version`" in out
    linked = (
        " AND (namespace, source_uri) IN (SELECT namespace, from_address FROM loom.item_links"
        " WHERE org = {lg_org:String} AND namespace IN {lg_ns_all:Array(String)}"
        " AND relation = {lg_release_items_rel:String}"
        " AND to_address IN {lg_release_items_tk:Array(String)})"
    )
    # the documents and the one facet read, by item
    assert out.count(linked) == 2
    assert out.count("FROM loom.document_facet_items FINAL") == 1
    assert "FROM loom.document_facets FINAL" not in out
    links = re.search(r"INNER JOIN \((SELECT namespace, from_address, to_address, .*)\) AS lk", out)
    assert links is not None
    for rule in (
        "argMin(attributes, asserter) AS attributes",
        "FROM loom.item_links FINAL",
        "authority = 'strong' AND removed = 0",
        "relation NOT IN {lg_rule_names:Array(String)}",
        "NOT (startsWith(asserter, 'extractor:')",
        "valid_to > now64(3)",
        "(namespace, owner_uri) IN (SELECT namespace, source_uri FROM loom.documents FINAL",
        "GROUP BY namespace, from_address, to_address",
    ):
        assert rule in links[1], rule
    assert out.endswith(
        "AS lk ON lk.namespace = it.k_ns AND lk.from_address = it.k_uri)"
        " WHERE release_version = {v:String}"
    )


def test_a_projection_is_rendered_once_per_shape() -> None:
    spec = store_loom.default_spec(["team"])
    scope = _scope(spec)
    sql = f"SELECT title FROM {DB}.github_issues FINAL"
    first, _ = store_loom.rewrite(sql, spec, scope, ItemBound(refs=("acme/widgets#1",)))
    again, _ = store_loom.rewrite(sql, spec, scope, ItemBound(refs=("acme/widgets#2",)))
    assert first == again
    unbound, _ = store_loom.rewrite(sql, spec, scope)
    assert unbound != first
