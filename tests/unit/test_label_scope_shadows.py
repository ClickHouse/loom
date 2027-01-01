"""Which shadow rows a request reads (`label_scope`, `namespace_labels._with_shadows`): a
label set is readable when the request holds every entry of it at the namespace's current
incarnation, its rows are served under the target's name, and a scope that cannot read
the sets serves none of them."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, fail_closed, namespace_labels, reach
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import label_scope, request_work
from server.core.label_scope import AdmitContext, LabelScope
from server.knowledge.app import coverage_tally
from server.memory.api.models_crud import MemorySetOutput
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG = "acme"
R1, R12 = 11, 12  # the ids of the sets {r1} and {r1, r2}


def _ctx(*entries: str) -> AdmitContext:
    return AdmitContext(frozenset(entries))


def _admitted(*entries: str, unverified: bool = False) -> tuple[Any, ...]:
    """What `_admission` answers outside a count of an assistant answer when the audience
    cut none of the names: the request's `entries`, whether a check went unverified, no
    entry of the audience's cut and none of an asker's (None)."""
    return (_ctx(*entries), unverified, frozenset[str](), None)


# --- admission ------------------------------------------------------------------------


def test_a_set_is_readable_only_with_every_entry_at_its_incarnation() -> None:
    assert label_scope.set_admitted(["r1#0"], _ctx("r1#0"))
    assert not label_scope.set_admitted(["r1#0"], _ctx())
    assert not label_scope.set_admitted(["r1#0", "r2#0"], _ctx("r1#0"))
    assert label_scope.set_admitted(["r1#0", "r2#0"], _ctx("r1#0", "r2#0"))
    # A namespace erased since holds a new incarnation: the old entry is held by nobody.
    assert not label_scope.set_admitted(["r1#0"], _ctx("r1#1"))


def test_reach_alone_holds_no_person_entry() -> None:
    person = "user:ana@example.com/notes"
    assert not label_scope.entry_admitted(person, _ctx(person))


# --- statements -----------------------------------------------------------------------


def _scope(ids: tuple[int, ...], **kw: Any) -> LabelScope:
    return LabelScope(
        targets=("c",),
        shadows={"c~derived": ids},
        org=ORG,
        admit=_ctx("r1#0"),
        **kw,
    )


def test_a_readable_shadow_is_read_inside_its_targets_group() -> None:
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(_scope((R1,)), params)
    assert sql == (
        "(namespace = {ls_t0:String}"
        " OR (namespace = {ls_s0:String} AND label_set_id IN {ls_l0:Array(UInt64)}))"
    )
    assert (params["ls_t0"], params["ls_s0"], params["ls_l0"]) == ("c", "c~derived", [R1])
    keys: dict[str, Any] = {}
    assert label_scope.key_sql(_scope((R1,)), keys) == "namespace IN {lk_n:Array(String)}"
    assert keys["lk_n"] == ["c", "c~derived"]


@pytest.mark.parametrize(("count", "bound"), [(1_000, True), (1_001, False)])
def test_past_the_bound_a_shadow_reads_its_sets_in_a_subquery(count: int, bound: bool) -> None:
    ids = tuple(range(1, count + 1))
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(_scope(ids), params)
    assert ("ls_l0" in params) is bound
    assert ("loom.label_sets" in sql) is not bound
    if not bound:
        assert params["ls_l0_a"] == ["r1#0"] and params["ls_l0_org"] == ORG
        assert all(not isinstance(v, list) or len(v) < 1_000 for v in params.values())
    # Postgres takes one array parameter of any length.
    args: list[Any] = []
    label_scope.pg_namespaces(_scope(ids), label_scope.binder(args))
    assert list(ids) in args


def test_a_capped_shadow_reads_its_sets_in_a_subquery_whatever_its_ids() -> None:
    for ids in ((R1,), ()):
        params: dict[str, Any] = {}
        sql = label_scope.namespaces_sql(_scope(ids, capped=frozenset({"c~derived"})), params)
        assert "loom.label_sets" in sql and "ls_l0" not in params
        assert params["ls_l0_a"] == ["r1#0"]


def test_without_sets_in_clickhouse_a_term_binds_the_ids_it_holds() -> None:
    # Under the Postgres authority the loader leaves `admit` out: no statement reads the
    # sets, so a term binds the ids past the bound and a capped shadow serves only those.
    ids = tuple(range(1, 1_002))
    params: dict[str, Any] = {}
    scope = replace(_scope(ids), admit=None)
    assert "loom.label_sets" not in label_scope.namespaces_sql(scope, params)
    assert params["ls_l0"] == list(ids)
    capped = replace(_scope(()), admit=None, capped=frozenset({"c~derived"}))
    assert label_scope.namespaces_sql(capped, {}) == "(namespace = {ls_t0:String})"


@pytest.mark.parametrize(
    ("row", "kept"),
    [
        ({"namespace": "c"}, True),
        ({"namespace": "c~derived", "label_set_id": R1}, True),
        ({"namespace": "c~derived", "label_set_id": R12}, False),
        ({"namespace": "d~derived", "label_set_id": R1}, False),
    ],
)
def test_a_fetched_row_is_kept_as_the_statement_keeps_it(row: dict[str, Any], kept: bool) -> None:
    assert label_scope.admits(row, _scope((R1,))) is kept


def test_a_scope_without_shadows_reads_the_namespace_alone() -> None:
    scope = label_scope.without_shadows(_scope((R1,), capped=frozenset({"c~derived"})))
    assert scope.shadows == {} and scope.capped == frozenset()
    params: dict[str, Any] = {}
    assert label_scope.namespaces_sql(scope, params) == "(namespace = {ls_t0:String})"


def test_the_purged_label_condition_reads_the_same_with_the_memory_table_named() -> None:
    """The cascade counts' condition over a purge's recorded label
    (`decision_sources._admitted_purges`) names `loom.memory` and renders as with no table:
    with no shadow read, the table brings no own-row term and no requested version. The whole
    scope, which holds an own-only set, a requested version and a capped shadow, renders
    differently with the table named; the condition reads the namespace's own rows alone."""
    requested = label_scope.RequestedRow("00000000-0000-0000-0000-000000000001", R12, "a" * 64, "c")
    scope = _scope(
        (R1,),
        unheld={"c": ("e1#0:everyone",)},
        capped=frozenset({"c~derived"}),
        own_only={"c~derived": frozenset({R12})},
        own_actor="me",
        requested={"c~derived": (requested,)},
    )
    bare: dict[str, Any] = {}
    named: dict[str, Any] = {}
    assert label_scope.namespaces_sql(scope, bare) != label_scope.namespaces_sql(
        scope, named, table="loom.memory"
    )
    own = label_scope.without_shadows(scope)
    bare, named = {}, {}
    sql = label_scope.namespaces_sql(own, bare, alias="purged_label", prefix="lp")
    assert (
        label_scope.namespaces_sql(
            own, named, alias="purged_label", prefix="lp", table="loom.memory"
        )
        == sql
    )
    assert named == bare
    assert sql == (
        "(((purged_label.namespace = {lp_t0:String})"
        " AND NOT hasAny(purged_label.reach_removed, {lp_u0:Array(String)})))"
    )


