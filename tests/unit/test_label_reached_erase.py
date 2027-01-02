"""An erasure of a label namespace reaches the rows other namespaces hold labelled with it or
carrying a removal entry naming it, at every earlier incarnation, and erases those its
requester's plan admits, counting the rest.

A defect this fails on: a reach that misses an earlier incarnation or takes a later one, a
plan that admits a namespace its requester does not administer or a set it cannot read, or
leaves out one whose admin check could not be read or a set its label scope could not read
whole, a step that erases a row outside its plan or forgets its documents, deletes a key's
reached version and leaves an older one to be served again, keeps a reached older version of
a document whose latest version stays or the mark episodes stamped with that version's
label, runs its ClickHouse deletes before the Postgres heads', deletes a thread whole for
its title, marks its Postgres half in the ledger row, decides what it takes from a read that
is not sequentially consistent, drops a held document with no wait row, a release that takes
a version written during the hold, or a request that starts a saga an older build would
complete without the step.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, namespace_labels
from server.auth import context as auth_context
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets
from server.core import content_directory, instances, label_scope, naming, pg
from server.core.errors import BackendUnavailableError, OverloadedError
from server.core.label_scope import LabelScope
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers, hold_waits, label_reach, saga_steps
from server.erasure.store import steps_labels
from server.erasure.store.steps_labels import ReachedDocument
from server.knowledge.app import legal_holds, mark_writes
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.marks import PartChange
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity
from server.memory.app import derived_erasure, labels, projection_failures
from server.memory.app.labels import Reached
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import label_sets
from server.operations.base import Role
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE

BEFORE = 50
# The real read of a taken version's vector copies, which `versions_taken` replaces.
_VERSIONS_WITH_VECTORS = steps_labels.versions_with_vectors


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The label state: sets and removal entries naming `r` at incarnations 5 and 60 (an
    erasure at 50 reaches the first only), and the bound each read took."""
    state: dict[str, Any] = {"reads": []}
    sets = [("c~derived", 7, 5), ("c~derived", 8, 60), ("d~derived", 9, 5)]
    entries = [("d", "r#5:everyone"), ("e", "r#60:public")]

    async def sets_naming(org: str, names: Any, shadows: Any, before: int) -> Any:
        state["reads"].append((list(names), list(shadows), before))
        return [(s, i) for s, i, inc in sets if inc < before and s not in shadows]

    async def entries_naming(org: str, names: Any, before: int) -> Any:
        return [(t, e) for t, e in entries if int(e.split("#")[1].split(":")[0]) < before]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_sets, "sets_naming", sets_naming)
    monkeypatch.setattr(label_sets, "entries_naming", entries_naming)
    return state


async def test_the_reach_takes_every_earlier_incarnation_and_never_the_erased_names(
    stored: dict[str, Any],
) -> None:
    reached = await labels.label_reached_rows("acme", ["r"], before=BEFORE)
    assert reached == {
        "c~derived": Reached((7,), ()),
        "d": Reached((), ("r#5:everyone",)),
        "d~derived": Reached((9,), ("r#5:everyone",)),
    }
    assert stored["reads"] == [(["r"], ["r~derived"], BEFORE)]


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A namespace admin of `c` and `d` with no org-wide view, whose label scope reads set
    7 of c's shadow and none of d's, and whose admin check of each namespace of `unread`
    could not be read."""
    who: dict[str, Any] = {
        "admin_of": {"c", "d"},
        "unread": set(),
        "org_wide": False,
        "auth": object(),
    }

    async def row_reach(org: str, ns: str, role: Any) -> bool | None:
        assert role == Role.ADMIN
        return None if ns in who["unread"] else ns in who["admin_of"]

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(targets), shadows={"c~derived": (7, 11)})

    monkeypatch.setattr(auth_context, "current_auth", lambda: who["auth"])
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: who["org_wide"])
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "scope", scope)
    return who


REACHED = {
    "c~derived": Reached((7, 8), ()),
    "d": Reached((), ("r#5:everyone",)),
    "d~derived": Reached((9,), ("r#5:everyone",)),
    "e": Reached((), ("r#5:everyone",)),
}


@pytest.mark.parametrize("org_wide, auth", [(True, object()), (False, None)])
async def test_an_org_admin_or_auth_off_erases_every_reached_row(
    caller: dict[str, Any], org_wide: bool, auth: Any
) -> None:
    caller.update(org_wide=org_wide, auth=auth)
    assert await labels.reach_plan("acme", REACHED) == {"label_reach": "org"}


async def test_a_namespace_admin_erases_only_what_it_administers_and_reads(
    caller: dict[str, Any],
) -> None:
    plan = await labels.reach_plan("acme", REACHED)
    # c's shadow: the reached set it reads; d: its unlabelled rows; d's shadow: no set it
    # reads; e: not administered.
    assert plan == {"label_reach": {"c~derived": [7], "d": [0], "d~derived": []}}


@pytest.mark.parametrize("unread", ["d", "e"])
async def test_an_admin_check_that_could_not_be_read_refuses_the_erasure(
    stored: dict[str, Any], caller: dict[str, Any], monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """The saga keeps its plan for every run and replay: a target whose admin check could
    not be read, one the caller administers or not, refuses a retryable 503 before any
    saga starts, never a plan that leaves its rows out as outside the caller's scope."""

    async def fleet_at_cached(migration: int) -> bool:
        return True

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    caller["unread"] = {unread}
    with pytest.raises(BackendUnavailableError) as refused:
        await labels.reach_plan("acme", REACHED)
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retryable"]) == ("grants_unread", True)
    assert refused.value.message == labels.REACH_PLAN_UNREAD_TEXT
    with pytest.raises(BackendUnavailableError):
        await label_reach.plan_detail("acme", ["r"])


