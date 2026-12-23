"""`bench/dependency_marks.py`: the notes drawn from commit messages, which note is written at
which commit, the sample drawn from the marks, what its labels say, the published count, and one
mark for a change whose file is renamed later, also where git no longer pairs the two files."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bench.dependency_marks import Replay, _parser, by_commit, notes, sample, score, stated
from server.memory.app import code_state
from server.memory.domain.code_change import DependencyChange
from tests.unit.git_repo import git
from tests.unit.test_anchor_follow_subject import _Repo

_ROOT = Path(__file__).resolve().parents[2]
_REMOTE = "https://github.com/acme/widgets.git"


def _mark(n: int, language: str = "python") -> dict[str, Any]:
    return {
        "repository": _REMOTE,
        "agent": "a",
        "memory_key": f"note-{n:03}",
        "path": "src/rules.py",
        "symbol": "price_limit",
        "commit": "b" * 40,
        "language": language,
    }


def _labelled(*worth: bool | None, language: str = "python") -> dict[str, Any]:
    marks = [_mark(i, language) | {"worth_a_look": w} for i, w in enumerate(worth)]
    return {"size": len(marks), "marks": marks}


def test_a_seed_draws_the_same_marks_whatever_order_they_come_in() -> None:
    marks = [_mark(n) for n in range(80)]
    drawn = sample(marks, 50, 0)
    assert drawn == sample(marks[::-1], 50, 0)
    assert drawn["marks"] != sample(marks, 50, 1)["marks"]
    assert len({m["memory_key"] for m in drawn["marks"]}) == 50 and drawn["of"] == 80
    assert {m["worth_a_look"] for m in drawn["marks"]} == {None}


def test_fewer_marks_than_the_sample_are_refused() -> None:
    with pytest.raises(SystemExit, match="49 marks"):
        sample([_mark(n) for n in range(49)], 50, 0)


@pytest.mark.parametrize(("worth", "passes"), [(24, False), (25, True)])
def test_half_of_the_sample_worth_a_second_look_passes(worth: int, passes: bool) -> None:
    labelled = _labelled(*(n < worth for n in range(50)))
    labelled["marks"][0]["language"] = "go"
    assert score(labelled) == {
        "marks": 50,
        "worth_a_look": worth,
        "passes": passes,
        "languages": {
            "go": {"marks": 1, "worth_a_look": 1},
            "python": {"marks": 49, "worth_a_look": worth - 1},
        },
    }


def test_a_mark_without_a_label_or_left_out_is_refused() -> None:
    with pytest.raises(SystemExit, match="1 of 2 marks have no label"):
        score(_labelled(True, None))
    with pytest.raises(SystemExit, match="in a sample of 50"):
        score(_labelled(True, True) | {"size": 50})


def test_the_published_count_is_what_the_committed_labels_say() -> None:
    labels = _ROOT / "bench/fixtures/dependency_marks_labels.json"
    counted = score(json.loads(labels.read_text(encoding="utf-8")))
    page = (_ROOT / "docs/benchmarks/results.md").read_text(encoding="utf-8")
    section = page.split("\n### Changed dependencies of linked notes\n")[1].split("\n### ")[0]
    rows = [[cell.strip() for cell in row.split("|")[1:-1]] for row in section.splitlines()]
    published = {row[0]: row[1:] for row in rows if len(row) == 3}
    everything = [str(counted["marks"]), str(counted["worth_a_look"])]
    assert published["All"] == everything and not counted["passes"]
    assert f"**{everything[1]} of {everything[0]}**" in section
    for language, n in counted["languages"].items():
        assert published[language.capitalize()] == [str(n["marks"]), str(n["worth_a_look"])]


def test_a_note_is_written_at_the_last_commit_made_by_then() -> None:
    def note(key: str, updated: str | None, **over: Any) -> dict[str, Any]:
        said = {"created_at": "1970-01-01T00:00:05Z", "updated_at": updated}
        return {"memory_key": key, "status": "active", "user_id": "-"} | said | over

    written = [
        note("older than the history", None),
        note("no time zone", "1970-01-01T00:00:25"),
        note("at a commit", "1970-01-01T00:00:30Z"),
        note("after the last", "1970-01-02T00:00:00+00:00"),
        note("superseded", None, status="superseded"),
        note("one person's", None, user_id="ana"),
    ]
    # the third commit carries an earlier time than the second
    due = by_commit(written, [10, 20, 15, 30])
    assert [[n["memory_key"] for n in some] for some in due] == [
        ["older than the history"],
        [],
        ["no time zone"],
        ["at a commit", "after the last"],
    ]


async def test_a_mark_is_kept_once_with_its_diff_when_the_file_is_renamed(
    tmp_path, monkeypatch
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    text = "def price_limit(n):\n    return n > 1\n"
    repo.commit({"src/rules.py": text})
    changed = repo.commit({"src/rules.py": text.replace("1", "2")})
    renamed = repo.commit({"src/rules.py": None, "src/limits.py": text.replace("1", "2")})
    run = Replay(argparse.Namespace(git_dir=repo.root / ".git", remote=_REMOTE, run="r", prefix=[]))
    run.heads = [{"mid": "m", "agent": "a", "memory_key": "k", "value": '"A note"'}]

    async def shown_at(path: str, commit: str) -> None:
        name = f"src.{path[4:-3]}::price_limit"
        link = {
            "path": "src/use.py",
            "qualified_name": "src.use::price",
            "deps_changed": [{"path": path, "name": name}],
        }
        change = DependencyChange(path=path, symbol=name, changed_since=changed)
        state = SimpleNamespace(deps=[change], links=[link])
        monkeypatch.setattr(code_state, "page_states", AsyncMock(return_value={"m": state}))
        await run._collect(commit)

    # the link pass moves a mark with its file: one read before the rename and after it, and
    # one of a change and a rename that no pass came between
    await shown_at("src/rules.py", changed)
    before = dict(run.marks)
    await shown_at("src/limits.py", renamed)
    assert run.marks == before
    run.marks.clear()
    await shown_at("src/limits.py", renamed)
    assert run.marks == before
    (mark,) = before.values()
    assert (mark["path"], mark["symbol"], mark["commit"]) == (
        "src/rules.py",
        "price_limit",
        changed,
    )
    assert mark["linked_code"] == [{"path": "src/use.py", "symbol": "src.use::price"}]
    assert "-    return n > 1\n+    return n > 2" in mark["diff"]
    # a file at the old path again: git pairs the two no more
    again = repo.commit({"src/rules.py": "from src.limits import price_limit\n"})
    await shown_at("src/limits.py", again)
    assert run.marks == before


_MESSAGE = """Prices round once (#7)

* `price_limit` rounds
  the limit of find_rule
* and nothing else

* `price_limit` is a squashed title

It is quicker on GitHub, and names nothing.

    limit = price_limit(order)

Fixes: `find_rule` of a closed order
Signed-off-by: Ana <ana@example.com>
"""


def test_a_commit_message_gives_its_paragraphs() -> None:
    assert stated(_MESSAGE) == [
        "* `price_limit` rounds the limit of find_rule * and nothing else",
        "It is quicker on GitHub, and names nothing.",
    ]


async def test_a_paragraph_that_names_code_its_commit_changed_is_a_note_about_those_files(
    tmp_path, monkeypatch
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    code = "def price_limit(n):\n    return n > 1\n"
    repo.commit(
        {
            "src/rules.py": code,
            "src/other.py": "LIMIT = 1\n",
            "docs/rules.py": code,
            "src/tests/test_rules.py": code,
        }
    )
    git(repo.root, "commit", "-q", "--amend", "-m", _MESSAGE)
    sha = git(repo.root, "rev-parse", "HEAD").strip()
    args = _parser().parse_args(
        ["notes", "--git-dir", str(repo.root / ".git"), "--prefix", "src/", "--size", "1"]
        + ["--out", "notes.json"]
    )
    (note,) = await notes(args)
    assert (note["memory_key"], note["files"]) == (f"commit/{sha[:12]}/0", ["src/rules.py"])
    # a replay writes it at its commit
    made = int(git(repo.root, "show", "-s", "--format=%ct", sha))
    assert by_commit([note], [made - 1, made]) == [[], [note]]
    args.size = 2
    with pytest.raises(SystemExit, match="1 paragraphs name code"):
        await notes(args)
