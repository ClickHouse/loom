"""The retirement step scans the live file rows in ordered pages of `path`, checks the
pass budget before each page, and saves the last path it scanned in the namespace's
state, so a namespace larger than one pass's budget is covered across passes. Past its last
page it retires the facet rows of paths with no live file row and the rows a file past the
size cap kept from before its error row, under sequential and decision reads, before it
records its done time."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import ingest_pass as w
from server.code.app.index import pass_budget as ingest_budget
from server.code.app.index import reconcile
from server.code.app.index.dependents import OWED_KEY
from server.code.app.index.ingest_stats import SKIPPED
from server.core import ch
from server.embedding import embedder
from server.llm import customer
from server.settings import settings
from tests.unit.code_fixtures import deadline_error, repo_config

PAGE = 3
_REAL_RESOLVE = reconcile.resolve_owed_dependents  # the autouse fixture replaces it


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
        self.refuses: set[str] = set()  # paths whose tombstone write fails
        self.owed: dict[str, Any] = {}  # the owed dependents record
        self.state_reads = 0
        # Each facet table's live rows of paths with no live file row, by path
        self.orphans: dict[str, dict[str, list[dict[str, Any]]]] = {
            "code_test_facets": {},
            "code_contract_facets": {},
        }
        # The live file rows that record the size cap, and the kinds of live row each holds
        self.oversize: dict[str, set[str]] = {}
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        # Each orphan or oversize read: what it asked, and whether it ran under sequential
        # and decision reads
        self.asked: list[tuple[Any, ...]] = []
        self.calls: list[tuple[str, Any]] = []  # the oversize step's calls, in order

    async def live_paths_page(self, org: str, ns: str, after: str, limit: int) -> list[str]:
        assert (org, ns) == ("o", "code-a") and limit == PAGE
        self.pages.append(after)
        return sorted(p for p in self.live if p > after)[:limit]

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.state_reads += 1
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        self.state_reads += 1
        out: dict[str, Any] = {k: {"value": v} for k, v in self.state.items()}
        if self.owed:
            out[OWED_KEY] = {"value": "", "detail": json.dumps({"paths": self.owed})}
        return out

    def _read(self, *what: Any) -> None:
        self.asked.append((*what, ch.sequential_reads_active(), ch.decision_reads_var.get()))

    async def orphan_paths(
        self, org: str, ns: str, table: str, grace_s: int, limit: int
    ) -> list[str]:
        self._read(table, grace_s, limit)
        return sorted(p for p, rows in self.orphans[table].items() if rows)[:limit]

    async def live_facets_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return {p: list(self.orphans["code_test_facets"].get(p, [])) for p in paths}

    async def live_contracts_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return {p: list(self.orphans["code_contract_facets"].get(p, [])) for p in paths}

    @staticmethod
    def tombstone_of(table: str, row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "tombstoned_at": "now"}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))
        for r in rows:
            live = self.orphans[table][r["path"]]
            live.remove({**r, "tombstoned_at": None})

    async def oversize_leftover_paths(
        self, org: str, ns: str, model: str, prefix: str, grace_s: int, limit: int
    ) -> list[str]:
        self._read("oversize", model, prefix, grace_s, limit)
        return sorted(p for p, held in self.oversize.items() if held)[:limit]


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

    async def tombstone(
        repo: _Repo, cfg: Any, head: str, paths: list[str], *, keep_file_row: bool = False
    ) -> list[Any]:
        ok = [p for p in paths if p not in repo.refuses]  # a failure is logged, not returned
        if keep_file_row:  # an oversize file: its other rows go, its error row stays
            repo.calls.append(("tombstone", list(paths)))
            for p in ok:
                repo.oversize[p] = set()
            return ok
        repo.live -= set(ok)
        repo.tombstoned += ok
        return ok

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(w, "scope_at", scope)
    monkeypatch.setattr(w, "_tombstone_gone", tombstone)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", PAGE)
    monkeypatch.setattr(reconcile, "owe_dependents", nothing)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", nothing)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))


def _pass(
    repo: _Repo, pages: int | None = None, *, errors: list[str] | None = None
) -> ingest_budget.CodeIngestResult:
    """One pass; `pages` is the checks the budget answers 'not spent' (None: no budget)."""
    result = ingest_budget.CodeIngestResult()
    budget: Any = _Checks(pages) if pages is not None else None
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=budget))
    assert result.errors == (errors or [])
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


def test_a_completed_scan_starts_again_from_the_beginning_once_the_interval_passes() -> None:
    repo = _Repo(_live(5))
    _pass(repo, pages=1)
    done = _pass(repo, pages=5)  # the short second page ends the scan
    assert not done.partial and repo.state[w._RETIRE_SCAN_KEY] == ""
    repo.live.add("src/a_refused.py")  # behind the first position of the last scan
    _pass(repo, pages=5)
    assert repo.pages == ["", "src/f02.py"] and repo.tombstoned == []  # not due yet
    repo.state[w._RETIRE_DONE_KEY] = "0"  # the interval has passed
    # the checks before three pages and a batch, then the orphan step's two budget checks
    again = _pass(repo, pages=6)
    assert repo.pages[2] == "" and repo.tombstoned == ["src/a_refused.py"]
    assert not again.partial


def test_a_pass_retires_at_most_the_cap_and_reads_its_page_again() -> None:
    refused = [f"src/r{i}_refused.py" for i in range(5)]
    repo = _Repo([*_live(2), *refused])
    _pass(repo, pages=10)
    assert repo.tombstoned == refused[:PAGE] and repo.state[w._RETIRE_SCAN_KEY] == refused[0]
    _pass(repo, pages=10)
    assert repo.tombstoned == refused and repo.state[w._RETIRE_SCAN_KEY] == ""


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

    spent = {"now": False}

    class _Flag:
        stop_after = 1e12

        def exhausted(self) -> bool:
            return spent["now"]

    async def resolve(*a: Any, **k: Any) -> None:
        spent["now"] = True  # the persisted record's step consumed what was left

    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolve)
    repo = _Repo(_live(8), {w._RETIRE_SCAN_KEY: "src/f02.py"})
    repo.owed = {"src/f01.py": []}
    result = ingest_budget.CodeIngestResult()
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=_Flag()))
    assert repo.pages == [] and repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"
    assert result.partial and not result.errors


def _held_step(calls: list[bool]) -> Any:
    """`resolve_owed_dependents` as the real one behaves: a held model call is raised
    when the caller asks (`reraise`), and swallowed, recorded, when it does not."""

    async def resolve(*a: Any, reraise: bool = False, **k: Any) -> None:
        calls.append(reraise)
        if reraise:
            raise customer.ModelCallsDisabled("the org's model calls are off")
        return None

    return resolve


def _held_leg(repo: _Repo) -> ingest_budget.CodeIngestResult:
    """The retirement run as a leg of the pass, which reports a hold and goes on."""
    result = ingest_budget.CodeIngestResult()
    plan = ingest_budget.RepoPass(_cfg(), repo, "h", "w", True)

    async def run(plan: Any, result: Any, budget: Any) -> None:
        await w._retire_refused(plan.repo, plan.cfg, plan.head, result, budget=budget)

    asyncio.run(w._run_leg(result, _Checks(99), [plan], "walk", run))
    return result


def test_a_held_dependents_call_before_the_scan_keeps_the_record_and_opens_no_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    calls: list[bool] = []
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", _held_step(calls))
    repo = _Repo(_live(8), {w._RETIRE_SCAN_KEY: "src/f02.py"})
    repo.owed = {"src/f01.py": []}
    result = _held_leg(repo)
    assert calls == [True] and repo.pages == []
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"
    assert result.unserved == {("o", "code-a")} and not result.errors


def test_a_held_dependents_call_after_a_batch_stops_the_scan_at_its_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", _held_step(calls))
    live = ["src/f03.py", "src/f04.py", "src/g_refused.py", "src/h00.py"]
    repo = _Repo(live, {w._RETIRE_SCAN_KEY: "src/f02.py"})
    result = _held_leg(repo)
    assert calls == [True] and repo.pages == ["src/f02.py"]
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"  # the page is read again
    assert result.unserved == {("o", "code-a")} and not result.errors
    # once the org is back, the next pass resumes at the same page
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", _held_step([]))
    asyncio.run(w._retire_refused(repo, _cfg(), "h", ingest_budget.CodeIngestResult()))


def _failing_symbol_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The real dependents step, its symbol-key read raising; returns the paths whose
    owed record was settled (cleared), which must stay empty."""
    from server.code.app.index import dependents

    settled: list[str] = []

    async def settle(repo: Any, org: str, ns: str, owed: Any) -> None:
        settled.extend(owed)

    async def read(*a: Any, **k: Any) -> Any:
        raise RuntimeError("symbol read down")

    monkeypatch.setattr(reconcile, "resolve_owed_dependents", _REAL_RESOLVE)
    monkeypatch.setattr(reconcile, "symbol_keys", read)
    monkeypatch.setattr(dependents, "settle_owed", settle)
    return settled


