"""The one-time identity pass: its cursor, the repair's groups and endpoint test, the
sweep's flatten and variant rules, the ways a pass ends early, and the state
`memory.health` reports."""

from __future__ import annotations

import random
import time
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError
from server.memory.app import entity_redecide as app
from server.memory.domain.entity_identity import Facts, MapRow, gate_reason, star, walk_end
from server.memory.domain.entity_redecide import (
    MAX_CURSOR,
    Cursor,
    Summary,
    endpoint_fate,
    fitting,
    flatten,
    flush_bound,
    furthest,
    groups,
    named_in,
    variant_head,
)
from server.memory.domain.graph_quality import identifier_mismatch
from server.memory.store.entity_repair import EDGES, TRIPLES

WALKING = Cursor(t0=7, step="repair", org="o", namespace="n", orgs_at="2026-01-01T00:00:00")


def _facts(joins: dict[str, str]) -> Facts:
    return Facts(forward={m: MapRow(m, c) for m, c in joins.items()})


# --- the cursor ------------------------------------------------------------------------


def test_cursor_round_trips_and_ignores_text_it_did_not_write() -> None:
    at = replace(WALKING, table="memory", after=("a", "u", "s", "k"), counts=(1, 2, 3))
    assert Cursor.parse(at.text()) == at
    for text in ("", "null", "[1]", '{"t0": 1}', "not json", at.text().replace("repair", "x")):
        assert Cursor.parse(text) == Cursor()


def test_a_cursor_too_long_to_keep_drops_its_place_not_its_pass() -> None:
    long = replace(WALKING, org="o" * 63, namespace="ñ" * 128, table="memory")
    at = replace(long, after=("é" * 256, "u", "s", "k"), counts=(4, 5, 6))
    assert not at.fits()
    kept = Cursor.parse(at.text())
    assert len(at.text()) <= MAX_CURSOR
    # The residue walk restarts its table, so its count restarts too; the rest stays.
    assert kept == replace(at, after=(), counts=(4, 5, 0))
    flatten_at = replace(long, step="sweep", table="", after=("é" * 256,), counts=(4, 5, 6))
    assert Cursor.parse(flatten_at.text()).counts == (4, 5, 6)


def test_a_page_ends_at_its_last_key_whose_cursor_fits() -> None:
    at = replace(WALKING, org="o" * 63, namespace="n" * 128, step="sweep")
    keys = [("a",), ("b" * 100,), ("c" * 400,), ("d",)]
    assert fitting(at, keys) == 4
    assert fitting(at, keys[:3]) == 2
    assert fitting(at, [("x" * 400,)]) == 1  # none fits: the page keeps all its keys


def test_place_orders_the_walk_then_each_catch_up() -> None:
    keys = Cursor(t0=7)
    repair = replace(keys, step="repair", org="a", namespace="n")
    sweep = replace(keys, step="sweep", org="a", namespace="m")
    idle = Cursor(t0=7, walked=True, orgs_seq=3, orgs_at="t1")
    catching = replace(idle, org="b", step="keys", catch_at="t2", catch_seq=3)
    later_org = replace(catching, org="c")
    later_catch = Cursor(t0=7, walked=True, orgs_seq=4, orgs_at="t2")
    ordered = [keys, repair, sweep, idle, catching, later_org, later_catch]
    assert sorted(ordered, key=Cursor.place) == ordered
    shuffled = [c.text() for c in ordered]
    random.Random(3).shuffle(shuffled)
    assert furthest(shuffled) == later_catch.text()
    assert furthest([]) == ""


def test_may_visit_while_walking_or_catching_up_an_org_not_yet_passed() -> None:
    assert Cursor().may_visit("any")
    idle = Cursor(t0=7, walked=True, orgs_seq=3, orgs_at="t1")
    assert not idle.may_visit("a")
    catching = replace(idle, org="m", catch_at="t2")
    assert catching.may_visit("m") and catching.may_visit("z") and not catching.may_visit("a")


def test_flush_bound() -> None:
    assert flush_bound(300.0, 900.0) == 300.0
    assert flush_bound(600.0, 900.0) == 450.0
    assert flush_bound(0.0, 900.0) == 450.0  # 0 is unbounded