def test_a_write_is_judged_beside_the_rows_of_its_own_readers() -> None:
    read = _scope((R1, R12), capped=frozenset({"c~derived"}))
    # An unlabelled write: the target's rows alone.
    assert label_scope.beside_write(read, 0) == label_scope.without_shadows(read)
    # A labelled one: those and its own set's shadow rows, never a wider or narrower set's.
    own = label_scope.beside_write(read, R1)
    assert own.shadows == {"c~derived": (R1,)} and own.capped == frozenset()
    assert label_scope.reads_shadows(own, ["c"]) == ["c~derived"]
    # A set the request does not read: no shadow row.
    assert label_scope.beside_write(read, 99).shadows == {}
    plain = LabelScope(targets=("c",))
    assert label_scope.beside_write(plain, 0) is plain


def test_a_capped_shadow_is_read_by_any_statement_that_judges_sets_in_sql() -> None:
    capped = _scope((), capped=frozenset({"c~derived"}))
    assert label_scope.reads_shadows(capped, ["c"]) == ["c~derived"]
    assert label_scope.sql_admitted(capped) == {"c~derived": frozenset({"r1#0"})}
    # Without `admit` no statement judges a set in SQL: the capped shadow serves its ids.
    assert label_scope.sql_admitted(replace(capped, admit=None)) == {}
    assert label_scope.reads_shadows(replace(capped, admit=None), ["c"]) == []


def test_the_withheld_scope_reads_the_withheld_sets_alone_under_the_same_removals() -> None:
    """The scope a count reads what the audience withheld for their label under: the rows
    of the withheld sets, under the removals the request leaves out. Fails when it reads a
    target's own row, a readable, capped, per-item or requested set, or no removal term,
    or when it shares a cache key with a scope that reads the target too."""
    scope = _scope(
        (R1,),
        unheld={"c": ("e1#0:everyone",)},
        withhold={"c~derived": (R12,)},
        capped=frozenset({"c~derived"}),
        per_item={"c~derived": frozenset({R1})},
        own_only={"c~derived": frozenset({R1})},
    )
    withheld = label_scope.withheld_scope(scope)
    params: dict[str, Any] = {}
    assert label_scope.namespaces_sql(withheld, params) == (
        "((((namespace = {ls_s0:String} AND label_set_id IN {ls_l0:Array(UInt64)}))"
        " AND NOT hasAny(reach_removed, {ls_u0:Array(String)})))"
    )
    assert (params["ls_s0"], params["ls_l0"]) == ("c~derived", [R12])
    assert params["ls_u0"] == ["e1#0:everyone"]
    keys: dict[str, Any] = {}
    label_scope.key_sql(withheld, keys)
    assert keys["lk_n"] == ["c~derived"] == label_scope.read_names(withheld)
    assert withheld.narrows and not withheld.plain and withheld.leaves_out("c")
    assert not label_scope.admits({"namespace": "c"}, withheld)
    assert label_scope.admits({"namespace": "c~derived", "label_set_id": R12}, withheld)
    assert not label_scope.admits({"namespace": "c~derived", "label_set_id": R1}, withheld)
    args: list[Any] = []
    label_scope.pg_namespaces(withheld, label_scope.binder(args), row="")
    assert "c" not in args and "c~derived" in args
    same_sets = LabelScope(targets=("c",), shadows={"c~derived": (R12,)}, org=ORG)
    assert withheld.cache_key != replace(same_sets, unheld=scope.unheld).cache_key
    # Nothing withheld: a statement over it reads no row, an org-wide scope's neither.
    assert label_scope.namespaces_sql(label_scope.withheld_scope(_scope((R1,))), {}) == "(0)"
    empty = label_scope.withheld_scope(_scope((R1,)))
    assert label_scope.pg_namespaces(empty, label_scope.binder([]), row="") == "(FALSE)"
    org_wide = label_scope.withheld_scope(LabelScope(targets=None, org=ORG))
    assert label_scope.namespaces_sql(org_wide, {}) == "(0)"
    assert not label_scope.admits({"namespace": "c"}, org_wide)


def test_the_served_shadows_include_the_capped_ones() -> None:
    from server.core import request_work

    with request_work.collect_served() as served:
        request_work.note_admitted({"a~derived": (R1,)}, {"c~derived": {"r1#0"}})
    assert served.admitted == {"a~derived": {R1}, "c~derived": set()}
    assert served.capped == {"c~derived": {"r1#0"}}


# --- presentation ---------------------------------------------------------------------


def test_a_reply_names_the_target_wherever_it_names_the_shadow() -> None:
    answer = {
        "hits": [{"namespace": "c~derived", "ref": "memory:c~derived/k1"}],
        "text": "From c~derived. See knowledge:c~derived/a.md, not abc~derived.",
        "by_namespace": {"c": 2, "c~derived": 3},
        "names": ("c~derived",),
    }
    shown = label_scope.present_answer(answer, {"c~derived"})
    assert shown == {
        "hits": [{"namespace": "c", "ref": "memory:c/k1"}],
        "text": "From c. See knowledge:c/a.md, not abc~derived.",
        "by_namespace": {"c": 5},
        "names": ("c",),
    }
    assert answer["hits"][0]["namespace"] == "c~derived"  # the stored row is not touched


def test_a_rows_stored_text_is_sent_as_its_writer_wrote_it() -> None:
    hit = {
        "namespace": "c~derived",
        "value": "moved from c~derived",
        "content": "see memory:c~derived/k1",
        "title": "c~derived notes",
        "description": "about c~derived",
        "content_excerpt": "moved from c~derived (#k1)",
        "excerpt": "moved from c~derived",
        "span": "see memory:c~derived/k1",
        "section": "Notes > c~derived",
    }
    shown = label_scope.present_answer({"results": [hit]}, ["c~derived"])
    assert shown == {"results": [{**hit, "namespace": "c"}]}

    class Hit(BaseModel):
        namespace: str
        value: str

    shown_hit = label_scope.present_answer(
        Hit(namespace="c~derived", value="c~derived"), ["c~derived"]
    )
    assert (shown_hit.namespace, shown_hit.value) == ("c", "c~derived")


def test_a_structured_value_is_sent_as_its_writer_wrote_it() -> None:
    """A memory's value may be any JSON: a mapping or a list that names the shadow, in a
    text or as a key, reads as stored, so a client that writes it back under
    `if_match_sha256` stores the same value."""
    value = {"from": "c~derived", "c~derived": ["memory:c~derived/k1", {"in": "c~derived"}]}
    answer = {
        "namespace": "c~derived",
        "value": value,
        "results": [{"namespace": "c~derived", "value": [value]}],
    }
    assert label_scope.present_answer(answer, ["c~derived"]) == {
        "namespace": "c",
        "value": value,
        "results": [{"namespace": "c", "value": [value]}],
    }