def test_a_failed_symbol_read_before_the_scan_is_recorded_and_stops_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    settled = _failing_symbol_read(monkeypatch)
    repo = _Repo(_live(8), {w._RETIRE_SCAN_KEY: "src/f02.py"})
    repo.owed = {"src/f01.py": []}
    result = ingest_budget.CodeIngestResult()
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=None))
    assert result.errors == ["o/code-a: retire: dependents: RuntimeError: RuntimeError"]
    assert settled == []  # the owed record stays in storage
    assert repo.pages == []  # no page is read after the failure
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f02.py"


def test_a_failed_symbol_read_after_a_batch_is_recorded_and_stops_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def owe(repo: Any, cfg: Any, owed: dict[str, Any], paths: list[str], *, sha: str) -> None:
        assert sha == "h"
        owed.update({p: [] for p in paths})

    settled = _failing_symbol_read(monkeypatch)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    repo = _Repo(["src/a_refused.py", *_live(8)])
    result = ingest_budget.CodeIngestResult()
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=None))
    assert repo.tombstoned == ["src/a_refused.py"]
    assert result.errors == ["o/code-a: retire: dependents: RuntimeError: RuntimeError"]
    assert settled == []
    assert repo.pages == [""]  # the first page only: the scan stopped at the failure
    assert repo.state.get(w._RETIRE_SCAN_KEY, "") == ""


