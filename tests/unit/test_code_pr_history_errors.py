"""code_pr_history: GitHub errors must be logged and counted, not just appended.

`rec.outcome` must carry the errors, not only prs_upserted/cursor/note, so a
private repo answering 404 or a revoked token shows in the logs and in
/v1/admin/workers.status instead of passing silently.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import replace
from datetime import UTC
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.workers import pr_history as w
from tests.unit.code_closing_fakes import CFG, World, issue, ledger_row
from tests.unit.code_closing_fakes import world as world  # the fixture
from tests.unit.code_fixtures import repo_config


def _Cfg(*_a: Any, **_k: Any) -> Any:
    return repo_config(org="o", namespace="code-x", repo="Org/Repo", github_token="tok")


@pytest.mark.asyncio
async def test_github_error_is_logged_and_counted(caplog: pytest.LogCaptureFixture) -> None:
    from server.clients.github import GitHubError
    from server.workers.status import get_registry

    get_registry().reset()
    repo = AsyncMock()

    async def _state(org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""  # indexed; no PR cursor yet

    repo.get_state.side_effect = _state

    async def _fail(*_: Any, **__: Any) -> Any:
        raise GitHubError("404 Not Found: Org/Repo")

    async def _none(*_: Any, **__: Any) -> Any:
        return []  # the items sync must not reach GitHub from a unit test

    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[_Cfg()]),
        patch("server.clients.github.merged_prs_since", _fail),
        patch("server.clients.github.github_items_since", _none),
        caplog.at_level(logging.WARNING, logger="loom.workers.code_pr_history"),
    ):
        result = await w.run_pass()

    assert result.errors == ["o/code-x: 404 Not Found: Org/Repo"]
    # The error text reaches the log — once at the append site, once in the
    # per-pass summary.
    texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("github error" in t and "404 Not Found" in t for t in texts)
    assert any("1 error(s) this pass" in t for t in texts)
    # ...and the count reaches the status registry.
    snap = get_registry().snapshot()["code_pr_history"]
    assert snap["last_outcome"]["errors"] == 1
    # Cursor untouched: pass over, never a gap.
    repo.set_state.assert_not_called()


def test_pr_assignees_union_requested_minus_author_and_dupes() -> None:
    from server.clients.github import pr_assignees

    pr = {
        "user": {"login": "Author"},
        "assignees": [{"login": "rev1"}, {"login": "author"}],
        "requested_reviewers": [{"login": "Rev1"}, {"login": "rev2"}, {}],
    }
    assert pr_assignees(pr) == ["rev1", "rev2"]
    assert pr_assignees({"user": {"login": "a"}}) == []


def test_parse_gh_item_marks_prs_and_reads_state_dates() -> None:
    from server.clients.github import parse_gh_item

    issue = parse_gh_item(
        {
            "number": 118000,
            "state": "closed",
            "state_reason": "not_planned",
            "user": {"login": "alice"},
            "title": "t",
            "labels": [{"name": "bug"}],
            "created_at": "2026-08-01T10:00:00Z",
            "updated_at": "2026-08-02T00:00:00Z",
            "closed_at": "2026-08-02T00:00:00Z",
        }
    )
    assert (
        issue
        and not issue.is_pr
        and issue.state_reason == "not_planned"
        and issue.labels == ["bug"]
    )
    pr = parse_gh_item(
        {
            "number": 118001,
            "state": "closed",
            "user": {"login": "bob"},
            "created_at": "2026-08-01T10:00:00Z",
            "updated_at": "2026-08-03T00:00:00Z",
            "closed_at": "2026-08-03T00:00:00Z",
            "pull_request": {"merged_at": "2026-08-03T00:00:00Z"},
        }
    )
    assert pr and pr.is_pr and pr.merged_at is not None
    assert parse_gh_item({"number": 0}) is None


@pytest.mark.asyncio
async def test_github_items_since_keeps_progress_when_a_later_page_is_rate_limited() -> None:
    from server.clients import github as gh

    calls: list[int] = []

    async def _fake_get(url: str, token: str, params: dict[str, Any] | None = None) -> Any:
        page = int((params or {}).get("page") or 1)
        calls.append(page)
        if page == 3:
            raise gh.RateLimited("secondary rate limit")
        return [
            {
                "number": page * 100 + i,
                "state": "open",
                "user": {"login": "u"},
                "created_at": "2026-08-01T00:00:00Z",
                "updated_at": f"2026-08-0{page}T00:00:00Z",
            }
            for i in range(100)
        ]

    with patch.object(gh, "_get", _fake_get):
        items = await gh.github_items_since("o/r", "tok", None, max_pages=10, pace_s=0)
    assert calls == [1, 2, 3] and len(items) == 200, "two full pages kept, the walk stops"
    assert max(i.updated_at for i in items).day == 2, "cursor can advance to the last kept page"

    async def _fail_first(url: str, token: str, params: dict[str, Any] | None = None) -> Any:
        raise gh.RateLimited("secondary rate limit")

    with patch.object(gh, "_get", _fail_first), pytest.raises(gh.RateLimited):
        await gh.github_items_since("o/r", "tok", None, max_pages=3, pace_s=0)


def _pr_get(pr: dict[str, Any], urls: list[str]) -> Any:
    """A `_get` answering the PR object at `/pulls/<n>` and one changed file at its
    `/files`, recording each URL asked."""

    async def _get(url: str, token: str, params: dict[str, Any] | None = None) -> Any:
        urls.append(url)
        return [{"filename": "src/a.py"}] if url.endswith("/files") else pr

    return _get


_PR: dict[str, Any] = {
    "number": 7,
    "title": "Retry with backoff",
    "user": {"login": "ana"},
    "body": "Why: a fixed delay overloaded the store.",
    "merged_at": "2026-09-22T12:00:00Z",
    "updated_at": "2026-09-22T12:00:00Z",
    "base": {"ref": "main"},
    "author_association": "member",
}


@pytest.mark.asyncio
async def test_merged_pr_none_when_not_merged() -> None:
    from server.clients import github as gh

    urls: list[str] = []
    with patch.object(gh, "_get", _pr_get({**_PR, "merged_at": None}, urls)):
        assert await gh.merged_pr("o/r", "tok", 7) is None
    assert urls == ["https://api.github.com/repos/o/r/pulls/7"], "no file read"


@pytest.mark.asyncio
async def test_a_description_read_again_is_one_read_of_the_pr() -> None:
    """The closing links' catch-up reads a cut description again from the PR alone, never
    its files; a PR not merged gives none."""
    from server.clients import github as gh

    urls: list[str] = []
    cfg = repo_config(repo="o/r", git_remote="https://github.com/o/r.git", github_token="tok")
    with patch.object(gh, "_get", _pr_get(_PR, urls)):
        assert await w._forge_description(cfg, {"pr_number": 7}) == _PR["body"]
    assert urls == ["https://api.github.com/repos/o/r/pulls/7"]
    with patch.object(gh, "_get", _pr_get({**_PR, "merged_at": None}, [])):
        assert await gh.merged_pr_body("o/r", "tok", 7) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "gone"), [(404, True), (410, True), (403, False), (502, False)])
async def test_a_pr_the_forge_no_longer_holds_reads_as_no_description(
    status: int, gone: bool
) -> None:
    """Read after a sync in which the same token read the repository, a 404 or 410 for one
    PR says the forge holds no such PR (an admin deleted it): the catch-up derives that
    change from its excerpt and reads on. Any other refusal is raised with its status, and
    stops the pass's reads."""
    import httpx

    from server.clients import github as gh

    client = AsyncMock()
    client.get.return_value = httpx.Response(status, text='{"message": "Not Found"}')
    cfg = repo_config(repo="o/r", git_remote="https://github.com/o/r.git", github_token="tok")
    with patch.object(gh, "get_client", return_value=client):
        if gone:
            assert await w._forge_description(cfg, {"pr_number": 7}) is None
        else:
            with pytest.raises(gh.GitHubError) as exc:
                await w._forge_description(cfg, {"pr_number": 7})
            assert exc.value.status == status