def test_a_key_or_uri_that_spells_the_shadow_is_sent_as_its_writer_chose_it() -> None:
    """Only a namespace is presented: a key, URI, path or tag its writer chose, in its own
    field or inside a reference, reads as stored, so a follow-up call with it finds the
    row."""
    hit = {
        "namespace": "c~derived",
        "memory_key": "notes/c~derived",
        "source_uri": "s3://b/c~derived/a.md",
        "section_path": ["c~derived"],
        "tags": ["c~derived", "team"],
        "ref": "memory:c~derived/notes/c~derived",
        "citation": "knowledge:c~derived/s3://b/c~derived/a.md",
        "hint": "the key notes/c~derived holds a newer version in c~derived",
    }
    shown = label_scope.present_answer({"hits": [hit]}, ["c~derived"])
    assert shown == {
        "hits": [
            {
                **hit,
                "namespace": "c",
                "ref": "memory:c/notes/c~derived",
                "citation": "knowledge:c/s3://b/c~derived/a.md",
                "hint": "the key notes/c~derived holds a newer version in c",
            }
        ]
    }


def test_values_a_target_and_its_shadow_both_hold_are_merged() -> None:
    answer = {
        "counts": {"c": 2, "c~derived": 3},
        "flags": {"c": False, "c~derived": True},
        "hits": {"c": ["a"], "c~derived": ("b",)},
        "nested": {"c": {"facts": 1, "kinds": ["x"]}, "c~derived": {"facts": 2, "kinds": ["y"]}},
        "same": {"c": "ok", "c~derived": "ok"},
    }
    assert label_scope.present_answer(answer, ["c~derived"]) == {
        "counts": {"c": 5},
        "flags": {"c": True},
        "hits": {"c": ["a", "b"]},
        "nested": {"c": {"facts": 3, "kinds": ["x", "y"]}},
        "same": {"c": "ok"},
    }


_EARLY, _LATE = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("a", "b", "kept"),
    [("ok", "late", "ok"), (1.5, 2.5, 1.5), (1, True, 1), (None, 1, 1), (_EARLY, _LATE, _EARLY)],
)
def test_values_that_do_not_merge_keep_the_targets(a: Any, b: Any, kept: Any) -> None:
    for by_ns in ({"c": a, "c~derived": b}, {"c~derived": b, "c": a}):
        shown = label_scope.present_answer({"by_ns": by_ns}, ["c~derived"])
        assert shown == {"by_ns": {"c": kept}}


def test_a_per_namespace_entry_with_times_merges_its_counts_and_keeps_the_targets_times() -> None:
    entry = {"rows": 2, "last_write_at": _EARLY}
    shown = label_scope.present_answer(
        {"namespaces": {"c~derived": {"rows": 3, "last_write_at": _LATE}, "c": entry}},
        ["c~derived"],
    )
    assert shown == {"namespaces": {"c": {"rows": 5, "last_write_at": _EARLY}}}


def test_a_model_is_copied_only_where_it_changes() -> None:
    out = MemorySetOutput(version=1, namespace="c~derived", memory_key="k")
    shown = label_scope.present_answer(out, ["c~derived"])
    assert (shown.namespace, out.namespace) == ("c", "c~derived")
    kept = MemorySetOutput(version=1, namespace="c", memory_key="k")
    assert label_scope.present_answer(kept, ["c~derived"]) is kept
    assert label_scope.present_answer(out, []) is out


# --- the loader -----------------------------------------------------------------------


async def test_a_read_past_the_cap_caps_the_shadow_it_stopped_in_and_those_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "namespace": ns,
            "label_set_id": i,
            "input_namespaces": [f"r{i}#0"],
            "item_set_id": 0,
            "item_count": 0,
        }
        for ns, i in (("a~derived", 1), ("b~derived", 2), ("b~derived", 3), ("b~derived", 4))
    ]
    reads: list[list[str]] = []

    async def read_sets(org: str, shadows: list[str]) -> list[Any]:
        reads.append(shadows)
        return [r for r in rows if r["namespace"] in shadows]

    monkeypatch.setattr(namespace_labels, "SETS_READ_MAX", 3)
    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    namespace_labels._shadow_sets.clear()
    wanted = ["a~derived", "b~derived", "c~derived"]
    got = await namespace_labels.shadow_sets(ORG, wanted)
    assert got["a~derived"] == ShadowSets((ShadowSet(1, ("r1#0",)),))
    assert got["b~derived"] == ShadowSets(
        (ShadowSet(2, ("r2#0",)), ShadowSet(3, ("r3#0",))), capped=True
    )
    assert got["c~derived"] == ShadowSets(capped=True)
    # The shadow read whole answers from this process. The one the read stopped in, whose
    # own sets did not fill it, is read again with the one it never reached, and read so,
    # it is whole.
    again = await namespace_labels.shadow_sets(ORG, wanted)
    assert reads[-1] == ["b~derived", "c~derived"]
    assert again == {
        "a~derived": got["a~derived"],
        "b~derived": ShadowSets(tuple(ShadowSet(i, (f"r{i}#0",)) for i in (2, 3, 4))),
        "c~derived": ShadowSets(),
    }
    namespace_labels._shadow_sets.clear()