def test_summary_keeps_only_fields_of_their_type() -> None:
    full = Summary(1, 2, 3, 4, 5, "2026-01-01T00:00:00")
    assert Summary.parse(full.text()) == full
    assert Summary.parse('{"healed": "4", "swept_at": 5, "residue_rows": 2}') == Summary(
        residue_rows=2
    )
    assert Summary.parse("[]") == Summary.parse("bad") == Summary()


# --- the repair ------------------------------------------------------------------------


def test_groups_join_every_stored_version() -> None:
    # A flip left C_old -> m and n -> m; an older version m -> C_old is still stored.
    by_name = groups([("c_old", "m"), ("n", "m"), ("m", "c_old"), ("x", "y")])
    assert by_name["n"] == by_name["c_old"] == frozenset({"c_old", "m", "n"})
    assert by_name["x"] == frozenset({"x", "y"})


def test_an_endpoint_is_rederived_to_the_one_other_name_its_text_names() -> None:
    group = frozenset({"acme corp", "acme-labs", "globex"})
    assert named_in("Met Acme Labs today.", group) == {"acme-labs"}
    assert endpoint_fate(named_in("Met Acme Labs today.", group), "globex") == "acme-labs"
    assert endpoint_fate(named_in("Globex and Acme Labs", group), "globex") == "globex"
    both = named_in("Acme Corp bought Acme Labs", group)
    assert endpoint_fate(both, "globex") is None
    assert endpoint_fate(named_in("nothing", group), "globex") is None


def _link(
    mid: str, a: str, b: str, *, sha: str = "s", relation: str | None = None
) -> dict[str, Any]:
    row = {
        "id": mid,
        "sha": sha,
        "user_id": "u",
        "agent": "ag",
        "session_id": "-",
        "memory_key": f"k/{mid}",
        "end_a": hash((mid, a)) & 0xFFFF,
        "end_b": hash((mid, b)) & 0xFFFF,
    }
    if relation is None:
        return {**row, "entity_a": a, "entity_b": b}
    return {**row, "subject": a, "object": b, "relation": relation, "inferred": False}


def _text(value: str) -> dict[str, Any]:
    return {"value": value, "confidence": 0.5, "valid_at": None, "valid_to": None}


def test_judge_rewrites_edges_from_their_own_text() -> None:
    by_name = groups([("beta", "alpha")])
    links = [
        _link("1", "beta", "gamma"),  # the text names alpha: re-derived
        _link("2", "beta", "gamma"),  # the text names beta: right as stored
        _link("3", "beta", "delta"),  # the text names neither: not re-derived
        _link("4", "beta", "zeta"),  # re-derived to a link the value already holds
        _link("4", "alpha", "zeta"),
        _link("5", "alpha", "beta"),  # both ends become one name: no new link
    ]
    texts = {
        ("1", "s"): _text("alpha met gamma"),
        ("2", "s"): _text("beta met gamma"),
        ("3", "s"): _text("nothing here"),
        ("4", "s"): _text('"alpha and zeta"'),
        ("5", "s"): _text("alpha alone"),
    }
    page = app._judge(EDGES, "o", "n", links, texts, by_name)
    assert [(r["memory_id"], r["entity_a"], r["entity_b"]) for r in page.links] == [
        ("1", "alpha", "gamma")
    ]
    assert [(r["entity_a"], r["entity_b"], r["co_occur"]) for r in page.facts] == [
        ("alpha", "gamma", 1)
    ]
    assert page.memories[0]["memory_key"] == "k/1"
    assert (page.repaired, page.not_rederived) == (3, 1)
    assert page.ends == [links[0]["end_a"], links[3]["end_a"], links[5]["end_b"]]
    assert page.votes == {
        ("1", "s"): {"beta": "alpha"},
        ("4", "s"): {"beta": "alpha"},
        ("5", "s"): {"beta": "alpha"},
    }


def test_judge_rewrites_triples_with_their_relation_and_provenance() -> None:
    by_name = groups([("beta", "alpha")])
    links = [_link("1", "gamma", "beta", relation="knows")]
    page = app._judge(TRIPLES, "o", "n", links, {("1", "s"): _text("Gamma knows Alpha")}, by_name)
    assert [(r["subject"], r["relation"], r["object"]) for r in page.links] == [
        ("gamma", "knows", "alpha")
    ]
    fact = page.facts[0]
    assert (fact["provenance"], fact["confidence"], fact["adapter_name"]) == (
        "extracted",
        0.5,
        "entity_redecide",
    )
    assert page.ends == [links[0]["end_b"]]