@pytest.mark.asyncio
async def test_after_a_sync_the_forge_refused_no_description_is_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forge answers 404 for a repository the token cannot see as for a PR it no longer
    holds. After a sync whose list read it refused, the catch-up reads no description, so
    no 404 for a PR reads as one gone: a cut change keeps the links found past its cut
    through a rules change. Once the sync answers, the description is read again."""
    from server.clients import github as gh
    from server.code.app import closing
    from server.code.domain import pr_links
    from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS

    cut = "x" * BODY_EXCERPT_CHARS
    world.rows = {12: ledger_row(12, cut)}
    await closing.record(CFG, [world.rows[12]], {12: f"{cut}\nCloses #7"})
    monkeypatch.setattr(pr_links, "rules_digest", lambda: "0123456789abcdef")
    real = closing.catch_up

    async def catch_up(cfg: Any, repo: Any, refetch: Any, *, verify_remote: bool, stop: Any) -> int:
        return await real(
            CFG, world, refetch, verify_remote=verify_remote, stop=stop
        )  # the fake ledger's entry

    async def no_items(*_: Any, **__: Any) -> list[Any]:
        return []

    repo = AsyncMock()

    async def state(org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""

    repo.get_state.side_effect = state
    listed: list[Any] = [gh.GitHubError("404 Not Found: Org/Repo", status=404)]
    bodies: list[Any] = [gh.GitHubError("404 Not Found", status=404)]

    async def merged_prs_since(*_: Any, **__: Any) -> list[Any]:
        if isinstance(answer := listed.pop(0), Exception):
            raise answer
        return list(answer)

    async def merged_pr_body(*_: Any) -> str | None:
        if isinstance(answer := bodies.pop(0), Exception):
            raise answer
        return str(answer)

    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[_Cfg()]),
        patch.object(gh, "merged_prs_since", merged_prs_since),
        patch.object(gh, "merged_pr_body", merged_pr_body),
        patch.object(gh, "github_items_since", no_items),
        patch.object(w, "_backfill_windows", AsyncMock()),
        patch.object(closing, "catch_up", catch_up),
    ):
        await w.run_pass()
        assert len(world.batches) == 1 and len(bodies) == 1  # nothing derived, nothing read
        listed.append([])
        bodies[:] = [f"{cut}\nCloses #7\nCloses #8"]
        await w.run_pass()
    assert world.derived() == [[12], [12]] and bodies == []
    assert [a.to_address for a in world.batches[-1][0].assertions] == [issue(7), issue(8)]


@pytest.mark.asyncio
async def test_hydrate_reads_author_association() -> None:
    from server.clients import github as gh

    urls: list[str] = []
    with patch.object(gh, "_get", _pr_get(_PR, urls)):
        pr = await gh.merged_pr("o/r", "tok", 7)
    assert pr is not None
    assert (pr.number, pr.author_association, pr.files) == (7, "MEMBER", ["src/a.py"])
    with patch.object(gh, "_get", _pr_get({**_PR, "author_association": None}, [])):
        bare = await gh.merged_pr("o/r", "tok", 7)
    assert bare is not None and bare.author_association == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remote", "forge"),
    [("https://gitlab.com/acme/shop.git", ""), ("https://git.example.org/acme/shop.git", "git")],
)
async def test_merged_pr_off_github_and_forgejo_reads_no_forge(remote: str, forge: str) -> None:
    """A GitLab entry's `owner/name` would name another repository on GitHub, and a
    `forge: git` entry's PRs come from its mirror's history."""
    from server.clients import github as gh

    cfg = repo_config(repo="acme/shop", git_remote=remote, forge=forge)
    urls: list[str] = []
    with (
        patch.object(gh, "_get", _pr_get(_PR, urls)),
        pytest.raises(ValueError, match="no forge API to read PRs from"),
    ):
        await w.merged_pr(cfg, 7)
    assert urls == []


def test_items_cursor_is_positional_not_the_page_maximum() -> None:
    from datetime import datetime

    from server.clients.github import GhItem, items_cursor

    def it(n: int, upd: datetime) -> GhItem:
        return GhItem(n, False, "open", "", "u", "", [], upd, None, None, upd)

    base = datetime(2024, 10, 1, tzinfo=UTC)
    page = [it(i, base.replace(hour=i % 24, day=1 + i // 24)) for i in range(100)]
    page[57] = it(9999, datetime(2026, 5, 11, tzinfo=UTC))  # GitHub's out-of-order item
    cur = items_cursor(page, per_page=100)
    assert cur is not None and cur.year == 2024, (
        "an outlier must not drag the cursor 19 months ahead"
    )
    assert cur <= page[30].updated_at
    short = page[:40]
    assert items_cursor(short, per_page=100) == max(i.updated_at for i in short), (
        "tail reached: max"
    )
    assert items_cursor([], 100) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "body", "limited"),
    [
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1"}, "{}", True),
        (429, {"X-RateLimit-Remaining": "0"}, "{}", True),
        (403, {"Retry-After": "60"}, "{}", True),
        (403, {}, '{"message": "You have exceeded a secondary rate limit."}', True),
        (403, {}, '{"message": "Resource not accessible by integration"}', False),
        (404, {}, '{"message": "Not Found"}', False),
    ],
)
async def test_get_classifies_every_github_rate_limit_shape(
    status: int, headers: dict[str, str], body: str, limited: bool
) -> None:
    """Primary exhaustion and the secondary limit arrive as 403 or 429; each
    must be a RateLimited so the callers stop with the cursor kept, instead of
    treating the refusal as a per-item error and moving on."""
    import httpx

    from server.clients import github as gh

    client = AsyncMock()
    client.get.return_value = httpx.Response(status, headers=headers, text=body)
    with patch.object(gh, "get_client", return_value=client), pytest.raises(gh.GitHubError) as exc:
        await gh._get("https://api.github.com/x", "tok")
    assert isinstance(exc.value, gh.RateLimited) is limited


def _three() -> list[Any]:
    return [
        repo_config(org="o", namespace=f"code-{n}", repo=f"Org/{n}", github_token="tok")
        for n in ("a", "b", "c")
    ]


class _Budget:
    """Exhausted from the `after`-th check on."""

    seconds = 675.0

    def __init__(self, after: int) -> None:
        self.after, self.checks = after, 0

    def exhausted(self) -> bool:
        self.checks += 1
        return self.checks > self.after


async def _pass_order(
    resume: str,
    budget: _Budget,
    *,
    hang_in: str = "",
    entries: list[Any] | None = None,
    result: Any = None,
) -> tuple[list[str], Any]:
    import asyncio

    from server.workers import pass_context

    seen: list[str] = []

    async def _sync(cfg: Any, *_: Any) -> None:
        seen.append(cfg.namespace)
        if cfg.namespace == hang_in:
            await asyncio.sleep(3600)

    async def _noop(*_: Any) -> None:
        return None

    ctx = pass_context.begin("code_pr_history", resume_cursor=resume)
    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch("server.code.domain.index.repos.configured_repos", return_value=entries or _three()),
        patch.object(w, "_pass_budget", return_value=budget),
        patch.object(w, "_sync_repo", _sync),
        patch.object(w, "_sync_items", _noop),
        patch.object(w, "_fill_pr_heads", _noop),
    ):
        try:
            if hang_in:
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.2):
                        await w._run(w.CodePrHistoryResult())
            else:
                await w._run(result or w.CodePrHistoryResult())
        finally:
            pass_context.clear()
    return seen, ctx


@pytest.mark.asyncio
async def test_pass_starts_at_the_entry_the_last_one_did_not_finish() -> None:
    seen, ctx = await _pass_order("code-b", _Budget(after=99))
    assert seen == ["code-b", "code-c", "code-a"]
    # A finished pass sends the next one back to the configured order's start.
    assert ctx.cursor == "code-a"


@pytest.mark.asyncio
async def test_budget_stops_the_pass_and_names_where_the_next_starts() -> None:
    seen, ctx = await _pass_order("", _Budget(after=1))
    assert seen == ["code-a"]
    assert ctx.cursor == "code-b"


@pytest.mark.asyncio
async def test_pass_cancelled_inside_an_entry_resumes_after_it() -> None:
    seen, ctx = await _pass_order("", _Budget(after=99), hang_in="code-b")
    assert seen == ["code-a", "code-b"]
    # One entry that outlasts the deadline must not stall the others.
    assert ctx.cursor == "code-c"


@pytest.mark.asyncio
async def test_an_entry_whose_token_waits_for_the_key_manager_reads_no_forge() -> None:
    """Its stored token has not opened: the forge would be read anonymously, and a private
    repository would answer 404 on Health. The pass names why and syncs the others."""
    from server.code.domain.index.repos import TOKEN_UNOPENED

    waiting = repo_config(
        org="o", namespace="code-w", repo="Org/w", github_token="", github_token_unopened=True
    )
    result = w.CodePrHistoryResult()
    seen, _ = await _pass_order("", _Budget(after=99), entries=[*_three(), waiting], result=result)
    assert seen == ["code-a", "code-b", "code-c"]
    assert result.note == f"o/code-w: {TOKEN_UNOPENED}" and result.errors == []


def _mirror_reads(
    monkeypatch: pytest.MonkeyPatch, *, tip: Any, failing: str = "", pulls: bool = True
) -> None:
    """The mirror's git reads: `tip` the branch tip (an exception when its read fails),
    `failing` the read that fails for PR 1's head, and `pulls` whether it has pull heads."""
    from server.code.app.index import gitrepo

    async def heads(git_dir: str) -> dict[int, str]:
        return {1: "1" * 40, 2: "2" * 40} if pulls else {}

    async def branch_tip(git_dir: str, branch: str) -> str:
        if isinstance(tip, Exception):
            raise tip
        return tip

    async def merge_base(git_dir: str, head: str, base: str) -> str:
        if failing == "merge_base" and head == "1" * 40:
            raise gitrepo.GitError("bad pack", 128)
        return "b" * 40

    async def names(git_dir: str, base: str, head: str) -> list[str]:
        if failing == "diff_name_only" and head == "1" * 40:
            raise gitrepo.GitError("bad pack", 128)
        return ["src/a.cpp"]

    monkeypatch.setattr(gitrepo, "local_pull_heads", heads)
    monkeypatch.setattr(gitrepo, "branch_tip", branch_tip)
    monkeypatch.setattr(gitrepo, "merge_base", merge_base)
    monkeypatch.setattr(gitrepo, "diff_name_only", names)
    from server.code.app.index import mirrors

    async def on_disk(cfg: Any) -> str:
        return cfg.git_dir

    monkeypatch.setattr(mirrors, "dir_on_disk", on_disk)


