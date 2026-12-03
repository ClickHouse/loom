"""A merged PR's brief is stored only when its diff was read and none of its reads
raised: one built where the mirror is missing (a host still cloning it), git failed or an
op was down would otherwise be served from the shared table as `precomputed` by every
later read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index import review_brief_build as rbb


class _Repo:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[Any]]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "head"

    async def insert_rows(self, table: str, rows: list[Any]) -> None:
        self.inserted.append((table, rows))


def _build(
    monkeypatch: pytest.MonkeyPatch,
    *,
    git_ok: bool,
    changed: list[str],
    sections: dict[str, Any] | None = None,
) -> _Repo:
    async def run(git_dir: str, *args: str) -> str:
        if not git_ok:
            raise gitrepo.GitError("fatal: not a git repository")
        return "parent\n" if args[0] == "rev-parse" else "diff --git a/x b/x\n"

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "sections": sections or {}}

    async def author(*a: Any) -> str:
        return ""

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "_ledger_author", author)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)
    repo = _Repo()

    async def call(*a: Any, **kw: Any) -> Any:
        return None

    asyncio.run(
        rbb.build_for_merge(
            repo,
            "acme",
            "code-widgets",
            git_dir="/nonexistent",
            pr_number=7,
            title="t",
            merge_sha="m" * 40,
            changed_paths=changed,
            call=call,
        )
    )
    return repo


def test_a_brief_without_its_diff_is_served_unstored(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _build(monkeypatch, git_ok=False, changed=["src/a.cpp"]).inserted == []


def test_a_brief_with_its_diff_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    [(table, _)] = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"]).inserted
    assert table == "code_review_briefs"


def test_a_pr_that_changed_no_file_is_stored_without_a_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(_build(monkeypatch, git_ok=False, changed=[]).inserted) == 1


@pytest.mark.parametrize(
    ("git_ok", "note", "stored"),
    [
        (False, "", False),  # no diff
        (True, "no_merge_base", False),  # the overlay was off: the base's functions alone
        (True, "no_git_mirror: the mirror is still cloning", False),
        (True, "error", False),  # the overlay raised as it loaded
        (True, "2 changed file(s) not reached: the request's parse time was spent", False),
        (True, "1 changed file(s) whose parse ran past its limits", False),
        (True, "head moved: bbbbbbbbbbbb", False),  # the overlay parsed a later push
        (True, "", True),
    ],
)
def test_an_open_brief_that_is_partial_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch, git_ok: bool, note: str, stored: bool
) -> None:
    async def run(git_dir: str, *args: str) -> str:
        if not git_ok:
            raise gitrepo.GitError("fatal: bad revision")
        return "diff --git a/src/a.cpp b/src/a.cpp\n"

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        assert inp.open and bool(inp.diff) is git_ok
        out = {"pr_number": inp.pr_number, "merge_sha": "", "sections": {}}
        return {**out, "overlay_note": note} if note else out

    async def call(*a: Any, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)
    repo = _Repo()
    payload = asyncio.run(
        rbb.build_for_open(
            repo,
            "acme",
            "code-widgets",
            git_dir="/nonexistent",
            pr_number=7,
            title="t",
            head_sha="h" * 40,
            base_sha="b" * 40,
            changed_paths=["src/a.cpp"],
            call=call,
        )
    )
    assert (len(repo.inserted), payload.get("stored", True)) == (int(stored), stored)


def test_a_brief_one_of_whose_reads_raised_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cause = "coverage_claim:TimeoutError"
    failed = {"tests": {"verdict": "no_subjects", "causes": [cause], "failed": [cause]}}
    assert _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=failed).inserted == []
    # an exception class of any spelling (`zlib.error`)
    lower = {"settings": {"verdict": "none", "causes": ["x:error"], "failed": ["x:error"]}}
    assert _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=lower).inserted == []
    # a cap is no failure: the next build cuts the same subjects
    capped = {"tests": {"verdict": "covered", "causes": ["not_claimed:2"]}}
    stored = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=capped).inserted
    assert len(stored) == 1