def test_residue_is_a_served_head_whose_text_names_another_name_of_its_group() -> None:
    by_name = groups([("beta", "alpha")])
    assert app._rederives("alpha shipped", ["beta", "x"], by_name)
    assert not app._rederives("beta shipped", ["beta"], by_name)
    assert not app._rederives("alpha shipped", ["x"], by_name)


def test_a_batch_takes_any_page_when_empty_and_none_past_its_bound() -> None:
    batch = app._Batch()
    huge = list(range(10**18, 10**18 + 4000))
    assert batch.fits(("o", "n"), huge)
    batch.add(("o", "n"), huge)
    assert not batch.fits(("o", "n"), [1])
    small = app._Batch()
    small.add(("o", "n"), [1, 2])
    assert small.fits(("o", "m"), [3])


# --- the sweep -------------------------------------------------------------------------


def test_flatten_rewrites_a_chain_to_one_hop() -> None:
    facts = _facts({"a": "b", "b": "c", "c": "c"})
    plan = flatten(facts, [("a", "b"), ("b", "c"), ("c", "c")])
    assert plan.rows == {"a": "c"} and plan.separated == []


def test_flatten_heals_refused_joins_as_reads_answer_them() -> None:
    facts = _facts({"issue 123": "issue-123", "issue-123": "issue-124", "issue-124": "issue-124"})
    plan = flatten(facts, [("issue 123", "issue-123"), ("issue-123", "issue-124")])
    # `issue 123 -> issue-123` stays; `issue-123` is separated from `issue-124`.
    assert plan.rows == {"issue-123": "issue-123"}
    assert plan.separated == [("issue-123", "issue-124")]
    assert gate_reason("issue-123", "issue-124") == "digit_runs"


def test_flatten_ends_a_cycle_at_its_smallest_name_from_any_page() -> None:
    facts = _facts({"b": "c", "c": "a", "a": "b"})
    pairs = [("a", "b"), ("b", "c"), ("c", "a")]
    for page in ([p] for p in pairs):
        assert flatten(facts, page).rows.get("a") == "a"
    assert walk_end(facts, "b", 64) == ("a", True)


def test_flatten_writes_the_same_rows_in_any_page_order_and_nothing_twice() -> None:
    joins = {
        "lib/x.py": "src/lib/x.py",
        "src/lib/x.py": "pkg/lib/x.py",
        "pkg/lib/x.py": "pkg/lib/x.py",
        "a/b/cell": "a/b/cella",
        "a/b/cella": "x/a/b/cellar",
        "p": "q",
        "q": "r",
        "r": "p",
        "s": "p",
    }
    facts = _facts(joins)
    pairs = sorted(joins.items())
    whole = flatten(facts, pairs)
    for seed in range(20):
        shuffled = pairs[:]
        random.Random(seed).shuffle(shuffled)
        rows: dict[str, str] = {}
        separated: set[tuple[str, str]] = set()
        for i in range(0, len(shuffled), 3):
            plan = flatten(facts, shuffled[i : i + 3])
            rows.update(plan.rows)
            separated |= set(plan.separated)
        assert rows == whole.rows and separated == set(whole.separated)
    after = {**joins, **whole.rows}
    for name in joins:
        assert star(_facts(after), name, 64) == star(facts, name, 64)
    again = flatten(_facts(after), sorted(after.items()))
    assert again.separated == [] and all(after[m] == c for m, c in again.rows.items())


def test_variant_head_joins_the_largest_star_unless_a_member_would_be_cut() -> None:
    heads = ["read-me", "readme"]
    weight = {"read-me": 5, "readme": 1}
    assert variant_head(heads, weight, {"read-me": [], "readme": []}, set()) == "read-me"
    assert variant_head(heads, {}, {"read-me": [], "readme": []}, set()) == "read-me"
    assert variant_head(heads, weight, {"read-me": [], "readme": []}, {"readme"}) is None
    assert identifier_mismatch("readme-v2", "read-me")
    assert variant_head(heads, weight, {"read-me": [], "readme": ["readme-v2"]}, set()) is None
    assert variant_head(["readme"], weight, {"readme": []}, set()) is None