async def test_a_shadow_whose_own_sets_fill_the_read_is_kept_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow that holds more sets than one read loads is not kept capped,
    and read again, by each request."""
    rows = [
        {
            "namespace": "b~derived",
            "label_set_id": i,
            "input_namespaces": [f"r{i}#0"],
            "item_set_id": 0,
            "item_count": 0,
        }
        for i in (2, 3, 4, 5)
    ]
    reads: list[list[str]] = []

    async def read_sets(org: str, shadows: list[str]) -> list[Any]:
        reads.append(shadows)
        return [r for r in rows if r["namespace"] in shadows]

    monkeypatch.setattr(namespace_labels, "SETS_READ_MAX", 3)
    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    namespace_labels._shadow_sets.clear()
    try:
        for _ in range(2):
            got = await namespace_labels.shadow_sets(ORG, ["a~derived", "b~derived"])
            assert got["b~derived"] == ShadowSets(
                tuple(ShadowSet(i, (f"r{i}#0",)) for i in (2, 3, 4)), capped=True
            )
        assert reads == [["a~derived", "b~derived"]]
    finally:
        namespace_labels._shadow_sets.clear()


class _Sets:
    def __init__(self, held: dict[str, Any]) -> None:
        self.held, self.asked, self.fail = held, [], False

    async def __call__(self, org: str, shadows: Any) -> dict[str, ShadowSets]:
        self.asked.append(list(shadows))
        if self.fail:
            raise RuntimeError("replica down")
        return {s: self.held.get(s, ShadowSets()) for s in shadows}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    sets = _Sets(
        {"c~derived": ShadowSets((ShadowSet(R1, ("r1#0",)), ShadowSet(R12, ("r1#0", "r2#0"))))}
    )
    # `audience_reads`: what a narrowed audience reads, None for none; `facts_asked`: the
    # namespaces each read of the label facts asked about.
    w = SimpleNamespace(sets=sets, reads={"r1"}, audience_reads=None, facts_asked=[])

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        # The gate's answer: the caller's own reach, then a narrowed audience's.
        return name in w.reads and (w.audience_reads is None or name in w.audience_reads)

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        w.facts_asked.append(list(names))
        return {n: NamespaceLabelFacts() for n in names}

    monkeypatch.setattr(namespace_labels, "shadow_sets", sets)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    return w


@pytest.fixture
def gate_checks() -> Iterator[namespace_labels.GateChecks]:
    """The gate checks of one request, bound as a request binds them."""
    checks = namespace_labels.GateChecks()
    token = namespace_labels.reach_memo.set(checks)
    yield checks
    namespace_labels.reach_memo.reset(token)


async def test_the_sets_of_every_entry_the_caller_reads_are_let_in(world: Any) -> None:
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1,)} and scope.capped == frozenset()
    assert scope.allowed == frozenset({"r1#0"}) and scope.admit == _ctx("r1#0")
    assert not scope.shadows_unread
    world.reads = {"r1", "r2"}
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1, R12)}


async def test_every_scope_the_loader_returns_names_the_sets_it_loaded(world: Any) -> None:
    """Fails when a path of the loader that returns a shadow's sets leaves `loaded` out: a
    scope with no `loaded` reads as one that hides no row of the shadow
    (`label_scope.keeps_every_row`), which serves a search trace's hits that name no row. A
    scope that could not read the sets says so (`shadows_unread`) instead."""
    every = frozenset({R1, R12})
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.loaded == {"c~derived": every} and not label_scope.keeps_every_row(scope, "c")
    world.reads = {"r1", "r2"}
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.loaded == {"c~derived": every} and label_scope.keeps_every_row(scope, "c")
    # No set carries items: a caller that reads only those reads no set.
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)), check_items=True)
    assert scope.loaded == {"c~derived": every} and not label_scope.keeps_every_row(scope, "c")
    world.sets.held = {}
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.loaded == {"c~derived": frozenset()} and label_scope.keeps_every_row(scope, "c")
    world.sets.fail = True
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows_unread and not label_scope.keeps_every_row(scope, "c")


async def test_under_an_audience_a_set_needs_every_entry_the_audience_reads(
    world: Any,
) -> None:
    world.reads, world.audience_reads = {"r1", "r2"}, {"r1"}
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1,)} and scope.admit == _ctx("r1#0")


async def test_the_sets_the_caller_reads_and_the_audience_does_not_are_withheld(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set whose every entry the caller reads and one of which the audience does not is
    withheld (`withhold`), and a count reads its rows. Fails when such a set is left out,
    when a set the caller cannot read itself is counted (a count would reveal its rows),
    or when the cut alone marks the scope uncounted: only a capped shadow, whose unread
    sets no count reads, does. Fails too when the incarnation of a cut namespace takes a
    read of its own beside that of the held ones."""

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        # The gate notes a namespace the caller reads and the audience does not as cut.
        if name in world.reads and name not in world.audience_reads:
            reach.note_withheld(name)
        return name in world.reads and name in world.audience_reads

    monkeypatch.setattr(authz, "row_reach", row_reach)
    world.reads, world.audience_reads = {"r1", "r2"}, {"r1"}
    r13 = 13  # {r1, r3}: the caller does not read r3
    held = (
        ShadowSet(R1, ("r1#0",)),
        ShadowSet(R12, ("r1#0", "r2#0")),
        ShadowSet(r13, ("r1#0", "r3#0")),
    )
    world.sets.held["c~derived"] = ShadowSets(held)
    group = reach.Audience("group", name="g", sent="group:g")
    with reach.bound(reach.Reach(org=ORG, audience=group)):
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.shadows == {"c~derived": (R1,)}
        assert scope.withhold == {"c~derived": (R12,)} and not scope.uncounted
        assert world.facts_asked == [["r1", "r2"]]
        world.sets.held["c~derived"] = ShadowSets(held, capped=True)
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.withhold == {"c~derived": (R12,)} and scope.uncounted
    # No audience: nothing is withheld.
    world.audience_reads = {"r1", "r2", "r3"}
    world.sets.held["c~derived"] = ShadowSets(held)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.withhold == {} and not scope.uncounted


def test_a_person_entry_the_audience_hides_is_withheld_for_its_person() -> None:
    """A person reading for a group holds their own entry under no audience and not under
    the group's: a set of it is withheld and counted. A person reading for themself holds
    it either way. Fails when the person's own rows go uncounted, or another person's are
    counted."""
    group = AdmitContext(reader="ana", audience="group:g")
    caller = namespace_labels._caller_admit(group, frozenset())
    sets = {"c~derived": ShadowSets((ShadowSet(21, ("user:ana",)), ShadowSet(22, ("user:bo",))))}
    assert namespace_labels._audience_withheld(sets, group, caller) == ({"c~derived": (21,)}, False)
    own = AdmitContext(reader="ana", audience="user:ana")
    assert namespace_labels._caller_admit(own, frozenset()) is own
    assert namespace_labels._audience_withheld(sets, own, own) == ({}, False)


