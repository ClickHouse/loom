"""The read condition of a labelled table: the lapse rule, the condition's SQL forms for
ClickHouse and Postgres, `admits`, `admits_row`, `kept_rows`, `hides`, `every_row`,
`present` and `judged_rows`."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from server.auth import sharing
from server.core import label_scope, naming
from server.core.collection_tree import MAX_DEPTH
from server.core.label_scope import GrantFacts, LabelScope, Removal
from server.core.set_ids import pg_int64
from tests._inner_run import run_inner
from tests.unit import clickhouse_local

_FACTS = GrantFacts(
    target="t",
    default_label=frozenset({"r"}),
    incarnations={"r": 0, "p": 0, "e": 0, "o": 0},
    granted_public=frozenset({"p"}),
    granted_everyone=frozenset({"e", "o"}),
)


@pytest.mark.parametrize(
    ("removal", "facts", "gone"),
    [
        (Removal("t", "r", 0, "default_label"), _FACTS, False),
        (
            Removal("t", "r", 0, "default_label"),
            GrantFacts("t", incarnations={"r": 0}),
            True,
        ),
        (Removal("t", "p", 0, "public"), _FACTS, False),
        (Removal("t", "p", 0, "public"), GrantFacts("t", incarnations={"p": 0}), True),
        (Removal("t", "e", 0, "everyone"), _FACTS, False),
        (Removal("t", "e", 0, "everyone"), GrantFacts("t", incarnations={"e": 0}), True),
        (Removal("t", "o", 0, "org_readable"), _FACTS, False),
        (
            Removal("t", "e", 0, "everyone"),
            GrantFacts(
                "t", public_reachable=True, granted_everyone=frozenset({"e"}), incarnations={}
            ),
            True,
        ),
        (
            Removal("t", "o", 0, "org_readable"),
            GrantFacts(
                "t", public_reachable=True, granted_everyone=frozenset({"o"}), incarnations={}
            ),
            True,
        ),
        (Removal("t", "r", 7, "default_label"), _FACTS, True),
        (
            Removal("t", "r", 7, "default_label"),
            GrantFacts("t", default_label=frozenset({"r"}), incarnations={"r": 7}),
            False,
        ),
    ],
)
def test_lapsed_is_the_one_lapse_rule(removal: Removal, facts: GrantFacts, gone: bool) -> None:
    """Fails when an entry whose rule no longer holds (the default label left the
    namespace, a grant to the public or to everyone ended, the target became reachable by
    the public, the namespace was erased since) is not reported lapsed, or one whose rule
    still holds is."""
    assert (removal.entry in label_scope.lapsed([removal], facts)) is gone


def test_a_removal_names_its_entry_and_holder() -> None:
    """Fails when the entry a row carries or what a reader holds to read past it changes
    its form."""
    r = Removal("t", "r", 12, "public")
    assert (r.entry, r.holder) == ("r#12:public", "r#12")


def test_one_target_with_nothing_to_leave_out_is_the_plain_filter() -> None:
    """Fails when a scope that leaves nothing out renders more than the namespace filter:
    an org with no removal entry would read under another statement."""
    params: dict[str, Any] = {}
    assert label_scope.namespaces_sql(LabelScope(targets=("a",)), params) == (
        "(namespace = {ls_t0:String})"
    )
    assert params == {"ls_t0": "a"}
    params = {}
    sql = label_scope.namespaces_sql(LabelScope(targets=("a", "b")), params, prefix="x")
    assert sql == "(namespace IN {x_g0:Array(String)})"
    assert params == {"x_g0": ["a", "b"]}


def test_the_targets_that_leave_out_the_same_entries_share_one_term() -> None:
    """Fails when the targets are not grouped by the entries they leave out, a group
    reads no removal term, or a namespace or an entry appears in the SQL text instead of a
    bound parameter."""
    scope = LabelScope(targets=("a", "b", "c"), unheld={"a": ("r#0:public",), "b": ("r#0:public",)})
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(scope, params, alias="d")
    assert sql == (
        "(((d.namespace IN {ls_g0:Array(String)})"
        " AND NOT hasAny(d.reach_removed, {ls_u0:Array(String)}))"
        " OR d.namespace = {ls_t1:String})"
    )
    assert params == {"ls_g0": ["a", "b"], "ls_u0": ["r#0:public"], "ls_t1": "c"}
    assert "r#0" not in sql and "'a'" not in sql


def test_an_unread_summary_hides_every_row_that_carries_an_entry() -> None:
    """Fails when a scope whose removals were not read keeps a row that carries an entry
    the request does not hold."""
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(LabelScope(targets=("a",), summary_unread=True), params)
    assert sql == "((namespace = {ls_t0:String}) AND empty(reach_removed))"
    held = LabelScope(targets=("a",), summary_unread=True, allowed=frozenset({"r#0"}))
    params = {}
    sql = label_scope.namespaces_sql(held, params)
    assert "arrayAll(e -> has({ls_a:Array(String)}" in sql
    assert params["ls_a"] == ["r#0"]


@pytest.mark.parametrize(
    ("request_holds", "owner_holds", "unverified", "admitted"),
    [
        ({"r#0"}, None, (True, False), {"r"}),
        ({"r#0", "s#0"}, {"r#0"}, (True, True), {"r"}),
        (None, {"s#0"}, (False, True), {"s"}),
        (None, None, (False, False), {"r", "s"}),
    ],
    ids=["request_unread", "both_unread", "owner_unread", "both_read"],
)
def test_a_scope_narrowed_by_anothers_removals_keeps_only_what_both_hold(
    request_holds: set[str] | None,
    owner_holds: set[str] | None,
    unverified: tuple[bool, bool],
    admitted: set[str],
) -> None:
    """`with_removals_of`: a run with nobody present reads its source in the request's
    label scope narrowed by the owner's. Where a scope's removals are unread it keeps only
    the entries it holds (`allowed`), so the narrowed scope keeps an entry every unread one
    holds, and is unverified where either is. Fails when the narrowed scope keeps an entry
    one of them leaves out, or drops the request's `allowed` when only it is unread."""

    def scope(holds: set[str] | None, unread_removals: bool) -> LabelScope:
        if holds is None:
            return LabelScope(targets=("t",))
        return LabelScope(
            targets=("t",),
            summary_unread=True,
            allowed=frozenset(holds),
            removals_unverified=unread_removals,
        )

    merged = label_scope.with_removals_of(
        scope(request_holds, unverified[0]), scope(owner_holds, unverified[1])
    )
    rows = {h: {"namespace": "t", "reach_removed": [f"{h}#0:default_label"]} for h in "rs"}
    assert {h for h, row in rows.items() if label_scope.admits(row, merged)} == admitted
    assert label_scope.admits({"namespace": "t", "reach_removed": []}, merged)
    assert merged.summary_unread is (request_holds is not None or owner_holds is not None)
    assert merged.removals_unverified is any(unverified)