# --- a pass that ends early ------------------------------------------------------------


@pytest.fixture
def _registry(monkeypatch):
    from server.core import org_registry

    async def refused() -> list[str]:
        return []

    async def changed(seq: int, at: datetime) -> list[str]:
        return []

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)


def _fleet(monkeypatch, *, at: bool = True, mutations: tuple[int, str] = (0, "")) -> None:
    async def fleet(ch: Any, migration: int) -> bool:
        assert migration == app.KEYS_MIGRATION
        return at

    async def unfinished(ch: Any) -> tuple[int, str]:
        return mutations

    monkeypatch.setattr(app, "fleet_at", fleet)
    monkeypatch.setattr(app.repair, "link_mutations", unfinished)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_a_pass_waits_for_the_fleet_and_for_unfinished_mutations(monkeypatch) -> None:
    deadline = time.monotonic() + 900
    _fleet(monkeypatch, at=False)
    progress = await app.run(None, WALKING, deadline=deadline)
    assert (progress.waiting, progress.cursor) == ("fleet", WALKING)
    _fleet(monkeypatch, mutations=(2, "Memory limit exceeded"))
    progress = await app.run(None, WALKING, deadline=deadline)
    assert (progress.waiting, progress.fail_reason) == ("mutation", "Memory limit exceeded")
    assert progress.cursor == WALKING


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_an_unread_erasure_ledger_fences_the_page(monkeypatch) -> None:
    _fleet(monkeypatch)

    async def unread(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ledger down")

    monkeypatch.setattr(app.ledger_reads, "unfinished_reaching", unread)
    at = replace(WALKING, step="keys")
    progress = await app.run(None, at, deadline=time.monotonic() + 900)
    assert (progress.waiting, progress.cursor) == ("erasure", at)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_registry")
async def test_paging_time_over_ends_the_pass_at_the_page(monkeypatch) -> None:
    _fleet(monkeypatch)
    at = replace(WALKING, step="keys", after=("m",))
    progress = await app.run(None, at, deadline=time.monotonic() + app.FLUSH_MARGIN_S - 1)
    assert (progress.waiting, progress.cursor) == ("", at)


@pytest.mark.asyncio
async def test_an_early_end_flushes_then_saves_and_a_cut_flush_saves_nothing(
    monkeypatch,
) -> None:
    deletes: list[tuple[str, list[tuple[str, str]], list[int]]] = []
    inserted: list[list[dict[str, Any]]] = []
    timeout = False

    async def delete_ends(ch: Any, table: Any, *, scopes: Any, ends: Any) -> None:
        if timeout:
            raise BackendTimeoutError("cut", statement_class="ddl", timeout_s=1.0)
        deletes.append((table.name, scopes, ends))

    async def insert_decision_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
        inserted.append(rows)

    monkeypatch.setattr(app.repair, "delete_ends", delete_ends)
    monkeypatch.setattr(app.names, "insert_decision_rows", insert_decision_rows)
    later = replace(WALKING, namespace="p")
    for cut in (False, True):
        timeout = cut
        work = app._Pass(None, WALKING, time.monotonic() + 900)
        work.batches[EDGES.name].add(("o", "n"), [1, 2])
        work.batches[TRIPLES.name].add(("o", "n"), [3])
        work.pending = [{"kind": "pass_summary"}]
        work._move(later)
        await work.end("erasure")
        if cut:
            assert (work.progress.waiting, work.progress.cursor) == ("mutation", WALKING)
        else:
            assert work.progress.cursor == later and inserted == [[{"kind": "pass_summary"}]]
    assert deletes == [
        ("loom.entity_edge_rows", [("o", "n")], [1, 2]),
        ("loom.entity_triple_rows", [("o", "n")], [3]),
    ]


# --- memory.health ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_reads_the_pass_state(monkeypatch) -> None:
    from server.memory.app import health
    from server.memory.store.entity_identity import DecisionRow

    summary: list[DecisionRow | None] = [None]
    cursors: list[list[str] | Exception] = [[]]

    async def pass_summary(ch: Any, *, org: str, namespace: str) -> DecisionRow | None:
        return summary[0]

    async def read_resume_cursors(worker: str, *, timeout_s: float) -> list[str]:
        assert worker == "entity_redecide" and 0 < timeout_s <= 1
        if isinstance(cursors[0], Exception):
            raise cursors[0]
        return cursors[0]

    monkeypatch.setattr(health, "get_client", lambda: None)
    monkeypatch.setattr(health.entity_identity, "pass_summary", pass_summary)
    monkeypatch.setattr(health.status_store, "read_resume_cursors", read_resume_cursors)

    assert (await health._identity("o", "n")).pass_state == "pending"  # not started
    idle = Cursor(t0=7, walked=True, orgs_seq=1, orgs_at="t")
    cursors[0] = [idle.text()]
    assert (await health._identity("o", "n")).pass_state == "not_needed"
    cursors[0] = [idle.text(), replace(idle, org="m", catch_at="t2").text()]
    assert (await health._identity("o", "n")).pass_state == "pending"
    assert (await health._identity("a", "n")).pass_state == "not_needed"
    cursors[0] = ConnectionError("status store down")
    assert await health._identity("o", "n") is None

    row = DecisionRow(
        "d", "pass_summary", "", "", "", "system:entity-redecide", datetime(2026, 1, 1)
    )
    summary[0] = replace(row, reason=Summary(1, 0, 2).text())
    pending = await health._identity("o", "n")
    assert pending.pass_state == "pending" and pending.residue_rows == 2 and pending.healed is None
    summary[0] = replace(row, reason=Summary(1, 0, 2, 3, 4, "2026-01-02T00:00:00").text())
    swept = await health._identity("o", "n")
    assert (swept.pass_state, swept.variant_groups, swept.swept_at) == (
        "swept",
        4,
        "2026-01-02T00:00:00",
    )


@pytest.mark.asyncio
async def test_the_walk_runs_each_step_over_every_namespace_then_catches_up(monkeypatch) -> None:
    from server.core import org_registry

    spaces = [("a", "1"), ("a", "2"), ("b", "1"), ("c", "1")]
    changed: list[str] = ["c"]  # c's registry row changed since the walk began
    done: list[tuple[str, str, str]] = []

    async def next_namespace(
        ch: Any, *, org: str, namespace: str, refused: Any, within_org: bool = False
    ) -> tuple[str, str] | None:
        later = [
            (o, n)
            for o, n in spaces
            if (o, n) > (org, namespace) and o not in refused and (not within_org or o == org)
        ]
        return later[0] if later else None

    async def refused() -> list[str]:
        return []

    async def changed_since(seq: int, at: datetime) -> list[str]:
        return changed

    async def clock(ch: Any) -> int:
        return 7

    async def count(ch: Any) -> int:
        return len(spaces)

    async def no_summary(ch: Any, *, org: str, namespace: str) -> None:
        return None

    def step(name: str) -> Any:
        async def run(self: Any, org: str, namespace: str) -> None:
            done.append((name, org, namespace))

        return run

    _fleet(monkeypatch)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app.names, "next_namespace", next_namespace)
    monkeypatch.setattr(app.names, "namespace_count", count)
    monkeypatch.setattr(app.names, "pass_summary", no_summary)
    monkeypatch.setattr(app.repair, "clock_ns", clock)
    for name in ("keys", "repair", "sweep"):
        monkeypatch.setattr(app._Pass, f"_{name}", step(name))

    walked = await app.run(None, Cursor(), deadline=time.monotonic() + 900)
    walk = [(s, o, n) for s in ("keys", "repair", "sweep") for o, n in spaces if o != "c"]
    assert done == walk
    at = walked.cursor
    assert (at.walked, at.t0, at.total, at.org, at.namespace, at.step) == (
        True,
        7,
        4,
        "",
        "",
        "keys",
    )
    assert walked.orgs_passed == ["c"]

    done.clear()
    caught = await app.run(None, at, deadline=time.monotonic() + 900)
    assert done == [("keys", "c", "1"), ("repair", "c", "1"), ("sweep", "c", "1")]
    end = caught.cursor
    assert (end.catch_at, end.org) == ("", "")
    assert end.orgs_at > at.orgs_at and not end.may_visit("c")
