"""The read condition of a labelled table: the lapse rule, the condition's SQL forms for
ClickHouse and Postgres, `admits` and `present`."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from itertools import pairwise
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from server.auth import sharing
from server.core import label_scope, naming
from server.core.collection_tree import MAX_DEPTH
from server.core.label_scope import GrantFacts, LabelScope, Removal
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
    assert keys == {"lk_n": ["t", "t~derived"]}
    assert label_scope.admits({"namespace": "t~derived", "label_set_id": 9}, scope)
    assert not label_scope.admits({"namespace": "t~derived", "label_set_id": 4}, scope)


def test_the_postgres_condition_reads_the_entries_from_the_row_document() -> None:
    """Fails when the Postgres form binds a value into the text, or does not test the
    row's removals with `?|`."""
    scope = LabelScope(targets=("a", "b"), unheld={"a": ("r#0:public",)})
    args: list[Any] = ["org"]
    sql = label_scope.pg_namespaces(scope, args, alias="h")
    assert sql == (
        "(((h.namespace = ANY($2::text[])) AND NOT coalesce((h.row->'reach_removed')"
        " ?| $3::text[], false)) OR h.namespace = ANY($4::text[]))"
    )
    assert args == ["org", ["a"], ["r#0:public"], ["b"]]
    unread: list[Any] = []
    sql = label_scope.pg_namespaces(LabelScope(targets=("a",), summary_unread=True), unread)
    assert "jsonb_array_length((row->'reach_removed'))" in sql


def test_the_postgres_names_alone_are_the_targets_and_their_readable_shadows() -> None:
    """Fails when the Postgres names-alone form binds a value into the text, names anything
    but the targets and their readable shadows, tests a label field, or keeps a reserved
    name of an org-wide read."""
    scope = LabelScope(targets=("t",), unheld={"t": ("r#0:public",)}, shadows={"t~derived": (5,)})
    args: list[Any] = ["org"]
    assert label_scope.pg_key(scope, args, alias="h") == "h.namespace = ANY($2::text[])"
    assert args == ["org", ["t", "t~derived"]]
    org_wide: list[Any] = []
    assert label_scope.pg_key(LabelScope(targets=None), org_wide) == "namespace !~ $1::text"
    assert org_wide == [naming.RESERVED_NAME_PATTERN]


def test_present_names_the_target_of_a_shadow() -> None:
    """Fails when a reply would name a reserved shadow, or a plain, mirror or code-store
    name is changed."""
    assert label_scope.present("c~derived") == "c"
    for name in ("c", "acme-docs", "code:acme/repo"):
        assert label_scope.present(name) == name


def test_the_removal_share_is_what_the_unheld_entries_leave_of_a_namespace() -> None:
    """Fails when a read plans by the share of a namespace's rows its label removals
    leave from anything but the unheld entries' estimates, or when an unread summary (a
    failed read, or more removals than `label_removals_max`) plans on fewer than every
    row: with no estimate the predicate on the read decides each row."""
    scope = LabelScope(targets=("a", "b"), unheld={"a": ("r#0:public",)}, est_hidden={"a": 300})
    assert label_scope.removal_share(scope, "a", 1000) == 0.7
    assert label_scope.removal_share(scope, "a", 200) == 0.0  # an estimate past the rows
    assert label_scope.removal_share(scope, "b", 1000) is None  # nothing unheld there
    unread = LabelScope(targets=("a",), summary_unread=True)
    assert label_scope.removal_share(unread, "a", 1000) == 1.0
    assert label_scope.removal_share(unread, "b", 1000) == 1.0  # whatever its rows carry
    # The estimate is no part of the scope's identity: two equal conditions compare equal.
    assert replace(scope, est_hidden={}) == scope


async def test_the_loader_sums_the_estimates_of_the_entries_a_target_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the loader's estimate of a target's hidden rows counts an entry the
    request holds, or misses one it leaves out."""
    from server.auth import authz, namespace_labels

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives(everyone_direct=frozenset({"kept"}))

    async def row_reach(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    removals = (
        Removal("t", "gone", 0, "everyone", est_rows=40),
        Removal("t", "lapsed", 0, "everyone", est_rows=2),
        Removal("t", "kept", 0, "everyone", est_rows=500),
        Removal("u", "kept", 0, "everyone", est_rows=7),
    )

    found = await namespace_labels._scope("acme", ("t", "u"), removals)

    assert found.unheld == {"t": ("gone#0:everyone", "lapsed#0:everyone")}
    assert found.est_hidden == {"t": 42}
    assert label_scope.removal_share(found, "t", 100) == pytest.approx(0.58)
    assert label_scope.removal_share(found, "u", 100) is None


async def test_removals_past_the_cap_plan_on_every_row() -> None:
    """Fails when an org past `label_removals_max`, whose removals no read loads, sends
    every graph read of its namespaces to the scan: the scope is unread, and its share
    plans on every row."""
    from server.auth import namespace_labels

    found = await namespace_labels._scope("acme", ("t",), None)

    assert found.summary_unread
    assert label_scope.removal_share(found, "t", 100) == 1.0


async def test_without_a_loader_a_scope_is_the_plain_filter() -> None:
    """Fails when a process with no loader (the CLI, a unit test) reads anything but the
    plain namespace filter, or the readiness check passes without one."""
    assert not label_scope.installed()
    assert not label_scope.readiness_check().ok
    params: dict[str, Any] = {}
    sql = await label_scope.where(params, org="acme", targets=["b", "a", "a"])
    assert sql == "(namespace IN {ls_g0:Array(String)})"
    assert params == {"ls_g0": ["a", "b"]}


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