def test_a_scope_narrowed_by_anothers_removals_leaves_out_what_either_leaves_out() -> None:
    """An entry either scope leaves out is left out, per target. Fails when the narrowed
    scope keeps a row the owner's scope leaves out."""
    request = LabelScope(targets=("t",), unheld={"t": ("r#0:default_label",)})
    owner = LabelScope(targets=("t",), unheld={"t": ("s#0:default_label",)})
    merged = label_scope.with_removals_of(request, owner)
    assert dict(merged.unheld) == {"t": ("r#0:default_label", "s#0:default_label")}
    for h in "rs":
        assert not label_scope.admits(
            {"namespace": "t", "reach_removed": [f"{h}#0:default_label"]}, merged
        )


def test_an_org_wide_read_leaves_out_the_reserved_names_and_never_serves_a_shadow() -> None:
    """Fails when an org-wide condition keeps a reserved name, reads no removal term for a
    target with unheld entries, or renders a shadow term; or when `admits` keeps a shadow
    row of an org-wide read."""
    scope = LabelScope(targets=None, unheld={"t": ("r#0:public",)}, shadows={"t~derived": (5,)})
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(scope, params)
    assert sql == (
        "(NOT match(namespace, {ls_r:String}) AND NOT ((namespace = {ls_p0:String}"
        " AND hasAny(reach_removed, {ls_u0:Array(String)}))))"
    )
    assert "label_set_id" not in sql
    assert not label_scope.admits({"namespace": "t~derived", "label_set_id": 5}, scope)
    assert label_scope.admits({"namespace": "u"}, scope)
    assert not label_scope.admits({"namespace": "t", "reach_removed": ["r#0:public"]}, scope)


def test_a_readable_shadow_renders_its_label_sets_and_key_sql_names_it() -> None:
    """Fails when a scope with readable shadow label sets leaves them out of the
    condition, or the pruning term names anything but the targets and their shadows."""
    scope = LabelScope(targets=("t",), shadows={"t~derived": (5, 9)})
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(scope, params)
    assert sql == (
        "(namespace = {ls_t0:String} OR (namespace = {ls_s0:String}"
        " AND label_set_id IN {ls_l0:Array(UInt64)}))"
    )
    assert params == {"ls_t0": "t", "ls_s0": "t~derived", "ls_l0": [5, 9]}
    keys: dict[str, Any] = {}
    assert label_scope.key_sql(scope, keys) == "namespace IN {lk_n:Array(String)}"
    assert keys == {label_scope.names_param(): ["t", "t~derived"]}
    assert label_scope.admits({"namespace": "t~derived", "label_set_id": 9}, scope)
    assert not label_scope.admits({"namespace": "t~derived", "label_set_id": 4}, scope)


@pytest.mark.parametrize(
    "scope",
    [
        LabelScope(targets=("t",)),
        LabelScope(targets=("t",), unheld={"t": ("r#0:public",)}),
        LabelScope(targets=("t",), summary_unread=True),
        LabelScope(targets=("t",), shadows={"t~derived": (5,)}),
        LabelScope(targets=("t",), shadows={"u~derived": (5,)}),
        LabelScope(targets=None, shadows={"t~derived": (5,)}),
        LabelScope(targets=None, unheld={"t": ("r#0:public",)}),
    ],
)
def test_a_scope_reads_labels_exactly_when_its_condition_holds_a_label_column(
    scope: LabelScope,
) -> None:
    """Fails when `reads_labels` disagrees with the condition: a read that skips `FINAL`
    while its condition reads a label column applies it to an older version of a key."""
    sql = label_scope.namespaces_sql(scope, {})
    assert scope.reads_labels == ("reach_removed" in sql or "label_set_id" in sql)


