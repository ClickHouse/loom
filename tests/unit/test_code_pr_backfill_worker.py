"""code_pr_history: after the syncs, each pass walks a GitHub entry's history window back
from where the last walk stopped, up to `code_pr_backfill_prs_per_hour`, so its
merged-PR ledger reaches `code_pr_backfill_months` without `loom code backfill-prs`;
the command runs the same walk to its end."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.clients.github import GitHubError, MergedPR, RateLimited
from server.code.workers import pr_history as w
from server.settings import settings
from tests.unit.code_fixtures import repo_config

NOW = datetime(2026, 12, 2, 12, 0, 0)


@pytest.fixture(autouse=True)
def _fresh_hour() -> Iterator[None]:
    w._walked.clear()
    yield
    w._walked.clear()


class _Open:
    seconds = 675.0

    def exhausted(self) -> bool:
        return False


def _entry(ns: str, **kw: Any) -> Any:
    fields = {"org": "o", "namespace": ns, "repo": f"Org/{ns}", "github_token": "tok", **kw}
    return repo_config(**fields)


def _repo(state: dict[tuple[str, str], str]) -> tuple[AsyncMock, list[int]]:
    written: list[int] = []
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get((ns, key), "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__((ns, key), value)
    repo.insert_rows.side_effect = lambda table, rows: written.extend(r["pr_number"] for r in rows)
    repo.gh_item_titles.return_value = {}
    return repo, written


def _indexed(*namespaces: str) -> dict[tuple[str, str], str]:
    return {(ns, "git_head"): "a" * 40 for ns in namespaces}


def _merged(day: str, n: int) -> MergedPR:
    at = datetime.fromisoformat(f"{day}T10:00:00")
    return MergedPR(
        number=n, title=f"PR {n}", body_excerpt="", author="a", labels=[],
        merge_commit_sha="f" * 40, merged_at=at, updated_at=at, files=["a.py"],
    )  # fmt: skip


def _two_a_day(asked: list[tuple[str, str]]) -> Any:
    async def window(name: str, _token: str, day: str, **_: Any) -> list[MergedPR]:
        asked.append((name, day))
        n = 1000 - 10 * len(asked)
        return [_merged(day, n), _merged(day, n + 1)]

    return window


async def _pass(repos: list[Any], repo: Any, window: Any, *, down: str = "") -> Any:
    async def _sync(cfg: Any, *_: Any) -> bool:
        return cfg.namespace != down  # False: the forge did not answer this pass's sync

    async def _noop(*_: Any) -> None:
        return None

    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=repos),
        patch("server.clients.github.merged_prs_window", window),
        patch.object(w, "naive_utc_now", return_value=NOW),
        patch.object(w.asyncio, "sleep", AsyncMock()),
        patch.object(w, "_pass_budget", return_value=_Open()),
        patch.object(w, "_sync_repo", _sync),
        patch.object(w, "_sync_items", _noop),
        patch.object(w, "_fill_pr_heads", _noop),
        patch.object(settings, "code_pr_backfill_prs_per_hour", 5),
    ):
        return await w.run_pass()


@pytest.mark.asyncio
async def test_the_walk_reads_its_hourly_share_and_the_next_hour_resumes() -> None:
    state = _indexed("code-a", "code-b")
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    entries = [_entry("code-a"), _entry("code-b")]

    first = await _pass(entries, repo, _two_a_day(asked))
    # A day is written whole, so the hour's 5 are spent on the third day, and the next
    # entry waits.
    assert asked == [("Org/code-a", d) for d in ("2026-12-02", "2026-12-01", "2026-11-30")]
    assert first.prs_backfilled == 6 and len(written) == 6
    assert state[("code-a", "pr_backfill_date")] == "2026-11-29"

    # A pass in the same hour reads nothing, whatever the interval.
    assert (await _pass(entries, repo, _two_a_day(asked))).prs_backfilled == 0
    assert len(asked) == 3

    w._walked[:] = [(t - 3600, n) for t, n in w._walked]  # an hour later
    await _pass(entries, repo, _two_a_day(asked))
    assert [d for _, d in asked[3:]] == ["2026-11-29", "2026-11-28", "2026-11-27"]


@pytest.mark.asyncio
async def test_a_rate_limit_stops_the_walk_on_that_token_only() -> None:
    state = _indexed("code-a", "code-b", "code-c")
    repo, written = _repo(state)
    asked: list[str] = []

    async def window(name: str, _token: str, day: str, **_: Any) -> list[MergedPR]:
        asked.append(name)
        if name == "Org/code-a":
            raise RateLimited("rate limited until 1796210000")
        return [_merged(day, 7)]

    entries = [_entry("code-a"), _entry("code-b"), _entry("code-c", github_token="other")]
    result = await _pass(entries, repo, window)
    # code-b shares code-a's token; code-c has its own.
    assert asked[0] == "Org/code-a" and "Org/code-b" not in asked and "Org/code-c" in asked
    assert ("code-a", "pr_backfill_date") not in state
    assert "backfill rate limited" in result.note and result.errors == []
    assert set(written) == {7}


@pytest.mark.asyncio
async def test_a_failed_walk_is_recorded_and_the_next_entry_is_walked() -> None:
    state = _indexed("code-a", "code-b", "code-c")
    repo, written = _repo(state)

    async def window(name: str, _token: str, day: str, **_: Any) -> list[MergedPR]:
        if name == "Org/code-a":
            raise GitHubError("GET /search/issues -> 502")
        return [_merged(day, 8 if name == "Org/code-b" else 9)]

    def insert(table: str, rows: list[dict[str, Any]]) -> None:
        if rows[0]["namespace"] == "code-b":
            raise RuntimeError("insert refused")
        written.extend(r["pr_number"] for r in rows)

    repo.insert_rows.side_effect = insert
    entries = [_entry("code-a"), _entry("code-b"), _entry("code-c")]
    result = await _pass(entries, repo, window)
    assert result.errors == [
        "o/code-a backfill: GET /search/issues -> 502",
        "o/code-b backfill: RuntimeError",
    ]
    assert ("code-a", "pr_backfill_date") not in state
    assert ("code-b", "pr_backfill_date") not in state
    assert set(written) == {9}


@pytest.mark.asyncio
async def test_a_finished_tokenless_forgejo_or_unanswered_entry_reads_nothing() -> None:
    # The window's oldest day is 360 days back; the finished walk's cursor is past it.
    done = date.fromordinal(NOW.date().toordinal() - 361).isoformat()
    state = {**_indexed("done", "anon", "forge", "down"), ("done", "pr_backfill_date"): done}
    repo, written = _repo(state)
    window = AsyncMock(return_value=[])
    forgejo = _entry(
        "forge",
        repo="forgejo.example.org/acme/widgets",
        git_remote="https://forgejo.example.org/acme/widgets.git",
        forge="forgejo",
    )
    entries = [_entry("done"), _entry("anon", github_token=""), forgejo, _entry("down")]

    result = await _pass(entries, repo, window, down="down")
    window.assert_not_called()
    assert written == [] and result.prs_backfilled == 0 and result.errors == []


@pytest.mark.asyncio
async def test_a_walk_paces_its_searches_and_stops_between_days_when_asked() -> None:
    state: dict[tuple[str, str], str] = {}
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    checks = iter([False, False, True])
    sleep = AsyncMock()
    with (
        patch("server.clients.github.merged_prs_window", _two_a_day(asked)),
        patch.object(w, "naive_utc_now", return_value=NOW),
        patch.object(w.asyncio, "sleep", sleep),
    ):
        step = await w.walk_window(
            _entry("code-a"), repo, months=12, max_prs=100, stop=lambda: next(checks)
        )
    assert [d for _, d in asked] == ["2026-12-02", "2026-12-01"] and len(written) == 4
    assert step.resume_day == state[("code-a", "pr_backfill_date")] == "2026-11-30"
    first, second = (c.args[0] for c in sleep.call_args_list)
    assert first == 0 and 1.5 < second <= w._SEARCH_GAP_S


async def _backfill_prs(args: Any, repo: Any, window: Any) -> int:
    from server.cli import code_prs

    with (
        patch.object(code_prs, "connect_code_plane", AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.clients.github.merged_prs_window", window),
        patch.object(w, "naive_utc_now", return_value=NOW),
        patch.object(w.asyncio, "sleep", AsyncMock()),
    ):
        return await code_prs._backfill_prs(args)


@pytest.mark.asyncio
async def test_backfill_prs_runs_the_walk_to_its_end_or_to_a_rate_limit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from server.cli import code_prs

    state: dict[tuple[str, str], str] = {("code-a", "pr_backfill_date"): "2026-11-04"}
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    args = SimpleNamespace(months=1, max_prs=100_000)

    async def limited(*_: Any, **__: Any) -> Any:
        raise RateLimited("rate limited until 1796210000")

    with patch.object(code_prs, "_repo_cfg", return_value=_entry("code-a")):
        assert await _backfill_prs(args, repo, limited) == 1
        assert "cursor kept at 2026-11-04" in capsys.readouterr().err
        # One month back is 30 days: the walk resumes at its cursor, ends past 2026-11-02.
        assert await _backfill_prs(args, repo, _two_a_day(asked)) == 0
    assert [d for _, d in asked] == ["2026-11-04", "2026-11-03", "2026-11-02"]
    assert len(written) == 6 and state[("code-a", "pr_backfill_date")] == "2026-11-01"
    assert "backfill-prs: 6 PRs; next resume day 2026-11-01" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_backfill_prs_without_a_namespace_writes_under_the_entry_it_reads() -> None:
    """With no --namespace and a scalar namespace no entry names, the command reads the
    first configured entry: its PRs and cursor go under that entry's namespace."""
    from server.code.domain.index import repos as r

    state: dict[tuple[str, str], str] = {}
    repo, _ = _repo(state)
    namespaces: list[str] = []
    repo.insert_rows.side_effect = lambda table, rows: namespaces.extend(
        x["namespace"] for x in rows
    )
    args = SimpleNamespace(org="o", namespace=None, months=1, max_prs=1)
    with (
        patch.object(r, "default_code_namespace", return_value="code-scalar"),
        patch.object(r, "repo_for_namespace", return_value=None),
        patch.object(r, "page_namespaces", return_value=set()),
        patch.object(r, "configured_repos", return_value=[_entry("code-a")]),
    ):
        assert await _backfill_prs(args, repo, _two_a_day([])) == 0
    assert set(namespaces) == {"code-a"}
    assert {ns for ns, _key in state} == {"code-a"}