async def test_a_label_namespace_the_audience_cuts_marks_the_answer_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admission asks the gate itself: a namespace the caller reads and the audience does
    not is held by no request, and is noted as the audience's cut. A set naming it whose
    other entries the request holds is one the audience withheld (`withhold`), whose rows a
    search counts; one that carries items is checked for no one, so its rows go uncounted
    (`uncounted`). Fails when a withheld set is left out of `withhold`, or a countable one
    still marks the scope uncounted."""
    import server.code.domain.index.repos as repos
    from server.auth.jwt import AuthInfo
    from server.identity.app import namespace_classification
    from server.settings import settings

    async def no_grant(org: str, ns: str, subject: str) -> None:
        return None

    async def not_restricted(org: str, ns: str) -> bool:
        return False

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"c", "r1"})

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    auth = AuthInfo(
        subject="sa:reader",
        org=ORG,
        namespaces=("c", "r1", "r2"),
        roles=(),
        is_service_account=True,
        ns_roles=tuple((ns, "viewer") for ns in ("c", "r1", "r2")),
    )
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: None)
    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())
    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    whole = _admitted("r1#0", "r2#0")
    assert await namespace_labels._admission(ORG, {"r1", "r2"}) == whole
    group = reach.Audience("group", name="g", sent="group:g")
    sets = _Sets({"c~derived": ShadowSets((ShadowSet(R1, ("r1#0",)),))})
    monkeypatch.setattr(namespace_labels, "shadow_sets", sets)
    with reach.bound(reach.Reach(org=ORG, audience=group)):
        assert await namespace_labels._admission(ORG, {"r1"}) == _admitted("r1#0")
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.shadows == {"c~derived": (R1,)} and not scope.uncounted
        # The audience's cut is a verified answer: the scope stays whole, and the cut
        # namespace's entry, which the caller holds, is read with the held one's.
        cut = (_ctx("r1#0"), False, frozenset({"r2#0"}), None)
        assert await namespace_labels._admission(ORG, {"r1", "r2"}) == cut
        assert reach.audience_cut() and reach.withheld_namespaces() == {"r2"}
        sets.held["c~derived"] = ShadowSets((ShadowSet(R12, ("r1#0", "r2#0")),))
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.shadows == {} and scope.withhold == {"c~derived": (R12,)}
        assert not scope.uncounted and not scope.shadows_unread
        items = ShadowSet(13, ("r1#0", "r2#0"), item_set_id=7, item_count=1)
        sets.held["c~derived"] = ShadowSets((ShadowSet(R12, ("r1#0", "r2#0")), items))
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.withhold == {"c~derived": (R12,)} and scope.uncounted


async def test_each_read_that_takes_a_scope_the_audience_cut_marks_its_own_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mark is the request's or a repeat the memo answers skips it: each
    leg of an answer counts what the audience withheld from its own reads, so it reads
    partial for the labelled rows the audience cut only when its own read took the scope,
    whichever leg built it first."""
    built: list[tuple[str, ...] | None] = []

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def with_shadows(org: str, scope: LabelScope) -> LabelScope:
        built.append(scope.targets)
        return replace(scope, uncounted=scope.targets == ("c",))

    auth = SimpleNamespace()
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    namespace_labels.scope_memo.set(None)
    with coverage_tally.collect() as answer:
        with coverage_tally.collect() as first:
            await namespace_labels.request_scope(ORG, ("c",))
        with coverage_tally.collect() as again:
            await namespace_labels.request_scope(ORG, ("c",))
        with coverage_tally.collect() as other:
            await namespace_labels.request_scope(ORG, ("d",))
    assert built == [("c",), ("d",)]
    assert first.audience_uncounted and again.audience_uncounted
    assert not other.audience_uncounted and not answer.audience_uncounted


async def test_a_read_of_withheld_sets_reads_uncounted_until_a_count_reads_their_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope whose sets the audience withheld marks no count, so a leg that
    never counts their rows reads whole, or when the count stays marked once a count read
    their shadow, so a search that counted them still reads partial. A count of the
    shadow settles no mark of rows no read counts, and a note of no shadow marks
    nothing."""

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def with_shadows(org: str, scope: LabelScope) -> LabelScope:
        return replace(scope, withhold={"c~derived": (R12,)})

    auth = SimpleNamespace()
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    namespace_labels.scope_memo.set(None)
    with coverage_tally.collect() as tally:
        await namespace_labels.request_scope(ORG, ("c",))
        assert tally.audience_uncounted and tally.labels_taken == {"c~derived"}
        coverage_tally.labels_counted(["c~derived"])
        await namespace_labels.request_scope(ORG, ("c",))
    assert not tally.audience_uncounted
    with coverage_tally.collect() as marked:
        reach.note_uncounted()
        coverage_tally.labels_counted(["c~derived"])
    assert marked.audience_uncounted
    # A note of no shadow leaves nothing to settle and marks nothing.
    with coverage_tally.collect() as none_withheld:
        reach.note_label_withheld(frozenset())
    assert not none_withheld.audience_uncounted


async def test_admission_keeps_no_handler_check_and_asks_a_bounded_few_at_once(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks that admit label sets decide which rows a read shows, not a namespace
    the call acts on: a repeat of the call is not held to every namespace a set of the
    shadow names. They run a bounded few at a time."""
    from server.core import request_work

    running, peak = 0, 0

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        authz.note_admitted(auth, org, name, authz.Role.VIEWER)
        running -= 1
        return True

    auth = SimpleNamespace(org=ORG)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    names = {f"r{i}" for i in range(40)}
    with request_work.bind(request_work.RequestWork()), request_work.handler_checks_noted():
        admit, _, _, _ = await namespace_labels._admission(ORG, names)
        authz.note_admitted(auth, ORG, "c", authz.Role.VIEWER)  # the handler's own check
        assert request_work.handler_checks() == {(ORG, "c"): ("VIEWER", int(authz.Role.VIEWER))}
    assert admit == _ctx(*(f"{n}#0" for n in names))
    assert peak == namespace_labels._GATE_CHECKS_AT_ONCE