def test_a_select_list_carries_the_label_columns_only_while_the_condition_reads_them() -> None:
    """Fails when a scope with nothing to leave out selects a label column, or when a
    group's newest label columns are not taken by the order its place names."""
    sql = "SELECT k/*newest_label*/, j/*newest_label:newest*/, r/*label_columns*/"
    assert label_scope.fill(sql, LabelScope(targets=("t",)), {}) == "SELECT k, j, r"
    hiding = LabelScope(targets=("t",), unheld={"t": ("r#0:public",)})
    assert label_scope.fill(sql, hiding, {}) == (
        "SELECT k, argMax(reach_removed, version) AS reach_removed,"
        " argMax(label_set_id, version) AS label_set_id,"
        " j, argMax(reach_removed, newest) AS reach_removed,"
        " argMax(label_set_id, newest) AS label_set_id,"
        " r, label_set_id, reach_removed"
    )


@pytest.mark.parametrize("hides", [False, True])
def test_the_rows_own_label_columns_refuse_an_alias(hides: bool) -> None:
    """Fails when `/*label_columns:m*/` renders the columns without the alias it names, or
    renders nothing: whatever the scope, the place is refused."""
    scope = LabelScope(targets=("t",), unheld={"t": ("r#0:public",)} if hides else {})
    with pytest.raises(ValueError, match="take no alias"):
        label_scope.fill("SELECT m.k/*label_columns:m*/ FROM t AS m", scope, {})


def test_the_newest_writer_is_selected_only_on_a_table_that_names_it() -> None:
    """Fails when `/*newest_writer*/` selects no writer for a HAVING whose own-row term tests
    it, selects one while the condition reads no label column, or renders on a table that
    names no writer, where the term it feeds is never rendered, or by a column of its own."""
    sql = "SELECT k/*newest_label*//*newest_writer*/ FROM loom.memory"
    plain = label_scope.fill(sql, LabelScope(targets=("t",)), {}, table="loom.memory")
    assert plain == "SELECT k FROM loom.memory"
    own = LabelScope(
        targets=("t",), own_only={"t~derived": frozenset({5})}, own_actor="human:a@x.io"
    )
    assert own.reads_labels
    assert label_scope.fill(sql, own, {}, table="loom.memory") == (
        "SELECT k, argMax(reach_removed, version) AS reach_removed,"
        f" argMax(label_set_id, version) AS label_set_id, {label_scope.NEWEST_WRITER}"
        " FROM loom.memory"
    )
    with pytest.raises(ValueError, match="table that names its writer"):
        label_scope.fill(sql, own, {}, table="loom.memory_embeddings")
    with pytest.raises(ValueError, match="table that names its writer"):
        label_scope.fill("SELECT k/*newest_writer:newest*/", own, {}, table="loom.memory")


@pytest.mark.parametrize("place", ["/*embedded_label*/", "/*newest_kept*/", "/*kept_label:m*/"])
def test_a_place_fill_does_not_render_is_refused(place: str) -> None:
    """Fails when `fill` passes over a place named like its own that another filler renders
    first: left in, it stays a comment, and the statement fails to parse or reads past the
    condition. A place of another form (`/*in_ring*/`) is left for its own filler."""
    with pytest.raises(ValueError, match="own filler"):
        label_scope.fill(f"SELECT k{place} FROM t WHERE /*label*/", LabelScope(targets=("t",)), {})
    sql = "SELECT k FROM t WHERE /*label*/ AND /*in_ring*//*row_labels*/"
    assert label_scope.fill(sql, LabelScope(targets=("t",)), {}).endswith(
        "/*in_ring*//*row_labels*/"
    )


def _rendered(scope: LabelScope) -> str:
    params: dict[str, Any] = {}
    return label_scope.namespaces_sql(scope, params) + repr(sorted(params.items()))


def test_two_scopes_share_a_cache_key_only_when_they_render_one_condition() -> None:
    """Fails when the order a loader built a scope's mappings in moves its cache key, or
    when a field that changes the condition does not."""
    one = LabelScope(targets=("a", "b"), unheld={"a": ("x#0:public",), "b": ("y#0:public",)})
    same = LabelScope(targets=("a", "b"), unheld={"b": ("y#0:public",), "a": ("x#0:public",)})
    assert one.cache_key == same.cache_key and hash(one.cache_key) == hash(same.cache_key)
    assert _rendered(one) == _rendered(same)
    unread = LabelScope(targets=("a", "b"), unheld=one.unheld, summary_unread=True)
    others = [
        LabelScope(targets=("a",), unheld=one.unheld),
        LabelScope(targets=("a", "b"), unheld={"a": ("x#0:public",)}),
        unread,
        LabelScope(targets=("a", "b"), unheld=one.unheld, shadows={"a~derived": (5,)}),
        replace(unread, allowed=frozenset({"x#0"})),
    ]
    scopes = [one, *others]
    assert len({_rendered(s) for s in scopes}) == len({s.cache_key for s in scopes}) == len(scopes)
    assert one.digest == same.digest and len({s.digest for s in scopes}) == len(scopes)