async def _fill_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], list[int], w.CodePrHistoryResult]:
    """One head fill of open PRs 1, 2 and 3, the last with no pull head in the mirror: (rows
    written, PRs left to the GitHub fill, the pass's result)."""
    from datetime import datetime

    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [{"number": n, "updated_at": now, "opened_at": now} for n in (1, 2, 3)]
    written: list[dict[str, Any]] = []
    to_github: list[int] = []

    class _Repo:
        async def open_prs_for_head_fill(self, org: str, ns: str, *, limit: int) -> list:
            return rows

        async def insert_rows(self, table: str, new_rows: list[dict[str, Any]]) -> None:
            written.extend(new_rows)

    async def github(cfg: Any, left: list[dict[str, Any]], *, limit: int) -> list:
        to_github.extend(int(r["number"]) for r in left)
        return []

    monkeypatch.setattr(w, "_fill_from_github", github)
    monkeypatch.setattr(w.settings, "code_gh_items_enabled", True)
    result = w.CodePrHistoryResult()
    cfg = repo_config(org="o", namespace="code-x", git_dir="/g", github_token="tok")
    await w._fill_pr_heads(cfg, _Repo(), result)
    return written, to_github, result


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["merge_base", "diff_name_only"])
async def test_a_pr_the_mirror_cannot_read_is_left_out_and_the_others_fill(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """One PR's failed read leaves that row to a later pass, or to the GitHub fill when it
    has no head yet, and fills the rest from the mirror; it never writes a row with no
    base. Only the failed read is a pass error, not the PR with no pull head."""
    _mirror_reads(monkeypatch, tip="c" * 40, failing=failing)
    written, to_github, result = await _fill_heads(monkeypatch)
    assert [r["number"] for r in written] == [2] and written[0]["base_sha"] == "b" * 40
    assert to_github == [1, 3] and result.errors == [
        f"{_Cfg().label} pr heads: 1 not read from the mirror"
    ]


@pytest.mark.asyncio
async def test_a_mirror_without_the_branch_fills_heads_with_no_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No branch is no failed read: the heads are filled, with no base and no files."""
    _mirror_reads(monkeypatch, tip="")
    written, to_github, result = await _fill_heads(monkeypatch)
    assert [(r["number"], r["base_sha"], r["files"]) for r in written] == [(1, "", []), (2, "", [])]
    assert to_github == [3] and result.errors == []


@pytest.mark.asyncio
async def test_a_failed_branch_tip_read_leaves_every_row_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import gitrepo

    _mirror_reads(monkeypatch, tip=gitrepo.GitError("bad pack", 128))
    written, to_github, result = await _fill_heads(monkeypatch)
    assert written == [] and to_github == [1, 2, 3]
    assert result.errors == [f"{_Cfg().label} pr heads: GitError"]


@pytest.mark.asyncio
async def test_a_mirror_with_no_pull_heads_reads_no_branch_tip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing to fill from the mirror: its tip is not read, so a tip it cannot read is no
    error of the pass."""
    from server.code.app.index import gitrepo

    _mirror_reads(monkeypatch, tip=gitrepo.GitError("bad pack", 128), pulls=False)
    written, to_github, result = await _fill_heads(monkeypatch)
    assert written == [] and to_github == [1, 2, 3] and result.errors == []


def _synced(order: list[str], *, queue_fails: bool = False) -> tuple[AsyncMock, Any, Any]:
    """A repository whose PR cursor is set, and the trailer and read-back steps of a sync
    that records each step in `order`."""
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: (
        "2026-09-01T00:00:00" if key == "pr_cursor" else ""
    )
    repo.gh_item_titles.return_value = {}
    repo.insert_rows.side_effect = lambda table, rows: order.append(table)

    async def trailers(cfg: Any, prs: list[Any]) -> Any:
        order.append("trailers")
        return w.run_links.TrailerMarks(written=1)

    async def queue(cfg: Any, prs: list[Any]) -> Any:
        order.append("queue")
        if queue_fails:
            raise RuntimeError("ClickHouse is down")
        return w.pr_decision_queue.Queued(queued=1, unchanged=1)

    return repo, trailers, queue


def _two_merged() -> list[Any]:
    from datetime import datetime

    from server.clients.github import MergedPR

    at = datetime(2026, 9, 22, 12, 0)
    return [MergedPR(n, f"PR {n}", "ana", [], "f" * 40, at, at, body="Why.") for n in (7, 8)]


@pytest.mark.asyncio
async def test_sync_repo_enqueues_after_trailers() -> None:
    order: list[str] = []
    repo, trailers, queue = _synced(order)
    result = w.CodePrHistoryResult()
    with (
        patch.object(w, "_merged_prs", AsyncMock(return_value=_two_merged())),
        patch.object(w.run_links, "record_trailers", trailers),
        patch.object(w.pr_decision_queue, "enqueue_reads", queue),
        patch.object(w, "_sync_reviews", AsyncMock(return_value=0)),
    ):
        assert await w._sync_repo(_Cfg(), repo, result, w.KeepOut(_Cfg(), w.WORKER_ACTOR)) is True
    assert order == ["trailers", "queue", "code_pr_history"]
    assert (result.pr_reads_queued, result.prs_unchanged, result.prs_upserted) == (1, 1, 2)
    repo.set_state.assert_awaited_once_with("o", "code-x", "pr_cursor", "2026-09-22T12:00:00")


@pytest.mark.asyncio
async def test_sync_repo_reads_the_titles_of_the_issues_of_the_entrys_repository() -> None:
    repo, trailers, queue = _synced([])
    body = (
        "Fixes https://github.com/org/repo/issues/5\n"
        "Fixes https://github.com/other/project/issues/6"
    )
    prs = [replace(pr, body=body) for pr in _two_merged()[:1]]
    with (
        patch.object(w, "_merged_prs", AsyncMock(return_value=prs)),
        patch.object(w.run_links, "record_trailers", trailers),
        patch.object(w.pr_decision_queue, "enqueue_reads", queue),
        patch.object(w, "_sync_reviews", AsyncMock(return_value=0)),
    ):
        result = w.CodePrHistoryResult()
        assert await w._sync_repo(_Cfg(), repo, result, w.KeepOut(_Cfg(), w.WORKER_ACTOR)) is True
    repo.gh_item_titles.assert_awaited_once_with("o", "code-x", [5])
    table, rows = repo.insert_rows.call_args.args
    assert table == "code_pr_history" and [r["linked_issues"] for r in rows] == [[]]


@pytest.mark.asyncio
async def test_enqueue_failure_keeps_the_cursor() -> None:
    from server.workers.status import get_registry

    get_registry().reset()
    order: list[str] = []
    repo, trailers, queue = _synced(order, queue_fails=True)
    repo.get_state.side_effect = lambda org, ns, key: "a" * 40 if key == "git_head" else ""
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[_Cfg()]),
        patch.object(w, "_merged_prs", AsyncMock(return_value=_two_merged())),
        patch.object(w.run_links, "record_trailers", trailers),
        patch.object(w.pr_decision_queue, "enqueue_reads", queue),
        patch.object(w, "_sync_items", AsyncMock()),
        patch.object(w, "_fill_pr_heads", AsyncMock()),
        patch.object(w, "_backfill_windows", AsyncMock()),
    ):
        result = await w.run_pass()
    assert order == ["trailers", "queue"], "no ledger row before the queue holds the PRs"
    assert result.errors == ["o/code-x: RuntimeError: ClickHouse is down"]
    repo.set_state.assert_not_called()
    assert get_registry().snapshot()["code_pr_history"]["last_outcome"]["errors"] == 1