def test_a_failed_tombstone_is_recorded_and_retried_by_the_next_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    repo = _Repo(["src/a_refused.py", *_live(7)])
    repo.refuses = {"src/a_refused.py"}
    _pass(repo, errors=["o/code-a: retire: 1 of 1 tombstones failed"])
    assert repo.pages == ["", "src/f01.py", "src/f04.py"] and repo.tombstoned == []
    assert repo.state.get(w._RETIRE_SCAN_KEY, "") == "" and repo.state[w._RETIRE_DONE_KEY]
    repo.refuses = set()
    _pass(repo)  # not on the next pass: no scan is due
    assert len(repo.pages) == 3 and repo.tombstoned == []
    repo.state[w._RETIRE_DONE_KEY] = "0"  # the interval has passed
    _pass(repo)
    assert repo.pages[3] == "" and repo.tombstoned == ["src/a_refused.py"]


def test_failing_paths_do_not_hold_the_scan_at_their_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    failing = [f"src/a{i}_refused.py" for i in range(PAGE)]
    repo = _Repo([*failing, "src/b_refused.py", *_live(2)])
    repo.refuses = set(failing)
    _pass(repo, errors=[f"o/code-a: retire: {PAGE} of {PAGE} tombstones failed"])
    assert repo.tombstoned == ["src/b_refused.py"] and not repo.state.get(w._RETIRE_SCAN_KEY)


