"""Merged-PR history from the mirror's first-parent git history.

An entry on a host Loom reads no PR API from (GitLab, Bitbucket, a self-hosted server)
fills `code_pr_history` from the numbers each forge writes into the commits it lands,
up to the indexed head. The parser is pure; the reader runs real git on a throwaway
repository. CH-free.
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.domain.index.git_history import host_kind, merged_change, parse_log
from server.code.domain.index.remote import pr_web_url
from server.memory.app.pr_block import _forge
from tests.unit.code_fixtures import repo_config

GITLAB = "https://gitlab.com/acme/widgets.git"


# ---- which commits name a merged change ----------------------------------------------


@pytest.mark.parametrize(
    ("subject", "body", "provider", "want"),
    [
        (
            "Merge pull request #12 from acme/feat-x",
            "Add the x option\n\nIt does y.",
            "git",
            (12, "Add the x option", "It does y."),
        ),
        (
            "Merge pull request #7 in PROJ/widgets from feature/y to main",
            "Speed up z",
            "git",
            (7, "Speed up z", ""),
        ),
        (
            "Merge pull request 'Fix the parser' (#31) from fix into main",
            "",
            "git",
            (31, "Fix the parser", ""),
        ),
        (
            "Merged in feature/q (pull request #4)",
            "Teach q\n\nApproved-by: someone",
            "bitbucket",
            (4, "Teach q", "Approved-by: someone"),
        ),
        ("Merged PR 88: Retry the upload", "", "git", (88, "Retry the upload", "")),
        (
            "Merge branch 'feat' into 'main'",
            "Add feat\n\nDetails.\n\nSee merge request acme/widgets!19",
            "gitlab",
            (19, "Add feat", "Details.\n\nSee merge request acme/widgets!19"),
        ),
        (
            "Add feat",
            "See merge request acme/widgets!20",
            "gitlab",
            (20, "Add feat", "See merge request acme/widgets!20"),
        ),
        (
            'Revert "Add w (#5)" (#6)',
            "body",
            "git",
            (6, 'Revert "Add w (#5)"', "body"),
        ),
        # `(#N)` names an issue on GitLab and Bitbucket.
        ("Fix the crash (#41)", "", "gitlab", None),
        ("Fix the crash (#41)", "", "bitbucket", None),
        # A direct push or a commit that only mentions a number.
        ("Fix #41: the crash", "", "git", None),
        ("Bump the version", "", "git", None),
    ],
)
def test_merged_change_reads_each_forges_message(
    subject: str, body: str, provider: str, want: tuple[int, str, str] | None
) -> None:
    assert merged_change(subject, body, provider=provider) == want


def test_a_self_hosted_gitlab_is_known_by_its_merges() -> None:
    (merge, push) = parse_log(
        "\x1ea\x1fA\x1f1\x1fMerge branch 'f' into 'main'\x1fF\n\nSee merge request g/p!3\x1f\n"
        "\x1eb\x1fA\x1f1\x1fFix the crash (#41)\x1f\x1f\n"
    )
    assert host_kind("git", [merge, push]) == "gitlab"
    assert host_kind("git", [push]) == "git" and host_kind("github", [merge]) == "github"


def test_parse_log_reads_each_commit_and_its_line_counts() -> None:
    text = (
        "\x1eaaa\x1fAna\x1f1700000000\x1fAdd x (#3)\x1fbody line\x1f\n\n"
        "3\t1\tsrc/x.py\n-\t-\tlogo.png\n"
        "\x1ebbb\x1fBo\x1f1690000000\x1fMerge pull request #2 from a/b\x1fTitle\x1f\n\n"
        "10\t0\tsrc/y.py\n"
    )
    first, second = parse_log(text)
    assert (first.sha, first.author, first.at, first.subject, first.body) == (
        "aaa",
        "Ana",
        1700000000,
        "Add x (#3)",
        "body line",
    )
    assert (first.files, first.additions, first.deletions) == (("src/x.py", "logo.png"), 3, 1)
    assert (second.files, second.additions, second.deletions) == (("src/y.py",), 10, 0)


# ---- choosing the source and linking to it -------------------------------------------


def test_any_host_this_deployment_indexes_reads_its_git_history() -> None:
    assert repo_config(git_remote=GITLAB).pr_source == "git"
    assert repo_config(git_remote="git@git.example.org:acme/w.git").pr_source == "git"
    assert repo_config(git_remote=GITLAB, indexer="external").pr_source == ""
    assert repo_config(repo="acme/widgets").pr_source == "github"


def test_a_git_history_entry_names_no_forge_on_the_pr_block() -> None:
    readable: Any = type("R", (), {"cfg": repo_config(git_remote=GITLAB)})()
    assert _forge(readable, "") == ""


def test_pr_links_follow_gitlab_and_bitbucket() -> None:
    assert (
        pr_web_url("gitlab.com/acme/widgets", 19)
        == "https://gitlab.com/acme/widgets/-/merge_requests/19"
    )
    assert (
        pr_web_url("bitbucket.org/acme/widgets", 4)
        == "https://bitbucket.org/acme/widgets/pull-requests/4"
    )
    assert pr_web_url("git.example.org/acme/w", 2) == "https://git.example.org/acme/w/pulls/2"


# ---- reading the mirror --------------------------------------------------------------


def _commit(work: Path, message: str, path: str, when: str, *, merge_from: str = "") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Ana",
        "GIT_AUTHOR_EMAIL": "ana@example.org",
        "GIT_COMMITTER_NAME": "Ana",
        "GIT_COMMITTER_EMAIL": "ana@example.org",
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(work), *args], check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    if merge_from:
        git("checkout", "-q", "-b", merge_from)
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(f"{path}\n")
    git("add", path)
    git("commit", "-q", "-m", message if not merge_from else f"work on {path}")
    if merge_from:
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", merge_from, "-m", message)
    return git("rev-parse", "HEAD")


@pytest.fixture
def mirror(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    work = tmp_path / "w"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    shas = {
        "old": _commit(work, "Old change (#1)", "a.py", "2020-01-01T00:00:00+00:00"),
        "direct": _commit(work, "Direct push", "b.py", "2026-01-02T00:00:00+00:00"),
        "merge": _commit(
            work,
            "Merge branch 'feat' into 'main'\n\nAdd feat\n\nSee merge request acme/widgets!19",
            "src/feat.py",
            "2026-01-03T00:00:00+00:00",
            merge_from="feat",
        ),
        "issue": _commit(work, "Fix the crash (#41)", "c.py", "2026-01-04T00:00:00+00:00"),
        "after": _commit(
            work,
            "Merge branch 'late' into 'main'\n\nLate\n\nSee merge request acme/widgets!20",
            "late.py",
            "2026-01-05T00:00:00+00:00",
            merge_from="late",
        ),
    }
    return work / ".git", shas


def _state(head: str, cursor: str = "") -> AsyncMock:
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: {"git_head": head, "pr_cursor": cursor}[key]
    repo.gh_item_titles.return_value = {}
    return repo


@pytest.mark.asyncio
async def test_git_history_stops_at_the_indexed_head_and_the_window(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers.pr_history import git_merged_prs

    git_dir, shas = mirror
    cfg = repo_config(git_remote=GITLAB, git_dir=str(git_dir), git_branch="main")
    prs = await git_merged_prs(cfg, _state(shas["issue"]), datetime(2025, 1, 1))
    # The merge only: the direct push names nothing, `(#41)` is an issue on GitLab, the
    # 2020 change is before the window and MR 20 after the indexed head.
    assert [p.number for p in prs] == [19]
    (pr,) = prs
    assert (pr.title, pr.body, pr.author, pr.labels) == (
        "Add feat",
        "See merge request acme/widgets!19",
        "Ana",
        [],
    )
    assert (pr.files, pr.additions, pr.deletions) == (["src/feat.py"], 1, 0)
    assert pr.merge_commit_sha == shas["merge"]
    assert pr.merged_at == pr.updated_at == datetime(2026, 1, 3)
    assert (pr.target_branch, pr.head_ref, pr.opened_at) == ("main", "", None)
    assert await git_merged_prs(cfg, _state(""), datetime(2025, 1, 1)) == []


@pytest.mark.asyncio
async def test_the_worker_writes_git_history_rows_and_moves_its_cursor(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers import pr_history as w

    git_dir, shas = mirror
    cfg = repo_config(git_remote=GITLAB, git_dir=str(git_dir), git_branch="main")
    repo = _state(shas["after"], cursor="2026-01-03T00:00:00")
    with patch.object(
        w.run_links, "record_trailers", AsyncMock(return_value=w.run_links.TrailerMarks())
    ):
        assert await w._sync_repo(cfg, repo, w.CodePrHistoryResult())
    ((table, rows),) = [c.args for c in repo.insert_rows.call_args_list]
    assert table == "code_pr_history"
    assert sorted(r["pr_number"] for r in rows) == [19, 20]
    late = next(r for r in rows if r["pr_number"] == 20)
    assert (late["title"], late["files"], late["merge_commit_sha"]) == (
        "Late",
        ["late.py"],
        shas["after"],
    )
    assert (late["namespace"], late["target_branch"]) == (cfg.namespace, "main")
    assert repo.set_state.call_args.args[2:] == ("pr_cursor", "2026-01-05T00:00:00")


@pytest.mark.asyncio
async def test_the_worker_skips_an_entry_another_loom_indexes() -> None:
    from server.code.workers import pr_history as w

    cfg = repo_config(git_remote=GITLAB, indexer="external")
    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
    ):
        result = await w.run_pass()
    assert result.note == "PR history is not available for gitlab remotes indexed elsewhere"