# A scope with a set in every field that holds one, two person entries among them.
_PRINT_DIGEST = """
from server.core.label_scope import AdmitContext, LabelScope
held = frozenset(f"g{i}#0" for i in range(12))
admit = AdmitContext(allowed=held, reader="p@o.test", bot="bot", audience="user:p@o.test")
assert len(admit.persons.exact) == 2
print(LabelScope(
    targets=("a", "b"),
    shadows={"b~derived": (7,), "a~derived": (5, 6)},
    allowed=held,
    capped=frozenset({"a~derived", "b~derived"}),
    org="o",
    admit=admit,
    per_item={"a~derived": frozenset({6, 5})},
    own_only={"b~derived": frozenset({9, 8})},
    own_actor="p@o.test",
).digest)
"""


def test_a_scope_has_one_digest_in_every_process() -> None:
    """Fails when the digest follows the order a process walks a set in, which moves with
    PYTHONHASHSEED: the processes of a deployment would store one scope's read under
    different keys and never share it."""
    root = Path(__file__).resolve().parents[2]
    digests = set()
    for seed in ("1", "2", "3"):
        result = run_inner(
            [sys.executable, "-c", _PRINT_DIGEST],
            env={**os.environ, "PYTHONHASHSEED": seed, "LOOM_ENV_FILE": ""},
            cwd=root,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        digests.add(result.stdout.strip())
    assert len(digests) == 1 and len(digests.pop()) == 64


def test_the_postgres_condition_reads_the_entries_from_the_row_document() -> None:
    """Fails when the Postgres form binds a value into the text, or does not test the
    row's removals with `?|`."""
    scope = LabelScope(targets=("a", "b"), unheld={"a": ("r#0:public",)})
    args: list[Any] = ["org"]

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    sql = label_scope.pg_namespaces(scope, bind, alias="h")
    assert sql == (
        "(((h.namespace = ANY($2::text[])) AND NOT coalesce((h.row->'reach_removed')"
        " ?| $3::text[], false)) OR h.namespace = ANY($4::text[]))"
    )
    assert args == ["org", ["a"], ["r#0:public"], ["b"]]
    sql = label_scope.pg_namespaces(LabelScope(targets=("a",), summary_unread=True), bind)
    assert "jsonb_array_length((row->'reach_removed'))" in sql


def test_the_postgres_condition_over_label_columns_reads_the_columns() -> None:
    """Fails when the form over a table's own label columns reads a `jsonb` field, binds a
    value into the text, or tests a label set id unsigned where the column holds it
    signed."""
    scope = LabelScope(
        targets=("a",),
        unheld={"a": ("r#0:public",)},
        shadows={"a~derived": (2**63 + 5,)},
        summary_unread=True,
        allowed=frozenset({"r#0"}),
    )
    args: list[Any] = []
    sql = label_scope.pg_namespaces(scope, label_scope.binder(args), row="", alias="w")
    assert sql == (
        "((((w.namespace = ANY($1::text[]) OR (w.namespace = $2::text"
        " AND w.label_set_id = ANY($3::bigint[]))) AND NOT (w.reach_removed && $4::text[])))"
        " AND (coalesce(cardinality(w.reach_removed), 0) = 0 OR NOT EXISTS (SELECT 1 FROM"
        " unnest(w.reach_removed) AS e(v) WHERE NOT (regexp_replace(e.v, ':[a-z_]+$', '')"
        " = ANY($5::text[])))))"
    )
    assert args == [["a"], "a~derived", [pg_int64(2**63 + 5)], ["r#0:public"], ["r#0"]]


def test_the_removals_of_several_shadows_leave_out_each_shadows_own_entries() -> None:
    """Fails when a read of several shadows in one statement leaves out a shadow's rows by
    another target's removal entries, leaves a shadow's own out of it, binds a value into
    the text, or keeps a row while the removals are unread that carries an entry the
    request does not hold."""
    scope = LabelScope(targets=("a", "b"), unheld={"a": ("r#0:public",)})
    params: dict[str, Any] = {}
    sql = label_scope.shadow_removals_and(scope, ["b~derived", "a~derived", "a~derived"], params)
    assert sql == (
        " AND NOT hasAny(reach_removed, arrayElement({lr_u:Array(Array(String))},"
        " indexOf({lr_s:Array(String)}, namespace)))"
    )
    assert params == {"lr_s": ["a~derived"], "lr_u": [["r#0:public"]]}
    assert label_scope.shadow_removals_and(LabelScope(targets=("a",)), ["a~derived"], {}) == ""
    unread = replace(scope, summary_unread=True, allowed=frozenset({"r#0"}))
    sql = label_scope.shadow_removals_and(unread, ["a~derived"], params)
    assert sql.endswith(
        " AND (empty(reach_removed) OR arrayAll(e -> has({lr_a:Array(String)},"
        " replaceRegexpOne(e, ':[a-z_]+$', '')), reach_removed))"
    )
    assert params["lr_a"] == ["r#0"]

    args: list[Any] = ["org"]
    sql = label_scope.pg_shadow_removals_and(
        scope, ["b~derived", "a~derived"], label_scope.binder(args)
    )
    assert sql == (
        " AND NOT (namespace = $2::text AND coalesce((row->'reach_removed') ?| $3::text[], false))"
    )
    assert args == ["org", "a~derived", ["r#0:public"]]
    sql = label_scope.pg_shadow_removals_and(unread, ["a~derived"], label_scope.binder(args))
    assert sql.endswith(
        " AND (coalesce(jsonb_array_length((row->'reach_removed')), 0) = 0 OR NOT EXISTS"
        " (SELECT 1 FROM jsonb_array_elements_text((row->'reach_removed')) AS e(v) WHERE NOT"
        " (regexp_replace(e.v, ':[a-z_]+$', '') = ANY($6::text[]))))"
    )


def test_the_postgres_names_alone_are_the_targets_and_their_readable_shadows() -> None:
    """Fails when the Postgres names-alone form binds a value into the text, names anything
    but the targets and their readable shadows, tests a label field, or keeps a reserved
    name of an org-wide read."""
    scope = LabelScope(targets=("t",), unheld={"t": ("r#0:public",)}, shadows={"t~derived": (5,)})
    args: list[Any] = ["org"]
    bind = label_scope.binder(args)
    assert label_scope.pg_key(scope, bind, alias="h") == "h.namespace = ANY($2::text[])"
    assert args == ["org", ["t", "t~derived"]]
    org_wide: list[Any] = []
    bind = label_scope.binder(org_wide)
    assert label_scope.pg_key(LabelScope(targets=None), bind) == "namespace !~ $1::text"
    assert org_wide == [naming.RESERVED_NAME_PATTERN]


def test_present_names_the_target_of_a_shadow() -> None:
    """Fails when a reply would name a reserved shadow, or a plain, mirror or code-store
    name is changed."""
    assert label_scope.present("c~derived") == "c"
    mirror, store = naming.new_mirror_name(), "crs-" + "0f" * 12
    assert naming.is_mirror_name(mirror) and naming.is_store_name(store)
    for name in ("c", "acme-docs", mirror, store):
        assert label_scope.present(name) == name


# One key's newest row under the target and under its shadow, in that order.
_TARGET_LIVE = {"namespace": "c", "version": 3, "gone": None}
_TARGET_GONE = {"namespace": "c", "version": 3, "gone": "2026-01-02 00:00:00"}
_SHADOW_LIVE = {"namespace": "c~derived", "version": 2, "gone": None}
_SHADOW_GONE = {"namespace": "c~derived", "version": 4, "gone": "2026-01-03 00:00:00"}
_SHADOW_GONE_TIED = {**_SHADOW_GONE, "version": 3}


@pytest.mark.parametrize(
    ("rows", "judged"),
    [
        ([], []),
        ([_TARGET_LIVE, _SHADOW_LIVE], [_TARGET_LIVE, _SHADOW_LIVE]),
        ([_TARGET_GONE, _SHADOW_LIVE], [_SHADOW_LIVE]),
        ([_TARGET_LIVE, _SHADOW_GONE], [_TARGET_LIVE]),
        ([_TARGET_GONE, _SHADOW_GONE], [_SHADOW_GONE]),
        ([_SHADOW_GONE, _TARGET_GONE], [_SHADOW_GONE]),
        ([_TARGET_GONE, _SHADOW_GONE_TIED], [_SHADOW_GONE_TIED]),
    ],
    ids=[
        "empty",
        "both-live",
        "live-shadow",
        "live-target",
        "all-deleted",
        "all-deleted-reversed",
        "tie",
    ],
)
def test_a_key_is_judged_by_its_live_rows_else_its_newest_deleted_one(
    rows: list[dict[str, Any]], judged: list[dict[str, Any]]
) -> None:
    """Fails when a live row under either name is not judged, when a deleted row is judged
    beside a live one, or when, with every row deleted, any but the newest is judged: of
    two at one version, the later in the rows read, the shadow's, as each caller reads the
    target first (`naming.key_names`)."""
    assert label_scope.judged_rows(rows, deleted_column="gone") == judged


async def test_without_a_loader_a_scope_is_the_plain_filter() -> None:
    """Fails when a process with no loader (the CLI, a unit test) reads anything but the
    plain namespace filter, or the readiness check passes without one."""
    assert not label_scope.scoped()
    assert not label_scope.readiness_check().ok
    params: dict[str, Any] = {}
    sql = await label_scope.where(params, org="acme", targets=["b", "a", "a"])
    assert sql == "(namespace IN {ls_g0:Array(String)})"
    assert params == {"ls_g0": ["a", "b"]}


async def test_a_keyed_reads_row_tests_run_under_the_requests_scope() -> None:
    """Fails when a keyed read's test of one row, or of the rows it fetched, ignores the
    installed loader's scope of the namespace it read."""
    asked: list[tuple[str, tuple[str, ...] | None]] = []

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return LabelScope(targets=targets, unheld={"a": ("r#0:public",)})

    label_scope.install(loader)
    shown = {"namespace": "a", "reach_removed": []}
    hidden = {"namespace": "a", "reach_removed": ["r#0:public"]}
    assert await label_scope.admits_row("acme", "a", shown)
    assert not await label_scope.admits_row("acme", "a", hidden)
    assert await label_scope.kept_rows("acme", "a", [hidden, shown, hidden]) == [shown]
    assert await label_scope.hides("acme", "a", hidden)
    assert not await label_scope.hides("acme", "a", shown)
    assert asked == [("acme", ("a",))] * 5
    assert not await label_scope.hides("acme", "a", None) and len(asked) == 5


def test_only_the_plain_filter_lets_one_readers_rows_serve_another() -> None:
    """Fails when a scope that hides rows or admits a shadow's is taken as plain: a result
    kept under it would serve one reader the rows of another."""
    assert LabelScope(("a",)).plain and LabelScope(None).plain
    assert not LabelScope(("a",), unheld={"a": ("r#0:public",)}).plain
    assert not LabelScope(("a",), summary_unread=True).plain
    assert not LabelScope(("a",), shadows={"a~derived": (5,)}).plain


_REQUESTED = label_scope.RequestedRow("m", 5, "0" * 64, "a")


@pytest.mark.parametrize(
    ("narrowing", "plain"),
    [
        ({}, {"a", "b"}),
        ({"unheld": {"a": ("r#0:public",)}}, {"b"}),
        ({"shadows": {"a~derived": (5,)}}, {"b"}),
        ({"capped": frozenset({"a~derived"})}, {"b"}),
        ({"own_only": {"a~derived": frozenset({5})}}, {"b"}),
        ({"requested": {"a~derived": (_REQUESTED,)}}, {"b"}),
        ({"summary_unread": True}, set()),
        ({"shadows_only": frozenset({"a", "b"})}, set()),
        ({"shadows_only": frozenset({"a"})}, {"b"}),
    ],
)
def test_a_target_reads_plain_where_no_term_of_its_own_narrows_it(
    narrowing: dict[str, Any], plain: set[str]
) -> None:
    """Fails when `reads_plain` answers a target its scope narrows, by the target's own
    terms, its shadow's or the whole scope's, as read by the plain filter, answers so of
    no other target of the scope, or disagrees with `LabelScope.plain` on the scope: a
    figure summed by the target's name alone would count a row its reader cannot read, or
    leave out an erased row's reads a plain read of the target counts."""
    scope = LabelScope(("a", "b"), **narrowing)
    assert {t for t in ("a", "b") if label_scope.reads_plain(scope, t)} == plain
    assert scope.plain is (plain == {"a", "b"})


def test_every_row_is_the_plain_filter_of_its_namespaces() -> None:
    """Fails when the scope a write reads under leaves out a row or names its namespaces
    in another order than a loaded scope's."""
    assert label_scope.every_row("b", "a", "b") == LabelScope(("a", "b"))
    assert label_scope.every_row("a").plain and not label_scope.every_row("a").narrows


# The property: `admits` keeps exactly the rows the ClickHouse condition keeps.
_NAMES = st.sampled_from(["a", "b", "c", "a~derived", "b~derived", "acl-" + "0" * 24])
_ENTRIES = st.sampled_from(["r#0:public", "r#1:everyone", "s#0:default_label"])
_ROWS = st.lists(
    st.tuples(_NAMES, st.sampled_from([0, 5, 9]), st.lists(_ENTRIES, max_size=2, unique=True)),
    min_size=1,
    max_size=12,
)
_SCOPES = st.builds(
    LabelScope,
    targets=st.one_of(
        st.none(),
        st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, unique=True).map(
            lambda t: tuple(sorted(t))
        ),
    ),
    unheld=st.dictionaries(
        st.sampled_from(["a", "b", "c"]),
        st.lists(_ENTRIES, min_size=1, unique=True).map(tuple),
        max_size=2,
    ),
    summary_unread=st.booleans(),
    shadows=st.dictionaries(
        st.sampled_from(["a~derived", "b~derived"]),
        st.lists(st.sampled_from([5, 9]), min_size=1, unique=True).map(tuple),
        max_size=1,
    ),
    allowed=st.frozensets(st.sampled_from(["r#0", "s#0"]), max_size=1),
)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(rows=_ROWS, scope=_SCOPES)
def test_admits_keeps_the_rows_the_condition_keeps(
    rows: list[tuple[str, int, list[str]]], scope: LabelScope
) -> None:
    """Fails when `admits`, applied to a fetched row, and the SQL condition disagree on
    any row: a keyed read and a scan of the same rows would answer differently."""
    params: dict[str, Any] = {}
    condition = label_scope.namespaces_sql(scope, params)
    values = ", ".join(
        f"({i}, {json.dumps(ns)}, {label}, {json.dumps(removed)})".replace('"', "'")
        for i, (ns, label, removed) in enumerate(rows)
    )
    got = clickhouse_local.run(
        [
            "CREATE TABLE loom.t (i UInt32, namespace String, label_set_id UInt64,"
            " reach_removed Array(String)) ENGINE = Memory",
            f"INSERT INTO loom.t VALUES {values}",
        ],
        f"SELECT i FROM loom.t WHERE {condition} ORDER BY i",
        params,
    )
    expected = [
        i
        for i, (ns, label, removed) in enumerate(rows)
        if label_scope.admits(
            {"namespace": ns, "label_set_id": label, "reach_removed": removed}, scope
        )
    ]
    assert [int(r["i"]) for r in got] == expected
    assert not re.search(r"'[a-z]#", condition)


