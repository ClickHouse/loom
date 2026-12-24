"""Which shadow rows a request reads (`label_scope`, `namespace_labels._with_shadows`): a
label set is readable when the request holds every entry of it at the namespace's current
incarnation, its rows are served under the target's name, and a scope that cannot read
the sets serves none of them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels, reach
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, _OrgState
from server.core import label_scope
from server.core.label_scope import AdmitContext, LabelScope
from server.memory.api.models_crud import MemorySetOutput

ORG = "acme"
R1, R12 = 11, 12  # the ids of the sets {r1} and {r1, r2}


def _ctx(*entries: str) -> AdmitContext:
    return AdmitContext(frozenset(entries))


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
    label_scope.pg_namespaces(_scope(ids), args)
    assert list(ids) in args


def test_withheld_sql_is_false_without_an_audience_cut() -> None:
    params: dict[str, Any] = {}
    assert label_scope.withheld_sql(_scope((R1,)), params) == "0"
    assert params == {}


@pytest.mark.parametrize(("count", "bound"), [(1, True), (1_001, False)])
def test_withheld_sql_names_the_sets_only_the_caller_reads(count: int, bound: bool) -> None:
    ids = tuple(range(100, 100 + count))
    scope = _scope((R1,), withhold={"c~derived": ids}, caller_admit=_ctx("r1#0", "r2#0"))
    params: dict[str, Any] = {}
    sql = label_scope.withheld_sql(scope, params)
    assert params["lw_s0"] == "c~derived"
    assert ("lw_i0" in params) is bound
    if not bound:
        assert "NOT arrayAll" in sql
        assert params["lw_i0_a"] == ["r1#0", "r2#0"] and params["lw_i0_r"] == ["r1#0"]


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
    scope = label_scope.without_shadows(_scope((R1,), withhold={"c~derived": (R12,)}))
    assert scope.shadows == {} and scope.withhold == {}
    params: dict[str, Any] = {}
    assert label_scope.namespaces_sql(scope, params) == "(namespace = {ls_t0:String})"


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


def test_a_model_is_copied_only_where_it_changes() -> None:
    out = MemorySetOutput(version=1, namespace="c~derived", memory_key="k")
    shown = label_scope.present_answer(out, ["c~derived"])
    assert (shown.namespace, out.namespace) == ("c", "c~derived")
    kept = MemorySetOutput(version=1, namespace="c", memory_key="k")
    assert label_scope.present_answer(kept, ["c~derived"]) is kept
    assert label_scope.present_answer(out, []) is out


# --- the loader -----------------------------------------------------------------------


class _Sets:
    def __init__(self, held: dict[str, Any]) -> None:
        self.held, self.asked, self.fail = held, [], False

    async def __call__(self, org: str, shadows: Any) -> dict[str, Any]:
        self.asked.append(list(shadows))
        if self.fail:
            raise RuntimeError("replica down")
        return {s: tuple(ShadowSet(*x) for x in self.held.get(s, ())) for s in shadows}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    sets = _Sets({"c~derived": ((R1, ("r1#0",)), (R12, ("r1#0", "r2#0")))})
    w = SimpleNamespace(sets=sets, reads={"r1"}, bound=None, audience_reads={"r1"})

    async def claims_reach(auth: Any, org: str, name: str, role: Any = None) -> bool | None:
        return name in w.reads

    async def state(org: str) -> _OrgState:
        return _OrgState(
            facts={}, labelled=frozenset(), incarnations={}, default_labels={}, working=frozenset()
        )

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def audience_allows(org: str, names: Any, audience: Any) -> frozenset[str]:
        return frozenset(set(names) & w.audience_reads)

    monkeypatch.setattr(namespace_labels, "shadow_sets", sets)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(reach, "current", lambda: w.bound)
    monkeypatch.setattr(reach, "audience_allows", audience_allows)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: SimpleNamespace())
    return w


async def test_the_sets_of_every_entry_the_caller_reads_are_let_in(world: Any) -> None:
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1,)} and scope.withhold == {}
    assert scope.allowed == frozenset({"r1#0"})
    world.reads = {"r1", "r2"}
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1, R12)}


async def test_withhold_holds_the_sets_only_the_caller_reads_under_an_audience(
    world: Any,
) -> None:
    world.reads = {"r1", "r2"}
    world.bound = SimpleNamespace(narrowed=True, audience=SimpleNamespace(kind="group"))
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {"c~derived": (R1,)}
    assert scope.withhold == {"c~derived": (R12,)}
    assert scope.caller_admit == _ctx("r1#0", "r2#0")
    world.reads = {"r1"}  # a set the caller cannot read is withheld from nobody
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.withhold == {}


async def test_unread_sets_serve_no_shadow_and_keep_the_removal_part(world: Any) -> None:
    world.sets.fail = True
    held = LabelScope(targets=("c",), unheld={"c": ("e1#0",)})
    scope = await namespace_labels._with_shadows(ORG, held)
    assert scope is held and scope.shadows == {}


async def test_an_org_wide_or_reserved_scope_reads_no_set(world: Any) -> None:
    for targets in (None, ("acl-0123456789abcdef01234567",)):
        scope = LabelScope(targets=targets)
        assert await namespace_labels._with_shadows(ORG, scope) is scope
    assert world.sets.asked == []


async def test_an_unverifiable_reach_holds_nothing(world: Any, monkeypatch: Any) -> None:
    async def unverified(auth: Any, org: str, name: str, role: Any = None) -> None:
        return None

    noted: list[bool] = []
    monkeypatch.setattr(authz, "claims_reach", unverified)
    monkeypatch.setattr(
        "server.auth.fail_closed.note_answered_unverified", lambda: noted.append(True)
    )
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))
    assert scope.shadows == {} and noted