def test_a_batch_cut_short_by_the_cap_is_read_again_before_the_scan_moves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed tombstone leaves the cap unspent; the refused paths the cap cut from the
    batch are still on the page, so the next pass reads that page again, not the next."""
    monkeypatch.setattr(settings, "code_reconcile_enabled", False)
    live = ["src/a_refused.py", "src/f00.py", "src/f01.py"]
    live += ["src/g_refused.py", "src/h_refused.py", "src/i_refused.py", "src/j.py"]
    repo = _Repo(live)
    repo.refuses = {"src/g_refused.py"}
    _pass(repo, errors=["o/code-a: retire: 1 of 2 tombstones failed"])
    assert repo.tombstoned == ["src/a_refused.py", "src/h_refused.py"]
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f01.py"  # the cut page's start
    _pass(repo, errors=["o/code-a: retire: 1 of 2 tombstones failed"])
    assert "src/i_refused.py" in repo.tombstoned


def test_a_pass_with_no_scan_due_and_nothing_owed_reads_its_state_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scopes: list[str] = []

    async def scope(cfg: Any, head: str) -> Any:
        scopes.append(head)
        return lambda path: True

    monkeypatch.setattr(w, "scope_at", scope)
    repo = _Repo(_live(8), {w._RETIRE_DONE_KEY: str(int(time.time()))})
    before = dict(repo.state)
    _pass(repo)
    assert repo.state_reads == 1 and repo.state == before
    assert repo.pages == [] and scopes == []


def test_an_owed_record_is_settled_when_no_scan_is_due(monkeypatch: pytest.MonkeyPatch) -> None:
    settled: list[Any] = []

    async def resolve(repo: Any, cfg: Any, head: str, owed: Any, **k: Any) -> None:
        settled.append(dict(owed))

    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolve)
    repo = _Repo(_live(8), {w._RETIRE_DONE_KEY: str(int(time.time()))})
    repo.owed = {"src/f01.py": []}
    _pass(repo, pages=5)
    assert settled == [{"src/f01.py": []}] and repo.pages == []
    assert w._RETIRE_SCAN_KEY not in repo.state


def test_only_the_batch_the_scan_retires_runs_its_step_at_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan tombstones a refused batch at the branch head, past which no row was
    written; a record an earlier step left runs at the revision it holds, which may sit
    behind rows a later heal wrote."""
    at_head: list[bool] = []

    async def resolve(repo: Any, cfg: Any, head: str, owed: Any, **k: Any) -> None:
        at_head.append(k["at_head"])

    monkeypatch.setattr(reconcile, "resolve_owed_dependents", resolve)
    repo = _Repo(["src/f03.py", "src/g_refused.py"], {w._RETIRE_SCAN_KEY: "src/f02.py"})
    repo.owed = {"src/f01.py": []}
    _pass(repo, pages=5)
    assert at_head == [False, True] and repo.tombstoned == ["src/g_refused.py"]