@pytest.mark.asyncio
async def test_a_failed_closing_catch_up_leaves_the_entry_to_its_history_walk() -> None:
    """The walk is the ledger's own backfill: an entry whose sync answered is handed to it
    even when a later step of the entry's share of the pass, the closing catch-up here,
    fails."""
    cfg, walk = _Cfg(), AsyncMock()
    failing = AsyncMock(side_effect=RuntimeError("ClickHouse is down"))
    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        patch("server.code.app.index.bootstrap.awaits_first_index", AsyncMock(return_value=False)),
        patch.object(w, "_sync_repo", AsyncMock(return_value=True)),
        patch.object(w, "_sync_items", AsyncMock()),
        patch.object(w, "_fill_pr_heads", AsyncMock()),
        patch.object(w.run_links, "resolve_pending", AsyncMock()),
        patch.object(w, "_refetch", AsyncMock(return_value=None)),
        patch.object(w.closing, "catch_up", failing),
        patch.object(w, "_backfill_windows", walk),
    ):
        result = await w.run_pass()
    assert failing.await_count == 1
    assert result.errors == ["o/code-x: RuntimeError: ClickHouse is down"]
    assert walk.await_args.args[0] == [cfg]


# ---- an entry named otherwise than its remote -------------------------------------

_REMOTE = "https://github.com/ClickHouse/loom.git"
_HOSTED = "git.example.com/team/loom"
# (the entry's name, its remote, the repository GitHub is asked about)
_NAMES = [
    (_HOSTED, _REMOTE, "ClickHouse/loom"),
    (_HOSTED, "git@github.com:ClickHouse/loom.git", "ClickHouse/loom"),
    ("git.example.com:3000/team/loom", _REMOTE, "ClickHouse/loom"),
    ("[2001:db8::1]/team/loom", _REMOTE, "ClickHouse/loom"),
    ("gitea/team/loom", _REMOTE, "ClickHouse/loom"),
    ("github.com/ClickHouse/loom", _REMOTE, "ClickHouse/loom"),
    ("org/loom", _REMOTE, "ClickHouse/loom"),
    ("org/loom", "ssh://git@github.com/ClickHouse/loom", "ClickHouse/loom"),
    # The same repository in another letter case keeps the entry's spelling.
    ("clickhouse/Loom", _REMOTE, "clickhouse/Loom"),
    # A remote that names no repository leaves the entry's name.
    ("Org/Repo", "", "Org/Repo"),
    ("Org/Repo", "/srv/git/loom.git", "Org/Repo"),
    ("Org/Repo", "mirrors/loom", "Org/Repo"),
]


