"""A first index never takes the turn of the walk or of the next first index.

Live on image 13.1 the bootstrap leg of `code-loom-wip-image-pr-b-f4` (hours of seed edges
and dependents) ran under the pass's whole budget, so the walk (the reconcile heal and the
extractor re-chunk) and the first index of `code-loom-wip-1680-pr-b-store-f4` were cut at the
same entries every pass.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import ingest_pass as w
from server.code.app.index import pass_budget as ingest_budget
from server.settings import settings
from tests.unit.test_code_ingest_pass_budget import _cfg, _Clock, _wire_run


def _set(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    if hasattr(settings, name):  # the share is new: a tree without it runs the tests as they were
        monkeypatch.setattr(settings, name, value)


def _spend_the_budget(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, ran: dict[str, float], step: float = 10.0
) -> None:
    """A bootstrap slice that works until its budget says stop, as the real one does."""

    async def bootstrap(plan: Any, result: Any, budget: Any) -> None:
        start = clock.now
        while not budget.exhausted():
            clock.now += step
        ran[plan.cfg.namespace] = clock.now - start

    monkeypatch.setattr(w, "_bootstrap_leg", bootstrap)


def _plans(**kw: Any) -> tuple[list[Any], dict[str, Any]]:
    cfgs = [_cfg(ns, source="registry" if ns.startswith("code-first") else "config") for ns in kw]
    plans = {
        c.namespace: ingest_budget.RepoPass(
            c,
            object(),
            "h",
            "" if "boot" in kw[c.namespace] else "w",
            c.source == "registry",
            bootstrap="boot" in kw[c.namespace],
            walk="walk" in kw[c.namespace],
        )
        for c in cfgs
    }
    return cfgs, plans


@pytest.fixture
def _budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import sandbox

    monkeypatch.setattr(sandbox, "_available", True)
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 1000)
    monkeypatch.setattr(settings, "code_ingest_pass_budget_fraction", 0.4)  # 400 s
    monkeypatch.setattr(settings, "code_ingest_walk_budget_share", 0.0)
    _set(monkeypatch, "code_ingest_walk_leg_share", 0.5)


def test_a_long_first_index_leaves_the_walk_its_share(
    monkeypatch: pytest.MonkeyPatch, _budget: None
) -> None:
    clock = _Clock()
    cfgs, plans = _plans(**{"code-first": {"boot"}, "code-walk": {"walk"}})
    order = _wire_run(monkeypatch, cfgs, plans, clock)
    ran: dict[str, float] = {}
    _spend_the_budget(monkeypatch, clock, ran)
    result = asyncio.run(w.run_pass())
    assert "walk:code-walk" in order, order
    assert ran["code-first"] <= 200.0  # half of the 400 s the commits left
    assert "walk" not in result.resume


def test_two_first_indexes_take_equal_parts_of_the_leg(
    monkeypatch: pytest.MonkeyPatch, _budget: None
) -> None:
    clock = _Clock()
    cfgs, plans = _plans(**{"code-first-a": {"boot"}, "code-first-b": {"boot"}})
    _wire_run(monkeypatch, cfgs, plans, clock)
    ran: dict[str, float] = {}
    _spend_the_budget(monkeypatch, clock, ran)
    asyncio.run(w.run_pass())
    assert set(ran) == {"code-first-a", "code-first-b"}
    assert 190.0 <= ran["code-first-a"] <= 210.0 and 190.0 <= ran["code-first-b"] <= 210.0


def test_with_no_walk_owed_the_first_index_takes_the_whole_budget(
    monkeypatch: pytest.MonkeyPatch, _budget: None
) -> None:
    clock = _Clock()
    cfgs, plans = _plans(**{"code-first": {"boot"}})
    _wire_run(monkeypatch, cfgs, plans, clock)
    ran: dict[str, float] = {}
    _spend_the_budget(monkeypatch, clock, ran)
    asyncio.run(w.run_pass())
    assert ran["code-first"] >= 390.0


def test_a_zero_share_leaves_the_first_indexes_the_old_whole_budget(
    monkeypatch: pytest.MonkeyPatch, _budget: None
) -> None:
    _set(monkeypatch, "code_ingest_walk_leg_share", 0.0)
    clock = _Clock()
    cfgs, plans = _plans(**{"code-first": {"boot"}, "code-walk": {"walk"}})
    order = _wire_run(monkeypatch, cfgs, plans, clock)
    ran: dict[str, float] = {}
    _spend_the_budget(monkeypatch, clock, ran)
    asyncio.run(w.run_pass())
    assert ran["code-first"] >= 390.0 and "walk:code-walk" not in order


def test_leave_and_part_cut_the_time_left_from_now(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(ingest_budget, "time", clock)
    b = ingest_budget.PassBudget(1000.0, 1400.0)
    clock.now = 1100.0  # 300 s left
    assert b.leave(0.5).stop_after == 1250.0
    assert b.leave(0.0) is b
    assert b.part(3).stop_after == 1200.0
    assert b.part(0).stop_after == 1400.0 and b.part(1).stop_after == 1400.0
    clock.now = 1500.0  # past it: nothing left, and no negative time
    assert b.leave(0.5).stop_after == 1500.0 and b.part(2).stop_after == 1500.0


def test_a_bootstrap_plan_dropped_after_a_newer_head_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed bootstrap plan for H1 reaches the fallback after another refresh
    published H2: a DONE document makes `build_step` return None, and the old plan's
    `index_slice` at H1 would clear the inherited seed and replace H2. The fallback
    rechecks the watermark under target ownership (the leg runs under the entry's
    lease) and is refused when the watermark moved past the plan's own head."""
    import contextlib

    from server.code.app.index import bootstrap as bs
    from server.code.app.index import pass_budget
    from server.code.app.index import seed as seed_mod

    h1, h2 = "a" * 40, "b" * 40
    cfg = _cfg("code-boot", source="registry")

    class _State:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            if key == "git_head":
                return h2
            return ""

    plan = pass_budget.RepoPass(cfg, _State(), h1, "", True, bootstrap=True)
    ran: list[str] = []

    async def no_step(*_a: Any, **_k: Any) -> None:
        return None

    async def slice_(cfg_: Any, repo_: Any, head: str, **_k: Any) -> dict[str, Any]:
        ran.append(head)
        return {"done": 0, "total": 0, "stage": "indexing"}

    monkeypatch.setattr(seed_mod, "build_step", no_step)
    monkeypatch.setattr(bs, "index_slice", slice_)
    monkeypatch.setattr(w, "git_text_source", lambda *a, **k: contextlib.nullcontext(object()))
    result = pass_budget.CodeIngestResult()
    asyncio.run(
        w._bootstrap_leg(plan, result, pass_budget.PassBudget(started=0.0, stop_after=1e18))
    )
    assert ran == [], "the plan at the old head indexed no slice"
    assert result.files_planned == 0
