"""A coding session that changed code and saw its tests pass leaves one fix record:
what its tool observations must show, what the extractor is asked for, and what the
record is checked against before it is written."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import fix_records, pipeline, pipeline_state
from server.memory.app.extract.prompts import _extraction_base_prompt
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.domain import durable_facts, fact_quality, fix_record
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_SYSTEM_PROMPT,
    _FIX_RECORD_RULES,
)
from tests.unit.llm_fake import ScriptedLLM

# The read itself: the unit suite replaces it with a session that made no tool call.
_SESSION_STEPS = fix_records.session_steps
_FILE = "/work/repo/http/parse.py"
_RUN = "pytest tests/test_parse.py -q 2>&1 | tail -5"
_CAUSE = (
    "`Request.__init__` in http/request.py indexed the result of `parse_header` in "
    "http/parse.py without a None check, so a None from `parse_header` crashed request "
    "construction. Fixed in `parse_header` in http/parse.py and `test_empty_header`."
)


def _edit(path: str = _FILE) -> dict[str, Any]:
    asked = json.dumps({"file_path": path, "old_string": "return None", "new_string": "return ()"})
    return {
        "kind": "file_edit",
        "tool_name": "Edit",
        "narrative": f"[file_edit] tool=Edit\ninput: {asked}\noutput: updated",
        "file_paths": [path],
    }


def _run(stdout: str, command: str = _RUN, *, failed: bool = False) -> dict[str, Any]:
    """A command step as `observe.record` stores it: the plugin sends the tool's input
    and response as JSON, cut at 800 characters."""
    asked = json.dumps({"command": command, "description": "Run the tests"})
    shown = json.dumps({"stdout": stdout, "stderr": "", "interrupted": False})
    if len(shown) > 800:
        shown = shown[:786].rstrip() + "\n…[truncated]"
    if failed:
        narrative = f"[error] tool=Bash\ninput: {asked}\nerror: {stdout}"
        return {"kind": "error", "tool_name": "Bash", "narrative": narrative, "error": stdout}
    narrative = f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}"
    return {"kind": "command_run", "tool_name": "Bash", "narrative": narrative, "file_paths": []}


_PASS = "..\n2 passed in 0.03s"
_KEY = fix_record.record_key(_CAUSE)
_ACTIVITY = fix_record.Activity(edited=(_FILE,), commands=(_RUN,))


def _record(value: str = _CAUSE, **more: Any) -> dict[str, Any]:
    return {"key": "fix_record", "value": value, "tags": ["fix-record", "code"], **more}


def test_an_edit_followed_by_a_passing_test_run_is_the_activity_of_a_fix() -> None:
    steps = [
        _run("F.\n1 failed, 1 passed in 0.04s"),
        _edit(),
        _run("Ran 46 tests in 0.066s\n\nOK", "python tests/runtests.py http.test_parse"),
        _run("ls output", "ls tests"),
        _run(_PASS),
    ]
    assert fix_record.session_activity(steps) == fix_record.Activity(
        edited=(_FILE,), commands=("python tests/runtests.py http.test_parse", _RUN)
    )


def test_a_command_line_input_and_a_summary_on_stderr_are_read() -> None:
    shown = json.dumps({"stdout": "", "stderr": "Ran 3 tests in 0.01s\n\nOK"})
    command = "python -m unittest tests.test_parse"
    run = {
        "kind": "command_run",
        "narrative": f"[command_run] tool=shell\ninput: {command}\noutput: {shown}",
    }
    assert fix_record.session_activity([_edit(), run]) == fix_record.Activity(
        edited=(_FILE,), commands=(command,)
    )


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [_run(_PASS)],  # tests ran, nothing was edited
        [_edit()],  # an edit nobody tested
        [_edit(), _run(_PASS), _edit()],  # the last edit was not tested
        [_edit(), _run(_PASS), _run("F.\n1 failed, 1 passed in 0.04s")],  # the last run failed
        [_edit(), _run("FAILED (failures=2)", "python tests/runtests.py http")],
        [_edit(), _run("exit code 1", failed=True)],  # the tool call itself failed
        [_edit(), _run("No module named pytest", "python -m pytest tests -q")],
        # 900 passing tests, and the summary line is past the cut
        [_edit(), _run("collected 900 items\n" + "." * 900 + "\n900 passed in 4.1s")],
        # a step kept without its content names no file
        [{"kind": "file_edit", "narrative": "[file_edit] tool=x", "file_paths": []}, _run(_PASS)],
    ],
)
def test_no_activity_without_an_edit_and_a_pass_seen_after_it(steps: list[dict[str, Any]]) -> None:
    assert fix_record.session_activity(steps) is None


def test_the_record_gets_its_key_its_files_and_the_commands_that_passed() -> None:
    cause_fact = {"key": "k", "value": "`a` in src/a.py calls `b` in src/b.py.", "tags": ["code"]}
    kept, dropped = fix_record.settle(
        [cause_fact, _record(files=["http/request.py", "notes.md"])], _ACTIVITY
    )
    assert dropped == [] and kept[0] == cause_fact
    record = kept[1]
    assert record["key"] == _KEY
    assert record["value"] == f"{_CAUSE} Tests passed after the change: `{_RUN}`."
    # The files its own text names, not those of the turns it cites.
    assert record["files"] == ["http/request.py", "http/parse.py"]
    # Neither the write-side rules nor the read-side filter take it for session narration.
    tags = [*record["tags"], "source:claude-code"]
    assert durable_facts.non_durable_class({**record, "tags": tags}) is None
    assert fact_quality.junk_class(record["key"], record["value"], tags=tags) is None


@pytest.mark.parametrize(
    ("value", "activity", "why"),
    [
        (_CAUSE, None, "no edit with a passing test run"),
        (_CAUSE + "\n```\nreturn ()\n```", _ACTIVITY, "patch text"),
        (_CAUSE + "\n-    return None\n+    return ()", _ACTIVITY, "patch text"),
        (
            "`a` in src/a.py dropped a row. Fixed in `a` in src/a.py.",
            _ACTIVITY,
            "names no edited file",
        ),
        ("The header parser crashed. Fixed in http/parse.py.", _ACTIVITY, "names no definition"),
    ],
)
def test_a_record_the_session_does_not_bear_out_is_left_out(
    value: str, activity: fix_record.Activity | None, why: str
) -> None:
    kept, dropped = fix_record.settle([_record(value)], activity)
    assert kept == [] and [f["_fix_record"] for f in dropped] == [why]


def test_the_key_is_the_definitions_fixed_whatever_the_wording() -> None:
    assert _KEY.startswith("fix_record_parse_header_test_empty_header_") and len(_KEY) <= 64
    # Another session's record of the same definitions, worded and ordered differently.
    again = "A None header value crashed. Fixed in `test_empty_header` and `parse_header` in http/parse.py"
    assert fix_record.record_key(again) == _KEY
    assert fix_record.record_key("Fixed in `parse_header` in http/parse.py.") != _KEY
    # Two long lists that differ past what the key has room for.
    long = "Fixed in `RequestHeaderParser.parse_continuation_line` and `RequestHeaderParser.%s`."
    a, b = fix_record.record_key(long % "parse_folded"), fix_record.record_key(long % "parse_whole")
    assert a != b and len(a) <= 64 and a[:-9] == b[:-9]


def test_one_record_per_session_and_it_is_the_last() -> None:
    first = _record(
        "`parse_header` in http/parse.py returned None. Fixed in `parse_header` in http/parse.py."
    )
    kept, dropped = fix_record.settle([first, _record()], _ACTIVITY)
    assert [f["key"] for f in kept] == [_KEY]
    assert [f["_fix_record"] for f in dropped] == ["a later record is kept"]


def test_the_rules_are_in_the_prompt_only_of_a_session_that_made_a_tested_change() -> None:
    plain = _extraction_base_prompt(False, coding_session=True)
    asked = _extraction_base_prompt(False, coding_session=True, fix_record=True)
    assert plain == _CODING_SESSION_SYSTEM_PROMPT and "FIX RECORD" not in plain
    assert asked.replace(_FIX_RECORD_RULES, "") == plain
    assert asked.index(_FIX_RECORD_RULES) < asked.index("EXISTING MEMORIES")
    assert '"fix-record"' in _FIX_RECORD_RULES and "the server appends" in _FIX_RECORD_RULES
    # The schema stays the last section, which is what a sweep's prompt takes.
    assert slim_sweep_system_prompt(asked) == slim_sweep_system_prompt(plain)
    # A conversation is never asked for one.
    assert "FIX RECORD" not in _extraction_base_prompt(False, fix_record=True)


def _capture(session_id: str = "s") -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        session_id=session_id,
        messages=[
            {"role": "user", "content": "An empty header value crashes request construction."},
            {"role": "assistant", "content": _CAUSE + " All tests pass."},
        ],
        extra_tags=["source:claude-code", "repo:r1"],
    )


_REPLY = json.dumps(
    {
        "facts": [
            _record(
                entities=["parse_header", "request.__init__"],
                relations=[
                    {"s": "request.__init__", "v": "indexes_result_of", "o": "parse_header"}
                ],
                source_message_indices=[1],
            )
        ]
    }
)


async def _extracted(
    monkeypatch: pytest.MonkeyPatch,
    steps: list[dict[str, Any]],
    *,
    stored: str = "",
    session_id: str = "s",
) -> tuple[pipeline_state.WorkflowState, ScriptedLLM, list[str]]:
    llm = ScriptedLLM([_REPLY])
    reinforced: list[str] = []

    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return steps

    async def _stored(state: pipeline_state.WorkflowState, key: str) -> str:
        return stored

    async def _reinforce(state: pipeline_state.WorkflowState, memory_ids: list[str]) -> None:
        reinforced.extend(memory_ids)

    async def _inherit(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    monkeypatch.setattr(fix_records, "_recorded_elsewhere", _stored)
    monkeypatch.setattr(pipeline, "_reinforce_restated", _reinforce)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _inherit)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    state = await pipeline._REGISTRY["loom.llm_extract"](_capture(session_id), {})
    return state, llm, reinforced


@pytest.mark.asyncio
async def test_a_capture_of_a_tested_change_writes_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm, reinforced = await _extracted(monkeypatch, [_edit(), _run(_PASS)])
    assert "FIX RECORD" in llm.calls[0].system and len(llm.calls) == 1
    (record,) = state.extracted_facts
    assert record["key"] == _KEY
    assert record["value"].endswith(f"Tests passed after the change: `{_RUN}`.")
    assert record["files"] == ["http/request.py", "http/parse.py"] and reinforced == []
    # The steps that follow keep it.
    for step in (
        "loom.drop_session_echoes",
        "loom.drop_activity_narration",
        "loom.drop_non_durable",
    ):
        state = await pipeline._REGISTRY[step](state, {})
    assert [f["key"] for f in state.extracted_facts] == [record["key"]]


@pytest.mark.parametrize("steps", [[], [_run(_PASS)], [_edit(), _run("1 failed in 0.02s")]])
@pytest.mark.asyncio
async def test_a_capture_without_a_tested_change_is_not_asked_and_writes_none(
    monkeypatch: pytest.MonkeyPatch, steps: list[dict[str, Any]]
) -> None:
    # The extractor returns a record all the same: it is not written.
    state, llm, _ = await _extracted(monkeypatch, steps)
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT
    assert state.extracted_facts == []


@pytest.mark.asyncio
async def test_a_capture_that_names_no_session_reads_no_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm, _ = await _extracted(monkeypatch, [_edit(), _run(_PASS)], session_id="-")
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT and state.extracted_facts == []


@pytest.mark.asyncio
async def test_the_activity_is_read_from_the_sessions_own_observations_in_write_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: dict[str, Any] = {}

    async def _rows(identity: Any, **kw: Any) -> list[SimpleNamespace]:
        asked.update(kw, identity=identity)
        # Newest first, as the list reads them, and one row that is not a step.
        return [
            SimpleNamespace(value=_run(_PASS), version=3),
            SimpleNamespace(value="a string value", version=2),
            SimpleNamespace(value=_edit(), version=1),
        ]

    monkeypatch.setattr(fix_records, "session_steps", _SESSION_STEPS)
    monkeypatch.setattr(fix_records.memory_repo, "list_by_namespace", _rows)
    assert await fix_records.activity_of(_capture("s-1")) == _ACTIVITY
    identity = asked["identity"]
    assert (identity.org, identity.namespace, identity.agent, identity.session_id) == (
        "o",
        "n",
        "a",
        "s-1",
    )
    assert asked["key_prefix"] == "obs:s-1:" and asked["memory_type"] == "episodic"
    assert asked["exclude_high_sensitivity"] is True and asked["limit"] == 400


@pytest.mark.asyncio
async def test_unreadable_observations_write_no_record(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        raise ConnectionError("store")

    monkeypatch.setattr(fix_records, "session_steps", _down)
    assert await fix_records.activity_of(_capture()) is None


@pytest.mark.asyncio
async def test_definitions_another_session_recorded_are_reinforced_not_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _, reinforced = await _extracted(monkeypatch, [_edit(), _run(_PASS)], stored="m-1")
    assert state.extracted_facts == [] and reinforced == ["m-1"]


@pytest.mark.asyncio
async def test_the_verifier_is_not_shown_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = {"verdicts": [{"i": 0, "keep": False, "why": "reports an edit"}]}
    llm = ScriptedLLM([json.dumps(verdicts)])

    async def _no_neighbours(state: pipeline_state.WorkflowState, facts: list[Any]) -> list[Any]:
        return []

    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    monkeypatch.setattr(pipeline, "_stored_neighbours", _no_neighbours)
    # A capture that holds the record alone makes no verifier call.
    state = _capture()
    state.extracted_facts = [_record()]
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert state.extracted_facts == [_record()] and llm.calls == []
    # Beside another fact, only that fact is judged, and the record is kept.
    state.extracted_facts = [_record(), {"key": "k", "value": "Tests were run.", "tags": []}]
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert state.extracted_facts == [_record()] and len(llm.calls) == 1
    assert "Tests were run." in llm.calls[0].user and "Fixed in" not in llm.calls[0].user