# Rows of every name, set and removal beside a scope over `q` and `t` that reads `t` through
# its shadow alone: set 5 is readable in both shadows, set 9 in neither.
_REMOVAL = "r#0:public"
_PARTIAL_ROWS = [
    (ns, label, removed)
    for ns in ("q", "q~derived", "t", "t~derived", "c")
    for label in (5, 9)
    for removed in ([], [_REMOVAL])
]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
@pytest.mark.parametrize(
    "unheld",
    [{}, {"q": (_REMOVAL,), "t": (_REMOVAL,)}, {"t": (_REMOVAL,)}],
    ids=["one_group", "one_group_with_removal", "two_groups"],
)
def test_a_target_read_through_its_shadow_alone_renders_as_admits_keeps(
    unheld: dict[str, tuple[str, ...]],
) -> None:
    """A scope over `q` and `t` that reads `q` whole and `t` through its readable shadow
    alone (`shadows_only`), the two in one removal group or each in its own: the ClickHouse
    condition keeps exactly the rows `admits` keeps, and `key_sql`, `read_names` and the
    names `pg_namespaces` binds are the names of those rows. Fails when a renderer reads
    `t`'s own rows, leaves out `q`'s or drops `t`'s shadow."""
    scope = LabelScope(
        ("q", "t"),
        unheld=unheld,
        shadows={"q~derived": (5,), "t~derived": (5,)},
        shadows_only=frozenset({"t"}),
    )
    kept = [
        i
        for i, (ns, label, removed) in enumerate(_PARTIAL_ROWS)
        if label_scope.admits(
            {"namespace": ns, "label_set_id": label, "reach_removed": removed}, scope
        )
    ]
    names = {_PARTIAL_ROWS[i][0] for i in kept}
    assert names == {"q", "q~derived", "t~derived"}
    params: dict[str, Any] = {}
    condition = label_scope.namespaces_sql(scope, params)
    values = ", ".join(
        f"({i}, {json.dumps(ns)}, {label}, {json.dumps(removed)})".replace('"', "'")
        for i, (ns, label, removed) in enumerate(_PARTIAL_ROWS)
    )
    got = clickhouse_local.run(
        [
            "CREATE TABLE loom.t (i UInt32, namespace String, label_set_id UInt64,"
            " reach_removed Array(String)) ENGINE = Memory",
            f"INSERT INTO loom.t VALUES {values}",
        ],
        f"SELECT i FROM loom.t WHERE {condition} ORDER BY i",
        params,
    )
    assert [int(r["i"]) for r in got] == kept
    keys: dict[str, Any] = {}
    label_scope.key_sql(scope, keys)
    assert sorted(keys["lk_n"]) == sorted(label_scope.read_names(scope)) == sorted(names)
    args: list[Any] = []
    label_scope.pg_namespaces(scope, label_scope.binder(args), row="")
    bound = [a for a in args if isinstance(a, str)]
    bound += [n for a in args if isinstance(a, list) for n in a if isinstance(n, str)]
    assert sorted(n for n in bound if n != _REMOVAL) == sorted(names)
    assert bound.count(_REMOVAL) == len(set(unheld.values()))


