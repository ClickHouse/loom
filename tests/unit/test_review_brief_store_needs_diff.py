"""A PR's brief is stored only when its diff was read and no read it ran fell back: one
built where the mirror is missing (a host still cloning it), git failed or a read named
in `degraded` failed would otherwise be served from the shared table as `precomputed`
by every later read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index import review_brief_build as rbb
from server.observability import degradations


class _Repo:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[Any]]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "head"

    async def insert_rows(self, table: str, rows: list[Any]) -> None:
        self.inserted.append((table, rows))


def _build(monkeypatch: pytest.MonkeyPatch, *, git_ok: bool, changed: list[str]) -> _Repo:
    async def run(git_dir: str, *args: str) -> str:
        if not git_ok:
            raise gitrepo.GitError("fatal: not a git repository")
        return "parent\n" if args[0] == "rev-parse" else "diff --git a/x b/x\n"

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "sections": {}}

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


def _noting_build(monkeypatch: pytest.MonkeyPatch, *, noting: set[int]) -> None:
    """`build_brief` that notes a fallback for each PR in `noting`, as an in-process
    code.impact or code.coverage_claim does when its read fails."""

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        if inp.pr_number in noting:
            degradations.note("code_index", "calls_tests_dropped", "DatabaseError", health=False)
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "sections": {}}

    async def author(*a: Any) -> str:
        return ""

    async def run(git_dir: str, *args: str) -> str:
        return "parent\n" if args[0] == "rev-parse" else "diff --git a/x b/x\n"

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "_ledger_author", author)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)


async def _none(*a: Any, **kw: Any) -> Any:
    return None


def test_a_brief_whose_read_fell_back_is_served_unstored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Merged and open: stored, it would be served later as `precomputed` without the
    `degraded` its build named."""
    repo = _Repo()
    _noting_build(monkeypatch, noting={7, 8})
    common: dict[str, Any] = {"git_dir": "/x", "title": "t", "changed_paths": ["a.cpp"]}

    async def both() -> list[dict[str, Any]]:
        degradations.begin()
        merged = await rbb.build_for_merge(
            repo, "acme", "code-widgets", pr_number=7, merge_sha="m" * 40, call=_none, **common
        )
        opened = await rbb.build_for_open(
            repo,
            "acme",
            "code-widgets",
            pr_number=8,
            head_sha="h" * 40,
            base_sha="b" * 40,
            call=_none,
            diff="diff --git a/x b/x\n",
            **common,
        )
        return [merged, opened]

    merged, opened = asyncio.run(both())
    assert repo.inserted == []
    assert merged["stored"] is False and opened["stored"] is False


def test_the_ingest_stores_each_brief_by_its_own_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The commit step builds briefs one after another in one pass, inline in a
    code.refresh that waits: each brief reads only its own notes, and the request keeps
    its own."""
    from types import SimpleNamespace

    from server.code.app.index.pass_stream import _brief_builder

    repo = _Repo()
    _noting_build(monkeypatch, noting={7})
    build = _brief_builder(SimpleNamespace(path_prefixes=()))

    async def pass_() -> list[str]:
        degradations.begin()
        degradations.note("rerank", "input_order_kept", "x", health=False)  # the request's
        for pr in (7, 9):
            await build(
                repo,
                "acme",
                "code-widgets",
                git_dir="/x",
                pr_number=pr,
                title="t",
                merge_sha=str(pr) * 40,
                changed_paths=["a.cpp"],
            )
        return degradations.current()

    assert asyncio.run(pass_()) == ["rerank: input_order_kept (x)"]
    assert [rows[0]["pr_number"] for _, rows in repo.inserted] == [9]
