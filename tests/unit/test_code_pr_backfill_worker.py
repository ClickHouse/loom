"""code_pr_history: after the syncs, each pass walks a bounded share of the history
window back from where the last walk stopped, so a new repository's merged-PR ledger
reaches `code_pr_backfill_months` without `loom code backfill-prs`."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.clients.github import MergedPR, RateLimited
from server.code.workers import pr_backfill
from server.code.workers import pr_history as w
from server.settings import settings
from tests.unit.code_fixtures import repo_config

NOW = datetime(2026, 12, 2, 12, 0, 0)


class _Open:
    seconds = 675.0

    def exhausted(self) -> bool:
        return False


def _entry(ns: str, **kw: Any) -> Any:
    return repo_config(
        **{"org": "o", "namespace": ns, "repo": f"Org/{ns}", "github_token": "tok", **kw}
    )


def _repo(state: dict[tuple[str, str], str]) -> tuple[AsyncMock, list[int]]:
    written: list[int] = []
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get((ns, key), "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__((ns, key), value)
    repo.insert_rows.side_effect = lambda table, rows: written.extend(r["pr_number"] for r in rows)
    repo.gh_item_titles.return_value = {}
    return repo, written


def _merged(day: str, n: int) -> MergedPR:
    at = datetime.fromisoformat(f"{day}T10:00:00")
    return MergedPR(
        number=n, title=f"PR {n}", body_excerpt="", author="a", labels=[],
        merge_commit_sha="f" * 40, merged_at=at, updated_at=at, files=["a.py"],
    )  # fmt: skip


async def _pass(repos: list[Any], repo: Any, window: Any) -> w.CodePrHistoryResult:
    async def _synced(*_: Any) -> bool:
        return True

    async def _noop(*_: Any) -> None:
        return None

    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=repos),
        patch("server.clients.github.merged_prs_window", window),
        patch.object(pr_backfill, "naive_utc_now", return_value=NOW),
        patch.object(w, "_pass_budget", return_value=_Open()),
        patch.object(w, "_sync_repo", _synced),
        patch.object(w, "_sync_items", _noop),
        patch.object(w, "_fill_pr_heads", _noop),
        patch.object(settings, "code_pr_backfill_prs_per_pass", 5),
    ):
        return await w.run_pass()


@pytest.mark.asyncio
async def test_each_pass_walks_its_share_of_the_window_and_the_next_resumes() -> None:
    state = {("code-a", "git_head"): "a" * 40}
    repo, written = _repo(state)
    days: list[str] = []

    async def window(_repo: str, _token: str, day: str, **_: Any) -> list[MergedPR]:
        days.append(day)
        n = 1000 - 10 * len(days)
        return [_merged(day, n), _merged(day, n + 1)]

    first = await _pass([_entry("code-a")], repo, window)
    # A day is written whole: the share of 5 is reached on the third day.
    assert days == ["2026-12-02", "2026-12-01", "2026-11-30"]
    assert first.prs_backfilled == 6 and len(written) == 6
    assert state[("code-a", "pr_backfill_date")] == "2026-11-29"

    await _pass([_entry("code-a")], repo, window)
    assert days[3:] == ["2026-11-29", "2026-11-28", "2026-11-27"]


@pytest.mark.asyncio
async def test_a_rate_limit_ends_the_walk_with_its_cursor_kept() -> None:
    state = {("code-a", "git_head"): "a" * 40, ("code-b", "git_head"): "b" * 40}
    repo, written = _repo(state)
    asked: list[str] = []

    async def window(name: str, _token: str, day: str, **_: Any) -> list[MergedPR]:
        asked.append(name)
        raise RateLimited("rate limited until 1796210000")

    result = await _pass([_entry("code-a"), _entry("code-b")], repo, window)
    # The next entry is not tried on the same token.
    assert asked == ["Org/code-a"] and written == []
    assert ("code-a", "pr_backfill_date") not in state
    assert "backfill rate limited" in result.note and result.errors == []


@pytest.mark.asyncio
async def test_a_finished_or_tokenless_window_reads_nothing() -> None:
    oldest = date(2026, 12, 2).toordinal() - 30 * 12
    state = {
        ("code-done", "pr_backfill_date"): date.fromordinal(oldest - 1).isoformat(),
        ("code-w", "pr_backfill_page"): "1",
        ("code-w", "pr_backfill_closed"): "",
    }
    for ns in ("code-done", "code-anon", "code-w"):
        state[(ns, "git_head")] = "a" * 40
    repo, written = _repo(state)
    window, walk = AsyncMock(return_value=[]), AsyncMock(return_value=([], 0, None))

    with patch("server.clients.forgejo.merged_prs_back_to", walk):
        result = await _pass(
            [
                _entry("code-done"),
                _entry("code-anon", github_token=""),
                _entry(
                    "code-w",
                    repo="forgejo.example.org/acme/widgets",
                    git_remote="https://forgejo.example.org/acme/widgets.git",
                    forge="forgejo",
                ),
            ],
            repo,
            window,
        )
    window.assert_not_called()
    walk.assert_not_called()
    assert written == [] and result.prs_backfilled == 0 and result.errors == []
