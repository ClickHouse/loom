"""The retirement step scans the live file rows in ordered pages of `path`, checks the
pass budget before each page, and saves the last path it scanned in the namespace's
state, so a namespace larger than one pass's budget is covered across passes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import ingest_pass as w
from server.code.app.index import pass_budget as ingest_budget
from server.code.app.index import reconcile
from server.settings import settings
from tests.unit.code_fixtures import repo_config

PAGE = 3


def _cfg() -> Any:
    return repo_config(org="o", namespace="code-a", path_prefixes=("src/",))


class _Repo:
    """The entry's live file rows and state rows; `state` outlives the object, as the
    namespace's state rows outlive a worker."""

    def __init__(self, live: list[str], state: dict[str, str] | None = None) -> None:
        self.live = set(live)
        self.state = state if state is not None else {}
        self.pages: list[str] = []
        self.tombstoned: list[str] = []

    async def live_paths_page(self, org: str, ns: str, after: str, limit: int) -> list[str]:
        assert (org, ns) == ("o", "code-a") and limit == PAGE
        self.pages.append(after)
        return sorted(p for p in self.live if p > after)[:limit]

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {}


class _Checks:
    """A budget that answers `allowed` checks with 'not spent', then reports itself spent:
    the scan checks once before each page and once before each batch it retires."""

    stop_after = 1e12

    def __init__(self, allowed: int) -> None:
        self.allowed, self.asked = allowed, 0

    def exhausted(self) -> bool:
        self.asked += 1
        return self.asked > self.allowed


@pytest.fixture(autouse=True)
def _wired(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scope(cfg: Any, head: str) -> Any:
        return lambda path: "refused" not in path

    async def tombstone(repo: _Repo, cfg: Any, paths: list[str]) -> list[Any]:
        repo.live -= set(paths)
        repo.tombstoned += paths
        return list(paths)

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(w, "_scope_of", scope)
    monkeypatch.setattr(w, "_tombstone_gone", tombstone)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", PAGE)
    monkeypatch.setattr(reconcile, "owe_dependents", nothing)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", nothing)


def _pass(repo: _Repo, pages: int | None = None) -> ingest_budget.CodeIngestResult:
    """One pass; `pages` is the checks the budget answers 'not spent' (None: no budget)."""
    result = ingest_budget.CodeIngestResult()
    budget: Any = _Checks(pages) if pages is not None else None
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=budget))
    assert not result.errors
    return result


def _live(n: int) -> list[str]:
    return [f"src/f{i:02d}.py" for i in range(n)]


def test_a_namespace_larger_than_a_page_is_scanned_across_passes_under_a_small_budget() -> None:
    repo = _Repo(_live(8))
    first = _pass(repo, pages=1)
    assert repo.pages == [""] and repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"
    assert first.partial and "code-a:retire@scan" in first.cuts["walk"]
    _pass(repo, pages=1)
    assert repo.pages == ["", "src/f02.py"] and repo.state[w._RETIRE_SCAN_KEY] == "src/f05.py"


def test_a_refused_path_past_the_first_page_is_retired_on_a_later_pass() -> None:
    repo = _Repo([*_live(7), "src/z_refused.py"])
    _pass(repo, pages=1)
    _pass(repo, pages=1)
    assert repo.tombstoned == []
    _pass(repo, pages=2)  # the check before the page, and the one before its batch
    assert repo.tombstoned == ["src/z_refused.py"] and "src/z_refused.py" not in repo.live


def test_the_scan_starts_again_from_the_beginning_once_it_completes() -> None:
    repo = _Repo(_live(5))
    _pass(repo, pages=1)
    done = _pass(repo, pages=5)  # the short second page ends the scan
    assert not done.partial and repo.state[w._RETIRE_SCAN_KEY] == ""
    repo.live.add("src/a_refused.py")  # behind the first position of the last scan
    again = _pass(repo, pages=5)
    assert repo.pages[2] == "" and repo.tombstoned == ["src/a_refused.py"]
    assert not again.partial


def test_a_fresh_worker_resumes_from_the_saved_position() -> None:
    state: dict[str, str] = {}
    _pass(_Repo(_live(8), state), pages=1)
    fresh = _Repo(_live(8), state)  # new process state, the namespace's rows only
    _pass(fresh, pages=1)
    assert fresh.pages == ["src/f02.py"]


def test_a_spent_budget_reads_no_further_page() -> None:
    repo = _Repo(_live(8), {w._RETIRE_SCAN_KEY: "src/f02.py"})
    result = _pass(repo, pages=0)
    assert repo.pages == [] and repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"
    assert result.partial


def test_a_position_past_every_path_wraps_and_breaks_nothing() -> None:
    # what a newer worker finds after an older one retired the paths up to it, or after
    # the tree shrank: the page is empty, the scan starts over next pass
    repo = _Repo(_live(2), {w._RETIRE_SCAN_KEY: "src/zzz.py"})
    result = _pass(repo, pages=5)
    assert repo.pages == ["src/zzz.py"] and repo.state[w._RETIRE_SCAN_KEY] == ""
    assert not result.partial


def test_a_dependents_read_that_spends_the_budget_opens_no_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import dependents

    spent = {"now": False}

    class _Flag:
        stop_after = 1e12

        def exhausted(self) -> bool:
            return spent["now"]

    async def owed_record(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"src/f01.py": []}

    async def resolve(*a: Any, **k: Any) -> None:
        spent["now"] = True  # the persisted record's step consumed what was left

    monkeypatch.setattr(dependents, "read_owed", owed_record)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolve)
    repo = _Repo(_live(8), {w._RETIRE_SCAN_KEY: "src/f02.py"})
    result = ingest_budget.CodeIngestResult()
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=_Flag()))
    assert repo.pages == [] and repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"
    assert result.partial and not result.errors
