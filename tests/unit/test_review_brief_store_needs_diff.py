"""A PR's brief is stored only when its diff was read, none of its reads raised and no
read it ran fell back: one built where the mirror is missing (a host still cloning it),
git failed, an op was down or a read named in `degraded` failed would otherwise be served
from the shared table as `precomputed` by every later read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import gitrepo
from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build as rbb
from server.core import ch
from server.observability import degradations


class _Repo:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[Any]]] = []
        self.rows: dict[str, dict[str, str]] = {}  # path -> its live file row
        self.rows_error: Exception | None = None

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "head"

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        # a heal's row from a moment ago may sit on another replica
        assert ch.sequential_reads_active()
        if self.rows_error is not None:
            raise self.rows_error
        return {p: self.rows[p] for p in paths if p in self.rows}

    async def insert_rows(self, table: str, rows: list[Any]) -> None:
        self.inserted.append((table, rows))


def _build(
    monkeypatch: pytest.MonkeyPatch,
    *,
    git_ok: bool,
    changed: list[str],
    sections: dict[str, Any] | None = None,
    store: bool = True,
    provenance: dict[str, Any] | None = None,
    diff: str = "diff --git a/x b/x\n",
    paths_section: bool = False,
    rows: dict[str, dict[str, str]] | None = None,
    rows_error: Exception | None = None,
) -> tuple[_Repo, dict[str, Any], list[str]]:
    """The repo it stored into, the payload served (with the inputs' drift) and the
    request's notes; with `paths_section`, the brief's paths section is built for real.
    `rows` and `rows_error` are what the repo answers for the changed files' rows."""

    async def run(git_dir: str, *args: str) -> str:
        if not git_ok:
            raise gitrepo.GitError("fatal: not a git repository")
        return "parent\n" if args[0] == "rev-parse" else diff

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        built = dict(sections or {})
        if paths_section:
            built["paths"] = rbb._paths_section(None, inp.changed_paths, inp, inp.diff, {})
        drift = {"drifted": list(inp.drifted), "drift_failed": inp.drift_failed}
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "sections": built, **drift}

    async def author(*a: Any) -> str:
        return ""

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "_ledger_author", author)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)
    repo = _Repo()
    repo.rows, repo.rows_error = rows or {}, rows_error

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
            store=store,
            provenance=provenance,
        )
        return payload, degradations.current()

    payload, notes = asyncio.run(build())
    return repo, payload, notes


def test_a_brief_without_its_diff_is_served_unstored(monkeypatch: pytest.MonkeyPatch) -> None:
    """It says so: `stored: false`, and `degraded` names the unread diff and drift."""
    repo, payload, notes = _build(monkeypatch, git_ok=False, changed=["src/a.cpp"])
    assert repo.inserted == [] and payload["stored"] is False and payload[rb.HELD_BACK]
    # the drift read, which git fails too, is named beside the diff
    assert notes == ["git_mirror: diff_unread (GitError)", "git_mirror: drift_unread (GitError)"]


def test_a_brief_with_its_diff_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, payload, notes = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"])
    [(table, _)] = repo.inserted
    assert table == "code_review_briefs" and "stored" not in payload and notes == []
    assert rb.HELD_BACK not in payload


def _row(commit: str, blob: str, lang: str = "cpp") -> dict[str, str]:
    return {"indexed_commit": commit, "blob_sha": blob, "lang": lang}


def _blobs_at(monkeypatch: pytest.MonkeyPatch, held: dict[str, str]) -> list[list[str]]:
    """`gitrepo.blob_ids_at` answering `held`; the list returned gets each call's paths."""
    asked: list[list[str]] = []

    async def blob_ids_at(git_dir: str, shas: list[str], paths: set[str]) -> Any:
        asked.append(sorted(paths))
        return {sha: {p: b for p, b in held.items() if p in paths} for sha in shas}

    monkeypatch.setattr(gitrepo, "blob_ids_at", blob_ids_at)
    return asked