async def test_a_request_asks_the_gate_once_per_label_namespace(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scopes of one request over different targets name some label namespaces alike:
    the gate is asked about each once, and its answer holds for the rest of the request."""
    asked: list[str] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        return name == "r1"

    monkeypatch.setattr(authz, "row_reach", row_reach)
    token = namespace_labels.reach_memo.set(namespace_labels.GateChecks())
    try:
        assert await namespace_labels._admission(ORG, {"r1", "r2"}) == _admitted("r1#0")
        assert await namespace_labels._admission(ORG, {"r1", "r3"}) == _admitted("r1#0")
    finally:
        namespace_labels.reach_memo.reset(token)
    assert sorted(asked) == ["r1", "r2", "r3"]
    # Outside a request nothing is kept.
    await namespace_labels._admission(ORG, {"r1"})
    assert asked.count("r1") == 2


async def test_a_capped_shadow_is_named_and_postgres_binds_its_ids(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sets.held["c~derived"] = ShadowSets((ShadowSet(R1, ("r1#0",)),), capped=True)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.capped == frozenset({"c~derived"}) and scope.admit == _ctx("r1#0")
    monkeypatch.setattr(namespace_labels.pg, "enabled", lambda: True)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.admit is None and scope.shadows == {"c~derived": (R1,)}


@pytest.mark.parametrize(
    ("check_items", "loaded"),
    [
        pytest.param(False, (), id="no-set"),
        pytest.param(True, (), id="no-set-items-checked"),
        # Under the item check a loaded set that carries no items is no set to read.
        pytest.param(True, (ShadowSet(R1, ("r1#0",)),), id="no-item-set-items-checked"),
    ],
)
async def test_a_capped_shadow_with_no_set_loaded_stays_capped(
    world: Any, monkeypatch: pytest.MonkeyPatch, check_items: bool, loaded: tuple[Any, ...]
) -> None:
    """A read of several shadows, as the kept count's is, stopped at the first set of this
    one, which it caps with no set loaded, or under the item check with none that carries
    items. Fails when the scope drops `capped`, and on ClickHouse `admit`, so that a read
    drops the shadow's term and a caller that refuses a capped shadow, such as the kept
    count, runs past the bound; `namespace.rollback` refuses it too, as a second line of
    defence."""
    world.sets.held["c~derived"] = ShadowSets(loaded, capped=True)
    scope = await namespace_labels._with_shadows(
        ORG, LabelScope(targets=("c",)), check_items=check_items
    )
    assert scope.capped == frozenset({"c~derived"}) and scope.admit is not None
    assert label_scope.reads_shadows(scope, ["c"]) == ["c~derived"]
    monkeypatch.setattr(namespace_labels.pg, "enabled", lambda: True)
    scope = await namespace_labels._with_shadows(
        ORG, LabelScope(targets=("c",)), check_items=check_items
    )
    assert scope.capped == frozenset({"c~derived"}) and scope.admit is None


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_term_of_a_capped_shadow_with_no_set_loaded_admits_held_person_sets_alone(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ClickHouse term of a shadow capped with no set loaded, run on clickhouse-local
    over the shadow's label sets past the cut, for a caller who reads the target and `r1`
    and reads as `ana`. No loaded set names a namespace, so the request is judged on none
    (`admit.allowed` is empty), and the subquery admits only the sets every entry of which
    is a person entry it holds: a set naming a namespace is left out, the target's own and
    one the caller reads included, as are another person's set, a set that mixes the two
    and a set that carries items. Fails when the term admits another set, or none."""
    world.sets.held["c~derived"] = ShadowSets(capped=True)
    world.reads = {"c", "r1"}

    async def person_context(org: str, auth: Any, bound: Any) -> tuple[str, str, str]:
        return "ana", "", ""

    monkeypatch.setattr(namespace_labels, "_person_context", person_context)
    auth = SimpleNamespace(session_id="", token_id="jti-r")
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.admit is not None and scope.admit.allowed == frozenset()
    params: dict[str, Any] = {}
    term = label_scope.namespaces_sql(scope, params)
    sets = [
        (1, ["user:ana"], 0),
        (2, ["user:ana/notes"], 0),
        (3, ["c#0"], 0),
        (4, ["r1#0"], 0),
        (5, ["user:bob"], 0),
        (6, ["user:ana", "r1#0"], 0),
        (7, ["user:ana"], 9),
    ]
    rows = ", ".join(
        f"('{ORG}', 'c~derived', {i}, {entries!r}, {items})" for i, entries, items in sets
    )
    insert = (
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces,"
        f" item_set_id) VALUES {rows}"
    )
    read = run(
        [ddl("label_sets"), insert],
        "SELECT label_set_id FROM (SELECT 'c~derived' AS namespace,"
        f" arrayJoin({[i for i, _, _ in sets]!r}) AS label_set_id) WHERE {term}"
        " ORDER BY label_set_id",
        params,
    )
    assert [int(r["label_set_id"]) for r in read] == [1, 2]


async def test_unread_sets_serve_no_shadow_and_keep_the_removal_part(world: Any) -> None:
    """A read under a scope whose sets could not be read renders the condition it rendered
    before the scope said so, and keys a cache alike: only a caller that keeps the
    readable sets (an erasure's plan) reads `shadows_unread`."""
    world.sets.fail = True
    held = LabelScope(targets=("c",), unheld={"c": ("e1#0",)})
    scope = await namespace_labels._with_shadows(ORG, held)
    assert scope == replace(held, shadows_unread=True) and scope.shadows == {}
    read: dict[str, Any] = {}
    before: dict[str, Any] = {}
    assert label_scope.namespaces_sql(scope, read) == label_scope.namespaces_sql(held, before)
    assert read == before and scope.cache_key == held.cache_key


async def test_an_org_wide_or_reserved_scope_reads_no_set(world: Any) -> None:
    for targets in (None, ("acl-0123456789abcdef01234567",)):
        scope = LabelScope(targets=targets)
        assert await namespace_labels._with_shadows(ORG, scope) is scope
    assert world.sets.asked == []


async def test_an_unverifiable_reach_holds_nothing(world: Any, monkeypatch: Any) -> None:
    async def unverified(org: str, name: str, role: Any = None) -> None:
        return None

    noted: list[bool] = []
    monkeypatch.setattr(authz, "row_reach", unverified)
    monkeypatch.setattr(
        "server.auth.fail_closed.note_answered_unverified", lambda: noted.append(True)
    )
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {} and noted and scope.shadows_unread


@pytest.mark.usefixtures("gate_checks")
async def test_a_reach_unverified_earlier_in_the_request_leaves_the_scope_unread(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is asked once a request: a later scope naming a namespace whose answer
    could not be verified is not whole either, and hears that it could not, though it asks
    the gate nothing."""
    asked: list[str] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        asked.append(name)
        return None if name == "r2" else name == "r1"

    monkeypatch.setattr(authz, "row_reach", row_reach)
    assert await namespace_labels._admission(ORG, {"r2"}) == _admitted(unverified=True)
    scope, heard = await fail_closed.noting_unverified(
        namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    )
    assert asked == ["r2", "r1"]
    assert scope.shadows == {"c~derived": (R1,)} and scope.shadows_unread and heard


@pytest.mark.usefixtures("gate_checks")
async def test_scopes_built_at_once_share_the_gate_s_check_of_a_namespace(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two scopes of a request built at the same time ask the gate once per namespace, one
    awaiting the other's check, and each hears that a check it awaited could not verify."""
    asked: list[str] = []
    release = asyncio.Event()

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        asked.append(name)
        if len(asked) == 3:  # every check is in flight
            release.set()
        await release.wait()
        return None if name == "r2" else name == "r1"

    monkeypatch.setattr(authz, "row_reach", row_reach)
    async with asyncio.timeout(5):
        first, second = await asyncio.gather(
            fail_closed.noting_unverified(namespace_labels._admission(ORG, {"r1", "r2"})),
            fail_closed.noting_unverified(namespace_labels._admission(ORG, {"r2", "r3"})),
        )
    assert sorted(asked) == ["r1", "r2", "r3"]
    assert first == (_admitted("r1#0", unverified=True), True)
    assert second == (_admitted(unverified=True), True)


@pytest.mark.usefixtures("gate_checks")
async def test_a_check_that_raises_fails_each_scope_awaiting_it_and_is_asked_again(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every scope of a burst awaiting a check that raises raises as it would have alone,
    and the failure is no answer for a later scope: that one asks the gate again."""
    asked: list[str] = []
    down = True

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        await asyncio.sleep(0)
        if down:
            raise RuntimeError("grants unreadable")
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    burst = await asyncio.gather(
        *(namespace_labels._admission(ORG, {"r1"}) for _ in range(3)), return_exceptions=True
    )
    assert [type(answer) for answer in burst] == [RuntimeError] * 3
    assert asked == ["r1"]
    down = False
    assert await namespace_labels._admission(ORG, {"r1"}) == _admitted("r1#0")
    assert asked == ["r1", "r1"]


@pytest.mark.usefixtures("gate_checks")
async def test_a_scope_that_stops_waiting_leaves_the_check_to_the_scope_still_awaiting_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leg cut at its deadline does not cancel the check another scope awaits: that scope
    gets the gate's answer, from the one check."""
    asked: list[str] = []
    asking, release = asyncio.Event(), asyncio.Event()

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        asking.set()
        await release.wait()
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    cut = asyncio.ensure_future(namespace_labels._admission(ORG, {"r1"}))
    kept = asyncio.ensure_future(namespace_labels._admission(ORG, {"r1"}))
    await asyncio.wait_for(asking.wait(), 5)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    release.set()
    assert await kept == _admitted("r1#0")
    assert asked == ["r1"]


@pytest.mark.usefixtures("gate_checks")
async def test_a_check_no_scope_awaits_any_longer_is_cancelled_and_asked_again(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check the request no longer waits for sends nothing more, and a later scope asks
    the gate again rather than take the cancelled check for its answer."""
    asked: list[str] = []
    stopped: list[str] = []
    asking, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        asking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopped.append(name)
            cancelled.set()
            raise
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    cut = asyncio.ensure_future(namespace_labels._admission(ORG, {"r1"}))
    await asyncio.wait_for(asking.wait(), 5)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    await asyncio.wait_for(cancelled.wait(), 5)
    release.set()
    assert await namespace_labels._admission(ORG, {"r1"}) == _admitted("r1#0")
    assert asked == ["r1", "r1"] and stopped == ["r1"]


@pytest.mark.usefixtures("gate_checks")
async def test_a_scope_asking_while_a_check_is_being_cancelled_asks_the_gate_again(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check its last scope cancelled may still be unwinding when another scope asks: that
    scope starts a check of its own rather than join one that ends cancelled."""
    asked: list[str] = []
    asking, release, stopping, finish, unwound = (asyncio.Event() for _ in range(5))

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        asking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopping.set()
            await finish.wait()
            unwound.set()
            raise
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    cut = asyncio.ensure_future(namespace_labels._admission(ORG, {"r1"}))
    await asyncio.wait_for(asking.wait(), 5)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    await asyncio.wait_for(stopping.wait(), 5)
    release.set()
    async with asyncio.timeout(5):
        assert await namespace_labels._admission(ORG, {"r1"}) == _admitted("r1#0")
    finish.set()
    await asyncio.wait_for(unwound.wait(), 5)
    assert asked == ["r1", "r1"]


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.usefixtures("gate_checks")
async def test_a_scope_whose_other_check_raises_leaves_its_checks_to_the_scopes_awaiting_them(
    world: Any, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """A scope stops waiting when one of its checks raises. Its check of r2 runs on for
    another scope awaiting it, which takes the answer of that one check, and with no other
    scope awaiting it is cancelled."""
    asked: list[str] = []
    stopped: list[str] = []
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        if name == "r1":
            await started.wait()
            raise RuntimeError("grants unreadable")
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopped.append(name)
            cancelled.set()
            raise
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    async with asyncio.timeout(5):
        other = asyncio.create_task(namespace_labels._admission(ORG, {"r2"})) if shared else None
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            await namespace_labels._admission(ORG, {"r1", "r2"})
        if other is None:
            await cancelled.wait()
        release.set()
        if other is not None:
            assert await other == _admitted("r2#0")
    assert sorted(asked) == ["r1", "r2"]
    assert stopped == ([] if shared else ["r2"])


async def test_a_request_s_scopes_take_turns_on_one_set_of_gate_check_slots(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks of a request's scopes run in the request's slots, whichever scope started
    them: scopes built at the same time ask the gate about no more namespaces at once than
    one scope may."""
    running = peak = 0

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_GATE_CHECKS_AT_ONCE", 2)
    token = namespace_labels.reach_memo.set(namespace_labels.GateChecks())
    try:
        async with asyncio.timeout(5):
            answers = await asyncio.gather(
                namespace_labels._admission(ORG, {"r1", "r2"}),
                namespace_labels._admission(ORG, {"r3"}),
            )
    finally:
        namespace_labels.reach_memo.reset(token)
    assert answers == [
        _admitted("r1#0", "r2#0"),
        _admitted("r3#0"),
    ]
    assert peak == 2


async def test_a_check_runs_outside_the_asking_scope_s_clickhouse_blocks(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another leg's scope may await the check, so the blocks of the leg that asked stay out
    of it: its statements are not sent as reads the asking leg's cut stops."""
    from server.core import ch

    sent: list[dict[str, Any]] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        sent.append(ch.statement_settings("SELECT 1"))
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    with ch.stops_when_cut():
        assert await namespace_labels._admission(ORG, {"r1"}) == _admitted("r1#0")
        assert ch.statement_settings("SELECT 1")["readonly"] == 2
    assert ["readonly" in settings for settings in sent] == [False]


@pytest.mark.usefixtures("gate_checks")
async def test_scopes_reading_under_two_reaches_at_once_each_ask_the_gate(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check is shared only by scopes asking the same question: a scope reading under
    another reach at the same time is answered for its own."""
    asked: list[str] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        bound = reach.current()
        assert bound is not None
        asked.append(bound.person)
        await asyncio.sleep(0)
        return bound.person == "ann"

    async def admitted_as(person: str) -> tuple[AdmitContext, bool, frozenset[str]]:
        with reach.rebound(reach.Reach(org=ORG, person=person)):
            return await namespace_labels._admission(ORG, {"r1"})

    monkeypatch.setattr(authz, "row_reach", row_reach)
    ann, bob = await asyncio.gather(admitted_as("ann"), admitted_as("bob"))
    assert ann == _admitted("r1#0") and bob == _admitted()
    assert sorted(asked) == ["ann", "bob"]


@pytest.mark.parametrize(
    ("scope", "ordered"),
    [
        (LabelScope(targets=("c",)), False),
        (_scope((R1,)), True),
        # A capped shadow with no set loaded is still read, by its SQL term.
        (_scope((), capped=frozenset({"c~derived"})), True),
    ],
)
async def test_a_keyed_read_and_a_bulk_read_pick_one_row_of_a_key_in_both_names(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, ordered: bool
) -> None:
    """A key the target and a shadow the request reads both hold: memory.get and
    memory.bulk_get each answer one row, picked by the same order (a served row before a
    retired or proposed one, then the newest), as the Postgres authority picks it."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    sent: list[str] = []

    async def lookup(ch: Any, sql: str, params: Any, **kw: Any) -> None:
        sent.append(sql)

    async def current(org: str, targets: Any) -> LabelScope:
        return scope

    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    monkeypatch.setattr(reads, "_point_lookup", lookup)
    monkeypatch.setattr(label_scope, "scope", current)
    identity = reads.Identity(org=ORG, namespace="c", agent="a", user_id="-", session_id="-")
    await reads.get_by_key(identity, "k", scope=WHOLE_NAMESPACE, ch=object())  # type: ignore[arg-type]
    located, _ = reads._keys_locate(
        identity,
        ["k"],
        label=scope,
        scope=WHOLE_NAMESPACE,
        strong=False,
        exclude_high_sensitivity=False,
        columns="memory_key",
    )
    assert (f"ORDER BY {reads.WILDCARD_KEY_ORDER}" in sent[0]) is ordered
    one_per_key = f"ORDER BY memory_key ASC, {reads.WILDCARD_KEY_ORDER} LIMIT 1 BY memory_key"
    assert (one_per_key in located) is ordered


async def test_a_count_of_an_answer_withholds_the_sets_naming_its_cut_the_token_cannot_read(
    world: Any, gate_checks: namespace_labels.GateChecks
) -> None:
    """An answer's token reads `r1` alone; `r2` is a namespace of the answer's cut, which
    its asker reads and its audience does not, so the gate refuses it to the token. Judged
    for the asker (`judged_for_asker`), a set naming `r1` and `r2` is withheld: the asker
    holds it and the token does not. A set naming a namespace outside the cut is not, the
    asker reading it or not, nor is the set the token reads; outside such a count nothing
    is withheld, and the count's scopes and gate checks are its own. Fails when a row
    labelled with the cut goes uncounted, a row the asker may not read is counted, or a
    scope judged for the asker reaches the request's reads."""
    world.reads = {"r1"}
    r13 = 13  # {r1, r3}: r3 is in no cut
    held = (
        ShadowSet(R1, ("r1#0",)),
        ShadowSet(R12, ("r1#0", "r2#0")),
        ShadowSet(r13, ("r1#0", "r3#0")),
    )
    world.sets.held["c~derived"] = ShadowSets(held)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1,)} and scope.withhold == {}
    with namespace_labels.judged_for_asker(("r2",)):
        assert namespace_labels.reach_memo.get() is not gate_checks, "checks of its own"
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.shadows == {"c~derived": (R1,)}
        assert scope.withhold == {"c~derived": (R12,)} and not scope.uncounted
        assert world.facts_asked[-1] == ["r1", "r2"], "the cut's entry read with the held one"
    assert namespace_labels.reach_memo.get() is gate_checks
    with namespace_labels.judged_for_asker(("r4",)):
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
        assert scope.shadows == {"c~derived": (R1,)} and scope.withhold == {}


async def test_a_count_of_an_answer_that_cannot_read_its_cuts_incarnations_withholds_nothing(
    world: Any, gate_checks: namespace_labels.GateChecks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Judged for the asker, a set naming `r1` and `r2`, a namespace of the answer's cut,
    is withheld only at `r2`'s current incarnation, read beside the request's own
    (`_admission`). When that read fails, the label state is unread: the scope serves no
    shadow row, withholds no set and says so (`shadows_unread`), as for any label state it
    cannot read. Fails when the failure escapes the scope, so the count beside a page fails
    the read it runs for, or when a set is withheld on an entry no read confirmed."""
    world.reads = {"r1"}

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        world.facts_asked.append(list(names))
        if "r2" in names:
            raise namespace_labels.LabelStateUnavailable()
        return {n: NamespaceLabelFacts() for n in names}

    monkeypatch.setattr(namespace_labels, "facts", facts)
    with namespace_labels.judged_for_asker(("r2",)):
        scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.withhold == {} and scope.shadows_unread
    assert scope.shadows == {} and not scope.uncounted
    assert world.facts_asked == [["r1", "r2"]], "the request's entries and the asker's at once"


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "a gate check unverified"])
async def test_the_counts_of_one_search_judge_its_label_scope_for_the_asker_once(
    world: Any, monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    """Under `counts_share_scopes`, the counts beside the legs of one search, run at once,
    take the scope judged for the asker in turn (`shared_scope`): the first builds it,
    asking the gate of each label namespace and reading their incarnations once, and the
    second takes it from the memo they share; a count of another cut builds its own, and
    outside the block each count builds its own. Where the gate could not verify `r2`, the
    scope is noted unverified for each count that takes it, the one that took it from the
    memo too, and none of it reaches the request. Fails when the legs of one search ask the
    gate or read incarnations again, when one cut's scope is taken for another's, or when a
    count takes an unverified scope as verified."""
    asked: list[str] = []
    gate = authz.row_reach

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        asked.append(name)
        await asyncio.sleep(0.01)  # the second count asks while the first builds
        return None if name == "r2" and not verified else await gate(org, name, role)

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    auth = SimpleNamespace()
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    namespace_labels.scope_memo.set(None)
    request_work.begin()

    async def count(cut: tuple[str, ...]) -> tuple[LabelScope, bool]:
        with namespace_labels.judged_for_asker(cut):
            return await fail_closed.noting_unverified(
                namespace_labels.shared_scope(ORG, ["c"]), apart=True
            )

    with namespace_labels.counts_share_scopes():
        (first, first_unverified), (second, second_unverified) = await asyncio.gather(
            count(("r2",)), count(("r2",))
        )
        assert asked == ["r1", "r2"] and world.facts_asked == [["r1", "r2"]]
        assert second is first and first.withhold == {"c~derived": (R12,)}
        assert first.shadows_unread is not verified
        assert first_unverified is second_unverified is (not verified)
        other, _ = await count(("r4",))
        assert other.withhold == {} and asked == ["r1", "r2", "r1", "r2"]
    assert not fail_closed.answered_unverified()
    asked.clear()
    await asyncio.gather(count(("r2",)), count(("r2",)))
    assert sorted(asked) == ["r1", "r1", "r2", "r2"], "no shared memo outside the block"


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "a removal unverified"])
async def test_the_counts_of_one_search_build_the_tokens_scope_of_the_cut_once(
    world: Any, monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    """The counts of the answer's cut beside the vector and word legs of one search each
    read apart from the request (`scopes_apart`). Under `counts_share_scopes` they take
    the token's own scope over the cut in turn (`shared_scope`): the first builds it,
    asking the gate and reading incarnations once, and the second takes it from the memo
    they share, which no count judged for the asker takes. A check the build could not
    verify and the scope does not record, here the gate's check of a lapsed removal entry
    (`_scope`), is noted for the count that took the scope from the memo too. Fails when
    the counts of one search build the token's scope of the cut twice, when a scope judged
    for the asker is taken for it, or when a count takes as verified a scope whose build
    heard a check it could not verify."""
    built: list[Any] = []
    asked: list[str] = []
    gate = authz.row_reach

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        asked.append(name)
        return await gate(org, name, role)

    async def removals_checked(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        built.append(namespace_labels._asker_cut.get())
        await asyncio.sleep(0.01)  # the second count asks while the first builds
        if not verified:
            fail_closed.note_answered_unverified()
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    auth = SimpleNamespace()
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_scope", removals_checked)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    namespace_labels.scope_memo.set(None)
    request_work.begin()

    async def count() -> tuple[LabelScope, bool]:
        with namespace_labels.scopes_apart():
            return await fail_closed.noting_unverified(
                namespace_labels.shared_scope(ORG, ["c"]), apart=True
            )

    with namespace_labels.counts_share_scopes():
        (first, first_unverified), (second, second_unverified) = await asyncio.gather(
            count(), count()
        )
        assert second is first and built == [None]
        assert asked == ["r1", "r2"] and world.facts_asked == [["r1"]]
        assert first_unverified is second_unverified is (not verified)
        with namespace_labels.judged_for_asker(("r2",)):
            await fail_closed.noting_unverified(
                namespace_labels.shared_scope(ORG, ["c"]), apart=True
            )
        assert built == [None, frozenset({"r2"})], "a scope judged for the asker is its own"
    assert not fail_closed.answered_unverified()
    built.clear()
    await asyncio.gather(count(), count())
    assert built == [None, None], "no shared memo outside the block"