def test_a_failed_dependents_retry_of_the_scan_fails_the_ingest_tier_with_its_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a pass with no commit to ingest and no reconcile due, the retirement scan's retry
    may be the only one of an owed step. When it fails, the ingest tier fails with the kind
    its error names, as a failed reconcile retry does."""
    from server.code.domain.index import tier_health

    async def times_out(*a: Any, **k: Any) -> None:
        raise deadline_error("read")

    monkeypatch.setattr(reconcile, "resolve_owed_dependents", times_out)
    repo = _Repo(_live(8), {w._RETIRE_DONE_KEY: str(int(time.time()))})
    repo.owed = {"src/f01.py": []}
    result = ingest_budget.CodeIngestResult()
    asyncio.run(w._retire_refused(repo, _cfg(), "h", result, budget=None))
    error = result.tier_outcomes[("o", "code-a", "ingest")]
    assert error.startswith("retire: dependents: ")
    assert tier_health.classify(error) == "timeout"


# ---------------------------------------------------------------- rows an earlier build left


def _facet(path: str, name: str, confidence: float = 1.0) -> dict[str, Any]:
    return {"path": path, "name": name, "confidence": confidence, "tombstoned_at": None}


def test_a_completed_scan_retires_the_facet_rows_of_paths_with_no_file_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """gone.py was deleted while a build that left its test facets and contract facts
    served: the folder dialect row among them, and no live file row."""
    caplog.set_level(logging.INFO, logger="loom.workers.code_ingest")
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 900)
    repo = _Repo(_live(2))
    repo.orphans["code_test_facets"]["gone.py"] = [
        _facet("gone.py", "env_var:ALPHA_MODE"),
        _facet("gone.py", "dialect:clickhouse", 0.5),
    ]
    repo.orphans["code_contract_facets"]["gone.py"] = [_facet("gone.py", "GET /v1/alpha")]
    result = _pass(repo, pages=5)
    assert repo.orphans == {
        "code_test_facets": {"gone.py": []},
        "code_contract_facets": {"gone.py": []},
    }
    assert [table for table, _rows in repo.inserted] == ["code_test_facets", "code_contract_facets"]
    tables = ("code_test_facets", "code_contract_facets")
    assert repo.asked[:2] == [(table, 1800, PAGE, True, True) for table in tables]
    assert repo.state[w._RETIRE_DONE_KEY] and not repo.state.get(w._RETIRE_SCAN_KEY)
    assert not result.partial
    assert "retired the facet rows of 1 path(s) with no file row" in caplog.text


def test_a_completed_scan_retires_the_rows_an_oversize_file_kept_and_keeps_its_error_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """big.json still holds a chunk of its earlier content and gen.pb.go a symbol; the
    rows of empty.json's earlier content are gone already."""

    async def owe(repo: _Repo, cfg: Any, owed: dict[str, Any], paths: list[str], *, sha: str):
        assert sha == "h"
        repo.calls.append(("owe", list(paths)))
        owed.update({p: [] for p in paths})

    async def settle(repo: _Repo, cfg: Any, head: str, owed: Any, **k: Any) -> None:
        repo.calls.append(("settle", (sorted(owed), k["at_head"])))

    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 900)
    monkeypatch.setattr(reconcile, "owe_dependents", owe)
    monkeypatch.setattr(reconcile, "resolve_owed_dependents", settle)
    oversize = ["big.json", "empty.json", "gen.pb.go"]
    repo = _Repo([*oversize, *_live(2)])
    repo.oversize = {"big.json": {"chunk"}, "empty.json": set(), "gen.pb.go": {"symbol"}}
    _pass(repo)
    kept = ["big.json", "gen.pb.go"]
    assert repo.calls == [
        ("owe", kept),
        ("tombstone", kept),  # their file rows kept; empty.json costs no tombstone
        ("settle", (kept, True)),
    ]
    assert repo.oversize == dict.fromkeys(oversize, set()) and set(oversize) <= repo.live
    assert repo.asked[2:] == [("oversize", "m", f"{SKIPPED}: ", 1800, PAGE, True, True)]
    assert repo.state[w._RETIRE_DONE_KEY] and not repo.state.get(w._RETIRE_SCAN_KEY)


