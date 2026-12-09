"""A PR's brief is stored only when its diff was read, none of its reads raised and no
read it ran fell back: one built where the mirror is missing (a host still cloning it),
git failed, an op was down or a read named in `degraded` failed would otherwise be served
from the shared table as `precomputed` by every later read."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build as rbb
from server.observability import degradations
from tests.unit import test_code_review_brief_sections as sections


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
    diff: str = "diff --git a/x b/x\n",
) -> tuple[_Repo, dict[str, Any], list[str]]:
    """The repo it stored into, the payload served (with the `diff_unread` the build was
    given) and the request's notes."""

    async def run(git_dir: str, *args: str) -> str:
        if not git_ok:
            raise gitrepo.GitError("fatal: not a git repository")
        return "parent\n" if args[0] == "rev-parse" else diff

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {
            "pr_number": inp.pr_number,
            "merge_sha": inp.merge_sha,
            "sections": sections or {},
            "diff_unread": inp.diff_unread,
        }

    async def author(*a: Any) -> str:
        return ""

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "_ledger_author", author)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)
    repo = _Repo()

    async def call(*a: Any, **kw: Any) -> Any:
        return None

    async def build() -> tuple[dict[str, Any], list[str]]:
        degradations.begin()
        payload = await rbb.build_for_merge(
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
        return payload, degradations.current()

    payload, notes = asyncio.run(build())
    return repo, payload, notes


def test_a_brief_without_its_diff_is_served_unstored(monkeypatch: pytest.MonkeyPatch) -> None:
    """It says so: `stored: false`, and `degraded` names the unread diff and drift."""
    repo, payload, notes = _build(monkeypatch, git_ok=False, changed=["src/a.cpp"])
    assert repo.inserted == [] and payload["stored"] is False and payload["diff_unread"]
    # the drift read, which git fails too, is named beside the diff
    assert notes == ["git_mirror: diff_unread (GitError)", "git_mirror: drift_unread (GitError)"]


def test_a_brief_with_its_diff_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, payload, notes = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"])
    [(table, _)] = repo.inserted
    assert table == "code_review_briefs" and "stored" not in payload and notes == []


def test_a_brief_whose_diff_git_read_empty_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A merge whose changes were on its branch already: the empty diff git answered was
    read, so the brief names no unread diff and a later read does not build it again."""
    repo, payload, notes = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], diff="")
    assert len(repo.inserted) == 1 and "stored" not in payload and notes == []
    assert payload["diff_unread"] is False


@pytest.mark.parametrize(
    ("impact", "verdict", "cause"),
    [
        # impact seeds every function of the files sent without a diff: their claims decide
        (None, "gaps", "uncovered_symbol"),
        # it touched none: no symbol was read, so the brief does not settle
        (
            {"touched_symbols": [], "verdict": "no_static_callers"},
            "unsettled",
            "symbols:no_static_callers",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_brief_built_from_an_empty_diff_settles_only_on_what_it_read(
    impact: dict[str, Any] | None, verdict: str, cause: str
) -> None:
    """The stored brief of a merge whose diff git read empty names no unread diff, and its
    verdict reads the sections built from the file list: it is never `covered_no_gaps` or
    `nothing_to_check` on a change no claim covers."""
    inp = dataclasses.replace(sections._inputs(), diff="", diff_unread=False)
    calls = sections._Calls() if impact is None else sections._ImpactCalls(**impact)
    payload = await rbb.build_brief(
        inp,
        call=calls,
        repo=sections._Repo(),
        tracker_rows=sections._tracker_not_bound,
        now=sections._fixed_now,
    )
    secs = payload["sections"]
    assert "diff_unread" not in secs["paths"]["causes"] and rb.failed_reads(secs) == []
    impact_body = next(body for op, body in calls.calls if op == "code.impact")
    assert impact_body["diff"] == "" and impact_body["files"] == sections.PATHS
    # with the rationale settled too, so only the sections built here decide
    got, why = rb.brief_verdict({**secs, rb.RATIONALE: {"verdict": "none"}})
    assert got == verdict and cause in why


def test_a_pr_that_changed_no_file_is_stored_without_a_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, notes = _build(monkeypatch, git_ok=False, changed=[])
    assert len(repo.inserted) == 1 and notes == []


_LIMITS = "1 changed file(s) whose parse ran past its limits"
_UNREACHED = (
    "2 changed file(s) not reached: the request's parse time was spent or a parse could not run"
)


@pytest.mark.parametrize(
    ("git_ok", "note", "stored"),
    [
        (False, "", False),  # no diff
        (True, "no_merge_base", False),  # the overlay was off: the base's functions alone
        (True, "no_git_mirror: the mirror is still cloning", False),
        (True, "error", False),  # the overlay raised as it loaded (a git call that failed)
        (True, _UNREACHED, False),  # the parse window ran out
        (True, "head moved: bbbbbbbbbbbb", False),  # the overlay parsed a later push
        # a parse that ran past its limits or raised does so again: stored, `overlay:partial`
        (True, _LIMITS, True),
        (True, "1 changed file(s) whose parse failed", True),
        (True, f"{_LIMITS}; {_UNREACHED}", False),
        (True, f"{_LIMITS}; head moved: bbbbbbbbbbbb", False),
        (True, "", True),
    ],
)
def test_an_open_brief_is_stored_unless_a_later_read_may_change_it(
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
    if note:
        # stored or not, the brief names the note and is not settled
        verdict, causes = rb.brief_verdict(
            payload["sections"], overlay_note=payload["overlay_note"]
        )
        assert verdict == "unsettled" and causes[-1].startswith("overlay:")


def test_a_brief_one_of_whose_reads_raised_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cause = "coverage_claim:TimeoutError"
    failed = {"tests": {"verdict": "no_subjects", "causes": [cause], "failed": [cause]}}
    assert (
        _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=failed)[0].inserted == []
    )
    # an exception class of any spelling (`zlib.error`)
    lower = {"settings": {"verdict": "none", "causes": ["x:error"], "failed": ["x:error"]}}
    assert _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=lower)[0].inserted == []
    # a cap is no failure: the next build cuts the same subjects
    capped = {"tests": {"verdict": "covered", "causes": ["not_claimed:2"]}}
    stored = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=capped)[0].inserted
    assert len(stored) == 1


def test_an_open_brief_whose_diff_failed_names_it_and_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(git_dir: str, *args: str) -> str:
        raise gitrepo.GitError("fatal: bad revision")

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {"pr_number": inp.pr_number, "merge_sha": "", "sections": {}}

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    repo = _Repo()

    async def build() -> tuple[dict[str, Any], list[str]]:
        degradations.begin()
        payload = await rbb.build_for_open(
            repo,
            "acme",
            "code-widgets",
            git_dir="/x",
            pr_number=8,
            title="t",
            head_sha="h" * 40,
            base_sha="b" * 40,
            changed_paths=["a.cpp"],
            call=_none,
        )
        return payload, degradations.current()

    payload, notes = asyncio.run(build())
    assert repo.inserted == [] and payload["stored"] is False
    # the drift read, which git fails too, is named beside the diff
    assert notes == ["git_mirror: diff_unread (GitError)", "git_mirror: drift_unread (GitError)"]


def _noting_build(monkeypatch: pytest.MonkeyPatch, *, noting: set[int]) -> None:
    """`build_brief` that notes a fallback for each PR in `noting`, as an in-process
    code.impact or code.coverage_claim does when its read fails."""

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        if inp.pr_number in noting:
            degradations.partial("code_index", "calls_tests_dropped", "DatabaseError")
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
        degradations.partial("rerank", "input_order_kept", "x")  # the request's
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


def test_a_brief_whose_head_read_failed_names_it_and_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merged and open: stored with a blank `indexed_commit`, it would be served later
    without the head it was built at."""

    class _NoHead(_Repo):
        async def get_state(self, org: str, ns: str, key: str) -> str:
            raise TimeoutError

    repo = _NoHead()
    _noting_build(monkeypatch, noting=set())
    common: dict[str, Any] = {"git_dir": "/x", "title": "t", "changed_paths": ["a.cpp"]}

    async def both() -> tuple[list[dict[str, Any]], list[str]]:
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
        return [merged, opened], degradations.current()

    (merged, opened), notes = asyncio.run(both())
    assert repo.inserted == []
    assert merged["stored"] is False and opened["stored"] is False
    assert notes == ["code_index: head_unread (TimeoutError)"]  # one note per kind