@pytest.mark.parametrize(("path", "lang"), [("src/a.cpp", "cpp"), ("src/server.go", "go")])
@pytest.mark.parametrize(
    ("blob", "off"),
    [("b2", True), ("", True), ("b1", False)],
    ids=["another blob", "no file", "the same blob"],
)
def test_a_brief_whose_file_rows_hold_another_blob_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch, path: str, lang: str, blob: str, off: bool
) -> None:
    """The heal wrote the file at a later commit than the one the rows are read at
    (`git_head` here): when that commit's file is another blob, the merge's lines would
    land on code it does not hold, so the file is drifted and the brief is noted and not
    kept. A row a re-chunk wrote at a later commit over the same blob holds that commit's
    lines and is placed. A Go file's lines map onto its rows as a C++ file's do, though
    no call graph is built for it."""
    asked = _blobs_at(monkeypatch, {path: blob} if blob else {})
    rows = {path: _row("9" * 40, "b1", lang)}
    repo, payload, notes = _build(monkeypatch, git_ok=True, changed=[path], rows=rows)
    assert asked == [[path]]
    assert payload["drifted"] == ([path] if off else [])
    assert (repo.inserted == []) is off and (payload.get("stored") is False) is off
    assert notes == (["code_index: file_rows_drifted (1 not at head)"] if off else [])


@pytest.mark.parametrize(
    ("path", "row"),
    [
        ("src/a.cpp", _row("head", "b1")),
        ("src/a.cpp", _row("9" * 40, "")),
        ("src/notes.md", _row("9" * 40, "b1", "doc")),
        ("src/a\nb.cpp", _row("9" * 40, "b1")),
    ],
    ids=["the rows' commit", "no blob", "a document", "a path no batch line names"],
)
def test_a_row_left_unchecked_is_not_read_against_the_mirror(
    monkeypatch: pytest.MonkeyPatch, path: str, row: dict[str, str]
) -> None:
    """The ingest's own brief reads the rows it just wrote at the merge, which hold its
    blob: the mirror is not asked, nor about a row that names no blob, nor about a document,
    whose rows no line maps onto, nor about a path a `cat-file` line cannot name, which
    would read as drifted on every build."""

    async def blob_ids_at(*a: Any) -> Any:
        raise AssertionError("asked")

    monkeypatch.setattr(gitrepo, "blob_ids_at", blob_ids_at)
    repo, payload, notes = _build(monkeypatch, git_ok=True, changed=[path], rows={path: row})
    assert [table for table, _ in repo.inserted] == ["code_review_briefs"] and notes == []


@pytest.mark.parametrize(
    ("fails", "note", "cause"),
    [
        ("rows", "code_index: file_rows_unread (TimeoutError)", "file_rows_for_paths:TimeoutError"),
        ("git", "git_mirror: drift_unread (GitTimedOut)", "git_cat_file:GitTimedOut"),
    ],
)
def test_a_brief_whose_rows_check_failed_names_the_read_and_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch, fails: str, note: str, cause: str
) -> None:
    """A failed row read names the index; a failed blob read names the mirror, as a failed
    drift read does."""

    async def blob_ids_at(*a: Any) -> Any:
        raise gitrepo.GitTimedOut("git cat-file timed out")

    monkeypatch.setattr(gitrepo, "blob_ids_at", blob_ids_at)
    repo, payload, notes = _build(
        monkeypatch,
        git_ok=True,
        changed=["src/a.cpp"],
        rows={"src/a.cpp": _row("9" * 40, "b1")},
        rows_error=TimeoutError() if fails == "rows" else None,
    )
    assert repo.inserted == [] and payload["stored"] is False and payload[rb.HELD_BACK]
    assert payload["drift_failed"] == cause and notes == [note]