def test_an_orphan_step_cut_short_keeps_the_scan_at_its_last_path() -> None:
    # The facet read answers PAGE paths: there may be more, and the oversize read waits
    repo = _Repo(_live(2))
    repo.orphans["code_test_facets"] = {
        f"gone{i}.py": [_facet(f"gone{i}.py", "x")] for i in range(4)
    }
    _pass(repo)
    assert [what[0] for what in repo.asked] == ["code_test_facets", "code_contract_facets"]
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f01.py" and w._RETIRE_DONE_KEY not in repo.state
    _pass(repo)  # one empty page past the last path, then the step again
    assert repo.pages == ["", "src/f01.py"]
    assert all(not rows for rows in repo.orphans["code_test_facets"].values())
    assert [what[0] for what in repo.asked[2:]] == [
        "code_test_facets",
        "code_contract_facets",
        "oversize",
    ]
    assert repo.state[w._RETIRE_SCAN_KEY] == "" and repo.state[w._RETIRE_DONE_KEY]

    # The oversize read finds PAGE files that still hold rows
    big = [f"big{i}.json" for i in range(PAGE + 1)]
    repo = _Repo([*big, *_live(2)])
    repo.oversize = {p: {"chunk"} for p in big}
    _pass(repo)
    assert repo.calls == [("tombstone", big[:PAGE])]
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f01.py" and w._RETIRE_DONE_KEY not in repo.state
    _pass(repo)
    assert repo.calls[1:] == [("tombstone", big[PAGE:])]
    assert repo.state[w._RETIRE_SCAN_KEY] == "" and repo.state[w._RETIRE_DONE_KEY]


@pytest.mark.parametrize(
    ("checks", "where", "reads"),
    [
        (1, "retire@orphans", []),  # the check before the page passes, the next one not
        (2, "retire@oversize", ["code_test_facets", "code_contract_facets"]),
    ],
)
def test_a_spent_budget_cuts_the_orphan_step_before_its_next_read(
    checks: int, where: str, reads: list[str]
) -> None:
    repo = _Repo(_live(2))
    cut = _pass(repo, pages=checks)
    assert cut.partial and f"code-a:{where}" in cut.cuts["walk"]
    assert [what[0] for what in repo.asked] == reads
    assert repo.state[w._RETIRE_SCAN_KEY] == "src/f01.py" and w._RETIRE_DONE_KEY not in repo.state
    _pass(repo, pages=5)
    assert repo.pages == ["", "src/f01.py"]
    assert repo.state[w._RETIRE_SCAN_KEY] == "" and repo.state[w._RETIRE_DONE_KEY]


def test_a_failed_oversize_tombstone_is_recorded_and_does_not_hold_the_scan() -> None:
    big = [f"big{i}.json" for i in range(PAGE)]
    repo = _Repo([*big, *_live(2)])
    repo.oversize = {p: {"chunk"} for p in big}
    repo.refuses = {"big1.json"}
    _pass(repo, errors=[f"o/code-a: retire: orphans: 1 of {PAGE} tombstones failed"])
    assert repo.calls == [("tombstone", big)]
    # The read came back full, but a failed tombstone does not count toward the cap: the
    # scan completes, and the next scan retries the path.
    assert repo.oversize["big1.json"] == {"chunk"}
    assert repo.state[w._RETIRE_DONE_KEY] and not repo.state.get(w._RETIRE_SCAN_KEY)


def test_a_failed_orphan_read_is_recorded_and_the_scan_completes() -> None:
    from server.code.domain.index import tier_health

    async def times_out(*a: Any, **k: Any) -> list[str]:
        raise deadline_error("read")

    repo = _Repo(_live(2))
    repo.orphan_paths = times_out  # type: ignore[method-assign]
    result = _pass(
        repo,
        errors=[
            "o/code-a: retire: orphans: BackendTimeoutError: "
            "BACKEND_TIMEOUT: ClickHouse read statement exceeded 30 s"
        ],
    )
    error = result.tier_outcomes[("o", "code-a", "ingest")]
    assert error.startswith("retire: orphans: ") and tier_health.classify(error) == "timeout"
    assert repo.state[w._RETIRE_DONE_KEY] and not repo.state.get(w._RETIRE_SCAN_KEY)
