"""A coding session that changed code and saw its tests pass leaves one fix record:
what its tool observations must show, what the extractor is asked for, and what the
record is checked against before it is written."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.api.models_observe import ObserveRecordInput
from server.memory.app import extraction_queue, fix_records, observe, pipeline, pipeline_state
from server.memory.app.extract.prompts import _extraction_base_prompt
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.app.trajectory_notes import TRAJECTORY_EXTRACTION_INSTRUCTIONS
from server.memory.domain import durable_facts, fact_quality, fix_record
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_SYSTEM_PROMPT,
    _FIX_RECORD_RULES,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.llm_fake import ScriptedLLM

# The read itself: the unit suite replaces it with a session that made no tool call.
_SESSION_STEPS = fix_records.session_steps
_FILE = "/work/repo/http/parse.py"
_RUN = "pytest tests/test_parse.py -q 2>&1 | tail -5"
_WRONG = (
    "`Request.__init__` in http/request.py indexed the result of `parse_header` in "
    "http/parse.py without a None check, so a None from `parse_header` crashed request "
    "construction."
)
_CAUSE = f"{_WRONG} Fixed in `parse_header` in http/parse.py and `test_empty_header`."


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


def _shell(command: list[str], output: str, *, key: str = "command") -> dict[str, Any]:
    """A command step of a shell tool whose input names the command as an argv array."""
    asked = json.dumps({key: command, "workdir": "/work/repo"})
    narrative = (
        f"[command_run] tool=shell\ninput: {asked}\noutput: {json.dumps({'output': output})}"
    )
    return {"kind": "command_run", "tool_name": "shell", "narrative": narrative}


_PASS = "..\n2 passed in 0.03s"
_FAIL = "F.\n1 failed, 1 passed in 0.04s"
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
        # A line for one test, package or file is no summary of the run, whatever hides
        # the exit status and the failure.
        [
            _edit(),
            _run(
                "TAP version 13\nok 1 - adds\nnot ok 2 - subtracts", "node --test 2>&1 | head -40"
            ),
        ],
        [_edit(), _run("ok 1 - adds\nok 2 - subtracts", "node --test 2>&1 | head -2")],
        [_edit(), _run("ok  \tpkg/a\t0.2s\n--- FAIL: TestB (0.00s)", "go test ./... || true")],
        [_edit(), _run("ok  \tpkg/a\t0.2s\n" * 60 + "FAIL\tpkg/b", "go test ./... || true")],
        [
            _edit(),
            _run(
                "PASS src/a.test.js\n" + "  ✓ adds\n" * 90 + "FAIL src/b.test.js",
                "npx jest; echo done",
            ),
        ],
        # One test binary passed, and the output is cut before the next one's result.
        [
            _edit(),
            _run(
                "test result: ok. 3 passed; 0 failed\n" + "." * 900 + "\ntest result: FAILED",
                "cargo test || true",
            ),
        ],
        # The first command's summary is ahead of the cut, the second one's result past it.
        [
            _edit(),
            _run(
                "..\n2 passed in 0.03s\nF\n=== FAILURES ===\n"
                + "E   assert 1 == 2\n" * 60
                + "1 failed in 0.10s",
                "pytest tests/a.py -q && pytest tests/b.py -q",
            ),
        ],
        [
            _edit(),
            _run(
                "Ran 3 tests in 0.01s\n\nOK\n" + "." * 900 + "\nFAILED (failures=1)",
                "python -m unittest tests.a; python -m unittest tests.b",
            ),
        ],
        # a step kept without its content names no file
        [{"kind": "file_edit", "narrative": "[file_edit] tool=x", "file_paths": []}, _run(_PASS)],
        # The last run failed, and its runner is the first word of a quoted script or of
        # an argv array's.
        [_edit(), _run(_PASS), _run(_FAIL, 'bash -lc "pytest -q"')],
        [_edit(), _run(_PASS), _run(_FAIL, "sh -c 'pytest tests'")],
        [_edit(), _run(_PASS), _shell(["bash", "-lc", "pytest -q"], _FAIL)],
        [_edit(), _run(_PASS), _shell(["pytest", "-q"], _FAIL, key="cmd")],
        # The only passing command writes its test file and names no runner outside it.
        [_edit(), _run(_PASS, "python - <<'PY'\nimport pytest\npytest.main(['-q'])\nPY")],
    ],
)
def test_no_activity_without_an_edit_and_a_pass_seen_after_it(steps: list[dict[str, Any]]) -> None:
    assert fix_record.session_activity(steps) is None


@pytest.mark.parametrize(
    ("stdout", "command"),
    [
        ("===== 2 passed, 1 warning in 0.03s =====", "pytest tests -q"),
        (
            "Ran 124 tests in 0.718s\n\nOK (skipped=1)\nDestroying test database",
            "python runtests.py",
        ),
        ("# tests 2\n# pass 2\n# fail 0", "node --test"),
        ("Tests:       1 skipped, 2 passed, 3 total\nTime:        1.2 s", "npx jest"),
        ("3 examples, 0 failures", "bundle exec rspec"),
        ("running 3 tests\ntest result: ok. 3 passed; 0 failed; 0 ignored", "cargo test"),
        ("  3 passing (12ms)", "npx mocha"),
    ],
)
def test_the_closing_summary_of_a_clean_run_is_a_pass(stdout: str, command: str) -> None:
    assert fix_record.session_activity([_edit(), _run(stdout, command)]) == fix_record.Activity(
        edited=(_FILE,), commands=(command,)
    )


@pytest.mark.parametrize(
    ("step", "listed"),
    [
        # An argv array is the command it runs, without the shell that wraps it.
        (
            _shell(["bash", "-lc", "cd /work/repo && pytest -q"], _PASS),
            "cd /work/repo && pytest -q",
        ),
        (_shell(["/bin/zsh", "-c", "pytest -q"], _PASS), "pytest -q"),
        (_shell(["pytest", "tests/test_parse.py", "-q"], _PASS, key="cmd"), _RUN.split(" 2>")[0]),
        # A quoted script is listed as the session ran it.
        (_run(_PASS, 'bash -lc "pytest -q"'), 'bash -lc "pytest -q"'),
        # Of several lines, the ones that run tests: never the file a command writes.
        (
            _run(
                _PASS,
                "cat > tests/test_t.py <<'EOF'\nimport pytest\n\ndef test_x():\n"
                "    assert parse('') == ()\nEOF\npytest tests/test_t.py -q",
            ),
            "pytest tests/test_t.py -q",
        ),
        (_run(_PASS, "cd /work/repo\npytest tests \\\n  -q"), "pytest tests -q"),
    ],
)
def test_a_test_command_is_listed_as_the_command_that_ran_the_tests(
    step: dict[str, Any], listed: str
) -> None:
    assert fix_record.session_activity([_edit(), step]) == fix_record.Activity(
        edited=(_FILE,), commands=(listed,)
    )


def test_an_argv_array_cut_inside_its_script_is_still_read() -> None:
    asked = json.dumps({"command": ["bash", "-lc", "pytest -q " + "tests/a.py " * 90]})
    narrative = f"[command_run] tool=shell\ninput: {asked[:786]}\n…[truncated]\noutput: {_FAIL}"
    failing = {"kind": "command_run", "narrative": narrative}
    assert fix_record.session_activity([_edit(), _run(_PASS), failing]) is None


def test_an_output_the_server_cut_is_read_for_its_summary_after_the_cut() -> None:
    """The server keeps the start and the end of an output it cuts: the summary that
    closes the last command is in the end."""
    command = "pytest tests/a.py -q && pytest tests/b.py -q"

    def stored(output: str) -> dict[str, Any]:
        narrative = observe._build_narrative(
            tool_name="shell",
            kind="command_run",
            tool_input=command,
            tool_output=output,
            error=None,
        )
        assert "chars elided]" in narrative and "2 passed in 0.03s" in narrative
        return {"kind": "command_run", "narrative": narrative}

    first = "..\n2 passed in 0.03s\n" + "." * 900
    steps = [_edit(), stored(first + "\n900 passed in 4.1s")]
    assert fix_record.session_activity(steps) == fix_record.Activity((_FILE,), (command,))
    # Nothing after the cut closes the run, or what does is a failure.
    assert fix_record.session_activity([_edit(), stored(first + "\n" + "." * 300)]) is None
    failing = [_edit(), stored(first + "\n1 failed, 899 passed in 4.1s")]
    assert fix_record.session_activity(failing) is None


def test_the_edited_file_is_the_one_the_tool_was_given() -> None:
    # `observe.record` also lists the paths an edit's text quotes.
    quoting = {**_edit(), "file_paths": [_FILE, "http/request.py"]}
    activity = fix_record.session_activity([quoting, _run(_PASS)])
    assert activity is not None and activity.edited == (_FILE,)
    # A tool that names its file under another key: the first path, the caller's own.
    patch = {
        "kind": "file_edit",
        "narrative": '[file_edit] tool=apply_patch\ninput: {"input":"*** Begin Patch"}',
        "file_paths": ["http/parse.py", "http/request.py"],
    }
    activity = fix_record.session_activity([patch, _run(_PASS)])
    assert activity is not None and activity.edited == ("http/parse.py",)
    # A record that names only a quoted file is not this session's.
    quoted = "`a` in http/request.py dropped a row. Fixed in `a` in http/request.py."
    _, dropped = fix_record.settle([_record(quoted)], activity)
    assert [f["_fix_record"] for f in dropped] == ["names no edited file"]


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


_TEMPLATE = fix_record.Activity(edited=("/work/repo/views/home.tmplx",), commands=(_RUN,))


@pytest.mark.parametrize(
    ("value", "activity", "why", "cause"),
    [
        (_CAUSE, None, "no edit with a passing test run", _WRONG),
        (_CAUSE + "\n```\nreturn ()\n```", _ACTIVITY, "patch text", _WRONG),
        (_CAUSE + "\n-    return None\n+    return ()", _ACTIVITY, "patch text", _WRONG),
        # a list of the definitions, one to a line
        (
            f"{_WRONG}\nFixed in:\n- `parse_header` in http/parse.py",
            _ACTIVITY,
            "patch text",
            _WRONG,
        ),
        (
            "`a` in src/a.py dropped a row. Fixed in `a` in src/a.py.",
            _ACTIVITY,
            "names no edited file",
            "`a` in src/a.py dropped a row.",
        ),
        # a file of a kind the file detection does not know
        (
            "`render` in views/home.tmplx kept a stale title; fixed in `render` in views/home.tmplx.",
            _TEMPLATE,
            "names no edited file",
            "`render` in views/home.tmplx kept a stale title",
        ),
        # the definition is not written as code
        (
            "The header parser crashed. Fixed in parse_header in http/parse.py.",
            _ACTIVITY,
            "names no definition",
            "The header parser crashed.",
        ),
    ],
)
def test_a_record_the_session_does_not_bear_out_is_left_out_and_its_cause_kept(
    value: str, activity: fix_record.Activity | None, why: str, cause: str
) -> None:
    kept, dropped = fix_record.settle([_record(value, key="request_init_none_header")], activity)
    assert [f["_fix_record"] for f in dropped] == [why]
    # The cause is an ordinary fact under the extractor's key, for the verifier to judge.
    assert kept == [{"key": "request_init_none_header", "value": cause, "tags": ["code"]}]


def test_a_record_that_states_no_cause_leaves_nothing() -> None:
    kept, dropped = fix_record.settle([_record("Fixed in `parse_header` in http/parse.py.")], None)
    assert kept == [] and len(dropped) == 1


@pytest.mark.parametrize(
    "value",
    [
        # the patch text is in the cause
        "`f` in http/parse.py returned None:\n```\nreturn None\n```\nFixed in `f` in http/parse.py.",
        "`f` in http/parse.py returned None:\n-    return None\nFixed in `f` in http/parse.py.",
        # no "Fixed in": the whole value is the cause
        "`f` in http/parse.py returned None:\n```\nreturn None\n```",
    ],
)
def test_a_cause_that_holds_patch_text_is_not_kept(value: str) -> None:
    kept, dropped = fix_record.settle([_record(value, key="k")], _ACTIVITY)
    assert kept == [] and [f["_fix_record"] for f in dropped] == ["patch text"]


def test_an_edit_the_tool_named_with_backslashes_is_the_file_the_record_names() -> None:
    windows = fix_record.Activity(edited=("C:\\repo\\http\\parse.py",), commands=(_RUN,))
    kept, dropped = fix_record.settle([_record()], windows)
    assert [f["key"] for f in kept] == [_KEY] and dropped == []


def test_the_key_is_the_definitions_one_session_fixed_whatever_the_wording() -> None:
    assert _KEY.startswith("fix_record_parse_header_test_empty_header_") and len(_KEY) <= 64
    # The session's record of the same definitions, worded and ordered differently.
    again = "A None header value crashed. Fixed in `test_empty_header` and `parse_header` in http/parse.py"
    assert fix_record.record_key(again) == _KEY
    assert fix_record.record_key("Fixed in `parse_header` in http/parse.py.") != _KEY
    # A cause that holds the phrase does not move the clause: its names are not the key's.
    regression = "A regression of the bug fixed in `load_rows` in db/rows.py. " + again
    assert fix_record.record_key(regression) == _KEY
    # One name in two files, and in two repositories, is two records.
    one = "Fixed in `Reader.__init__` in a/x.py."
    assert fix_record.record_key(one) != fix_record.record_key(one.replace("a/x.py", "b/y.py"))
    in_r1 = fix_record.record_key(one, ["repo:r1"])
    assert in_r1 != fix_record.record_key(one, ["repo:r2"]) and in_r1 != fix_record.record_key(one)
    assert in_r1[:-9] == fix_record.record_key(one)[:-9] and len(in_r1) <= 64
    # Two sessions that fixed the same definitions recorded two fixes.
    by_s1 = fix_record.record_key(one, ["repo:r1"], "s-1")
    assert by_s1 not in (in_r1, fix_record.record_key(one, ["repo:r1"], "s-2"))
    assert by_s1[:-9] == in_r1[:-9] and by_s1 == fix_record.record_key(one, ["repo:r1"], "s-1")
    # Two long lists that differ past what the key has room for.
    long = "Fixed in `RequestHeaderParser.parse_continuation_line` and `RequestHeaderParser.%s`."
    a, b = fix_record.record_key(long % "parse_folded"), fix_record.record_key(long % "parse_whole")
    assert a != b and len(a) <= 64 and a[:-9] == b[:-9]


def test_the_names_the_link_pass_holds_back_are_the_definitions_after_fixed_in() -> None:
    # `Request.__init__` is the cause's: trunk has it as the record describes it.
    held = fix_record.waiting_names(["Fix-Record", "code"], _CAUSE)
    assert held == {"parse_header", "test_empty_header"}
    assert fix_record.waiting_names(["code"], _CAUSE) == frozenset()


def test_one_record_per_session_and_it_is_the_last() -> None:
    first = _record(
        "`parse_header` in http/parse.py returned None. Fixed in `parse_header` in http/parse.py."
    )
    kept, dropped = fix_record.settle([first, _record()], _ACTIVITY, ["repo:r1"], "s-1")
    # The earlier one stays as its cause, in its place.
    assert [(f["key"], f["tags"]) for f in kept] == [
        ("fix_record", ["code"]),
        (fix_record.record_key(_CAUSE, ["repo:r1"], "s-1"), ["fix-record", "code"]),
    ]
    assert kept[0]["value"] == "`parse_header` in http/parse.py returned None."
    assert [f["_fix_record"] for f in dropped] == ["a later record is kept"]


def test_the_rules_are_in_the_prompt_only_of_a_session_that_made_a_tested_change() -> None:
    plain = _extraction_base_prompt(False, coding_session=True)
    asked = _extraction_base_prompt(False, coding_session=True, fix_record=True)
    assert plain == _CODING_SESSION_SYSTEM_PROMPT and "FIX RECORD" not in plain
    assert asked.replace(_FIX_RECORD_RULES, "") == plain
    assert asked.index(_FIX_RECORD_RULES) < asked.index("EXISTING MEMORIES")
    assert '"fix-record"' in _FIX_RECORD_RULES and "the server appends" in _FIX_RECORD_RULES
    # The extractor keys it as any fact: a record left out is written under that key.
    assert '"key" as for any other fact' in _FIX_RECORD_RULES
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


def _reply(value: str = _CAUSE) -> str:
    record = _record(
        value,
        key="request_init_none_header",
        entities=["parse_header", "request.__init__"],
        relations=[{"s": "request.__init__", "v": "indexes_result_of", "o": "parse_header"}],
        source_message_indices=[1],
    )
    return json.dumps({"facts": [record]})


# The key of the capture's record: its definitions and file, in its repository and session.
_CAPTURE_KEY = fix_record.record_key(_CAUSE, ["repo:r1"], "s")


async def _extracted(
    monkeypatch: pytest.MonkeyPatch,
    steps: list[dict[str, Any]],
    *,
    reply: str = "",
    session_id: str = "s",
) -> tuple[pipeline_state.WorkflowState, ScriptedLLM]:
    llm = ScriptedLLM([reply or _reply()])

    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return steps

    async def _inherit(org: str, namespace: str) -> None:
        return None

    events: list[dict[str, Any]] = []

    async def _event(**sent: Any) -> None:
        events.append(sent)

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    monkeypatch.setattr("server.memory.store.usage.record_usage_event", _event)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _inherit)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    state = await pipeline._REGISTRY["loom.llm_extract"](_capture(session_id), {})
    # The extract step reads no other session's row and reinforces nothing.
    assert events == []
    return state, llm


@pytest.mark.asyncio
async def test_a_capture_of_a_tested_change_writes_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm = await _extracted(monkeypatch, [_edit(), _run(_PASS)])
    assert "FIX RECORD" in llm.calls[0].system and len(llm.calls) == 1
    (record,) = state.extracted_facts
    assert record["key"] == _CAPTURE_KEY != _KEY
    assert record["value"] == f"{_CAUSE} Tests passed after the change: `{_RUN}`."
    assert record["files"] == ["http/request.py", "http/parse.py"]
    # The steps that follow keep it, up to the write.
    for step in (
        "loom.drop_session_echoes",
        "loom.drop_activity_narration",
        "loom.drop_non_durable",
        "loom.verify_durable",
        "loom.hash_dedup",
    ):
        state = await pipeline._REGISTRY[step](state, {})
    assert [f["key"] for f in state.extracted_facts] == [record["key"]]


@pytest.mark.parametrize("steps", [[], [_run(_PASS)], [_edit(), _run("1 failed in 0.02s")]])
@pytest.mark.asyncio
async def test_a_capture_without_a_tested_change_is_not_asked_and_writes_no_record(
    monkeypatch: pytest.MonkeyPatch, steps: list[dict[str, Any]]
) -> None:
    # The extractor returns a record all the same: its cause is a fact like any other.
    state, llm = await _extracted(monkeypatch, steps)
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT
    assert [(f["key"], f["value"], f["tags"]) for f in state.extracted_facts] == [
        ("request_init_none_header", _WRONG, ["code"])
    ]


@pytest.mark.asyncio
async def test_a_capture_that_names_no_session_reads_no_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm = await _extracted(monkeypatch, [_edit(), _run(_PASS)], session_id="-")
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT
    assert [f["value"] for f in state.extracted_facts] == [_WRONG]


def _row(value: Any, version: int, created: int, called: int | None = None) -> SimpleNamespace:
    """A stored step: the second it arrived in, and the one its client saw the call in."""
    at = datetime(2024, 1, 1, 0, 0, created)
    return SimpleNamespace(
        value=value,
        version=version,
        created_at=at,
        valid_at=None if called is None else at.replace(second=called),
    )


@pytest.mark.parametrize(
    "rows",
    [
        # Newest first, as the list reads them, and one row that is not a step. The
        # edit was rewritten since (`observe.crystallize`), so its version is the latest.
        [_row(_run(_PASS), 3, 9), _row("a string", 2, 5), _row(_edit(), 7, 5)]
        + [_row(_run("1 failed"), 1, 5)],
        # The failing run was called before the edit and arrived after the passing one.
        [_row(_run("1 failed"), 4, 12, 4), _row(_run(_PASS), 3, 10, 9), _row(_edit(), 2, 6, 5)],
    ],
)
@pytest.mark.asyncio
async def test_the_activity_is_read_from_the_sessions_own_observations_in_call_order(
    monkeypatch: pytest.MonkeyPatch, rows: list[SimpleNamespace]
) -> None:
    asked: dict[str, Any] = {}

    async def _rows(identity: Any, **kw: Any) -> list[SimpleNamespace]:
        asked.update(kw, identity=identity)
        return rows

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
async def test_the_cause_of_a_record_that_is_refused_is_extracted_and_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = f"{_WRONG}\nFixed in:\n- `parse_header` in http/parse.py\n- `test_empty_header`"
    state, _ = await _extracted(monkeypatch, [_edit(), _run(_PASS)], reply=_reply(listed))
    (cause,) = state.extracted_facts
    assert (cause["key"], cause["value"], cause["tags"]) == (
        "request_init_none_header",
        _WRONG,
        ["code"],
    )
    # No longer a record, so the verifier is shown it.
    llm = ScriptedLLM([json.dumps({"verdicts": [{"i": 0, "keep": True, "why": "a cause"}]})])

    async def _no_neighbours(state: pipeline_state.WorkflowState, facts: list[Any]) -> list[Any]:
        return []

    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    monkeypatch.setattr(pipeline, "_stored_neighbours", _no_neighbours)
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert [f["value"] for f in state.extracted_facts] == [_WRONG]
    assert len(llm.calls) == 1 and "crashed request construction" in llm.calls[0].user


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
    # A trajectory replay settles no record: a fact it tags as one is judged like any.
    replay = _capture()
    replay.extra_tags = ["repo:r1"]
    replay.extraction_instructions = TRAJECTORY_EXTRACTION_INSTRUCTIONS
    replay.extracted_facts = [_record()]
    llm.replies.append(json.dumps(verdicts))
    replay = await pipeline._REGISTRY["loom.verify_durable"](replay, {})
    assert replay.extracted_facts == [] and "Fixed in" in llm.calls[1].user


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_replayed_capture_reads_the_observations_its_session_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both bodies as a plugin sends them, neither naming a user: each tool call stored
    by `observe.record` in the real table, and the session's deferred capture run by
    the queue's replay, which reads them under its own identity and read scope."""
    import server.identity.app.namespace_ontology as ontology
    import server.memory.app.extract.handler as handler
    from server.memory.app import extraction_policy

    ch = KeptCH(tmp_path, ddl("memory"))

    async def _insert(rows: list[dict[str, Any]], **_: Any) -> None:
        await ch.insert("loom.memory", [dict(r) for r in rows])

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_rows(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _no_policy(org: str, namespace: str) -> str:
        return ""

    async def _no_ontology(org: str, namespace: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(observe, "insert_memory_versions", _insert)
    monkeypatch.setattr(observe, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", _none)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr(fix_records, "session_steps", _SESSION_STEPS)
    who = {"org": "o", "namespace": "n", "agent": "claude-code"}

    def call(
        tool: str, asked: dict[str, Any], shown: dict[str, Any], second: int, session: str = "s-1"
    ) -> ObserveRecordInput:
        return ObserveRecordInput(
            **who,
            session_id=session,
            tool_name=tool,
            tool_input=json.dumps(asked),
            tool_output=json.dumps(shown),
            file_paths=[asked["file_path"]] if "file_path" in asked else [],
            observed_at=f"2024-01-01T10:00:{second:02d}.250Z",
        )

    edit = call(
        "Edit",
        {"file_path": _FILE, "old_string": "return None", "new_string": "return ()  # http/a.py"},
        {"filePath": _FILE},
        3,
    )
    failed = call("Bash", {"command": _RUN}, {"stdout": "F.\n1 failed, 1 passed in 0.04s"}, 1)
    passed = call("Bash", {"command": _RUN}, {"stdout": _PASS, "stderr": ""}, 5)
    later = call("Bash", {"command": _RUN}, {"stdout": "F\n1 failed in 0.02s"}, 9, "s-2")
    # They arrive in another order than the calls were made in, beside another session's.
    stored = [await observe.handle_observe_record(sent) for sent in (edit, passed, later, failed)]
    # The edit's text quotes a path, which the stored step lists beside the edited one.
    assert stored[0].file_paths == [_FILE, "http/a.py"]

    seen: list[Any] = []

    async def _pipeline(steps: Any, state: pipeline_state.WorkflowState) -> Any:
        seen.append((state.user_id, await fix_records.activity_of(state)))
        return state

    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr(extraction_policy, "effective", _no_policy)
    monkeypatch.setattr(pipeline, "run_pipeline", _pipeline)
    monkeypatch.setattr(ontology, "load_namespace_ontology", _no_ontology)
    monkeypatch.setattr(handler, "_write_source_evidence", _no_rows)
    for write in ("_link_written_memories_to_evidence", "write_memory_chunks"):
        monkeypatch.setattr(handler, write, _none)
    monkeypatch.setattr(handler, "_write_session_summary", _none)
    capture = MemorySetFromMessagesInput(
        **who,
        session_id="s-1",
        messages=[
            {"role": "user", "content": "An empty header value crashes request construction."},
            {"role": "assistant", "content": _CAUSE + " All tests pass."},
        ],
        extra_tags=["source:claude-code", "repo:r1"],
        defer=True,
    )
    payload, _, _ = extraction_queue.payload_for(
        capture, scope=WHOLE_NAMESPACE, enqueued_by="process:sa:t:writer"
    )
    await extraction_queue.replay_row({"org": "o", "namespace": "n", "payload": payload})
    assert seen == [("-", _ACTIVITY)]