# The property past the bound and on a capped shadow: the shadow's term reads its sets in a
# subquery of `loom.label_sets`, and `admits` applies the same rule to a head row's entries.
# Each set carries no items, so it is stored under the id of its entries alone.
_SETS = {
    label_scope.label_identity(entries, 0): entries
    for entries in (("r1#0",), ("r1#0", "r2#0"), ("r3#0",))
}
_HEAD_ROWS = st.lists(
    st.tuples(st.sampled_from(["c", "c~derived", "d~derived"]), st.sampled_from(sorted(_SETS))),
    min_size=1,
    max_size=10,
)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    rows=_HEAD_ROWS,
    allowed=st.frozensets(st.sampled_from(["r1#0", "r2#0", "r3#0"])),
    capped=st.booleans(),
    loaded=st.frozensets(st.sampled_from(sorted(_SETS))),
)
def test_past_the_bound_admits_keeps_the_rows_the_subquery_keeps(
    rows: list[tuple[str, int]], allowed: frozenset[str], capped: bool, loaded: frozenset[int]
) -> None:
    """Fails when `admits` and a shadow's subquery term disagree on a head row: over the
    bound the loader holds every readable set, and on a capped shadow only some of them,
    while the term judges every set of the shadow by what the request holds."""
    from unittest import mock

    admit = label_scope.AdmitContext(allowed)
    readable = [i for i, entries in _SETS.items() if label_scope.set_admitted(entries, admit)]
    held = tuple(i for i in readable if i in loaded) if capped else tuple(readable)
    scope = LabelScope(
        targets=("c",),
        shadows={"c~derived": held} if held else {},
        capped=frozenset({"c~derived"}) if capped else frozenset(),
        org="acme",
        admit=admit,
    )
    with mock.patch.object(label_scope, "SHADOW_IDS_BOUND_MAX", 0):
        params: dict[str, Any] = {}
        condition = label_scope.namespaces_sql(scope, params)
        kept = [
            i
            for i, (ns, set_id) in enumerate(rows)
            if label_scope.admits(
                {"namespace": ns, "label_set_id": set_id, "input_namespaces": _SETS[set_id]},
                scope,
            )
        ]
    sets = ", ".join(
        f"('acme', '{shadow}', {i}, {list(entries)})"
        for shadow in ("c~derived", "d~derived")
        for i, entries in _SETS.items()
    )
    values = ", ".join(
        f"({i}, '{ns}', {set_id}, {list(_SETS[set_id])})" for i, (ns, set_id) in enumerate(rows)
    )
    got = clickhouse_local.run(
        [
            clickhouse_local.ddl("label_sets"),
            "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces)"
            f" VALUES {sets}",
            "CREATE TABLE loom.t (i UInt32, namespace String, label_set_id UInt64,"
            " input_namespaces Array(String), reach_removed Array(String)) ENGINE = Memory",
            f"INSERT INTO loom.t (i, namespace, label_set_id, input_namespaces) VALUES {values}",
        ],
        f"SELECT i FROM loom.t WHERE {condition} ORDER BY i",
        params,
    )
    assert [int(r["i"]) for r in got] == kept
    if held or capped:
        assert "loom.label_sets" in condition


