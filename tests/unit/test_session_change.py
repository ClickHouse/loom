"""A session capture's fact about a file its session changed says so, and names the
commit that holds the change when the capture's client did."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import context_pack, fix_records, pipeline_state
from server.memory.domain import fix_record, session_change
from server.memory.domain.evidence_pack import EvidenceItem, pack_evidence

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_CAUSE = "`Index.rename_back` in src/schema/operations.py is a no-op for an unnamed index."
_RECORD = (
    "`load` in src/reader.py dropped the last row. Fixed in `load` in src/reader.py. "
    "Tests passed after the change: `pytest -q`."
)


def _edit(path: str) -> dict[str, Any]:
    asked = json.dumps({"file_path": path, "old_string": "a", "new_string": "b"})
    narrative = f'[file_edit] tool=Edit\ninput: {asked}\noutput: {{"type": "update"}}'
    return {"kind": "file_edit", "narrative": narrative, "file_paths": [path]}


def _run(output: str) -> dict[str, Any]:
    asked = json.dumps({"command": "python -m pytest tests -q"})
    shown = json.dumps({"stdout": output, "stderr": ""})
    narrative = f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}"
    return {"kind": "command_run", "narrative": narrative, "file_paths": []}


def test_a_sessions_changes_are_its_edited_files_that_are_no_test_passing_run_or_not() -> None:
    steps = [
        _edit("/work/repo/src/schema/operations.py"),
        _edit("/work/repo/tests/schema/test_operations.py"),
        _run("F.\n1 failed, 1 passed in 0.04s"),
    ]
    # No run passed, so the session has no fix record, and it still changed the file.
    assert fix_record.session_activity(steps) is None
    assert fix_record.session_changes(steps) == ("/work/repo/src/schema/operations.py",)
    # What the client found changed in the checkout is read instead of the edit calls.
    at = datetime(2026, 1, 2, 3, 4, 5)
    changed = [fix_record.Change("src/reader.py", at), fix_record.Change("tests/test_r.py", at)]
    assert fix_record.session_changes(steps, changed) == ("src/reader.py",)
    assert fix_record.session_changes([], []) == ()


def test_a_fact_that_names_a_file_its_session_changed_is_marked() -> None:
    changed = ("/work/repo/src/schema/operations.py",)
    facts = [
        {
            "key": "cause",
            "tags": ["code", "bug"],
            "files": ["src/schema/operations.py", "notes.yaml"],
        },
        {"key": "tests", "tags": ["code"], "files": ["tests/schema/test_operations.py"]},
        {"key": "rule", "tags": ["preference"], "files": []},
    ]
    marked = session_change.mark(facts, changed)
    assert [session_change.TAG in f["tags"] for f in marked] == [True, False, False]
    assert marked[0]["tags"] == ["code", "bug", session_change.TAG]
    # The commit the capture named rides beside the mark, on the marked fact alone.
    named = session_change.mark(facts, changed, _COMMIT)
    assert named[0]["tags"] == ["code", "bug", session_change.TAG, f"change:{_COMMIT}"]
    assert named[1]["tags"] == ["code"] and named[2]["tags"] == ["preference"]
    # A second capture of the same session marks nothing twice, and no change marks nothing.
    assert session_change.mark(marked, changed) == marked
    assert session_change.mark(facts, ()) == [dict(f) for f in facts]
    assert facts[0]["tags"] == ["code", "bug"], "the facts it was given are left as they were"


def test_a_read_names_the_commit_that_holds_the_change_or_says_it_is_unknown() -> None:
    marked = ["code", session_change.TAG]
    assert session_change.changed_in(["code", f"change:{_COMMIT}"]) == "", "no session change"
    assert session_change.changed_in(marked) == session_change.UNKNOWN
    assert session_change.changed_in([*marked, f"change:{_COMMIT}"]) == _COMMIT
    # A tag is a caller's text: one that is no full commit id names no commit.
    for odd in ("change:", "change:HEAD", "change:0123456", f"change:{_COMMIT} x"):
        assert session_change.commit_of([odd]) == ""
    assert session_change.label(_COMMIT) == " changed_in=0123456789ab"
    assert session_change.label(session_change.UNKNOWN) == " changed_in=unknown"
    assert session_change.label("") == ""


def test_a_reply_lists_a_marked_records_commit_and_a_fix_records_fixed_in_clause() -> None:
    tags = ["code", session_change.TAG, f"change:{_COMMIT}"]
    assert session_change.served(["code"], _CAUSE) is None
    assert session_change.served(tags, _CAUSE) == {"commit": _COMMIT, "fixed": ""}
    assert session_change.served(["fix-record", session_change.TAG], _RECORD) == {
        "commit": "",
        "fixed": "Fixed in `load` in src/reader.py. Tests passed after the change: `pytest -q`.",
    }
    # The clause starts at the last "Fixed in": a cause may hold the phrase too.
    again = "A regression of the bug fixed in `a`. Fixed in `b` in src/b.py."
    assert fix_record.fixed_clause(again) == "Fixed in `b` in src/b.py."
    assert fix_record.fixed_clause(_CAUSE) == ""


def test_a_line_carries_the_label_and_the_list_says_once_what_it_means() -> None:
    items = [
        EvidenceItem("memory:ns/cause", _CAUSE, score=0.9, changed_in=_COMMIT),
        EvidenceItem("memory:ns/other", "x", score=0.8, changed_in=session_change.UNKNOWN),
        EvidenceItem("memory:ns/rule", "Changelog entries only for visible changes.", score=0.7),
    ]
    packed = pack_evidence(items, char_budget=2000)
    lines = packed.rendered.splitlines()
    assert lines[0] == f"{session_change.NOTE}."
    assert lines[1].startswith("- [memory:ns/cause source=fact changed_in=0123456789ab] ")
    assert lines[2].startswith("- [memory:ns/other source=fact changed_in=unknown] ")
    assert lines[3].startswith("- [memory:ns/rule source=fact] ")
    assert packed.rendered.count(session_change.NOTE) == 1
    # No marked line, no sentence.
    assert session_change.NOTE not in pack_evidence(items[2:], char_budget=2000).rendered
    # The sentence is inside the budget: a marked line that fits only without it is left out.
    alone = "- [memory:ns/cause source=fact changed_in=0123456789ab] " + _CAUSE
    tight = pack_evidence(items[:1], char_budget=len(alone) + 10)
    assert tight.citations == [] and tight.truncated is True


def _capture(session_id: str = "s-1") -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="o", namespace="n", agent="a", user_id="-", session_id=session_id
    )


@pytest.mark.asyncio
async def test_a_capture_marks_its_facts_about_the_files_its_session_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return [_edit("/repo/src/reader.py"), _run("1 failed in 0.04s")]

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    state = _capture()
    state.extracted_facts = [
        {"key": "cause", "value": "x", "tags": ["code"], "files": ["src/reader.py"]},
        {"key": "other", "value": "y", "tags": ["code"], "files": ["src/writer.py"]},
    ]
    # No run passed: no fix record is asked for, and the changed file is still known.
    assert await fix_records.activity_of(state) is None
    assert state.session_changes == ("/repo/src/reader.py",)
    # The capture's client named the commit that holds the change, beside its other tags.
    state.extra_tags = ["source:claude-code", f"change:{_COMMIT}", "change:log"]
    fix_records.settle(state, None, [])
    assert [f["tags"] for f in state.extracted_facts] == [
        ["code", session_change.TAG, f"change:{_COMMIT}"],
        ["code"],
    ]
    # Only the marked fact carries the commit: it is no longer a tag of every fact.
    assert state.extra_tags == ["source:claude-code", "change:log"]
    # A capture that names no session has none to read.
    nameless = _capture("-")
    assert await fix_records.activity_of(nameless) is None and nameless.session_changes == ()


def test_the_memories_section_lists_the_session_changes_of_the_records_it_serves() -> None:
    def hit(key: str, text: str) -> SimpleNamespace:
        return SimpleNamespace(memory_key=key, content_excerpt=f"{json.dumps(text)} (#{key})")

    marked = ("code", session_change.TAG, f"change:{_COMMIT}")
    served = [
        ("memory:n/cause", hit("cause", _CAUSE), marked),
        ("memory:n/fix", hit("fix", _RECORD), ("fix-record", *marked)),
        ("memory:n/rule", hit("rule", "A rule."), ("preference",)),
    ]
    assert context_pack._session_changes(served) == {
        "session_changes": {
            "memory:n/cause": {"commit": _COMMIT, "fixed": ""},
            "memory:n/fix": {
                "commit": _COMMIT,
                "fixed": "Fixed in `load` in src/reader.py. "
                "Tests passed after the change: `pytest -q`.",
            },
        }
    }
    # Nothing to list: the key is absent, and the section's meta is as it was.
    assert context_pack._session_changes(served[2:]) == {}
    # An excerpt cut short of its value is read as it is.
    cut = SimpleNamespace(memory_key="k", content_excerpt='"`load` dropped a row. Fixed in `lo')
    assert context_pack._stored_text(cut) == '"`load` dropped a row. Fixed in `lo'