@pytest.mark.parametrize("via", ["erasure.request", "erase_namespace"])
async def test_a_refused_plan_starts_no_saga(
    stored: dict[str, Any], caller: dict[str, Any], monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """A namespace scope of `erasure.request`, and the erasure of a deleted namespace, read
    the plan before `begin_erasure`: a plan that refuses leaves no request row and starts
    no saga."""
    begun: list[Any] = []

    async def begin_erasure(input: Any, **_: Any) -> None:
        begun.append(input)

    async def admin_of_scope(input: Any) -> bool:
        return True

    async def no_holds(*_: Any) -> None:
        return None

    async def fleet_at_cached(migration: int) -> bool:
        return True

    monkeypatch.setattr(handlers, "begin_erasure", begin_erasure)
    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", admin_of_scope)
    monkeypatch.setattr(authz, "is_platform_admin", lambda auth: False)
    monkeypatch.setattr(hold_waits, "require_holds_rollout", no_holds)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    caller["unread"] = {"d"}
    with pytest.raises(BackendUnavailableError) as refused:
        if via == "erasure.request":
            request = ErasureRequestInput(
                org="acme", scope_type="namespace", scope_value="r", requester="admin"
            )
            await handlers.handle_erasure_request(request)
        else:
            await handlers.erase_namespace("acme", "r", requester="admin")
    assert refused.value.to_detail()["reason"] == "grants_unread"
    assert begun == []


@pytest.fixture
def loaded(caller: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The caller's label scope from the loader itself (`namespace_labels._with_shadows`):
    c's shadow holds set 7 naming `r1` and set 8 naming `r2`, both of which the caller
    reads, unless the sets cannot be read (`fail`) or the gate cannot verify a namespace of
    `unverified`."""
    world: dict[str, Any] = {"fail": False, "unverified": set()}

    async def row_reach(org: str, ns: str, role: Any = Role.VIEWER) -> bool | None:
        if role == Role.ADMIN:
            return None if ns in caller["unread"] else ns in caller["admin_of"]
        return None if ns in world["unverified"] else ns in {"r1", "r2"}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        if world["fail"]:
            raise RuntimeError("replica down")
        held = {"c~derived": ShadowSets((ShadowSet(7, ("r1#0",)), ShadowSet(8, ("r2#0",))))}
        return {s: held.get(s, ShadowSets()) for s in shadows}

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def scope(org: str, targets: Any) -> LabelScope:
        return await namespace_labels._with_shadows(org, LabelScope(targets=tuple(targets)))

    async def fleet_at_cached(migration: int) -> bool:
        return True

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    return world


async def test_a_whole_scope_plans_every_set_the_caller_reads(loaded: dict[str, Any]) -> None:
    plan = await labels.reach_plan("acme", {"c~derived": Reached((7, 8), ())})
    assert plan == {"label_reach": {"c~derived": [7, 8]}}


@pytest.mark.parametrize("unread", ["sets", "grant"])
async def test_a_reached_shadow_whose_scope_is_not_whole_refuses_the_erasure(
    stored: dict[str, Any], loaded: dict[str, Any], unread: str
) -> None:
    """The label sets of a reached shadow, or the grant of a namespace a set names, that
    cannot be read hide sets from a read's scope: the plan would keep that shadow's rows
    as outside the caller's scope for every run and replay of the saga. It refuses a
    retryable 503 before any saga starts instead, naming no namespace."""
    if unread == "sets":
        loaded["fail"] = True
    else:
        loaded["unverified"] = {"r2"}
    with pytest.raises(BackendUnavailableError) as refused:
        await labels.reach_plan("acme", {"c~derived": Reached((7, 8), ())})
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retryable"]) == ("grants_unread", True)
    assert refused.value.message == labels.REACH_PLAN_UNREAD_TEXT
    # The request row's detail is never built, so no erasure is recorded.
    with pytest.raises(BackendUnavailableError):
        await label_reach.plan_detail("acme", ["r"])


async def test_a_target_an_entry_reaches_brings_its_shadow_and_so_its_scope_check(
    stored: dict[str, Any], loaded: dict[str, Any]
) -> None:
    """A removal entry reaches a target together with its shadow (`label_reached_rows`), so
    a label scope that is not whole refuses a plan that reaches the target's own rows too."""
    loaded["fail"] = True
    reached = await labels.label_reached_rows("acme", ["r"], before=BEFORE)
    of_d = {n: r for n, r in reached.items() if naming.target_of(n) == "d"}
    assert of_d.keys() == {"d", "d~derived"}
    with pytest.raises(BackendUnavailableError) as refused:
        await labels.reach_plan("acme", of_d)
    assert refused.value.to_detail()["reason"] == "grants_unread"


async def test_a_plan_holds_at_most_the_removal_bound_of_ids(
    caller: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "label_removals_max", 1)
    plan = await labels.reach_plan("acme", REACHED)
    assert sum(len(ids) for ids in plan["label_reach"].values()) == 1


@pytest.mark.parametrize("ready", [True, False])
async def test_a_plan_that_reaches_a_row_waits_for_every_build_to_run_the_step(
    stored: dict[str, Any], caller: dict[str, Any], monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    async def fleet_at_cached(migration: int) -> bool:
        # The build that takes a shadow's reached turns; it runs the step and takes the
        # shadow's episodes too.
        assert migration == label_scope.LABEL_REACH_TURNS_MIGRATION
        return ready

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    caller["org_wide"] = True
    if not ready:
        with pytest.raises(OverloadedError) as refused:
            await label_reach.plan_detail("acme", ["r"])
        detail = refused.value.to_detail()
        assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
        # A scope whose names label nothing runs at once.
        assert await label_reach.plan_detail("acme", ["r~derived"]) == ""
        return
    assert json.loads(await label_reach.plan_detail("acme", ["r"])) == {"label_reach": "org"}


def test_the_step_waits_for_the_build_that_takes_a_shadows_turns() -> None:
    """The plan's gate names the migration of the build that takes the turns a capture
    stored apart, a later one than the build that labels a shadow's episodes, itself later
    than the build that first ran the step."""
    migrations = Path(__file__).parents[2] / "schemas" / "migrations"
    (named,) = migrations.glob(f"{label_scope.LABEL_REACH_TURNS_MIGRATION}_*.sql")
    assert named.name.endswith("_label_reach_turns_gate.sql")
    (episodes,) = migrations.glob("*_document_mark_labels.sql")
    assert (
        label_scope.LABEL_REACH_TURNS_MIGRATION
        > int(episodes.name.split("_", 1)[0])
        > label_scope.DERIVED_LABEL_MIGRATION
    )


class _Keys:
    """The key reads of `steps_labels`: each family's whole keys, by its head table, and
    the newest reached thread versions (`threads`), with the rows it inserts."""

    def __init__(self, whole: dict[str, list[tuple[str, ...]]], order: list[str]) -> None:
        self.whole = whole
        self.order = order
        self.threads: list[dict[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        if f"FROM {steps_labels.THREADS} FINAL" in sql:
            after = [t for t in self.threads if t["thread_id"] > params["after"]]
            return after[: params["limit"]]
        head = re.search(r"WHERE k IN \(SELECT .*? FROM (\S+) ", sql)
        assert head, sql
        return [{"k": k} for k in self.whole.get(head.group(1), [])]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.append((table, rows))
        self.order.append(f"insert:{table}")


# c's shadow: a document taken whole, one taken whole that a hold keeps, and one whose
# latest version stays, which loses its reached version 1 alone.
_DOCS = [
    ReachedDocument("doc-1", True, (2, 3)),
    ReachedDocument("doc-held", True, (4,)),
    ReachedDocument("doc-old", False, (1,)),
]


async def _no_entries(org: str, namespaces: Any = None) -> list[content_directory.Entry]:
    return []


@pytest.fixture
def erased(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The step over fakes: what it deletes, sends to the document steps, keeps for a hold
    and counts, in the order it does them."""
    seen: dict[str, Any] = {
        "deletes": [],
        "docs": [],
        "versions": [],
        "waits": [],
        "outside": [],
        "purged": [],
        "chunks_purged": [],
        "order": [],
        "held": {"doc-held": (3,)},
        "hold_reads": [],
        "stored": {},
        "orphans": [],
        "episodes_deleted": [],
        "drafts": {},
        "turns": {},
        "targets": [],
        "held_turns": {},
    }
    seen["keys"] = _Keys({}, seen["order"])

    async def reached_turns(org: str, ns: str, *_: Any, target: Any) -> dict[str, Any]:
        seen["order"].append(f"turns:{ns}")
        seen["targets"].append((ns, target))
        return dict(seen["turns"])

    async def held_link_turns(org: str, ns: str) -> dict[str, frozenset[str] | None]:
        seen["order"].append(f"held:{ns}")
        return dict(seen["held_turns"])

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        seen["before"] = before
        return {"c~derived": Reached((7, 8), ()), "d": Reached((), ("r#5:everyone",))}

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        seen["deletes"].append((table, scope_where, params))
        seen["order"].append(table)
        return 1

    async def documents(org: str, ns: str, *_: Any) -> list[ReachedDocument]:
        return list(_DOCS) if ns == "c~derived" else []

    async def run_page(org: str, ns: str, docs: Any, *, erasure_id: str) -> list[str]:
        seen["docs"].append((ns, list(docs)))
        seen["order"].append("documents")
        return [d for d in docs if d in seen["held"]]

    async def stored_versions(org: str, ns: str, uris: Any) -> dict[str, frozenset[int]]:
        read = {d.uri: d.versions for d in _DOCS}
        return {u: frozenset(seen["stored"].get(u, read.get(u, ()))) for u in uris}

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        seen["hold_reads"].append(list(uris))
        return {u: seen["held"][u] for u in uris if u in seen["held"]}

    async def record_waits(
        org: str, ns: str, erasure_id: str, scope_type: str, held: Any, **kw: Any
    ) -> int:
        if held:
            seen["waits"].append((ns, scope_type, dict(held), kw["decision_keys"], kw["reference"]))
        return len(held)

    async def erase_versions(org: str, erasure_id: str, ns: str, versions: Any) -> int:
        if versions:
            seen["versions"].append((ns, dict(versions)))
        return sum(map(len, versions.values()))

    async def count_outside(
        org: str, ns: str, sets: Any, entries: Any, admitted: Any, *, waiting: Any
    ) -> int:
        seen["outside"].append((ns, admitted, dict(waiting)))
        return 0 if admitted is None else 2

    async def reached_episodes(org: str, ns: str, *_: Any) -> list[tuple[str, ...]]:
        seen["order"].append(f"episodes:{ns}")
        return list(seen["orphans"])

    async def delete_episodes(org: str, ns: str, keys: Any) -> None:
        seen["episodes_deleted"].append(list(keys))

    async def reached_drafts(org: str, ns: str, *_: Any) -> dict[str, list[str]]:
        seen["order"].append(f"drafts:{ns}")
        return dict(seen["drafts"].get(ns, {}))

    async def request_purge(spec: Any, org: str, ns: str, **_: Any) -> None:
        # Both memory indexes hold copies of the reached rows: each takes one request.
        if spec is MEMORY_CHUNK_INDEX:
            seen["chunks_purged"].append(ns)
        else:
            assert spec is MEMORY_INDEX
            seen["purged"].append(ns)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    # Under the Postgres authority: no reached namespace is placed on a content shard.
    monkeypatch.setattr(content_directory, "org_entries", _no_entries)
    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: seen["keys"])
    monkeypatch.setattr(steps_labels, "reached_documents", documents)
    monkeypatch.setattr(label_reach, "_erase_versions", erase_versions)
    monkeypatch.setattr(steps_labels, "count_outside", count_outside)
    monkeypatch.setattr(steps_labels, "stored_versions", stored_versions)
    monkeypatch.setattr(steps_labels, "reached_episodes", reached_episodes)
    monkeypatch.setattr(steps_labels, "delete_episodes", delete_episodes)
    monkeypatch.setattr(steps_labels, "reached_drafts", reached_drafts)
    monkeypatch.setattr(steps_labels, "reached_turns", reached_turns)
    monkeypatch.setattr(projection_failures, "held_link_turns", held_link_turns)
    monkeypatch.setattr(hold_waits, "run_page", run_page)
    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(label_reach.index_state, "request_purge", request_purge)
    return seen


async def _step(plan: Any) -> tuple[int, dict[str, Any]]:
    from datetime import UTC, datetime

    from server.erasure.store.mutations import recorded_scope

    row: dict[str, Any] = {
        "detail": json.dumps({"label_reach": plan}),
        "reference": "req-made-up-1",
    }
    with label_reach.request_scope(row), recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
        n = await label_reach.erase_label_reached("acme", ["r", "r~derived"])
    return n, json.loads(row["detail"])


async def test_an_org_plan_erases_every_reached_row_with_its_documents(
    erased: dict[str, Any],
) -> None:
    n, detail = await _step("org")
    rows = [(t, w, p) for t, w, p in erased["deletes"] if t != steps_labels.CHANGE_REQUESTS]
    per_ns = {p["ns"] for _t, _w, p in rows}
    assert per_ns == {"c~derived", "d"}
    assert len(rows) == 2 * len(steps_labels.REACH_TABLES)
    assert {t for t, _w, _p in rows} == set(steps_labels.REACH_TABLES)
    assert not any("admitted" in w for _t, w, _p in erased["deletes"])
    # The asks of the shadow's target that carry a set, and the target's that carry none.
    asks = [(w, p["ns"]) for t, w, p in erased["deletes"] if t == steps_labels.CHANGE_REQUESTS]
    assert [(("label_set_id != 0" in w), ns) for w, ns in asks] == [(True, "c"), (False, "d")]
    assert "label_set_id = 0" in asks[1][0]
    assert erased["docs"] == [("c~derived", ["doc-1", "doc-held"])]
    # A document whose latest version stays loses its reached version alone.
    assert erased["versions"] == [("c~derived", {"doc-old": (1,)})]
    # A held one stays, its wait row naming the versions the release takes and carrying
    # the reference of the request row.
    assert erased["waits"] == [
        (
            "c~derived",
            label_reach.WAIT_SCOPE,
            {"doc-held": (3,)},
            {"doc-held": ["version:4"]},
            "req-made-up-1",
        )
    ]
    assert sorted(erased["purged"]) == sorted(erased["chunks_purged"]) == ["c~derived", "d"]
    assert erased["outside"] == [("c~derived", None, {"doc-held": (4,)}), ("d", None, {})]
    # doc-1 and doc-old's version; a held document stays, so it is not counted erased.
    assert n == 2 * (len(steps_labels.REACH_TABLES) + 1) + 2
    assert detail == {"label_reach": "org", "label_outside": 0}
    # The incarnation `namespace_incarnations.bump` wrote: no entry at or above it.
    assert erased["before"] == label_reach.incarnation_at(1767225600)


@pytest.mark.parametrize("plan", [{"c~derived": [7]}, {"c~derived": [7], "d": []}])
async def test_a_scoped_plan_erases_only_what_it_admits_and_counts_the_rest(
    erased: dict[str, Any], plan: dict[str, list[int]]
) -> None:
    _n, detail = await _step(plan)
    assert {(t == steps_labels.CHANGE_REQUESTS, p["ns"]) for t, _w, p in erased["deletes"]} == {
        (False, "c~derived"),
        (True, "c"),
    }
    assert all(p["admitted"] == [7] for _t, _w, p in erased["deletes"])
    # `d` is outside the plan, or in it with no set the requester reads: nothing of it is
    # read or erased, and all of it is counted.
    # The held document's versions its release takes are not counted outside.
    assert erased["outside"] == [("c~derived", [7], {"doc-held": (4,)}), ("d", [], {})]
    assert {p["ns"] for _sql, p in erased["keys"].sent} == {"c~derived"}
    assert erased["purged"] == erased["chunks_purged"] == ["c~derived"]
    assert detail["label_outside"] == 4


PLACED = content_directory.Entry(
    org="acme",
    namespace="c~derived",
    org_id=7,
    ns_id=11,
    shards=(content_directory.ShardRange(0, 0, 1),),
    state="active",
    generation=1,
    writer_buckets=1,
    models=("m",),
)


def _placed(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any], *names: str
) -> dict[str, content_directory.Entry]:
    """The reached namespaces `names` placed on a content shard, the step's shard calls kept
    in `seen["shards"]` and its reads of the directory in `seen["placed"]`."""
    from server.knowledge.app import content_erasure

    entries = {n: dataclasses.replace(PLACED, namespace=n) for n in names}
    seen |= {"shards": [], "placed": []}

    async def placed(org: str, asked: Any) -> dict[str, content_directory.Entry]:
        seen["placed"].append(list(asked))
        return {n: e for n, e in entries.items() if n in asked}

    async def erase(entry: Any, sets: Any, entries_: Any, admitted: Any, *, saga: str) -> Any:
        seen["shards"].append(("erase", entry.namespace, sets, entries_, admitted))
        seen.setdefault("order", []).append(f"shards:{entry.namespace}")
        return 2, {b"k" * 16: (5,)}

    async def outside(entry: Any, sets: Any, entries_: Any, admitted: Any, *, held: Any) -> int:
        seen["shards"].append(("outside", entry.namespace, admitted, dict(held)))
        return 3

    async def left(entry: Any, sets: Any, entries_: Any, admitted: Any) -> int:
        seen["shards"].append(("left", entry.namespace, sets, entries_, admitted))
        return 4

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_erasure, "label_reach_placed", placed)
    monkeypatch.setattr(content_erasure, "end_label_reached_on_shards", erase)
    monkeypatch.setattr(content_erasure, "outside_on_shards", outside)
    monkeypatch.setattr(content_erasure, "left_on_shards", left)
    return entries


async def _unplaced(org: str, namespaces: Any = None) -> list[content_directory.Entry]:
    raise AssertionError("ClickHouse alone has no content shard to read")


async def test_under_clickhouse_alone_the_step_reads_no_content_shard(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_directory, "org_entries", _unplaced)
    n, detail = await _step({"c~derived": [7]})
    assert n and detail["label_outside"] == 4


async def test_under_the_postgres_authority_a_placed_namespaces_documents_end_on_its_shards(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on a step that leaves the documents of a reached namespace placed on a content
    shard there: each namespace the plan takes has its shard's documents ended after its
    cell's, with the reach and the plan's sets, and every reached namespace's versions there
    that the plan leaves are counted outside, less those a held document's wait ends."""
    from server.erasure.store import steps_pg

    monkeypatch.setattr(steps_pg, "delete_pg_reached", AsyncMock(return_value=0))
    _placed(monkeypatch, erased, "c~derived", "d")
    n, detail = await _step({"c~derived": [7], "d": []})
    assert erased["placed"] == [["c~derived", "d"]]
    assert erased["shards"] == [
        ("erase", "c~derived", (7, 8), (), [7]),
        ("outside", "c~derived", [7], {b"k" * 16: (5,)}),
        ("outside", "d", [], {}),
    ]
    order = erased["order"]
    assert order.index("shards:c~derived") > order.index("documents")
    # The cell's count (2 a namespace) and each shard's (3).
    assert detail["label_outside"] == 2 + 2 + 3 + 3
    # The versions each shard ended are counted erased.
    _placed(monkeypatch, erased)
    assert (await _step({"c~derived": [7], "d": []}))[0] == n - 2
    # An org-wide plan takes every reached namespace, and leaves nothing outside.
    _placed(monkeypatch, erased, "c~derived", "d")
    _n, detail = await _step("org")
    assert [c[:2] for c in erased["shards"]] == [
        ("erase", "c~derived"),
        ("erase", "d"),
        ("outside", "c~derived"),
        ("outside", "d"),
    ]


async def test_a_shadows_episodes_go_after_its_documents_and_a_held_addresss_stay_uncounted(
    erased: dict[str, Any],
) -> None:
    """In a derived shadow, once its documents went, the episodes no version left carries
    the label of go; a target's carry no label and are not read. A held address keeps its
    episodes, and they are not counted outside the requester's reach: the requester reaches
    them, and a hold keeps them."""
    erased["held"] = {"doc-held": (3,), "doc-kept": (5,)}
    at = ("acme", "c~derived")
    erased["orphans"] = [
        (*at, "doc-gone", "code", "m1"),
        (*at, "doc-held", "code", "m2"),
        (*at, "doc-kept", "code", "m3"),
        (*at, "doc-kept", "decision", "m4"),
    ]
    _n, detail = await _step("org")
    assert erased["order"].index("episodes:c~derived") > erased["order"].index("documents")
    assert "episodes:d" not in erased["order"]
    assert erased["episodes_deleted"] == [[(*at, "doc-gone", "code", "m1")]]
    # One read of the holds for the documents, one for the episodes' addresses.
    assert erased["hold_reads"][-1] == ["doc-gone", "doc-held", "doc-kept"]
    assert detail["label_outside"] == 0


async def test_each_reached_draft_goes_whole_and_a_held_ones_wait_row_names_it(
    erased: dict[str, Any],
) -> None:
    """A draft with a reached version goes whole, by its id, after the head and derived
    rows of every namespace and its namespace's documents; one at an address a hold
    covers stays, not counted erased, and its address's wait row names it for the release
    (`DRAFT_KEY`), on a row of its own scope type, as no document of the step's is held
    there. A derived shadow stores no draft, and none is read there. Fails when the step
    leaves a reached draft, whose text and the erased incarnation's removal its publish
    would store, or names a held one on no wait row, which no release would then take."""
    erased["held"] = {"doc-held": (3,), "held.md": (1,)}
    erased["drafts"] = {"d": {"a.md": ["d-1", "d-2"], "held.md": ["d-3"]}}
    n, _detail = await _step("org")
    drafts = [(w, p) for t, w, p in erased["deletes"] if t == steps_labels.DRAFTS]
    by_id = f"{steps_labels.NS_EQ} AND draft_id IN {{ids:Array(UUID)}}"
    assert drafts == [(by_id, {"ns": "d", "ids": ["d-1", "d-2"]})]
    assert erased["hold_reads"][-1] == ["a.md", "held.md"]
    order = erased["order"]
    assert "drafts:c~derived" not in order
    rows = [i for i, what in enumerate(order) if what in steps_labels.REACH_TABLES]
    assert order[-2:] == ["drafts:d", steps_labels.DRAFTS]
    assert rows and rows[-1] < order.index("documents")
    (wait,) = [w for w in erased["waits"] if w[2] == {"held.md": (1,)}]
    assert wait == (
        "d",
        "label_reached_drafts",
        {"held.md": (1,)},
        {"held.md": ["draft:d-3"]},
        "req-made-up-1",
    )
    assert label_reach.DRAFT_WAIT_SCOPE == "label_reached_drafts"
    # each namespace's rows and its asks, and the documents, as without drafts, and one delete
    assert n == 2 * (len(steps_labels.REACH_TABLES) + 1) + 2 + 1


async def test_a_key_whose_latest_version_is_reached_goes_whole_with_its_history_and_copies(
    erased: dict[str, Any],
) -> None:
    """A key written plain, then again after a read of the erased name: deleting the
    reached version alone would serve the plain one again."""
    key = ("a", "-", "-", "plan")
    erased["keys"].whole = {"loom.memory": [key]}
    await _step({"d": [0]})
    memory = [(t, w, p) for t, w, p in erased["deletes"] if t in _MEMORY_FAMILY]
    # The copies and the history before the head, which a rerun reads the keys from.
    assert [t for t, _w, _p in memory] == [
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.memory_versions",
        "loom.memory",
    ]
    for table, where, params in memory:
        column = "parent_memory_key" if table == "loom.memory_chunks" else "memory_key"
        assert f"tuple(agent, user_id, session_id, {column}) IN {{keys:" in where, table
        assert params["keys"] == [key] and params["admitted"] == [0]
    # Every other table deletes the reached rows alone.
    rest = [w for t, w, _p in erased["deletes"] if t not in _MEMORY_FAMILY]
    assert rest and not any("{keys:" in w for w in rest)
    _read, params = erased["keys"].sent[0]
    assert params["ns"] == "d"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_key_goes_whole_only_over_an_older_unreached_version() -> None:
    """A key written plain then reached goes whole; one reached at every version goes by
    the reached rows alone, and one whose latest version is plain keeps it."""
    cols = (
        "org, namespace, agent, user_id, session_id, memory_id, memory_key, memory_type, "
        "value, version, label_set_id, reach_removed"
    )
    reached = "['r#5:everyone']"
    values = ", ".join(
        f"('o', 'd', 'a', '-', '-', generateUUIDv4(), '{key}', 'semantic', 'v', {v}, 0, {rr})"
        for key, v, rr in (
            ("plan", 1, "[]"),
            ("plan", 2, reached),
            ("only", 1, reached),
            ("only", 2, reached),
            ("older", 1, reached),
            ("older", 2, "[]"),
        )
    )
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_versions"),
        f"INSERT INTO loom.memory ({cols}) VALUES {values}",
        f"INSERT INTO loom.memory_versions ({cols}) VALUES {values}",
    )
    _where, params = steps_labels.reached_where("d", [], ["r#5:everyone"], None)
    family = steps_labels.FAMILIES[0]
    keys = await steps_labels._whole_keys(ch, "o", family, steps_labels._hit(None), params)
    assert keys == [("a", "-", "-", "plan")]


async def test_a_skill_with_a_reached_act_goes_whole_with_its_plain_acts(
    erased: dict[str, Any],
) -> None:
    """A skill reads as the fold of its acts: deleting a reached act alone would serve the
    revision before it."""
    erased["keys"].whole = {"loom.skills": [("deploy",)]}
    await _step({"d": [0]})
    skills = [(w, p) for t, w, p in erased["deletes"] if t == "loom.skills"]
    assert len(skills) == 1
    where, params = skills[0]
    assert "tuple(name) IN {keys:Array(Tuple(String))}" in where
    assert params["keys"] == [("deploy",)]


async def test_a_reached_thread_keeps_its_row_and_loses_its_title(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread's row carries removals for its title alone, while its metadata is the
    thread's own: a thread whose newest version is reached gets a newer one with no title
    and no label before the reached versions go, so it is never left without a row and the
    delete passes it over. Under the Postgres authority the heads' blanking publishes that
    version."""
    from datetime import datetime

    from server.erasure.store import steps_pg

    # The newest version as the step reads it: every column but its title and label.
    newest = {
        "thread_id": "t1",
        "metadata": '{"team": "web"}',
        "updated_at": datetime(2030, 1, 1),
    }
    erased["keys"].threads = [newest]
    await _step({"d": [0]})
    ((read, _params),) = [
        (sql, p) for sql, p in erased["keys"].sent if f"FROM {steps_labels.THREADS}" in sql
    ]
    kept = set(steps_labels._KEPT_THREAD_COLUMNS.split(", "))
    assert not {"title", "label_set_id", "reach_removed"} & kept
    assert read.startswith(f"SELECT {steps_labels._KEPT_THREAD_COLUMNS} FROM")
    blanked = {
        **newest,
        "title": "",
        "label_set_id": 0,
        "reach_removed": [],
        "updated_at": datetime(2030, 1, 1, 0, 0, 1),
    }
    assert erased["keys"].inserted == [(steps_labels.THREADS, [blanked])]
    ((where, params),) = [(w, p) for t, w, p in erased["deletes"] if t == steps_labels.THREADS]
    assert "{keys:" not in where and params["ns"] == "d" and params["admitted"] == [0]
    order = erased["order"]
    assert order.index(f"insert:{steps_labels.THREADS}") < order.index(steps_labels.THREADS)

    async def delete_pg_reached(org: str, ns: str, reach: Any) -> int:
        return 0

    erased["keys"].inserted.clear()
    erased["keys"].sent.clear()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg, "delete_pg_reached", delete_pg_reached)
    await _step({"d": [0]})
    assert erased["keys"].inserted == []
    assert not any(steps_labels.THREADS in sql for sql, _p in erased["keys"].sent)


async def test_reached_threads_are_blanked_a_page_at_a_time(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace can hold a thread for every session it had: the newest reached versions
    are read and blanked `THREADS_PAGE` threads at a time, by thread id."""
    from datetime import datetime

    monkeypatch.setattr(steps_labels, "THREADS_PAGE", 2)
    at = datetime(2030, 1, 1)
    erased["keys"].threads = [
        {"thread_id": t, "metadata": "{}", "updated_at": at} for t in ("t1", "t2", "t3")
    ]
    await _step({"d": [0]})
    inserted = [[r["thread_id"] for r in rows] for _t, rows in erased["keys"].inserted]
    assert inserted == [["t1", "t2"], ["t3"]]
    reads = [p for sql, p in erased["keys"].sent if f"FROM {steps_labels.THREADS}" in sql]
    assert [(p["after"], p["limit"]) for p in reads] == [("", 2), ("t2", 2)]


async def test_the_postgres_blanking_waits_out_the_publications_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publication that read a head before its blanking may still send the titled
    version: the blanking waits out the leases of the blanked heads' publications, read in
    the page's transaction, so the ClickHouse deletes after it find that version."""
    from server.core import jobs
    from server.erasure.store import steps_pg
    from server.knowledge.domain.conversations import THREAD_PUBLISH_KIND
    from server.settings import settings

    calls: list[Any] = []

    class _Conn:
        @contextlib.asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            yield
            calls.append("commit")

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            calls.append("blank")
            return [{"thread_id": "t1", "user_id": "-", "projected": True}]

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield _Conn()

    async def copied(conn: Any) -> None:
        return None

    async def thread_leases(conn: Any, org: str, kind: str, ns: str, ids: Any) -> list[float]:
        calls.append(("leases", kind, ns, list(ids)))
        return [5.0]

    async def enqueue(org: str, kind: str, payload: Any, **_: Any) -> None:
        calls.append(("publish", payload["thread_id"]))

    async def wait_out(leases: list[float]) -> None:
        calls.append(("wait", leases))

    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    monkeypatch.setattr(steps_pg, "_require_threads_copied", copied)
    monkeypatch.setattr(jobs, "thread_leases", thread_leases)
    monkeypatch.setattr(jobs, "enqueue", enqueue)
    reach = steps_pg.LabelReach((), ("r#5:everyone",), None)
    assert await steps_pg._untitle_reached("acme", "d", reach) == 1
    assert calls == [
        "blank",
        ("leases", THREAD_PUBLISH_KIND, "d", ["t1"]),
        ("publish", "t1"),
        "commit",
        ("wait", [5.0]),
    ]


def _skills(namespace: str, acts: list[tuple[str, int, int, str]]) -> clickhouse_local.LocalCH:
    """`loom.skills` holding `acts`: (skill, seq, label set id, removal entries)."""
    values = ", ".join(
        f"('o', '{namespace}', '{name}', {seq}, 'save', {set_id}, {removals})"
        for name, seq, set_id, removals in acts
    )
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("skills"),
        "INSERT INTO loom.skills (org, namespace, name, seq, act, label_set_id, reach_removed) "
        f"VALUES {values}",
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_skill_goes_whole_unless_a_reached_act_stays() -> None:
    """A skill with a reached act and a plain one goes whole, whichever act is newest; one
    reached at every act goes by the reached acts alone; one holding a reached act the plan
    leaves keeps its plain acts, hidden from every reader behind that act."""
    family = next(f for f in steps_labels.FAMILIES if f.versions[0][0] == "loom.skills")
    reached = "['r#5:everyone']"
    ch = _skills(
        "d",
        [
            ("later", 1, 0, "[]"),
            ("later", 2, 0, reached),
            ("middle", 1, 0, "[]"),
            ("middle", 2, 0, reached),
            ("middle", 3, 0, "[]"),
            ("every", 1, 0, reached),
            ("every", 2, 0, reached),
            ("plain", 1, 0, "[]"),
        ],
    )
    _where, params = steps_labels.reached_where("d", [], ["r#5:everyone"], None)
    keys = await steps_labels._whole_keys(ch, "o", family, steps_labels._hit(None), params)
    assert sorted(keys) == [("later",), ("middle",)]
    # c's shadow: set 7 the plan admits, set 8 it reaches and leaves, set 9 it does not reach.
    ch = _skills(
        "c~derived",
        [
            ("mine", 1, 9, "[]"),
            ("mine", 2, 7, "[]"),
            ("theirs", 1, 9, "[]"),
            ("theirs", 2, 7, "[]"),
            ("theirs", 3, 8, "[]"),
        ],
    )
    _where, params = steps_labels.reached_where("c~derived", [7, 8], [], [7])
    keys = await steps_labels._whole_keys(ch, "o", family, steps_labels._hit([7]), params)
    assert keys == [("mine",)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_document_goes_whole_or_by_its_taken_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose latest version the plan takes goes whole; one whose latest version
    stays loses its taken versions alone and keeps the rest. Each version is ingested in its
    own month, so each stays in its own partition."""
    versions = [
        # (document, version, label set id): sets 7 and 8 reached, 7 admitted, 9 not reached
        ("kept", 1, 7),
        ("kept", 2, 8),
        ("taken", 1, 9),
        ("taken", 2, 7),
        ("moved_on", 1, 7),
        ("moved_on", 2, 9),
    ]
    rows = ", ".join(
        f"('o', 'c~derived', '{uri}', 'x', {v}, toDateTime('2026-0{v}-05 00:00:00'), {set_id})"
        for uri, v, set_id in versions
    )
    chunks = ", ".join(
        f"('o', 'c~derived', '{uri}', 0, 'words of {uri}', 'm', 3, {v}, {set_id})"
        for uri, v, set_id in versions
    )
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("memory_change_requests"),
        # Less its vector codec, which refuses the empty vector: the view reads the width.
        re.sub(r" CODEC\(Quantized\([^)]*\)\)", "", clickhouse_local.ddl("chunks")),
        clickhouse_local.ddl("chunk_terms"),
        clickhouse_local.view("chunk_terms_mv"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at, "
        f"label_set_id) VALUES {rows}",
    )
    await ch.execute(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        f"embedding_model, embedding_dim, doc_version, label_set_id) VALUES {chunks}"
    )

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        (row,) = await ch.query_all(
            f"SELECT count() AS n FROM {table} WHERE {where}", {"org": org, **params}
        )
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return int(row["n"])

    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    reach = ("o", "c~derived", [7, 8], [])
    assert await steps_labels.reached_documents(*reach, [7], ch=ch) == [
        ReachedDocument("kept", False, (1,)),
        ReachedDocument("moved_on", False, (1,)),
        ReachedDocument("taken", True, (1, 2)),
    ]
    assert await steps_labels.reached_documents(*reach, None, ch=ch) == [
        ReachedDocument("kept", True, (1, 2)),
        ReachedDocument("moved_on", False, (1,)),
        ReachedDocument("taken", True, (1, 2)),
    ]
    monkeypatch.setattr(steps_labels, "_OUTSIDE_TABLES", ("loom.documents",))
    # kept's version 2 and nothing else: the scoped plan admits set 7 alone.
    assert await steps_labels.count_outside(*reach, [7], ch=ch) == 1
    assert await steps_labels.count_outside(*reach, None, ch=ch) == 0


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_reached_episode_goes_whole_once_no_version_carries_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a shadow's documents step, each episode with a reached version the plan admits
    whose label no version left at its address carries goes with every version of it and
    its open row: at `moved_on`, whose taken version 1 the step deleted, where a withheld
    version of the same label followed (mark 3); at `purged`, whose versions a tombstone
    purge deleted, and whose newest version an older build wrote with no label (mark 6); at
    `retired`, whose set 7 version a retired-version purge deleted. The episodes of set 9,
    which the plan does not reach, of set 8, which it leaves (counted outside), and of set
    7 at `again`, whose version that stays carries set 7, stay. A held address keeps its
    episodes, uncounted. Fails when such an episode or its open row stays, which no later
    step finds once its version is gone, or when the delete takes an episode a version that
    stays carries."""
    versions = [
        # (document, version, label set id): set 7 reached and admitted, 9 not reached
        ("moved_on", 2, 9),
        ("again", 2, 7),
        ("retired", 3, 9),
        ("held", 2, 9),
    ]
    entry = "r#5:everyone"
    episodes = [
        # (document, mark, version, label set id, removals, withheld)
        ("moved_on", 1, 1, 7, "", 0),
        ("moved_on", 1, 2, 7, "", 0),
        ("moved_on", 2, 1, 9, "", 0),
        ("moved_on", 3, 1, 7, "", 0),
        ("moved_on", 3, 2, 7, "", 1),
        ("moved_on", 4, 1, 8, "", 0),
        ("again", 5, 1, 7, "", 0),
        ("purged", 6, 1, 7, "", 0),
        ("purged", 6, 2, 0, "", 0),
        ("retired", 7, 1, 7, "", 0),
        ("retired", 8, 1, 9, "", 0),
        ("held", 9, 1, 7, "", 0),
        # reached by its removal: a label no stored version carries
        ("held", 10, 1, 7, entry, 0),
    ]
    rows = ", ".join(
        f"('o', 'c~derived', '{uri}', 'x', {v}, toDateTime('2026-0{v}-05 00:00:00'), {set_id})"
        for uri, v, set_id in versions
    )
    mark_id = "00000000-0000-4000-8000-{:012d}"
    marks_sql = ", ".join(
        f"('o', 'c~derived', '{uri}', 'code', '{mark_id.format(n)}', {v}, "
        f"{set_id}, [{repr(removed) if removed else ''}], {withheld})"
        for uri, n, v, set_id, removed, withheld in episodes
    )
    open_rows = ", ".join(
        f"('o', 'c~derived', '{uri}', 's{n}', 'code', '{mark_id.format(n)}', 1)"
        for uri, n in sorted({(uri, n) for uri, n, *_ in episodes})
    )
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_marks"),
        clickhouse_local.ddl("document_open_marks"),
        clickhouse_local.ddl("memory_change_requests"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at, "
        f"label_set_id) VALUES {rows}",
        # Each version stored: an insert's block would otherwise keep a key's newest alone.
        "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id, version, "
        f"label_set_id, reach_removed, withheld) SETTINGS optimize_on_insert = 0 VALUES {marks_sql}",
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause, "
        f"mark_id, version) VALUES {open_rows}",
    )

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        (row,) = await ch.query_all(
            f"SELECT count() AS n FROM {table} WHERE {where}", {"org": org, **params}
        )
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return int(row["n"])

    holds: list[list[str]] = []

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        holds.append(sorted(uris))
        return {u: (1,) for u in uris if u == "held"}

    async def left() -> list[tuple[str, int, int, int]]:
        found = await ch.query_all(
            "SELECT source_uri, toString(mark_id) AS mark, version, label_set_id "
            "FROM loom.document_marks ORDER BY mark, version"
        )
        return [
            (r["source_uri"], int(r["mark"][-2:]), r["version"], r["label_set_id"]) for r in found
        ]

    async def left_open() -> list[int]:
        found = await ch.query_all(
            "SELECT toString(mark_id) AS mark FROM loom.document_open_marks ORDER BY mark"
        )
        return [int(r["mark"][-2:]) for r in found]

    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    reached = Reached((7, 8), (entry,))
    await label_reach._erase_episodes("o", "c~derived", reached, [7])
    assert await left() == [
        ("moved_on", 2, 1, 9),
        ("moved_on", 4, 1, 8),
        ("again", 5, 1, 7),
        ("retired", 8, 1, 9),
        ("held", 9, 1, 7),
        ("held", 10, 1, 7),
    ]
    assert await left_open() == [2, 4, 5, 8, 9, 10]
    # One read of the holds, of the addresses whose episodes the step would take.
    assert holds == [["held", "moved_on", "purged", "retired"]]
    monkeypatch.setattr(steps_labels, "_OUTSIDE_TABLES", ("loom.document_marks",))
    # mark 4, reached by set 8, which the plan leaves.
    assert await steps_labels.count_outside("o", "c~derived", [7, 8], [entry], [7], ch=ch) == 1
    # A plan that takes every reached row takes mark 4 as well.
    await label_reach._erase_episodes("o", "c~derived", reached, None)
    assert [m for _, m, _, _ in await left()] == [2, 5, 8, 9, 10]
    assert await left_open() == [2, 5, 8, 9, 10]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_release_finds_the_episodes_of_its_taken_versions_labels(
    tmp_path: Path,
) -> None:
    """A release of a held document written again during the hold reads the labels of the
    versions it takes, then, before they go, each episode at the address with a version of
    one of those labels that no version left there once they go carries: marks 1 and 2
    (set 9, the second withheld). Mark 3 (set 7, which the version that stays carries) and
    mark 4 (set 9 at another address, whose version stays) are not found, and with no
    version left out the taken version keeps its own. Fails when the release leaves the
    taken version's episodes, or takes one a version that stays carries."""
    episodes = [("doc", 1, 9, 0), ("doc", 2, 9, 1), ("doc", 3, 7, 0), ("other", 4, 9, 0)]
    marks_sql = ", ".join(
        f"('o', 'c~derived', '{uri}', 'code', '00000000-0000-4000-8000-{n:012d}', 1, {set_id},"
        f" {withheld})"
        for uri, n, set_id, withheld in episodes
    )
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_marks"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        " label_set_id) VALUES ('o', 'c~derived', 'doc', 'x', 1, toDateTime('2026-01-05'), 9),"
        " ('o', 'c~derived', 'doc', 'y', 2, toDateTime('2026-02-05'), 7),"
        " ('o', 'c~derived', 'other', 'z', 1, toDateTime('2026-01-05'), 9)",
        "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id, version,"
        f" label_set_id, withheld) VALUES {marks_sql}",
    )
    taken = await steps_labels.version_labels("o", "c~derived", {"doc": [1]}, ch=ch)
    assert taken == [("doc", 9, [])]
    left = await steps_labels.labelled_episodes("o", "c~derived", taken, leaving={}, ch=ch)
    assert left == []
    found = await steps_labels.labelled_episodes(
        "o", "c~derived", taken, leaving={"doc": [1]}, ch=ch
    )
    assert [(k[2], int(k[4][-2:])) for k in found] == [("doc", 1), ("doc", 2)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_release_takes_an_episode_a_wave_wrote_while_its_versions_went(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release of a document written again during the hold, on the real tables: version 1
    (set 9) is taken and version 2 (set 7) stays. Its sweep takes mark 1, of set 9, with its
    open row. While the versions' steps run, a pass raises mark 3 from version 1's parse,
    still in force, so it carries set 9, withheld, and writes its open row, before version
    1's row goes. The sweep after the versions takes mark 3 too; mark 2, of set 7, stays.
    Fails when the release sweeps only before the versions go: mark 3 and its open row,
    which holds the erased version's section and parts, stay for good."""
    ids = "00000000-0000-4000-8000-{:012d}"
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_marks"),
        clickhouse_local.ddl("document_open_marks"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        " label_set_id) VALUES ('o', 'c~derived', 'doc', 'x', 1, toDateTime('2026-01-05'), 9),"
        " ('o', 'c~derived', 'doc', 'y', 2, toDateTime('2026-02-05'), 7)",
        "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id, version,"
        f" label_set_id) VALUES ('o', 'c~derived', 'doc', 'code', '{ids.format(1)}', 1, 9),"
        f" ('o', 'c~derived', 'doc', 'code', '{ids.format(2)}', 1, 7)",
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        f" mark_id, version) VALUES ('o', 'c~derived', 'doc', 's1', 'code', '{ids.format(1)}', 1),"
        f" ('o', 'c~derived', 'doc', 's2', 'code', '{ids.format(2)}', 1)",
    )

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE org = {{org:String}} AND {scope_where}"
            " SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return 0

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    async def erase_versions(org: str, erasure_id: str, ns: str, versions: Any) -> int:
        assert versions == {"doc": [1]}
        # The pass's wave, between the versions' first step and their rows' delete.
        await ch.execute(
            "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id,"
            f" version, label_set_id, withheld) VALUES ('o', 'c~derived', 'doc', 'code',"
            f" '{ids.format(3)}', 1, 9, 1)"
        )
        await ch.execute(
            "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key,"
            f" cause, mark_id, version) VALUES ('o', 'c~derived', 'doc', 's3', 'code',"
            f" '{ids.format(3)}', 1)"
        )
        await ch.execute(
            "ALTER TABLE loom.documents DELETE WHERE source_uri = 'doc' AND version = 1"
            " SETTINGS mutations_sync = 2"
        )
        return 1

    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(label_reach, "_erase_versions", erase_versions)
    await label_reach.release_reached(
        "o", "c~derived", ["doc"], erasure_id="e", rows=_waits({"doc": [1]})
    )
    for table in ("loom.document_open_marks", "loom.document_marks"):
        rows = await ch.query_all(f"SELECT toString(mark_id) AS mark FROM {table}")
        assert [r["mark"] for r in rows] == [ids.format(2)], table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_sweep_stopped_part_way_leaves_no_open_row_after_its_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep deletes a reached episode's open row before its versions, the rows a
    rerun finds it by, so a sweep stopped after its first delete leaves no open row once
    the step runs again. Fails when the versions go first: the rerun then finds no episode,
    and its open row, which holds the erased version's section and parts and carries no
    label, is served to every reader of the address for good."""
    mark = "00000000-0000-4000-8000-000000000001"
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_marks"),
        clickhouse_local.ddl("document_open_marks"),
        "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id, version,"
        f" label_set_id) VALUES ('o', 'c~derived', 'gone', 'code', '{mark}', 1, 7)",
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        f" mark_id, version) VALUES ('o', 'c~derived', 'gone', 's1', 'code', '{mark}', 1)",
    )
    calls: list[str] = []

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        calls.append(table)
        if len(calls) == 2:
            raise OverloadedError("the second delete fails")
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE org = {{org:String}} AND {scope_where}"
            " SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return 0

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    reached = Reached((7,), ())
    with pytest.raises(OverloadedError):
        await label_reach._erase_episodes("o", "c~derived", reached, None)
    await label_reach._erase_episodes("o", "c~derived", reached, None)
    for table in ("loom.document_open_marks", "loom.document_marks"):
        assert await ch.query_all(f"SELECT mark_id FROM {table}") == [], table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_swept_open_row_uncovers_no_other_episodes_open_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open key holds in turn the rows of several episodes: an episode's last row there
    is its tombstone, written below the next episode's first. At key `s1` episode 1 closed
    and episode 2 opened, and the sweep takes episode 2; at key `s2` episode 3 closed and
    episode 4 opened, and the sweep takes episode 3. Deleting a swept episode's rows by its
    id leaves `s1` closed and `s2` open with episode 4, as before. Fails when the delete
    uncovers an older open row of another episode, or takes one it did not sweep."""
    ids = "00000000-0000-4000-8000-{:012d}"
    open_rows = [
        # (section, mark, version, tombstoned)
        ("s1", 1, 1, False),
        ("s1", 1, 2, True),
        ("s1", 2, 3, False),
        ("s2", 3, 1, False),
        ("s2", 3, 2, True),
        ("s2", 4, 3, False),
    ]
    rows = ", ".join(
        f"('o', 'c~derived', 'doc', '{section}', 'code', '{ids.format(n)}', {v},"
        f" {'toDateTime64(1767225600, 3)' if gone else 'NULL'})"
        for section, n, v, gone in open_rows
    )
    episodes = ", ".join(
        f"('o', 'c~derived', 'doc', 'code', '{ids.format(n)}', 1, {set_id})"
        for n, set_id in ((1, 9), (2, 7), (3, 7), (4, 9))
    )
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_marks"),
        clickhouse_local.ddl("document_open_marks"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        " label_set_id) VALUES ('o', 'c~derived', 'doc', 'x', 2, toDateTime('2026-01-05'), 9)",
        "INSERT INTO loom.document_marks (org, namespace, source_uri, cause, mark_id, version,"
        f" label_set_id) VALUES {episodes}",
        # Each version stored, as the rows of separate waves are.
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        f" mark_id, version, tombstoned_at) SETTINGS optimize_on_insert = 0 VALUES {rows}",
    )

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE org = {{org:String}} AND {scope_where}"
            " SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return 0

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    await label_reach._erase_episodes("o", "c~derived", Reached((7,), ()), None)
    served = await ch.query_all(
        "SELECT section_key, toString(mark_id) AS mark FROM loom.document_open_marks FINAL"
        " WHERE tombstoned_at IS NULL ORDER BY section_key"
    )
    assert [(r["section_key"], int(r["mark"][-2:])) for r in served] == [("s2", 4)]


def _shadow_mark(section: str, at: datetime) -> marks.Mark:
    """An open code mark of `doc://a.md` in c's shadow, one part, raised at `at`."""
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c1",
        author="ada",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace="acme-billing",
        row_version=5,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace="c~derived",
        source_uri="doc://a.md",
        cause="code",
        section_key=section,
        section_path=("Guide", section),
        section_sha256="h1",
        at=at,
        mark_id=marks.episode_id(
            "o", "c~derived", "doc://a.md", section, "code", marks.opened_by(change)
        ),
    )
    assert out is not None
    return out


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_merged_episode_still_names_the_version_it_describes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer and the sweep together, over a merge. A document of set 9 opens `s1` at a
    shadow address. A document of set 7 is stored there and its effects do not run, so a
    pass opens `s3` from the stored parse, the set 9 document's. The set 7 document's
    effects then close `s1` and open `s2` from its own parse. The erasure of set 9 takes the
    set 9 version, and the episodes merge to their newest versions: `s1` and `s3` still
    carry set 9, withheld from every reader, so the sweep finds them and takes each whole
    with its open row, and `s2` stays. Fails when the close by the other document's wave or
    the pass's episode is written with no label, which the sweep never finds once merged,
    leaving the set 9 document's section and parts."""
    ns, doc = "c~derived", "doc://a.md"
    t0 = datetime(2026, 3, 1, 9)
    ch = clickhouse_local.KeptCH(
        tmp_path,
        *(
            clickhouse_local.ddl(t)
            for t in (
                "documents",
                "document_marks",
                "document_open_marks",
                "document_mark_events",
                "document_parses",
            )
        ),
        clickhouse_local.ddl_less_vector_codec("chunks"),
        # A month apart: no merge or insert keeps one version over another.
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at,"
        f" label_set_id) VALUES ('o', '{ns}', '{doc}', 'x', 1, toDateTime('2026-01-05 00:00:00'),"
        f" 9), ('o', '{ns}', '{doc}', 'y', 2, toDateTime('2026-02-05 00:00:00'), 7)",
    )
    head = {"label_set_id": 9, "reach_removed": [], "version": 1, "content_sha256": "text-1"}

    async def mark_label_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        return {u: {"source_uri": u, **head} for u in uris}

    async def no_options(writes: Any) -> dict[str, Any]:
        return {}

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return 0

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    for module in (document_marks, document_parses, documents_repo, steps_labels):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    monkeypatch.setattr(documents_repo, "mark_label_heads", mark_label_heads)
    monkeypatch.setattr(mark_writes, "_wave_body_marks", no_options)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)

    def parse(version: int) -> Any:
        at = {"org": "o", "namespace": ns, "source_uri": doc, "tombstoned_at": None}
        return {
            **at,
            "doc_version": version,
            "content_sha256": f"text-{version}",
            "version": version,
        }

    who = DocIdentity("-", "-", "-")
    s1 = _shadow_mark("s1", t0)
    first = WavePlan(parses=[parse(1)])
    first.marks.add("o", who, before=None, after=s1, actor="human:hal")
    await mark_writes.write_wave(first, at=t0)

    head.update(label_set_id=7, version=2, content_sha256="text-2")
    t1, t2 = t0 + timedelta(hours=1), t0 + timedelta(hours=2)
    s3 = _shadow_mark("s3", t1)
    stale = WavePlan()
    stale.marks.add("o", who, before=None, after=s3, actor="worker")
    await mark_writes.write_wave(stale, at=t1)

    close = marks.Close(how="text_changed", by="human:ada", by_kind="human", channel="", at=t2)
    closed = marks.close_parts(s1, {"k1"}, close)
    assert closed is not None
    s2 = _shadow_mark("s2", t2)
    own = WavePlan(parses=[parse(2)])
    own.marks.add("o", who, before=s1, after=closed, actor="human:ada")
    own.marks.add("o", who, before=None, after=s2, actor="human:ada")
    await mark_writes.write_wave(own, at=t2)

    await ch.execute(
        "ALTER TABLE loom.documents DELETE WHERE version = 1 SETTINGS mutations_sync = 2"
    )
    await ch.execute("OPTIMIZE TABLE loom.document_marks FINAL")
    found = await steps_labels.reached_episodes("o", ns, [9], [], [9])
    assert sorted(k[4] for k in found) == sorted([s1.mark_id, s3.mark_id])
    newest = await ch.query_all(
        "SELECT toString(mark_id) AS mark, label_set_id, withheld FROM loom.document_marks"
    )
    assert {r["mark"]: (r["label_set_id"], r["withheld"]) for r in newest} == {
        s1.mark_id: (9, 1),
        s2.mark_id: (7, 0),
        s3.mark_id: (9, 1),
    }

    await label_reach._erase_episodes("o", ns, Reached((9,), ()), [9])
    for table in ("loom.document_marks", "loom.document_open_marks"):
        stays = await ch.query_all(f"SELECT DISTINCT toString(mark_id) AS mark FROM {table}")
        assert [r["mark"] for r in stays] == [s2.mark_id], table


# The tables a revision purge reads or deletes besides those the step deletes itself.
_PURGED = (
    "chunk_supersessions",
    "discussion_turns",
    "knowledge_held_items",
    "document_anchors",
    "dataset_rows",
    "datasets",
    "link_audit_labels",
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_a_taken_version_leaves_no_row_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken version of a document whose latest version stays leaves its
    chunks, postings, vector copies, parse or label head behind, or when the delete takes
    a row of the latest version or a copy of another namespace at the same address and
    version. `moved_on`'s version 1 (revision 1) carries a removal of the erased name; its
    version 2 (revision 2) stays. Each version is ingested in its own month, so each stays
    in its own partition."""
    from server.erasure.store import steps_memory
    from server.knowledge.app import speaker_documents
    from server.knowledge.store import document_purge

    def ingested(v: int) -> str:
        return f"toDateTime('2026-0{v}-05 00:00:00')"

    local = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_label_heads"),
        clickhouse_local.view("document_label_heads_mv"),
        clickhouse_local.ddl_less_vector_codec("chunks"),
        clickhouse_local.ddl("chunk_terms"),
        clickhouse_local.view("chunk_terms_mv"),
        clickhouse_local.ddl_less_vector_codec("chunk_ivf"),
        clickhouse_local.ddl_less_vector_codec("chunk_vectors_staging"),
        *(
            clickhouse_local.ddl_less_vector_codec(t.removeprefix("loom."))
            for t in DOCUMENT_INDEX.tables
        ),
        clickhouse_local.ddl("document_parses"),
        *(clickhouse_local.ddl(t) for t in _PURGED),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, revision, "
        f"ingested_at, reach_removed) VALUES ('o', 'd', 'moved_on', 'x', 1, 1, {ingested(1)}, "
        f"['r#5:everyone']), ('o', 'd', 'moved_on', 'y', 2, 2, {ingested(2)}, []), "
        # A version that keeps its revision's text: a rewrite of the same text.
        f"('o', 'd', 'same_text', 'z', 1, 1, {ingested(1)}, ['r#5:everyone']), "
        f"('o', 'd', 'same_text', 'z', 2, 1, {ingested(2)}, [])",
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        "embedding_model, embedding_dim, doc_version) VALUES "
        "('o', 'd', 'moved_on', 0, 'words of one', 'm', 3, 1), "
        "('o', 'd', 'moved_on', 0, 'words of two', 'm', 3, 2)",
        # The same address and version in another namespace keeps its copy.
        "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, source_uri, chunk_idx, "
        "doc_version, embedding) VALUES ('o', 'd', 'm', 'moved_on', 0, 1, [1, 0, 0]), "
        "('o', 'd', 'm', 'moved_on', 0, 2, [0, 1, 0]), "
        "('o', 'e', 'm', 'moved_on', 0, 1, [0, 0, 1])",
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version, revision, "
        "version) VALUES ('o', 'd', 'moved_on', 1, 1, 11), ('o', 'd', 'moved_on', 2, 2, 12)",
    )

    async def delete_scoped(
        table: str, *, org: str, scope_where: str, params: Any, ch: Any = None
    ) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        (row,) = await local.query_all(
            f"SELECT count() AS n FROM {table} WHERE {where}", {"org": org, **params}
        )
        await local.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return int(row["n"])

    async def no_wait(*_: Any) -> float:
        return 0.0

    async def recentre_and_delete(org: str, erased: Any, delete: Any, **_: Any) -> int:
        """The lease and the means aside: each (namespace, model) holding a row of
        `erased`, deleted as the re-centre's last hold deletes it."""
        found = await local.query_all(
            "SELECT DISTINCT namespace, embedding_model FROM loom.chunk_ivf "
            f"WHERE org = {{org:String}} AND {erased.where}",
            {"org": org, **erased.params},
        )
        return sum([await delete(r["namespace"], r["embedding_model"]) for r in found])

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: local)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_memory, "delete_scoped", delete_scoped)
    monkeypatch.setattr(label_reach.index_state, "slot_fill_wait_seconds", no_wait)
    monkeypatch.setattr(label_reach.index_state, "fill_wait_seconds", no_wait)
    monkeypatch.setattr(
        label_reach.vector_ivf_maintenance, "recentre_and_delete", recentre_and_delete
    )
    # The revision purge's own deletes run on the tables; its index request, its carry of
    # held values' decisions, its pre-copy marker and its audit row are not ClickHouse's
    # rows of the version. The chunks and their copies went before it.
    monkeypatch.setattr(document_purge, "_default_client", lambda: local)
    monkeypatch.setattr(document_purge.chunks, "delete_versions", nothing)
    monkeypatch.setattr(document_purge.index_state, "request_purge", nothing)
    monkeypatch.setattr(document_purge.held_items, "carry_decisions", nothing)
    monkeypatch.setattr(document_purge.authority_copy, "marker", nothing)
    monkeypatch.setattr(speaker_documents.removal_audit, "audit_removed", nothing)

    # A revision a version that stays holds keeps its rows: its text stays with that one.
    taken = {"moved_on": (1,), "same_text": (1,)}
    assert await steps_labels.taken_revisions("o", "d", taken) == {"moved_on": [1]}
    assert await label_reach._erase_versions("o", "e1", "d", {"moved_on": (1,)}) == 1
    left = {
        table: [
            tuple(r.values())
            for r in await local.query_all(
                f"SELECT namespace, {version} FROM loom.{table} "
                f"WHERE source_uri = 'moved_on' ORDER BY namespace, {version}"
            )
        ]
        for table, version in (
            ("documents", "version"),
            ("document_label_heads", "version"),
            ("chunks", "doc_version"),
            ("chunk_ivf", "doc_version"),
            ("document_parses", "doc_version"),
        )
    }
    assert left == {
        "documents": [("d", 2)],
        "document_label_heads": [("d", 2)],
        "chunks": [("d", 2)],
        "chunk_ivf": [("d", 2), ("e", 1)],
        "document_parses": [("d", 2)],
    }
    postings = await local.query_all(
        "SELECT DISTINCT doc_version FROM loom.chunk_terms WHERE source_uri = 'moved_on'"
    )
    assert [r["doc_version"] for r in postings] == [2]
    terms = await local.query_all(
        "SELECT count() AS n FROM loom.chunk_terms WHERE term != '' AND version_id = "
        "sipHash64('d', 'moved_on', toUInt64(1))"
    )
    assert terms == [{"n": 0}]


_MEMORY_FAMILY = {
    "loom.memory",
    "loom.memory_versions",
    "loom.memory_embeddings",
    "loom.memory_chunks",
}


async def test_the_postgres_heads_go_before_the_clickhouse_rows_and_the_documents(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delivery claimed for a reached head lands its copy once the Postgres delete has
    waited it out, so the ClickHouse deletes run after it and find the copy."""
    from server.erasure.store import steps_pg

    async def delete_pg_reached(org: str, ns: str, reach: Any) -> int:
        erased["order"].append(f"pg:{ns}")
        return 1

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg, "delete_pg_reached", delete_pg_reached)
    await _step("org")
    order = erased["order"]
    # The turns a capture stored apart are judged once the heads of every namespace went,
    # and go before the rows that name them, so a rerun finds them again through those
    # rows; the links held for retry are read before the links.
    assert order[:4] == ["pg:c~derived", "pg:d", "held:c~derived", "turns:c~derived"]
    # Every namespace's rows, then the documents, and a target's drafts after them.
    assert order[-3:] == ["documents", "episodes:c~derived", "drafts:d"]
    # Each namespace's change request asks go with its rows.
    rows = [*steps_labels.REACH_TABLES, steps_labels.CHANGE_REQUESTS]
    assert sorted(order[4:-3]) == sorted(rows * 2)


async def test_a_shadows_turns_are_taken_and_counted_with_its_rows(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turns the shadow's reached rows name go through the person erasure's delete of
    turns stored apart, chunks first, but the reached chunks, which the step takes after
    them, and count among the rows erased; a target holds no such turn and is not read for
    one."""
    erased["turns"] = {
        "e1": steps_labels.NamedTurn({("s1", "p1")}, set()),
        "e2": steps_labels.NamedTurn({("s1", "p1")}, set()),
    }
    erased["held_turns"] = {"e2": None}  # a held link of the target's own rows names it
    taken: list[tuple[str, Any, Any, bool]] = []

    async def shadow_turns(
        org: str, ns: str, named: Any, *, reached: Any, apply: bool
    ) -> dict[str, int]:
        taken.append((ns, named, reached, apply))
        return {"loom.memory_chunks": 1, "loom.memory_evidence": 1}

    monkeypatch.setattr(derived_erasure, "shadow_turns", shadow_turns)
    n, _detail = await _step("org")
    reached = steps_labels.reached_where("c~derived", (7, 8), (), None)
    assert taken == [("c~derived", {"e1": {("s1", "p1")}}, reached, True)]
    assert "turns:d" not in erased["order"] and "held:d" not in erased["order"]
    # The plan does not reach the shadow's target.
    assert erased["targets"] == [("c~derived", None)]
    # Each namespace's rows and its asks, the two documents, and the turns' two rows.
    assert n == 2 * (len(steps_labels.REACH_TABLES) + 1) + 2 + 2


async def test_a_shadows_turns_are_read_before_any_row_goes_with_its_targets_reach(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step reads a shadow's turns with the target's reach and the set ids the plan
    admits there before it deletes a row of either, whichever order the reach lists them
    in; then the shadow's rows go, right after its turns, then the target's, and the
    documents only once every namespace's rows went."""

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        return {"c": Reached((), ("r#5:everyone",)), "c~derived": Reached((7,), ())}

    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    await _step({"c": [0], "c~derived": [7]})
    order = erased["order"]
    rows = [i for i, step in enumerate(order) if step in steps_labels.REACH_TABLES]
    assert order.index("turns:c~derived") < rows[0] and rows[-1] < order.index("documents")
    assert erased["targets"] == [("c~derived", ((), ("r#5:everyone",), [0]))]
    tables = len(steps_labels.REACH_TABLES)
    # An ask is bound to its target's name, whichever namespace's reach takes it.
    namespaces = [p["ns"] for t, _w, p in erased["deletes"] if t != steps_labels.CHANGE_REQUESTS]
    assert namespaces == ["c~derived"] * tables + ["c"] * tables


async def test_each_shadows_rows_go_right_after_its_turns_in_a_plan_of_two_shadows(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two derived shadows and their targets reached, the step reads a shadow's turns,
    then deletes the rows of that shadow and of its target, before it reads the next
    shadow's turns: no other namespace's deletes fall between a shadow's turns and its
    rows."""

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        return {
            "b": Reached((), ("r#5:everyone",)),
            "b~derived": Reached((7,), ()),
            "a": Reached((), ("r#5:everyone",)),
            "a~derived": Reached((7,), ()),
        }

    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    await _step("org")
    deletes = iter(p["ns"] for t, _w, p in erased["deletes"] if t != steps_labels.CHANGE_REQUESTS)
    seen = [
        step if step.startswith("turns:") else f"rows:{next(deletes)}"
        for step in erased["order"]
        if step.startswith("turns:") or step in steps_labels.REACH_TABLES
    ]
    tables = len(steps_labels.REACH_TABLES)
    assert seen == [
        "turns:a~derived",
        *["rows:a~derived"] * tables,
        *["rows:a"] * tables,
        "turns:b~derived",
        *["rows:b~derived"] * tables,
        *["rows:b"] * tables,
    ]
    assert [ns for ns, _target in erased["targets"]] == ["a~derived", "b~derived"]


def _sort_keys() -> dict[str, list[str]]:
    """Each table's sort key columns, from the dumped schema."""
    schema = (Path(__file__).resolve().parents[2] / "schemas" / "schema.sql").read_text()
    out = {}
    for name, body in re.findall(
        r"CREATE TABLE IF NOT EXISTS (loom\.\w+)\n(.*?)(?:SETTINGS|;)", schema, re.S
    ):
        if order := re.search(r"^ORDER BY \(?(.*?)\)?$", body, re.M):
            out[name] = [c.strip() for c in order.group(1).split(",")]
    return out


def _columns(key: tuple[str, ...]) -> set[str]:
    return {re.sub(r"^toString\((\w+)\)$", r"\1", c) for c in key}


def test_each_family_keys_its_versions_by_the_sort_key_less_the_version() -> None:
    """A key that left out a sort column would take every row sharing the rest whole; one
    that named a column outside it would leave a version behind."""
    sort_keys = _sort_keys()
    families = steps_labels.FAMILIES
    tables = [t for f in families for t, _ in (*f.versions, *f.dependents)]
    assert len(tables) == len(set(tables))
    assert set(tables) | set(steps_labels.APPENDED) | {steps_labels.THREADS} == set(
        steps_labels.REACH_TABLES
    )
    # The tables in no family append rows that replace none; a thread loses its title alone.
    assert steps_labels.APPENDED == ("loom.conversations",)
    assert steps_labels.THREADS not in tables
    for family in families:
        for table, order in family.versions:
            rest = set(sort_keys[table]) - {"org", "namespace", order}
            if table in ("loom.memory_records", "loom.memory_record_versions"):
                rest -= {"memory_key"}  # a record id names one record, whatever its key
            if table == "loom.session_brief_revisions":
                rest -= {"revision"}  # each revision of a brief is a version of its key
            assert rest == _columns(family.key), table
        for table, key in family.dependents:
            assert len(key) == len(family.key), table


async def test_a_row_without_a_plan_erases_nothing(erased: dict[str, Any]) -> None:
    """A saga an older build registered stores no plan."""
    row: dict[str, Any] = {"detail": ""}
    with label_reach.request_scope(row):
        assert await label_reach.erase_label_reached("acme", "r") == 0
    assert erased["deletes"] == [] and row["detail"] == ""


def test_the_receipt_reads_the_count_the_step_wrote() -> None:
    assert label_reach.outside(json.dumps({"label_reach": "org", "label_outside": 3})) == 3
    assert label_reach.outside("") is None
    assert label_reach.outside("not json") is None


def test_the_step_runs_right_after_the_incarnation_bump() -> None:
    names = [name for name, _ in saga_steps.NAMESPACE_STEPS]
    assert names[names.index("namespace_incarnations.bump") + 1] == "label_reached.erase"


def test_the_reach_tables_carry_the_label_columns_and_leave_documents_to_their_steps() -> None:
    from server.erasure.store.mutations import DOC_FILTER_KINDS

    assert not set(steps_labels.REACH_TABLES) & set(DOC_FILTER_KINDS)
    assert {"loom.memory", "loom.memory_versions", "loom.conversation_threads"} <= set(
        steps_labels.REACH_TABLES
    )
    where, params = steps_labels.reached_where("d", [7], ["r#5:everyone"], [0])
    assert "label_set_id IN {reach_sets:Array(UInt64)}" in where
    assert "label_set_id IN {admitted:Array(UInt64)}" in where
    assert params == {
        "ns": "d",
        "reach_sets": [7],
        "reach_entries": ["r#5:everyone"],
        "admitted": [0],
    }


def test_a_postgres_reach_matches_the_label_columns_and_a_heads_fields() -> None:
    from server.erasure.store import steps_pg

    reach = steps_pg.LabelReach((2**64 - 1,), ("r#5:everyone",), None)
    assert reach.args() == [[-1], ["r#5:everyone"], None]
    assert reach.args(jsonb=True) == [[str(2**64 - 1)], ["r#5:everyone"], None]
    assert "reach_removed && $5::text[]" in steps_pg.reach_pred(4)
    assert "row->'reach_removed'" in steps_pg.reach_pred(4, row="row")


async def test_the_postgres_half_marks_nothing_in_the_ledger_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step runs again after a restore of either store: a mark of its Postgres half
    would let the saga resumed after a ClickHouse restore skip its ClickHouse half."""
    from server.erasure.store import steps_pg

    calls: list[str] = []

    async def erase_once(org: str, names: Any, user_id: Any, *, reach: Any) -> Any:
        calls.append("heads")
        return 1, []

    async def nothing(*a: Any, **k: Any) -> Any:
        return []

    async def blocks(*a: Any, marks: bool = True, **k: Any) -> int:
        calls.append(f"blocks:marks={marks}")
        return 1

    async def untitle(org: str, ns: str, reach: Any) -> int:
        calls.append("titles")
        return 1

    async def mark_step(conn: Any, org: str) -> None:
        raise AssertionError("the reach marked the ledger row")

    monkeypatch.setattr(steps_pg, "_erase_once", erase_once)
    monkeypatch.setattr(steps_pg.content_deliveries, "in_scope", nothing)
    monkeypatch.setattr(steps_pg.content_deliveries, "wait_gone", nothing)
    monkeypatch.setattr(steps_pg.pg, "wait_out", nothing)
    monkeypatch.setattr(steps_pg, "_erase_in_pages", blocks)
    monkeypatch.setattr(steps_pg, "_untitle_reached", untitle)
    monkeypatch.setattr(steps_pg, "_mark_step", mark_step)
    reach = steps_pg.LabelReach((7,), (), None)
    assert await steps_pg.delete_pg_reached("acme", "c~derived", reach) == 3
    assert calls == ["heads", "blocks:marks=False", "titles"]


async def test_a_document_held_stays_waiting_and_one_left_otherwise_runs_the_step_again(
    erased: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held document is kept with a wait row naming the versions the step would take,
    which the release leg takes, and is not counted erased: one taken whole, or one whose
    latest version stays, which loses nothing meanwhile. One a step left that no hold
    covers runs the step again. One read of the holds answers both."""
    erased["held"] = {"doc-held": (3,), "doc-old": (5,)}
    docs = [*_DOCS, ReachedDocument("doc-free", False, (6, 7))]
    waiting = {"doc-old": (1,), "doc-held": (4,)}
    taken = await label_reach._erase_documents("acme", "e", "c~derived", docs, reference="")
    assert taken == (1 + 2, waiting)
    assert erased["hold_reads"] == [["doc-old", "doc-free", "doc-held"]]
    assert erased["waits"] == [
        (
            "c~derived",
            label_reach.WAIT_SCOPE,
            {"doc-old": (5,), "doc-held": (3,)},
            {"doc-old": ["version:1"], "doc-held": ["version:4"]},
            "",
        )
    ]
    assert erased["versions"] == [("c~derived", {"doc-free": (6, 7)})]
    assert label_reach.WAIT_SCOPE in hold_waits.RELEASE_RUNNERS
    assert "server.erasure.app.label_reach" in hold_waits.RUNNER_MODULES

    async def run_page(org: str, ns: str, docs: Any, *, erasure_id: str) -> list[str]:
        return ["doc-1"]

    erased["held"] = {}
    monkeypatch.setattr(hold_waits, "run_page", run_page)
    with pytest.raises(hold_waits.ReleaseLeft):
        await label_reach._erase_documents("acme", "e", "c~derived", _DOCS, reference="")


async def test_a_document_written_again_since_the_read_loses_the_versions_read_alone(
    erased: dict[str, Any],
) -> None:
    """The document steps delete every row of an address: a document whose latest version
    the plan took, written again before its page ran, keeps the newer version and loses
    the versions the step read."""
    erased["stored"] = {"doc-1": {2, 3, 9}}
    taken = await label_reach._erase_documents("acme", "e", "c~derived", _DOCS, reference="")
    assert taken == (0 + 3, {"doc-held": (4,)})
    assert erased["docs"] == [("c~derived", ["doc-held"])]
    assert erased["versions"] == [("c~derived", {"doc-old": (1,), "doc-1": (2, 3)})]


async def test_the_reads_that_decide_what_the_step_takes_are_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reads of the documents, keys, threads and episodes the step takes, and the
    page's and the release's read of the stored versions before a delete by address, see
    every replica's newest versions: a version the first read missed and the page's saw
    would read as written again and stay, a key would leave an older version to be served
    again, and a delete by address would take a newer version."""
    from server.core.ch import sequential_reads_active

    seen: list[bool] = []

    class _Reads:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            seen.append(sequential_reads_active())
            if "groupUniqArray(version) AS versions" in sql:
                return [{"source_uri": "doc-1", "versions": [2, 3]}]
            return []

    async def delete_scoped(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(steps_labels, "_default_client", _Reads)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    found = await steps_labels.stored_versions("acme", "c~derived", ["doc-1"])
    assert found == {"doc-1": frozenset({2, 3})}
    await steps_labels.reached_documents("acme", "c~derived", [7], [], None)
    await steps_labels.erase_reached("acme", "c~derived", [7], [], None)
    await steps_labels.reached_episodes("acme", "c~derived", [7], [], None)
    await steps_labels.version_labels("acme", "c~derived", {"doc-1": (2,)})
    # The stored versions, the documents, each family's keys, the newest threads, the
    # episodes no version left carries the label of, and the labels of versions a release
    # takes: an episode a version on another replica carries stays.
    assert seen == [True] * (5 + len(steps_labels.FAMILIES))


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The release runner over fakes: the stored versions of each document, the holds, and
    what it runs and deletes."""
    seen: dict[str, Any] = {
        "held": {},
        "stored": {},
        "docs": [],
        "versions": [],
        "order": [],
        "drafts": [],
    }

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: seen["held"][u] for u in uris if u in seen["held"]}

    async def delete_drafts(org: str, ns: str, ids: Any) -> int:
        seen["drafts"].append((ns, list(ids)))
        seen["order"].append("drafts")
        return len(ids)

    async def stored_versions(org: str, ns: str, uris: Any) -> dict[str, frozenset[int]]:
        return {u: frozenset(seen["stored"][u]) for u in uris if u in seen["stored"]}

    async def run_page(org: str, ns: str, docs: Any, *, erasure_id: str) -> list[str]:
        seen["docs"].append(list(docs))
        return []

    async def erase_versions(org: str, erasure_id: str, ns: str, versions: Any) -> int:
        seen["versions"].append(dict(versions))
        seen["order"].append("versions")
        if seen.get("fail_versions"):
            # The rows of `loom.documents` go last: some went before the failure.
            seen["fail_versions"] = False
            for uri, vs in versions.items():
                seen["stored"][uri] = set(seen["stored"][uri]) - set(vs)
            raise OverloadedError("the versions' delete fails part way")
        return sum(map(len, versions.values()))

    async def version_labels(org: str, ns: str, versions: Any) -> list[Any]:
        seen["order"].append(("labels", dict(versions)))
        return [(uri, 7, []) for uri in sorted(versions)]

    async def labelled_episodes(org: str, ns: str, labels: Any, **kw: Any) -> list[tuple[str, ...]]:
        seen["order"].append(("episodes", list(labels), dict(kw.get("leaving", {}))))
        return [(org, ns, uri, "code", "m1") for uri, _set, _removed in labels]

    async def delete_episodes(org: str, ns: str, keys: Any) -> None:
        seen["order"].append(("deleted", list(keys)))

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(steps_labels, "stored_versions", stored_versions)
    monkeypatch.setattr(steps_labels, "version_labels", version_labels)
    monkeypatch.setattr(steps_labels, "labelled_episodes", labelled_episodes)
    monkeypatch.setattr(steps_labels, "delete_episodes", delete_episodes)
    monkeypatch.setattr(label_reach, "_erase_versions", erase_versions)
    monkeypatch.setattr(steps_labels, "delete_drafts", delete_drafts)
    monkeypatch.setattr(hold_waits, "run_page", run_page)
    return seen


def _waits(named: dict[str, list[int]]) -> list[dict[str, Any]]:
    return [
        {"source_uri": uri, "decision_keys": label_reach.version_keys(vs)}
        for uri, vs in named.items()
    ]


async def test_a_release_takes_the_versions_its_wait_row_names_and_never_a_newer_one(
    released: dict[str, Any],
) -> None:
    """A document unchanged since the step goes whole; one written again during the hold,
    or whose latest version stayed, loses the named versions alone; one gone since needs
    nothing more than the document steps' check; one held again waits."""
    released["stored"] = {"same": {1, 2}, "rewritten": {2, 3}, "older": {1, 5}, "held": {4}}
    released["held"] = {"held": (9,)}
    rows = _waits({"same": [1, 2], "rewritten": [2], "older": [1], "gone": [8], "held": [4]})
    docs = [str(r["source_uri"]) for r in rows]
    with pytest.raises(hold_waits.ReleaseLeft) as left:
        await label_reach.release_reached("acme", "c~derived", docs, erasure_id="e", rows=rows)
    assert left.value.left == ("held",)
    assert released["docs"] == [["same", "gone"]]
    assert released["versions"] == [{"older": [1], "rewritten": [2]}]
    # A shadow's taken versions' labels are read, and the episodes no version left once
    # they go carries one of go, before the versions and again after them.
    taken = {"older": [1], "rewritten": [2]}
    labelled = [("older", 7, []), ("rewritten", 7, [])]
    at = ("acme", "c~derived")
    swept = [
        ("episodes", labelled, taken),
        ("deleted", [(*at, uri, "code", "m1") for uri in ("older", "rewritten")]),
    ]
    assert released["order"] == [("labels", taken), *swept, "versions", *swept]
    released["order"].clear()
    with pytest.raises(hold_waits.ReleaseLeft):
        await label_reach.release_reached("acme", "c", docs, erasure_id="e", rows=rows)
    assert released["order"] == ["versions"]  # a target's episodes carry no label


async def test_a_release_takes_each_draft_its_wait_row_names_and_runs_no_document_step_for_it(
    released: dict[str, Any],
) -> None:
    """A wait row names the reached drafts the step left at a held address (`DRAFT_KEY`),
    beside the versions of a held document or alone. Once no hold keeps the address each
    named draft goes whole, by its id, before the documents. Fails when a named draft
    stays, so its text and the erased incarnation's removal outlive the hold, or when an
    address whose row names no version goes through the document steps, which would take
    every other draft there and a document the step never reached."""
    released["stored"] = {"same": {1}, "kept": {3}}
    released["held"] = {"held": (9,)}
    named = {
        "same": ["version:1", "draft:d-1"],
        "new.md": ["draft:d-2", "draft:d-3"],
        "kept": ["draft:d-4"],
        "held": ["draft:d-5"],
    }
    rows = [{"source_uri": uri, "decision_keys": keys} for uri, keys in named.items()]
    with pytest.raises(hold_waits.ReleaseLeft) as left:
        await label_reach.release_reached("acme", "c", list(named), erasure_id="e", rows=rows)
    assert left.value.left == ("held",)
    assert released["drafts"] == [("c", ["d-1", "d-2", "d-3", "d-4"])]
    assert released["docs"] == [["same"]]
    assert released["order"] == ["drafts", "versions"] and released["versions"] == [{}]
    assert label_reach.draft_keys(["d-3", "d-2"]) == named["new.md"]
    for scope_type in (label_reach.WAIT_SCOPE, label_reach.DRAFT_WAIT_SCOPE):
        assert hold_waits.RELEASE_RUNNERS[scope_type].run is label_reach.release_reached


async def test_a_release_stopped_once_its_versions_began_to_go_has_taken_their_episodes(
    released: dict[str, Any],
) -> None:
    """A release whose delete of the taken versions fails part way, after some of their
    rows of `loom.documents` went, has taken their episodes already: their labels were read
    and the sweep ran before any version went. Its rerun reads the stored versions again,
    finds none of the named ones left and completes. Fails when the sweep runs after the
    versions: the rerun reads no label, so their episodes stay."""
    released["stored"] = {"rewritten": {2, 3}}
    released["fail_versions"] = True
    rows = _waits({"rewritten": [2]})
    with pytest.raises(OverloadedError):
        await label_reach.release_reached(
            "acme", "c~derived", ["rewritten"], erasure_id="e", rows=rows
        )
    await label_reach.release_reached("acme", "c~derived", ["rewritten"], erasure_id="e", rows=rows)
    deleted = [step for step in released["order"] if step[0] == "deleted"]
    assert deleted == [("deleted", [("acme", "c~derived", "rewritten", "code", "m1")])]


async def test_the_documents_run_in_pages_halved_on_overflow_and_ask_one_index_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page whose documents overflow one filter runs as two halves, a document a step
    left that no hold keeps runs the step again once every page ran, and the namespace's
    document index is asked to rebuild once, after the last page: also when a page fails,
    since a rerun no longer finds the documents erased before it, where a refused request
    leaves the page's own error raised."""
    from server.erasure.domain.held_scope import FilterOverflow

    runs: list[list[str]] = []
    purges: list[str] = []
    refused = {"purge": False}

    async def run_docs(org: str, ns: str, docs: Any, **_: Any) -> None:
        if len(docs) > 2:
            raise FilterOverflow("past one filter")
        runs.append(list(docs))
        hold_waits.note_index_due(ns)
        if "failing" in docs:
            raise RuntimeError("a step failed")
        if left := [d for d in docs if d.startswith("left")]:
            raise hold_waits.ReleaseLeft(left)

    async def stored_versions(org: str, ns: str, uris: Any) -> dict[str, frozenset[int]]:
        return {u: frozenset({1}) for u in uris}

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    async def record_waits(*_: Any, **__: Any) -> int:
        return 0

    async def request_purge(spec: Any, org: str, ns: str, **_: Any) -> None:
        assert spec is DOCUMENT_INDEX
        if refused["purge"]:
            raise ConnectionError("index state unreachable")
        purges.append(ns)

    monkeypatch.setattr(hold_waits, "_run_docs", run_docs)
    monkeypatch.setattr(hold_waits, "RELEASE_PAGE", 4)
    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
    monkeypatch.setattr(hold_waits.index_state, "request_purge", request_purge)
    monkeypatch.setattr(steps_labels, "stored_versions", stored_versions)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)

    def whole(*uris: str) -> list[ReachedDocument]:
        return [ReachedDocument(u, True, (1,)) for u in uris]

    async def erase(docs: list[ReachedDocument]) -> Any:
        return await label_reach._erase_documents("acme", "e", "c", docs, reference="")

    docs = [f"doc-{i}" for i in range(6)]
    assert await erase(whole(*docs)) == (6, {})
    assert runs == [docs[:2], docs[2:4], docs[4:]]
    assert purges == ["c"]
    with pytest.raises(hold_waits.ReleaseLeft) as left:
        await erase(whole("left-1", "doc-0", "left-2"))
    assert left.value.left == ("left-1", "left-2")
    assert purges == ["c", "c"]
    with pytest.raises(RuntimeError):
        await erase(whole("doc-0", "failing"))
    assert purges == ["c", "c", "c"]
    refused["purge"] = True
    with pytest.raises(RuntimeError, match="a step failed"):
        await erase(whole("doc-0", "failing"))


async def test_a_released_documents_vector_copies_wait_for_the_legs_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release runner's documents go through the document steps inside the leg's own
    run of the page, so the leg rebuilds the index and keeps their rows waiting until the
    copies are gone, as every other runner's."""

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {}

    async def stored_versions(org: str, ns: str, uris: Any) -> dict[str, frozenset[int]]:
        return {u: frozenset({1}) for u in uris}

    async def run_docs(org: str, ns: str, docs: Any, **_: Any) -> None:
        hold_waits.note_index_due(ns)

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(steps_labels, "stored_versions", stored_versions)
    monkeypatch.setattr(hold_waits, "_run_docs", run_docs)
    runner = hold_waits.RELEASE_RUNNERS[label_reach.WAIT_SCOPE]
    rows = _waits({"same": [1]})
    assert await hold_waits._attempt("acme", "c~derived", runner, "e", rows) == (set(), True)


@pytest.fixture
def versions_taken(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`_erase_versions` over fakes: what each of its deletes is sent, in order, and the
    fake `sleep` its fill waits take."""
    from server.erasure.domain import held_scope
    from server.knowledge.app import speaker_documents

    seen: dict[str, Any] = {"order": [], "filters": [], "copies": [], "purges": [], "slept": []}
    order: list[str] = seen["order"]
    filters: list[held_scope.DocFilter] = seen["filters"]

    async def versions_with_vectors(org: str, ns: str, versions: Any) -> bool:
        return False

    async def taken_originals(org: str, ns: str, versions: Any) -> list[str]:
        return ["sha-a", "sha-b"]

    async def document_steps(org: str, ns: str, f: Any, *, erasure_id: str, user_id: str) -> None:
        order.append("originals")
        filters.append(f)

    async def delete_version_chunks(org: str, ns: str, versions: Any) -> None:
        order.append("chunks")

    async def copy_fill(wait: Any, org: str, namespaces: Any) -> float:
        return 2.0

    async def index_fill(spec: Any, org: str, namespaces: Any) -> float:
        return 5.0

    async def sleep(seconds: float) -> None:
        order.append("fills")
        seen["slept"].append(seconds)

    async def recentre_and_delete(org: str, erased: Any, delete: Any, **kw: Any) -> int:
        order.append("copies")
        seen["copies"].append((erased, kw))
        return 1

    async def taken_revisions(org: str, ns: str, versions: Any) -> dict[str, list[int]]:
        return {"doc": [1]}

    async def purge_revisions(org: str, ns: str, revisions: Any, **kw: Any) -> None:
        order.append("revisions")
        seen["purges"].append((dict(revisions), kw))

    async def delete_version_documents(org: str, ns: str, versions: Any) -> None:
        order.append("documents")

    monkeypatch.setattr(steps_labels, "versions_with_vectors", versions_with_vectors)
    monkeypatch.setattr(steps_labels, "taken_originals", taken_originals)
    monkeypatch.setattr(steps_labels, "delete_version_chunks", delete_version_chunks)
    monkeypatch.setattr(steps_labels, "taken_revisions", taken_revisions)
    monkeypatch.setattr(steps_labels, "delete_version_documents", delete_version_documents)
    monkeypatch.setattr(hold_waits, "_document_steps", document_steps)
    monkeypatch.setattr(label_reach.index_state, "slot_fill_wait_seconds", copy_fill)
    monkeypatch.setattr(label_reach.index_state, "fill_wait_seconds", index_fill)
    monkeypatch.setattr(
        label_reach.vector_ivf_maintenance, "recentre_and_delete", recentre_and_delete
    )
    monkeypatch.setattr(speaker_documents, "purge_revisions", purge_revisions)
    seen["sleep"] = sleep
    return seen


async def test_a_taken_versions_rows_go_in_order_their_documents_rows_last(
    versions_taken: dict[str, Any],
) -> None:
    """Fails when a taken version's vector copies stay (a copy row holds its vectors and
    its label columns), when they go before the fills that read its chunks are waited
    out, which would write a copy back, when the rows of the revisions only the taken
    versions hold stay (their parses, turn maps, held values, datasets), or when the rows
    of `loom.documents`, which a rerun reads the versions from, go before any of them.
    The originals go first, so a rerun reads them again."""
    seen = versions_taken
    taken = {"doc": (1,), "none": ()}
    assert await label_reach._erase_versions("acme", "e", "c", taken, sleep=seen["sleep"]) == 1
    assert seen["order"] == [
        "originals",
        "chunks",
        "fills",
        "fills",
        "copies",
        "revisions",
        "documents",
    ]
    # The copy back-fill's wait, then the document index's, as the namespace step waits.
    assert seen["slept"] == [2.0, 5.0]
    ((copies, kw),) = seen["copies"]
    assert copies == steps_labels.version_copies("c", {"doc": (1,)})
    # Every cluster of the namespace moves, as the document step's re-centre under a filter
    # moves them, and the clusters a delete outside the lease recorded there move too.
    assert kw == {"whole": ["c"], "namespaces": ["c"], "erasure": "e"}
    assert seen["purges"] == [({"doc": [1]}, {"pass_id": "e", "actor": label_reach.ERASURE_ACTOR})]
    seen["copies"].clear()
    seen["order"].clear()
    await label_reach._erase_versions("acme", "e", "c~derived", {"doc": (1,)}, sleep=seen["sleep"])
    # A derived shadow's clusters, trained within its label sets, go whole: the erasure
    # drops them (`vector_ivf_maintenance.drop_shadow_clusters`).
    assert seen["copies"][0][1]["whole"] == ["c~derived"]
    # A shadow's episodes go after its versions, by their own labels: the step's sweep
    # and the release's (`_erase_episodes`, `release_reached`).
    assert seen["order"][-2:] == ["revisions", "documents"]


async def test_a_taken_versions_vectors_in_a_later_graph_table_note_the_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of a taken version's vector copies looks in the first graph
    table alone: a namespace whose index was placed in another holds its copies there,
    and with no rebuild noted they would stay after the step."""
    from server.erasure.store.steps_held import GRAPH_TABLES

    class _Placed:
        """A namespace whose index is in the third graph table."""

        def __init__(self) -> None:
            self.sent: list[tuple[str, dict[str, Any]]] = []

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            self.sent.append((sql, dict(params or {})))
            return [{"source_uri": "doc"}] if f"FROM {GRAPH_TABLES[2]} WHERE" in sql else []

    ch = _Placed()
    monkeypatch.setattr(steps_labels, "versions_with_vectors", _VERSIONS_WITH_VECTORS)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    with hold_waits.index_due() as due:
        await label_reach._erase_versions(
            "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
        )
    assert due == {"c"}
    (staging_sql, staging_params), (graph_sql, graph_params) = ch.sent
    assert (
        "FROM loom.chunk_vectors_staging WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (source_uri, doc_version) IN {pairs:Array(Tuple(String, UInt64))}"
    ) in staging_sql
    assert staging_params == {"org": "acme", "ns": "c", "pairs": [("doc", 1)]}
    for table in GRAPH_TABLES:
        assert (
            f"FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND (source_uri, doc_version) IN {pairs:Array(Tuple(String, UInt64))}"
        ) in graph_sql
    assert graph_params == {"org": "acme", "ns": "c", "pairs": [("doc", 1)]}


async def test_a_taken_versions_vectors_in_staging_alone_note_the_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that finished its fill without swapping holds the taken version's vectors
    in the staging table only; the first read finds them there and skips the graph tables
    and the second read."""

    class _Staged:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            self.sent.append(sql)
            return [{"source_uri": "doc"}] if "FROM loom.chunk_vectors_staging WHERE" in sql else []

    ch = _Staged()
    monkeypatch.setattr(steps_labels, "versions_with_vectors", _VERSIONS_WITH_VECTORS)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: ch)
    with hold_waits.index_due() as due:
        await label_reach._erase_versions(
            "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
        )
    assert due == {"c"}
    assert len(ch.sent) == 1 and "FROM loom.chunk_vectors_staging WHERE" in ch.sent[0]


@pytest.mark.parametrize("target", ["staging", "graph"])
async def test_a_fill_that_lands_during_version_erase_notes_the_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """When a fill lands between the first read and `_erase_copies`' fill wait, the second
    sequential read finds the vectors in staging or a graph table and notes the rebuild."""
    from server.core.ch import sequential_reads_active
    from server.erasure.store.steps_held import GRAPH_TABLES

    order: list[str] = versions_taken["order"]
    filled = False
    seq_flags: list[bool] = []
    reads: list[str] = []
    landed_table = "loom.chunk_vectors_staging" if target == "staging" else GRAPH_TABLES[0]

    async def recentre_and_delete(org: str, erased: Any, delete: Any, **kw: Any) -> int:
        nonlocal filled
        order.append("copies")
        filled = True
        return 1

    class _Raced:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            order.append("vec_read")
            seq_flags.append(sequential_reads_active())
            reads.append(sql)
            return [{"source_uri": "doc"}] if filled and f"FROM {landed_table} WHERE" in sql else []

    monkeypatch.setattr(
        label_reach.vector_ivf_maintenance, "recentre_and_delete", recentre_and_delete
    )
    monkeypatch.setattr(steps_labels, "versions_with_vectors", _VERSIONS_WITH_VECTORS)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: _Raced())
    with hold_waits.index_due() as due:
        await label_reach._erase_versions(
            "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
        )
    assert due == {"c"}
    assert all(seq_flags)
    # First pass reads staging + graph (both empty); after "copies", second pass hits target.
    copies_at = order.index("copies")
    assert order[:2] == ["vec_read", "vec_read"]
    assert "vec_read" in order[copies_at + 1 :]


async def test_a_fill_that_lands_during_release_version_erase_notes_the_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`release_reached` takes partial versions through `_erase_versions` inside its
    `index_due` block; a fill landing during the release notes the rebuild."""
    seen_calls = 0

    async def no_holds(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def stored(*_a: Any, **_k: Any) -> dict[str, frozenset[int]]:
        return {"doc": frozenset({1, 2})}

    async def vectors(*_a: Any, **_k: Any) -> bool:
        nonlocal seen_calls
        seen_calls += 1
        return seen_calls > 1

    monkeypatch.setattr(label_reach.legal_holds, "held_documents", no_holds)
    monkeypatch.setattr(steps_labels, "stored_versions", stored)
    monkeypatch.setattr(steps_labels, "versions_with_vectors", vectors)
    rows = [{"source_uri": "doc", "decision_keys": ["version:1"]}]
    with hold_waits.index_due() as due:
        await label_reach.release_reached("acme", "c", ["doc"], erasure_id="e", rows=rows)
    assert due == {"c"}
    assert seen_calls == 2


@pytest.mark.parametrize("fail_at", ["chunks", "copies", "second_read"])
async def test_version_erase_failure_after_empty_vector_read_notes_the_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    """A failure in chunk deletion, copy deletion, or the second vector read after an empty
    first read propagates and still asks for the rebuild unread."""
    rebuilds: list[tuple[str, str, bool]] = []
    calls = 0

    async def vectors(*_a: Any, **_k: Any) -> bool:
        nonlocal calls
        calls += 1
        if fail_at == "second_read" and calls > 1:
            raise RuntimeError("boom")
        return False

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    async def request_rebuild(org: str, ns: str, *, failed: bool = False) -> None:
        rebuilds.append((org, ns, failed))

    monkeypatch.setattr(steps_labels, "versions_with_vectors", vectors)
    monkeypatch.setattr(hold_waits, "request_rebuild", request_rebuild)
    if fail_at == "chunks":
        monkeypatch.setattr(steps_labels, "delete_version_chunks", boom)
    elif fail_at == "copies":
        monkeypatch.setattr(label_reach.vector_ivf_maintenance, "recentre_and_delete", boom)

    with pytest.raises(RuntimeError, match="boom"):
        async with label_reach._index_rebuilt("acme", "c"):
            await label_reach._erase_versions(
                "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
            )
    assert rebuilds == [("acme", "c", True)]


async def test_version_erase_with_no_vectors_before_or_after_skips_rebuild(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When neither read finds a vector copy, `_erase_versions` checks twice and asks for
    no rebuild."""
    order: list[str] = versions_taken["order"]

    async def no_vectors(*_a: Any, **_k: Any) -> bool:
        order.append("vec_read")
        return False

    monkeypatch.setattr(steps_labels, "versions_with_vectors", no_vectors)
    with hold_waits.index_due() as due:
        await label_reach._erase_versions(
            "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
        )
    assert due == set()
    assert order.count("vec_read") == 2
    assert order.index("vec_read") < order.index("chunks")
    assert order.index("copies") < len(order) - 1 - order[::-1].index("vec_read")


async def test_the_revision_purges_take_the_purges_own_address_bound(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the taken revisions are purged in pages other than the addresses one
    purge call takes: a smaller page sends more deletes per address, a larger one is
    refused by the purge."""
    from server.knowledge.app import speaker_documents

    async def taken_revisions(org: str, ns: str, versions: Any) -> dict[str, list[int]]:
        return {"a": [1], "b": [2], "c": [3]}

    monkeypatch.setattr(steps_labels, "taken_revisions", taken_revisions)
    monkeypatch.setattr(speaker_documents, "PURGE_ADDRESSES_MAX", 2)
    taken = {"a": (1,), "b": (2,), "c": (3,)}
    await label_reach._erase_versions("acme", "e", "c", taken, sleep=versions_taken["sleep"])
    assert [purged for purged, _ in versions_taken["purges"]] == [
        {"a": [1], "b": [2]},
        {"c": [3]},
    ]


async def test_a_taken_versions_originals_go_under_a_filter_naming_no_document(
    versions_taken: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The originals only the taken versions name go through the document steps under an
    include filter that names those originals and no document; a list past one filter runs
    as two halves."""
    from server.erasure.domain import held_scope

    filters: list[held_scope.DocFilter] = versions_taken["filters"]
    await label_reach._erase_versions(
        "acme", "e", "c", {"doc": (1,)}, sleep=versions_taken["sleep"]
    )
    (f,) = filters
    assert (f.mode, f.docs, f.doc_keys, f.version_ids) == ("include", (), (), ())
    assert {b for part in f.blobs for b in part} == {("c", "sha-a"), ("c", "sha-b")}
    assert f.predicate("doc")[0] == " AND 0"

    real = held_scope.include

    def include(chunk: Any, docs: Any, keys: Any, versions: Any, blobs: Any) -> Any:
        return None if len(blobs) > 1 else real(chunk, docs, keys, versions, blobs)

    monkeypatch.setattr(hold_waits, "include", include)
    filters.clear()
    await hold_waits.run_originals("acme", "c", ["sha-a", "sha-b"], erasure_id="e")
    assert [[b for part in f.blobs for b in part] for f in filters] == [
        [("c", "sha-a")],
        [("c", "sha-b")],
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_originals_and_the_outside_count_follow_what_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A taken version's original goes unless another stored version names it, as its
    original or as its extraction artifact; a held document's versions its wait row names
    are not counted outside, since its release takes them."""
    versions = [
        # (document, version, label set id, original, artifact): sets 7 and 8 reached, 7
        # admitted
        ("held", 1, 8, "sha-old", ""),
        ("held", 2, 7, "sha-new", ""),
        ("kept", 1, 7, "sha-shared", ""),
        ("kept", 2, 9, "sha-kept", ""),
        ("other", 1, 9, "sha-other", "sha-shared"),
    ]
    # Each row ingested in its own month, so each stays in its own partition.
    rows = ", ".join(
        f"('o', 'c~derived', '{uri}', 'x', {v}, toDateTime('2026-0{i}-05 00:00:00'), "
        f"{set_id}, '{blob}', '{artifact}')"
        for i, (uri, v, set_id, blob, artifact) in enumerate(versions, 1)
    )
    ch = clickhouse_local.SentCH(
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("memory_change_requests"),
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
        f"ingested_at, label_set_id, blob_path, artifact_sha256) VALUES {rows}",
    )
    taken = await steps_labels.taken_originals(
        "o", "c~derived", {"held": (1,), "kept": (1,)}, ch=ch
    )
    assert taken == ["sha-old"]
    monkeypatch.setattr(steps_labels, "_OUTSIDE_TABLES", ("loom.documents",))
    outside = ("o", "c~derived", [7, 8], [], [7])
    # held's version 1: reached by set 8, which the plan leaves.
    assert await steps_labels.count_outside(*outside, ch=ch) == 1
    assert await steps_labels.count_outside(*outside, waiting={"held": (1, 2)}, ch=ch) == 0


def test_the_outside_count_counts_each_link_once() -> None:
    """The link ends are the links again, by end, written by their view."""
    assert "loom.item_links" in steps_labels._OUTSIDE_TABLES
    assert "loom.item_link_ends" not in steps_labels._OUTSIDE_TABLES


def _document_version(uri: str, version: int, month: int, set_id: int) -> str:
    """One version of a document of `c~derived`, ingested in `month`, its own part."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at, "
        f"label_set_id) VALUES ('o', 'c~derived', '{uri}', 'x', {version}, "
        f"toDateTime('2026-0{month}-05 00:00:00'), {set_id})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_the_outside_count_reads_each_table_as_merged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outside count reads each table as its merges leave it, so a rerun counts the
    same rows before and after a merge: a key's versions in one partition count as their
    newest, a version stored in another partition counts on its own, and a table that
    replaces no row counts each one."""
    ch = clickhouse_local.SentCH(
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("skills"),
        clickhouse_local.ddl("memory_change_requests"),
        # Each version its own unmerged part: sets 7 and 8 reached, 7 admitted, 9 not.
        _document_version("relabelled", 1, 1, 8),  # replaced by version 2 of its month
        _document_version("relabelled", 2, 1, 9),
        _document_version("rewritten", 1, 1, 8),  # replaced by version 2, outside too
        _document_version("rewritten", 2, 1, 8),
        _document_version("older", 1, 1, 8),  # stays stored beside version 2's month
        _document_version("older", 2, 2, 7),
        "INSERT INTO loom.skills (org, namespace, name, seq, label_set_id) "
        "VALUES ('o', 'c~derived', 'deploy', 1, 8), ('o', 'c~derived', 'deploy', 2, 8)",
    )
    monkeypatch.setattr(steps_labels, "_OUTSIDE_TABLES", ("loom.documents", "loom.skills"))
    # rewritten's version 2, older's version 1 and both acts of the skill.
    assert await steps_labels.count_outside("o", "c~derived", [7, 8], [], [7], ch=ch) == 4


# The census of what the step leaves (`label_reach.residue`): a row stored after the step read
# what the name reaches, by a write whose label was computed before the name's new
# incarnation, shows in the namespace census and runs the step again.


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_real_tables_the_census_counts_the_admitted_reached_rows_left() -> None:
    """One statement over every reach table: a reached row the plan admits counts, a
    tombstone too, as the step deletes it; a reached row the plan leaves, a row of another
    set and a row of another namespace do not. The change requests' asks, which it reads in
    a statement of its own, hold none here."""
    cols = "org, namespace, agent, user_id, session_id, memory_id, memory_key, memory_type, value"
    ch = clickhouse_local.LocalCH(
        *(
            clickhouse_local.ddl_less_vector_codec(t.removeprefix("loom."))
            for t in steps_labels.REACH_TABLES
        ),
        clickhouse_local.ddl("memory_change_requests"),
        f"INSERT INTO loom.memory ({cols}, version, label_set_id, reach_removed, tombstoned_at) "
        "VALUES "
        "('o', 'c~derived', 'a', '-', '-', generateUUIDv4(), 'late', 'semantic', 'v', 1, 7, [], "
        "NULL), "
        "('o', 'c~derived', 'a', '-', '-', generateUUIDv4(), 'gone', 'semantic', 'v', 1, 7, [], "
        "now()), "
        "('o', 'c~derived', 'a', '-', '-', generateUUIDv4(), 'left', 'semantic', 'v', 1, 8, [], "
        "NULL), "
        "('o', 'c~derived', 'a', '-', '-', generateUUIDv4(), 'other', 'semantic', 'v', 1, 9, [], "
        "NULL), "
        "('o', 'e~derived', 'a', '-', '-', generateUUIDv4(), 'elsewhere', 'semantic', 'v', 1, 7, "
        "[], NULL)",
        "INSERT INTO loom.skills (org, namespace, name, seq, label_set_id) "
        "VALUES ('o', 'c~derived', 'deploy', 1, 7)",
    )
    counts = await steps_labels.count_reached("o", "c~derived", [7, 8], [], [7], ch=ch)
    assert counts == {"loom.memory": 2, "loom.skills": 1}
    every = await steps_labels.count_reached("o", "c~derived", [7, 8], [], None, ch=ch)
    assert every == {"loom.memory": 3, "loom.skills": 1}
    assert await steps_labels.count_reached("o", "d", [], ["r#5:everyone"], None, ch=ch) == {}


@pytest.fixture
def census(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The census's reads over fakes: what each reached namespace still stores, a held
    document among them, the drafts at its addresses, and the Postgres heads."""
    seen: dict[str, Any] = {"counted": [], "pg": [], "rows": {}, "before": None}

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        seen["before"] = before
        return {"c~derived": Reached((7, 8), ()), "d": Reached((), ("r#5:everyone",))}

    async def count_reached(org: str, ns: str, sets: Any, entries: Any, admitted: Any) -> Any:
        seen["counted"].append((ns, admitted))
        return dict(seen["rows"].get(ns, {}))

    async def documents(org: str, ns: str, *_: Any) -> list[ReachedDocument]:
        if ns != "c~derived":
            return []
        return [ReachedDocument("doc-late", True, (1, 2)), ReachedDocument("doc-held", True, (4,))]

    async def held_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: (3,) for u in uris if u == "doc-held"}

    async def count_pg_reached(org: str, ns: str, reach: Any) -> dict[str, int]:
        seen["pg"].append((ns, reach))
        return {"pg:loom.working_memory": 1} if ns == "d" else {}

    async def reached_drafts(
        org: str, ns: str, sets: Any, entries: Any, admitted: Any
    ) -> dict[str, list[str]]:
        seen["drafts_read"].append((ns, admitted))
        return {u: list(ids) for u, ids in seen["drafts"].items()}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(content_directory, "org_entries", _no_entries)
    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    monkeypatch.setattr(steps_labels, "count_reached", count_reached)
    monkeypatch.setattr(steps_labels, "reached_documents", documents)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(label_reach.pg_steps, "count_pg_reached", count_pg_reached)
    monkeypatch.setattr(steps_labels, "reached_drafts", reached_drafts)

    async def reached_turns(
        org: str, ns: str, sets: Any, entries: Any, admitted: Any, *, target: Any
    ) -> Any:
        seen["turns_read"].append((ns, admitted, target))
        return dict(seen["turns"])

    async def held_link_turns(org: str, ns: str) -> dict[str, frozenset[str] | None]:
        return {}

    async def shadow_turns(
        org: str, ns: str, named: Any, *, reached: Any, apply: bool
    ) -> dict[str, int]:
        assert not apply
        seen["reached"].append(reached)
        return {"loom.memory_evidence": len(named)} if named else {}

    seen |= {"turns": {}, "turns_read": [], "reached": [], "drafts": {}, "drafts_read": []}
    monkeypatch.setattr(steps_labels, "reached_turns", reached_turns)
    monkeypatch.setattr(projection_failures, "held_link_turns", held_link_turns)
    monkeypatch.setattr(derived_erasure, "shadow_turns", shadow_turns)
    return seen


async def _residue(plan: Any) -> dict[str, int]:
    from datetime import UTC, datetime

    from server.erasure.store.mutations import recorded_scope

    row: dict[str, Any] = {"detail": json.dumps({"label_reach": plan})} if plan else {}
    with recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
        return await label_reach.residue("acme", ["r", "r~derived"], row)


async def test_the_census_counts_what_a_late_write_left_where_the_step_erased(
    census: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under an org plan: each table's rows, and the versions of a document no hold
    covers, by `REACHED_RESIDUE` key, read with the bound the step read with."""
    census["rows"] = {"c~derived": {"loom.memory": 2}, "d": {"loom.conversations": 1}}
    prefix = label_reach.REACHED_RESIDUE
    assert await _residue("org") == {
        f"{prefix}loom.memory": 2,
        f"{prefix}loom.documents": 2,
        f"{prefix}loom.conversations": 1,
    }
    assert census["counted"] == [("c~derived", None), ("d", None)]
    assert census["before"] == label_reach.incarnation_at(1767225600)
    # Under the Postgres authority, the heads the step erases or blanks too.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert (await _residue("org"))[f"{prefix}pg:loom.working_memory"] == 1
    assert [(ns, reach.admitted) for ns, reach in census["pg"]] == [
        ("c~derived", None),
        ("d", None),
    ]


async def test_the_census_counts_the_reached_drafts_a_late_write_left(
    census: dict[str, Any],
) -> None:
    """A draft with a reached version, stored after the step read, is counted by its id as
    the step would take it, at an address no hold covers; one at a held address waits
    for the release, and a derived shadow, which stores no draft, is not read for one.
    Fails when the census leaves such drafts out, so a saga completes beside them."""
    census["drafts"] = {"doc-late": ["d1", "d2"], "doc-held": ["d3"]}
    counts = await _residue("org")
    assert counts[f"{label_reach.REACHED_RESIDUE}{steps_labels.DRAFTS}"] == 2
    assert census["drafts_read"] == [("d", None)]
    census["drafts"] = {"doc-held": ["d3"]}
    assert f"{label_reach.REACHED_RESIDUE}{steps_labels.DRAFTS}" not in await _residue("org")


async def test_the_census_counts_by_the_plan_and_nothing_without_one(
    census: dict[str, Any],
) -> None:
    """A scoped plan's census counts the sets it admits and skips a namespace it admits
    nothing of, reading none of its drafts; a request row with no plan, as an older
    build registered, counts nothing and reads nothing."""
    census["rows"] = {"c~derived": {"loom.memory": 1}}
    counts = await _residue({"c~derived": [7], "d": []})
    assert counts == {
        f"{label_reach.REACHED_RESIDUE}loom.memory": 1,
        f"{label_reach.REACHED_RESIDUE}loom.documents": 2,
    }
    assert census["counted"] == [("c~derived", [7])]
    assert census["drafts_read"] == []
    census["counted"].clear()
    assert await _residue(None) == {} and census["counted"] == []
    assert census["drafts_read"] == []


async def test_the_census_counts_the_turns_a_shadows_reached_rows_still_name(
    census: dict[str, Any],
) -> None:
    """A turn a capture stored apart beside a reached row stored after the step read is
    counted as the step would take it, beside the rows of its table; a target holds no
    such turn and is not read for one. The target's drafts are read under the sets the
    plan admits there, as the step reads them, so the census counts no draft the step
    leaves outside the plan."""
    census["rows"] = {"c~derived": {"loom.memory": 1}}
    census["turns"] = {
        "e1": steps_labels.NamedTurn({("s1", "p1")}, set()),
        "e2": steps_labels.NamedTurn({("s1", "p1")}, set()),
    }
    counts = await _residue({"c~derived": [7], "d": [0]})
    prefix = label_reach.REACHED_RESIDUE
    assert (counts[f"{prefix}loom.memory"], counts[f"{prefix}loom.memory_evidence"]) == (1, 2)
    assert census["turns_read"] == [("c~derived", [7], None)]
    assert census["drafts_read"] == [("d", [0])]
    # The reached chunks are counted with their table, not again with the turns.
    assert census["reached"] == [steps_labels.reached_where("c~derived", (7, 8), (), [7])]


async def test_under_clickhouse_alone_the_census_reads_no_content_shard(
    census: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_directory, "org_entries", _unplaced)
    census["rows"] = {"c~derived": {"loom.memory": 1}}
    assert await _residue("org") == {
        f"{label_reach.REACHED_RESIDUE}loom.memory": 1,
        f"{label_reach.REACHED_RESIDUE}loom.documents": 2,
    }


async def test_under_the_postgres_authority_the_census_counts_the_versions_left_on_shards(
    census: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version stored on a content shard after the step read it, at a document no hold
    names, is counted as the step would take it: the census fails the saga and runs the
    step again. A namespace the plan admits nothing of is not read."""
    from server.erasure.store import census as erasure_census

    _placed(monkeypatch, census, "c~derived", "d")
    key = f"{label_reach.REACHED_RESIDUE}{label_reach.SHARD_VERSIONS}"
    counts = await _residue({"c~derived": [7], "d": []})
    assert counts[key] == 4
    assert census["placed"] == [["c~derived"]]
    assert census["shards"] == [("left", "c~derived", (7, 8), (), [7])]
    assert erasure_census.steps_to_reopen(counts, "namespace") == {label_reach.STEP}
    assert (await _residue("org"))[key] == 8


def test_a_reached_residue_runs_the_step_again() -> None:
    from server.erasure.store import census as erasure_census

    key = f"{erasure_census.REACHED_RESIDUE}pg:loom.memory_current"
    assert erasure_census.steps_to_reopen({key: 1}, "namespace") == {label_reach.STEP}
    assert erasure_census.steps_to_reopen({key: 0}, "namespace") == set()


async def test_the_namespace_verify_fails_on_a_reached_row_left(
    census: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from server.erasure.store import census as erasure_census
    from server.erasure.store.mutations import recorded_scope

    async def residue_census(*_: Any, **__: Any) -> dict[str, int]:
        return {"loom.memory": 0}

    async def bucket_census(*_: Any) -> tuple[dict[str, int], dict[str, Any]]:
        return {}, {}

    monkeypatch.setattr(erasure_census, "residue_census", residue_census)
    monkeypatch.setattr(erasure_census, "bucket_census", bucket_census)
    census["rows"] = {"d": {"loom.memory": 1}}
    row: dict[str, Any] = {"detail": json.dumps({"label_reach": {"d": [0]}})}
    holder: dict[str, Any] = {}
    with recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
        with pytest.raises(saga_steps.ErasureResidueError):
            await saga_steps._step_verify_residue("acme", "namespace", ["r"], holder, row)
    assert holder["per_table"][f"{label_reach.REACHED_RESIDUE}loom.memory"] == 1


async def test_a_namespace_census_without_its_request_row_counts_nothing_and_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace census run without its request row passes: it could not
    count the rows of other namespaces the erased names reach, so it would pass over
    them."""
    from server.erasure.store import census as erasure_census

    counted: list[str] = []

    async def residue_census(*_: Any, **__: Any) -> dict[str, int]:
        counted.append("census")
        return {}

    monkeypatch.setattr(erasure_census, "residue_census", residue_census)
    with pytest.raises(ValueError, match="request row"):
        await saga_steps._step_verify_residue("acme", "namespace", ["r"], {})
    assert counted == []


@pytest.mark.parametrize("resume", [False, True])
async def test_a_re_verify_of_a_completed_namespace_saga_counts_and_erases_what_it_left(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], resume: bool
) -> None:
    """A saga a build whose census did not count the reached rows completed: `loom
    erasure-re-verify --completed-since` counts what its plan admits, and with `--resume`
    runs the saga's own step under its plan and the saga's id, then counts again."""
    from server.cli import hygiene
    from server.erasure.store.mutations import current_saga

    left = [3]
    ran: list[tuple[str, Any, Any, tuple[str, str]]] = []

    async def residue(org: str, scope: Any, row: Any) -> dict[str, int]:
        return {f"{label_reach.REACHED_RESIDUE}loom.memory": left[0]}

    async def erase(org: str, scope: Any) -> int:
        ran.append((org, scope, label_reach._ROW.get(), current_saga()))
        left[0] = 0
        return 3

    monkeypatch.setattr(label_reach, "residue", residue)
    monkeypatch.setattr(label_reach, "erase_label_reached", erase)
    row = {"id": "e1", "org": "acme", "detail": json.dumps({"label_reach": "org"})}
    found = await hygiene._label_reached_left(row, "namespace", ["r"], resume=resume)
    assert found == (0 if resume else 3)
    if resume:
        assert ran == [("acme", ["r"], row, ("e1", label_reach.STEP))]
        assert "erased 3; left 0" in capsys.readouterr().out
    else:
        assert ran == []
    assert await hygiene._label_reached_left(row, "user_id", "ann", resume=resume) == 0