def _asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """(read, repository) of each request the fake GitHub gets; it holds nothing."""
    seen: list[tuple[str, str]] = []

    def reads(name: str, answer: Any) -> None:
        async def read(repo: str, *_a: Any, **_k: Any) -> Any:
            seen.append((name, repo))
            return answer

        monkeypatch.setattr(f"server.clients.github.{name}", read)

    for name in ("merged_prs_since", "github_items_since", "pr_review_comments"):
        reads(name, [])
    reads("pr_head_and_base", ("", "", None))
    reads("merged_pr_assignees", {})
    reads("merged_pr", None)

    async def window(repo: str, *_a: Any, **_k: Any) -> Any:
        seen.append(("merged_prs_window", repo))
        for pr in ():
            yield pr

    monkeypatch.setattr("server.clients.github.merged_prs_window", window)
    monkeypatch.setattr(w.settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(w, "_SEARCH_GAP_S", 0.0)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "remote", "asked"), _NAMES)
async def test_github_is_asked_for_the_repository_the_remote_names(
    monkeypatch: pytest.MonkeyPatch, name: str, remote: str, asked: str
) -> None:
    cfg = repo_config(org="o", namespace="code-x", repo=name, git_remote=remote, github_token="tok")
    seen = _asked(monkeypatch)
    repo = AsyncMock()
    repo.get_state.return_value = ""
    result = w.CodePrHistoryResult()
    keep = w.KeepOut(cfg, w.WORKER_ACTOR)
    assert await w._sync_repo(cfg, repo, result, keep) is True
    await w._sync_items(cfg, repo, result, keep)
    await w._sync_reviews(cfg, repo, "o", "code-x", [7], keep)
    await w._fill_from_github(cfg, [{"number": 7}], limit=1)
    await w.walk_window(cfg, repo, months=0, max_prs=1)
    await w.merged_pr(cfg, 7)
    assert [read for read, _ in seen] == [
        "merged_prs_since",
        "github_items_since",
        "pr_review_comments",
        "pr_head_and_base",
        "merged_prs_window",
        "merged_pr",
    ]
    assert {repo for _, repo in seen} == {asked}
    assert result.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "resumed"),
    [("org/loom", False), ("ClickHouse/loom", True), ("clickhouse/Loom", True)],
)
async def test_each_read_resumes_where_the_same_repository_was_left(
    monkeypatch: pytest.MonkeyPatch, name: str, resumed: bool
) -> None:
    """An entry whose cursors were left by the repository its name gives, read twice from
    the one its remote names: the first pass reads the configured windows, the second goes
    on from the first."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from server.core.datetimes import naive_utc_now

    cfg = repo_config(
        org="o", namespace="code-x", repo=name, git_remote=_REMOTE, github_token="tok"
    )
    left = naive_utc_now().replace(microsecond=0) - timedelta(days=1)
    kept = {
        "pr_cursor": left.isoformat(),
        "gh_items_cursor": left.isoformat(),
        "pr_backfill_date": (left - timedelta(days=9000)).date().isoformat(),
    }
    repo = AsyncMock()

    async def get(_org: str, _ns: str, key: str) -> str:
        return kept.get(key, "")

    async def put(_org: str, _ns: str, key: str, value: str) -> None:
        kept[key] = value

    repo.get_state.side_effect, repo.set_state.side_effect = get, put
    repo.pr_heads_by_number.return_value = {}
    asked: list[datetime] = []
    days: list[str] = []
    now = left + timedelta(hours=1)
    item = SimpleNamespace(
        number=9, is_pr=False, state="open", state_reason="", author="ana", title="t", labels=[],
        opened_at=now, closed_at=None, merged_at=None, updated_at=now,
    )  # fmt: skip

    async def merged(_repo: str, _token: str, since: datetime, **_k: Any) -> list[Any]:
        asked.append(since)
        return [replace(pr, updated_at=now) for pr in _two_merged()[:1]]

    async def items(_repo: str, _token: str, since: datetime, **_k: Any) -> list[Any]:
        asked.append(since)
        return [item]

    async def window(_repo: str, _token: str, day: str, **_k: Any) -> Any:
        days.append(day)
        for pr in ():
            yield pr

    monkeypatch.setattr("server.clients.github.merged_prs_since", merged)
    monkeypatch.setattr("server.clients.github.github_items_since", items)
    monkeypatch.setattr("server.clients.github.items_cursor", lambda _items: now)
    monkeypatch.setattr("server.clients.github.merged_prs_window", window)
    monkeypatch.setattr(w.settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(w, "_SEARCH_GAP_S", 0.0)
    monkeypatch.setattr(w, "pr_rows", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(
        w.run_links, "record_trailers", AsyncMock(return_value=w.run_links.TrailerMarks())
    )
    monkeypatch.setattr(
        w.pr_decision_queue, "enqueue_reads", AsyncMock(return_value=w.pr_decision_queue.Queued())
    )
    monkeypatch.setattr(w.closing, "record", AsyncMock())
    monkeypatch.setattr(w, "_sync_reviews", AsyncMock(return_value=0))

    async def one_pass() -> tuple[list[bool], int]:
        asked.clear()
        days.clear()
        result, keep = w.CodePrHistoryResult(), w.KeepOut(cfg, w.WORKER_ACTOR)
        assert await w._sync_repo(cfg, repo, result, keep) is True
        await w._sync_items(cfg, repo, result, keep)
        await w.walk_window(cfg, repo, months=0, max_prs=1)
        assert result.errors == []
        return [since >= left for since in asked], len(days)

    assert await one_pass() == ([resumed, resumed], 0 if resumed else 1)
    assert await one_pass() == ([True, True], 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "remote", "asked"), [_NAMES[0], _NAMES[6]])
@pytest.mark.parametrize("command", ["prs", "reviews", "items", "assignees"])
async def test_a_backfill_command_asks_for_the_same_repository(
    monkeypatch: pytest.MonkeyPatch, command: str, name: str, remote: str, asked: str
) -> None:
    from server.cli import code_prs

    cfg = repo_config(org="o", namespace="code-x", repo=name, git_remote=remote, github_token="tok")
    seen = _asked(monkeypatch)
    repo = AsyncMock()
    repo.get_state.return_value = ""
    repo._ch.query_all.return_value = [{"pr_number": 7}]
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(code_prs, "_repo_cfg", lambda _args: cfg)
    monkeypatch.setattr(code_prs, "connect_code_plane", AsyncMock())
    monkeypatch.setattr("server.settings.settings.code_pr_backfill_months", 0)
    args = argparse.Namespace(months=0, max_prs=1, prs=1, pages=1, since="")
    assert await getattr(code_prs, f"_backfill_{command}")(args) == 0
    assert {repo for _, repo in seen} == {asked}


@pytest.mark.parametrize(("name", "remote", "asked"), _NAMES)
def test_links_and_citations_name_the_repository_github_is_asked_about(
    monkeypatch: pytest.MonkeyPatch, name: str, remote: str, asked: str
) -> None:
    from server.code.app import person_rows
    from server.code.domain.index.remote import issue_web_url, pr_web_url

    cfg = repo_config(org="o", namespace="code-x", repo=name, git_remote=remote)
    at = {"git_remote": cfg.git_remote, "pr_source": cfg.pr_source}
    assert pr_web_url(cfg.repo, 7, **at) == f"https://github.com/{asked}/pull/7"
    assert issue_web_url(cfg.repo, 7, **at) == f"https://github.com/{asked}/issues/7"
    monkeypatch.setattr(person_rows, "configured_repos", lambda: [cfg])
    assert person_rows.login_repositories("o") == {"code-x": asked}
    assert person_rows.citation_repositories("o") == {"code-x": f"github.com/{asked}"}


def test_an_entry_not_read_from_github_keeps_its_name() -> None:
    cfg = repo_config(repo=_HOSTED, git_remote="https://git.example.com/a/b.git", forge="forgejo")
    assert (cfg.pr_source, cfg.remote_repo) == ("forgejo", _HOSTED)


def test_a_remote_that_names_no_repository_leaves_the_name() -> None:
    from server.code.domain.index.remote import remote_repo

    for remote in ("", "/srv/git/loom.git", "https://git@github.com/ClickHouse/loom.git"):
        assert remote_repo(_HOSTED, remote) == _HOSTED


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [_HOSTED, "org/loom"])
async def test_a_bare_closing_reference_is_an_issue_of_the_remotes_repository(
    world: World, name: str
) -> None:
    """The closing links of an entry stand at the addresses of the repository its changes
    come from, whatever the entry is named."""
    from server.code.app import closing

    cfg = repo_config(org="acme", namespace="code-widgets", repo=name, git_remote=_REMOTE)
    await closing.record(cfg, [ledger_row(12, "Fixes #7")], {12: "Fixes #7"})
    (asserted,) = world.batches[0]
    (link,) = asserted.assertions
    assert link.from_address == "github://clickhouse/loom/pull/12"
    assert link.to_address == "github://clickhouse/loom/issues/7"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "written"),
    [
        (b"b" * 40, []),  # another merge commit: another repository's 4
        (b"a" * 40, [["ann"]]),
        (b"\x00" * 40, []),  # a row that names no merge commit
    ],
)
async def test_assignees_are_written_only_on_the_row_of_the_pull_request_they_are_of(
    monkeypatch: pytest.MonkeyPatch, stored: bytes, written: list[list[str]]
) -> None:
    from server.cli import code_prs

    async def listed(url: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        merged = {"merged_at": "2026-11-02T10:00:00Z", "merge_commit_sha": "a" * 40}
        return [{"number": 4, "assignees": [{"login": "ann"}], **merged}]

    cfg = repo_config(org="o", namespace="code-x", repo="org/app", github_token="tok")
    repo = AsyncMock()
    repo._ch.query_all.return_value = [
        {"org": "o", "namespace": "code-x", "pr_number": 4, "merge_commit_sha": stored}
    ]
    monkeypatch.setattr("server.clients.github._get_list", listed)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: repo)
    monkeypatch.setattr(code_prs, "_repo_cfg", lambda _args: cfg)
    monkeypatch.setattr(code_prs, "connect_code_plane", AsyncMock())
    assert await code_prs._backfill_assignees(argparse.Namespace(pages=1)) == 0
    rows = [r for call in repo.insert_rows.await_args_list for r in call.args[1]]
    assert [r["assignees"] for r in rows] == written


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_a_head_is_written_only_on_the_row_of_its_own_pull_request(
    monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    """The two head sources must agree on which open PR owns the number."""
    from datetime import datetime

    cfg = repo_config(org="o", namespace="code-x", repo="org/app", github_token="tok")
    at, other = datetime(2026, 11, 2, 10), datetime(2026, 10, 1, 9)
    held = {"number": 7, "opened_at": at if same else other, "updated_at": at}

    async def answered(*_a: Any, **_k: Any) -> dict[str, Any]:
        head, base = {"sha": "e" * 40}, {"sha": "b" * 40}
        return {"number": 7, "created_at": "2026-11-02T10:00:00Z", "head": head, "base": base}

    monkeypatch.setattr("server.clients.github._get_object", answered)
    filled = await w._fill_from_github(cfg, [held], limit=1)
    assert [r["head_sha"] for r in filled] == (["e" * 40] if same else [])

    mirror, missing, _ = await w._fill_from_mirror(cfg, "/g", [held], {7: "f" * 40}, "", True)
    assert not mirror and missing == [held]


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_a_delayed_mirror_push_is_checked_after_the_issue_cursor_advances(
    monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    from datetime import datetime

    from server.code.app.index import gitrepo, mirrors

    at = datetime(2026, 11, 2, 10)
    old, new = "a" * 40, "b" * 40
    cfg = repo_config(
        org="o",
        namespace="code-x",
        repo="org/app",
        git_remote="https://github.com/fork/app.git",
        github_token="tok",
    )
    repo = AsyncMock()
    repo.open_prs_for_head_fill.return_value = [
        {"number": 7, "opened_at": at, "head_sha": old, "files": ["old.py"], "updated_at": at}
    ]
    monkeypatch.setattr(mirrors, "dir_on_disk", AsyncMock(return_value="/g"))
    monkeypatch.setattr(gitrepo, "local_pull_heads", AsyncMock(side_effect=[{7: old}, {7: new}]))
    monkeypatch.setattr(gitrepo, "branch_tip", AsyncMock(return_value="c" * 40))
    get = AsyncMock(return_value=(new, "c" * 40, at if same else at.replace(hour=9)))
    monkeypatch.setattr("server.clients.github.pr_head_and_base", get)
    monkeypatch.setattr("server.clients.github.ITEMS_PAGE_PACE_S", 0)
    result = w.CodePrHistoryResult()
    await w._fill_pr_heads(cfg, repo, result, True)
    get.assert_not_awaited()
    await w._fill_pr_heads(cfg, repo, result, True)
    get.assert_awaited_once_with("fork/app", "tok", 7)
    if same:
        [row] = repo.insert_rows.await_args.args[1]
        assert (row["head_sha"], row["files"]) == (new, [])
    else:
        repo.insert_rows.assert_not_awaited()