def test_an_open_brief_whose_file_rows_hold_another_blob_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An open PR's lines are placed on the rows at `git_head` too: a row the heal wrote
    past it over another blob drifts the file and keeps the brief unstored."""
    seen: list[Any] = []

    async def run(git_dir: str, *args: str) -> str:
        return "diff --git a/src/a.cpp b/src/a.cpp\n"

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        seen.append(inp)
        return {"pr_number": inp.pr_number, "merge_sha": "", "sections": {}}

    async def call(*a: Any, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(rbb, "build_brief", build_brief)
    monkeypatch.setattr(rbb, "brief_row", lambda org, ns, payload: payload)
    _blobs_at(monkeypatch, {"src/a.cpp": "b2"})
    repo = _Repo()
    repo.rows = {"src/a.cpp": _row("9" * 40, "b1")}

    async def build() -> tuple[dict[str, Any], list[str]]:
        degradations.begin()
        payload = await rbb.build_for_open(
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
        return payload, degradations.current()

    payload, notes = asyncio.run(build())
    assert seen[0].drifted == ("src/a.cpp",) and notes == [
        "code_index: file_rows_drifted (1 not at head)"
    ]
    assert repo.inserted == [] and payload["stored"] is False


def test_a_file_whose_rows_hold_another_blob_has_no_line_placed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its change since the merge is not read: its rows hold other lines than the rows'
    commit, so the hunks up to that commit would place the merge's lines wrongly. Another
    drifted file is still placed."""

    async def run(git_dir: str, *args: str) -> str:
        if args[0] == "rev-parse":
            return "parent\n"
        if "--name-only" in args:
            return "src/a.cpp\0src/b.cpp\0"
        return "diff --git a/src/a.cpp b/src/a.cpp\n"

    monkeypatch.setattr(gitrepo, "run", run)
    asked = _blobs_at(monkeypatch, {"src/a.cpp": "b2"})
    repo = _Repo()
    repo.rows = {"src/a.cpp": _row("9" * 40, "b1")}

    async def merged() -> rbb.MergedDiff:
        degradations.begin()
        return await rbb.merged_diff(
            repo,
            "acme",
            "code-widgets",
            git_dir="/x",
            gap="",
            merge_sha="m" * 40,
            parent_sha="",
            changed_paths=["src/a.cpp", "src/b.cpp"],
            path_prefixes=(),
        )

    m = asyncio.run(merged())
    # the rows check, then the lines since the merge of the other file alone
    assert m.drifted == ("src/a.cpp", "src/b.cpp") and asked == [["src/a.cpp"], ["src/b.cpp"]]


_FAILED = {"symbols": {"causes": ["new_side_failed"], "failed": ["code.impact:new_side_failed"]}}


@pytest.mark.parametrize(
    ("payload", "noted", "held_back"),
    [
        ({}, False, False),
        ({"sections": _FAILED}, False, True),
        ({}, True, True),  # a read fell back, a diff that was not read among them
        ({"provenance": {"tracker": rb.FAILED}}, False, True),
        ({"overlay_note": "no_merge_base"}, False, True),
        ({"overlay_note": "1 changed file(s) whose parse failed"}, False, False),
    ],
)
def test_each_reason_holds_a_brief_back_alone(
    payload: dict[str, Any], noted: bool, held_back: bool
) -> None:
    """Each reason marks the brief on its own, with nothing noted beside it."""
    with degradations.unit():
        if noted:
            degradations.partial("code_index", "x_unread", RuntimeError("down"))
        held = bool(rbb.mark_held_back(payload))
    assert held is held_back and payload.get(rb.HELD_BACK, False) is held_back


def test_a_merge_whose_diff_failed_has_a_failed_paths_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The paths section says `diff_unread` as a failed read, so the shared rule holds the
    brief back whether or not a note says it."""
    repo, payload, _ = _build(monkeypatch, git_ok=False, changed=["src/a.cpp"], paths_section=True)
    assert repo.inserted == [] and payload[rb.HELD_BACK]
    paths = payload["sections"]["paths"]
    assert paths["failed"] == ["diff_unread"] and "diff_unread" in paths["causes"]


def test_a_brief_whose_diff_git_read_empty_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A merge whose changes were on its branch already: the empty diff git answered was
    read, so the brief names no unread diff and a later read does not build it again
    (`test_code_review_brief_sections` has the verdict such a brief answers)."""
    repo, payload, notes = _build(
        monkeypatch, git_ok=True, changed=["src/a.cpp"], diff="", paths_section=True
    )
    assert len(repo.inserted) == 1 and "stored" not in payload and notes == []
    paths = payload["sections"]["paths"]
    assert rb.HELD_BACK not in payload and "failed" not in paths
    assert paths["causes"] == ["diff_empty"]


