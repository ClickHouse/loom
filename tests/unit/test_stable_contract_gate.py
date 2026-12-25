"""The pull request gate on pinned contracts (`scripts/gates/stable_contract_changelog.py`):
a schema change names each op it changes in the changelog entry, and a contract rise takes
the Backward Incompatible Change category, says `contract N` and has its deprecation rows
in the newest release, which the gate reads at the tag and fails closed without."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from scripts.gates.stable_contract_changelog import (
    DEPRECATIONS,
    SNAPSHOT,
    VECTORS,
    main,
    read_rows,
)
from server.core.paths import REPO_ROOT
from server.operations.stable_contracts import flatten

ROWS_FILE = """
from server.operations.deprecations import Deprecation

DEPRECATIONS: tuple[Deprecation, ...] = (
{rows}
)
"""
NOTE_ROW = 'Deprecation("x.read", "note", "output", "deprecated", 2, "Read `total` instead."),'


class _Out(BaseModel):
    total: int
    note: str = ""


class _OutMore(_Out):
    count: int = 0


class _OutLessNote(BaseModel):
    total: int


class _In(BaseModel):
    q: str


def _snap(out: type[BaseModel] = _Out, contract: int = 1) -> str:
    entry = {
        "contract": contract,
        "maturity": "stable",
        "input": flatten(_In, side="input"),
        "output": flatten(out, side="output"),
    }
    return json.dumps({"version": 1, "ops": {"x.read": entry}, "routes": {}})


def _rows(*rows: str) -> str:
    return ROWS_FILE.format(rows="\n".join(f"    {r}" for r in rows))


class _Git:
    def __init__(self, files: dict[tuple[str, str], str], tag: str | None = "v1.4.0") -> None:
        self.files = files
        self.tag = tag

    def show(self, rev: str, path: str) -> str | None:
        return self.files.get((rev, path))

    def newest_tag(self, rev: str) -> str | None:
        assert rev == "base"
        return self.tag


def _body(category: str, entry: str) -> str:
    return (
        "### Changelog category (leave one):\n\n"
        f"- {category}\n\n"
        "### Changelog entry (one or two sentences):\n\n"
        f"{entry}\n\n"
        "### Why\n\nBecause.\n"
    )


def _gate(capsys: pytest.CaptureFixture[str], git: _Git, body: str) -> tuple[int, list[str]]:
    code = main(["--base", "base", "--head", "head"], body, git)
    out = capsys.readouterr()
    return code, (out.err or out.out).splitlines()


def _files(
    old: str, new: str, *, head_rows: str = "", tag_rows: str | None = None
) -> dict[tuple[str, str], str]:
    files = {
        ("base", SNAPSHOT): old,
        ("head", SNAPSHOT): new,
        ("head", DEPRECATIONS): head_rows or _rows(),
    }
    if tag_rows is not None:
        files[("v1.4.0", DEPRECATIONS)] = tag_rows
    return files


BUMP = "`x.read` contract 2: `note` is gone from the answer; read `total`."


def test_no_snapshot_change_passes(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap()))
    assert _gate(capsys, git, "") == (0, ["no stable contract change"])
    # A pull request that adds the snapshot for the first time names its ops too.
    del git.files[("base", SNAPSHOT)]
    code, lines = _gate(capsys, git, _body("New Feature", "Pins `x.read`."))
    assert (code, lines) == (0, ["stable contract changes: x.read"])


def test_an_additive_change_names_the_op(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutMore)))
    assert _gate(capsys, git, _body("Improvement", "The answer counts what it read."))[1] == [
        "the changelog entry names no `x.read`; a stable contract change names each op or "
        "route it changes"
    ]
    assert _gate(capsys, git, _body("Improvement", "`x.read` answers `count`.")) == (
        0,
        ["stable contract changes: x.read"],
    )


def test_a_category_without_an_entry_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutMore)))
    code, lines = _gate(capsys, git, _body("Not for changelog", "`x.read` answers `count`."))
    assert code == 1
    assert lines[0] == (
        "a stable contract change needs a changelog category with an entry "
        "(now: Not for changelog (changelog entry is not required))"
    )


def test_a_bump_needs_the_breaking_category(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(
        _files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows(NOTE_ROW))
    )
    code, lines = _gate(capsys, git, _body("Improvement", BUMP))
    assert (code, lines) == (
        1,
        [
            "`x.read` contract 2: a contract bump takes the Backward Incompatible Change "
            "category and says `contract 2` in the entry"
        ],
    )


def test_a_bump_with_a_released_row_passes(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(
        _files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows(NOTE_ROW))
    )
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        0,
        ["stable contract changes: x.read"],
    )


def test_a_bump_whose_row_is_not_released_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW), tag_rows=_rows()))
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        [
            "`x.read` contract 2: note has no deprecation row in v1.4.0; announce it a minor release ahead"
        ],
    )


def test_a_tag_without_the_rows_file_fails_closed(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW)))
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        [
            "`x.read` contract 2: v1.4.0 carries no server/operations/deprecations.py; announce "
            "the change in a released deprecation row first"
        ],
    )


def test_no_release_tag_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote, 2), head_rows=_rows(NOTE_ROW)), tag=None)
    assert _gate(capsys, git, _body("Backward Incompatible Change", BUMP)) == (
        1,
        ["no release tag below the merge base; a bump needs a released deprecation row"],
    )


def test_a_break_without_a_bump_fails(capsys: pytest.CaptureFixture[str]) -> None:
    git = _Git(_files(_snap(), _snap(_OutLessNote)))
    code, lines = _gate(
        capsys, git, _body("Backward Incompatible Change", "`x.read` drops `note`.")
    )
    assert (code, lines) == (
        1,
        [
            "x.read: note removed is a breaking change; raise contract from 1 to 2 and add its "
            "row to server/operations/deprecations.py"
        ],
    )


def test_rows_are_read_without_importing_them() -> None:
    rows: list[Any] = read_rows(
        _rows(
            NOTE_ROW,
            'Deprecation(op="y.read", field="", side="input", '
            'status="removed", contract=1, instead="Call `x.read`.")',
        )
    )
    assert [(r.op, r.field, r.status, r.contract) for r in rows] == [
        ("x.read", "note", "deprecated", 2),
        ("y.read", "", "removed", 1),
    ]
    with pytest.raises(ValueError, match="no DEPRECATIONS"):
        read_rows("ROWS = ()\n")


def _vectors(*requests: tuple[str, str, dict[str, Any]]) -> str:
    ops: dict[str, list[dict[str, Any]]] = {}
    for op, field, body in requests:
        ops.setdefault(op, []).append({"field": field, "body": body})
    return json.dumps({"ops": [{"op": op, "requests": rs} for op, rs in ops.items()]})


def _base_requests(
    capsys: pytest.CaptureFixture[str], vectors: str | None
) -> tuple[int, list[str]]:
    git = _Git(_files(_snap(), _snap()))
    if vectors is not None:
        git.files[("base", VECTORS)] = vectors
    code = main(["--base", "base", "--head", "head", "--check-base-requests"], "", git)
    out = capsys.readouterr()
    return code, (out.err or out.out).splitlines()


def test_the_base_requests_this_build_takes_pass(capsys: pytest.CaptureFixture[str]) -> None:
    committed = (REPO_ROOT / VECTORS).read_text(encoding="utf-8")
    assert _base_requests(capsys, committed) == (0, ["no stable contract change"])
    # A base from before the vectors existed has no request to check.
    assert _base_requests(capsys, None) == (0, ["no stable contract change"])


def test_a_base_request_this_build_refuses_fails(capsys: pytest.CaptureFixture[str]) -> None:
    code, lines = _base_requests(
        capsys,
        _vectors(
            ("search.query", "top_k", {"query": "x", "top_k": "many"}),
            ("search.query", "query", {"query": "x"}),
            ("x.read", "q", {"q": "a"}),
        ),
    )
    assert code == 1
    assert len(lines) == 2
    assert lines[0].startswith(
        "base request of search.query (field top_k) is refused by this build: top_k: "
    )
    assert (
        lines[1] == "base request of x.read (field q) is refused by this build: it serves no x.read"
    )
    # Without the flag the gate reads no vectors.
    git = _Git(_files(_snap(), _snap()))
    git.files[("base", VECTORS)] = _vectors(("x.read", "q", {"q": "a"}))
    assert main(["--base", "base", "--head", "head"], "", git) == 0