def test_a_dependent_row_of_a_set_the_loader_did_not_read_is_left_out() -> None:
    """Fails when `admits` lets in a row that carries no entries (a chunk, a search
    document) of a capped shadow's set the loader did not read: it cannot tell the set's
    entries, so it reads fewer rows than the term, never more."""
    scope = LabelScope(
        targets=("c",),
        capped=frozenset({"c~derived"}),
        org="acme",
        admit=label_scope.AdmitContext(frozenset({"r1#0"})),
    )
    label = label_scope.label_identity(["r1#0"], 0)
    head = {"namespace": "c~derived", "label_set_id": label, "input_namespaces": ["r1#0"]}
    assert label_scope.admits(head, scope)
    assert not label_scope.admits({**head, "input_namespaces": ["r1#0", "r2#0"]}, scope)
    assert not label_scope.admits({"namespace": "c~derived", "label_set_id": label}, scope)
    # A row whose label carries items is never let in by its entries alone.
    items = label_scope.label_identity(["r1#0"], 7)
    assert not label_scope.admits({**head, "label_set_id": items}, scope)


# --- The facts of a target, from the org's primitives -----------------------------------

_PRIMITIVES = label_scope.Primitives(
    incarnations={"n": 2},
    everyone_direct=frozenset({"p"}),
    public_direct=frozenset({"c"}),
    parent={"n": "p", "c2": "c"},
    code=frozenset({"code-a"}),
    org_readable=frozenset({"code-a"}),
    default_label={"t": ("k",)},
)