def test_a_merge_that_changed_no_file_has_no_failed_paths_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, payload, _ = _build(monkeypatch, git_ok=True, changed=[], diff="", paths_section=True)
    assert len(repo.inserted) == 1 and "failed" not in payload["sections"]["paths"]


def test_a_merge_with_its_diff_has_no_failed_paths_read(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, payload, _ = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], paths_section=True)
    assert len(repo.inserted) == 1 and "failed" not in payload["sections"]["paths"]


@pytest.mark.parametrize("git_ok", [True, False])
def test_a_brief_built_without_storing_is_held_back_by_the_same_rule(
    monkeypatch: pytest.MonkeyPatch, git_ok: bool
) -> None:
    repo, payload, _ = _build(monkeypatch, git_ok=git_ok, changed=["src/a.cpp"], store=False)
    assert repo.inserted == [] and payload.get(rb.HELD_BACK, False) is not git_ok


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
@pytest.mark.parametrize("store", [True, False])
def test_an_open_brief_is_stored_unless_a_later_read_may_change_it(
    monkeypatch: pytest.MonkeyPatch, git_ok: bool, note: str, stored: bool, store: bool
) -> None:
    """A brief built without storing (a posted post-image's) is marked by the same rule."""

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
            store=store,
        )
    )
    assert len(repo.inserted) == int(stored and store)
    assert payload.get("stored", True) is (stored or not store)
    assert payload.get(rb.HELD_BACK, False) is not stored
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
    repo, payload, _ = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=failed)
    assert repo.inserted == [] and payload[rb.HELD_BACK]
    # an exception class of any spelling (`zlib.error`)
    lower = {"settings": {"verdict": "none", "causes": ["x:error"], "failed": ["x:error"]}}
    repo, payload, _ = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=lower)
    assert repo.inserted == [] and payload[rb.HELD_BACK]
    # a cap is no failure: the next build cuts the same subjects
    capped = {"tests": {"verdict": "covered", "causes": ["not_claimed:2"]}}
    repo, payload, _ = _build(monkeypatch, git_ok=True, changed=["src/a.cpp"], sections=capped)
    assert len(repo.inserted) == 1 and rb.HELD_BACK not in payload


def test_a_brief_whose_tracker_failed_is_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, payload, _ = _build(
        monkeypatch, git_ok=True, changed=["src/a.cpp"], provenance={"tracker": rb.FAILED}
    )
    assert repo.inserted == [] and payload["stored"] is False and payload[rb.HELD_BACK]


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
    assert repo.inserted == [] and payload["stored"] is False and payload[rb.HELD_BACK]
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
    assert merged[rb.HELD_BACK] and opened[rb.HELD_BACK]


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
    assert merged[rb.HELD_BACK] and opened[rb.HELD_BACK]
    assert notes == ["code_index: head_unread (TimeoutError)"]  # one note per kind


def test_a_posted_post_image_without_its_diff_is_noted_and_held_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        return {"pr_number": inp.pr_number, "merge_sha": "", "sections": {}}

    async def call(*a: Any, **kw: Any) -> Any:
        return None

    monkeypatch.setattr(rbb, "build_brief", build_brief)

    async def build() -> tuple[dict[str, Any], list[str]]:
        degradations.begin()
        payload = await rbb.build_for_open(
            _Repo(),
            "acme",
            "code-widgets",
            git_dir="",
            pr_number=7,
            title="t",
            head_sha="h" * 40,
            base_sha="b" * 40,
            changed_paths=["src/a.cpp"],
            call=call,
            diff="",
            store=False,
        )
        return payload, degradations.current()

    payload, notes = asyncio.run(build())
    assert notes == ["code.review_brief: diff_unread (no pr_diff posted)"]
    assert payload[rb.HELD_BACK]