def test_grant_facts_inherits_everyone_and_never_public() -> None:
    """Fails when a collection under a parent granted to everyone is read as not granted,
    when a child of a public collection is read as public (a public grant reaches only
    the collection it names), or when org-readable code is not granted to everyone."""
    facts = label_scope.grant_facts("t", ["n", "c", "c2", "code-a", "r"], _PRIMITIVES)
    assert facts.granted_everyone == {"n", "code-a"}
    assert facts.granted_public == {"c"}
    assert facts.org_readable == {"code-a"}
    assert facts.default_label == {"k"}
    assert dict(facts.incarnations) == {"n": 2, "c": 0, "c2": 0, "code-a": 0, "r": 0}
    assert not facts.public_reachable


def test_grant_facts_walks_no_deeper_than_the_tree_bound() -> None:
    """Fails when the lapse rule reads a grant further up than the gate inherits it: both
    walk the tree with `collection_tree.lineage`."""
    chain = [f"c{i}" for i in range(MAX_DEPTH + 1)]
    parent = dict(pairwise(chain))
    granted = replace(_PRIMITIVES, parent=parent, everyone_direct=frozenset({chain[-1]}))
    assert label_scope.grant_facts("t", [chain[0]], granted).granted_everyone == {chain[0]}
    deep = replace(granted, parent={**parent, chain[-1]: "p"}, everyone_direct=frozenset({"p"}))
    assert label_scope.grant_facts("t", [chain[0]], deep).granted_everyone == frozenset()
    assert sharing.Tree(parent=dict(deep.parent)).lineage(chain[0]) == [*chain]


def test_the_public_reaches_a_working_namespace_through_its_whole_default_label() -> None:
    working = replace(_PRIMITIVES, default_label={"w": ("c", "k")}, working_for=frozenset({"w"}))
    assert not label_scope.grant_facts("w", [], working).public_reachable
    both = replace(working, public_direct=frozenset({"c", "k"}))
    assert label_scope.grant_facts("w", [], both).public_reachable
    # A namespace that is not a working one is reached only by a grant of its own.
    assert not label_scope.grant_facts(
        "w", [], replace(both, working_for=frozenset())
    ).public_reachable


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("n#2:everyone", ("n", 2, "everyone")),
        ("code-a#0:org_readable", ("code-a", 0, "org_readable")),
        ("n#2:shared", None),
        ("n#x:everyone", None),
        ("n:everyone", None),
        ("#2:everyone", None),
        ("n#2", None),
    ],
)
def test_removal_key_reads_a_removal_and_nothing_else(text: str, key: Any) -> None:
    assert label_scope.removal_key(text) == key
