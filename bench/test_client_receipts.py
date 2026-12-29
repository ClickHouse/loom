"""Native JSONL event fixtures, with a temporary benchmark checkout and no client process."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bench.client_receipts import MixedSessions, collect
from bench.client_spans import Row

SOURCE = "one\nδ-private\nthree\n"
PATH = "fixture-private.py"
READ = "mcp__loom__loom_code_read"
INIT = {
    "type": "system",
    "subtype": "init",
    "session_id": "private",
    "tools": [READ, "Read"],
    "plugins": [],
}
MESSAGE = {
    "type": "assistant",
    "message": {"id": "msg", "content": [{"type": "text", "text": "private"}]},
}
END: Row = {
    "type": "result",
    "total_cost_usd": 0.2,
    "duration_ms": 1500,
    "usage": {
        "input_tokens": 12,
        "cache_creation_input_tokens": 2,
        "cache_read_input_tokens": 100,
        "output_tokens": 33,
    },
}
START = [{"type": "thread.started", "thread_id": "private"}, {"type": "turn.started"}]
DONE = {
    "type": "turn.completed",
    "usage": {
        "input_tokens": 90,
        "cached_input_tokens": 77,
        "output_tokens": 15,
        "reasoning_output_tokens": 11,
    },
}


@pytest.fixture()
def context(tmp_path: Path) -> Row:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=tmp_path,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()

    git("init", "-q")
    (tmp_path / PATH).write_text(SOURCE)
    (tmp_path / "twin.py").write_text(SOURCE)
    (tmp_path / "indent.py").write_text("    w = 1\n")
    (tmp_path / "wide.py").write_text("x" * 200 + "\n" + "x" * 201 + "\n")
    (tmp_path / "bare.py").write_text("one")
    (tmp_path / "blank.py").write_text("one\n\n")
    (tmp_path / "empty.py").write_text("")
    git("add", ".")
    revision = git("commit-tree", git("write-tree"), "-m", "fixture")
    git("update-ref", "HEAD", revision)
    return {
        "task": "a",
        "revision": revision,
        "arm": "C",
        "model": "m",
        "client": "c",
        "version": "1",
        "instructions": "i",
        "oracle": "o",
        "cache_policy": "isolated",
        "repetition": 1,
        "resolved": False,
        "long": False,
        "multi_file": False,
        "prompt": "private",
        "rereads": 99,
        "dollars": 99,
    }


def stream(*rows: Row) -> list[bytes]:
    return [(json.dumps(row) + "\n").encode() for row in rows]


def answer(context: Row) -> str:
    return json.dumps(
        {
            "as_of": {"commit": context["revision"][:9]},
            "results": [
                {
                    "path": PATH,
                    "indexed_commit": context["revision"],
                    "start_line": 1,
                    "end_line": 3,
                    "status": "partial",
                    "windows": [{"start_line": 1, "end_line": 2, "text": "one\nδ-private\n"}],
                }
            ],
        }
    )


def call(key: str, name: str, content: str, /, **args: object) -> list[Row]:
    use = {"type": "tool_use", "id": key, "name": name, "input": args}
    result = {"type": "tool_result", "tool_use_id": key, "content": content}
    return [
        {"type": "assistant", "message": {"id": "request-" + key, "content": [use]}},
        {"type": "user", "message": {"content": [result]}},
    ]


def test_receipt_cli_keeps_failed_no_call_pointer_session(tmp_path: Path, context: Row) -> None:
    control = tmp_path / "context.json"
    control.write_text(json.dumps(context))
    hook = {
        "type": "system",
        "subtype": "hook_response",
        "hook_event": "UserPromptSubmit",
        "exit_code": 0,
        "stdout": json.dumps(
            {
                "hookSpecificOutput": {
                    "additionalContext": "Loom index pointers for this prompt, candidates:\n"
                    "- private.py:1-7 foo\n"
                    "- another.py:4\nCause: private"
                }
            }
        ),
    }
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "bench.client_receipts",
            "stream-json",
            str(control),
            str(tmp_path),
            "--include-hook-events",
        ],
        input=b"".join(stream(INIT, hook, MESSAGE, MESSAGE, END)),
        capture_output=True,
        check=True,
    )
    assert b"private" not in run.stdout + run.stderr
    row = json.loads(run.stdout)
    assert row["stream_complete"] and row["resolved"] is False
    assert row["tool_calls"] == {} and row["rereads"] == 0
    assert row["listed"] == [READ, "Read"] and row["plugins"] == []
    assert row["hooks"] == ["pointer"] and row["pointers_delivered"] == 2
    assert row["wall_seconds"] == 1.5 and row["answered_requests"] == 1
    assert row["dollars"] == 0.2 and row["server_dollars"] is None
    for key, value in END["usage"].items():
        assert row[key] == value


def test_windows_and_real_numbered_reads_respect_resets(tmp_path: Path, context: Row) -> None:
    rows = stream(
        INIT,
        *call("1", READ, answer(context)),
        *call("2", "Read", "3→three", file_path=PATH, offset=1, limit=2),
        *call("3", "Read", "2→δ-private", file_path="twin.py"),
        *call("4", "Read", "  2\tδ-private\n3\tthree", file_path=str(tmp_path / PATH)),
        {"type": "system", "subtype": "compact_boundary"},
        *call("5", "Read", "1→one", file_path=PATH),
        *call("6", READ, answer(context)),
        *call("7", "Edit", "private"),
        *call("8", "Read", "1→one", file_path=PATH),
        END,
    )
    row = collect(rows, context, tmp_path, codex=False)
    assert row["stream_complete"] and row["rereads"] == 1
    assert row["spans"][0]["end"] == 2 and row["spans"][1]["start"] == 3
    assert row["spans"].count({"kind": "reset"}) == 2
    assert row["hooks"] is None and row["pointers_delivered"] is None
    assert "private" not in json.dumps(row)


def test_native_read_terminal_row_has_no_source_coordinate(tmp_path: Path, context: Row) -> None:
    from bench.code_clients import Location
    from bench.code_launch import Observed

    for line in (1, 2):
        observed = Observed(tmp_path, context, Location(path="indent.py", line=line))
        observed.result("Read", {"file_path": "indent.py"}, "1\t    w = 1\n2\t")
        assert observed.unknown == 0
        assert observed.events[0]["start"] == observed.events[0]["end"] == 1
        assert (observed.first is not None) == (line == 1)


def test_terminal_row_preserves_real_blanks_and_overlap(tmp_path: Path, context: Row) -> None:
    events = [
        *call("a", READ, answer(context)),
        *call("b", "Read", "2\tδ-private\n3\tthree\n4\t", file_path=PATH),
        *call("c", "Read", "1\tone\n2\t", file_path="blank.py"),
        *call("d", "Read", "2\t\n3\t", file_path="blank.py"),
        *call("e", "Read", "1\tone", file_path="bare.py"),
    ]
    row = collect(stream(INIT, *events, END), context, tmp_path, codex=False)
    assert row["rereads"] == 1
    assert [(e["start"], e["end"]) for e in row["spans"][1:]] == [(2, 3), (1, 2), (2, 2), (1, 1)]
    assert navigation_run(tmp_path, *events, END)["overlap"] == {"Read": 1, "Grep": 0}


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("bare.py", "1\tone\n2\t"),
        ("empty.py", "1\t"),
        (PATH, "4\t"),
        (PATH, "3\tthree\n4\t\n5\t"),
        (PATH, "3\tthree\n5\t"),
        (PATH, "3\tthree\n4\t "),
        (PATH, "2\tδ-private\n3\t"),
        (PATH, "3\tthree\r\n4\t"),
        ("indent.py", "1\tw = 1\n2\t"),
    ],
)
def test_native_read_needs_exact_source_through_eof(
    tmp_path: Path, context: Row, path: str, content: str
) -> None:
    report = navigation_run(tmp_path, *call("a", "Read", content, file_path=path), END)
    assert not report["verified"] and report["overlap"] is None


def test_only_native_read_can_add_a_terminal_row(tmp_path: Path, context: Row) -> None:
    forged = json.loads(answer(context))
    forged["results"][0]["windows"] = [{"start_line": 3, "end_line": 4, "text": "three\n\n"}]
    for events in (
        call("a", READ, json.dumps(forged)),
        call("b", "Bash", "three\n\n", command=f"sed -n 3,4p {PATH}"),
        call("c", "Grep", f"{PATH}:3:three\n{PATH}:4:", output_mode="content"),
    ):
        assert navigation_run(tmp_path, *events, END)["overlap"] is None


def test_exec_stream_counts_completed_tools_and_separates_cache(
    tmp_path: Path, context: Row
) -> None:
    item = {
        "id": "t",
        "type": "mcp_tool_call",
        "server": "loom",
        "tool": "loom_code_read",
        "arguments": {"secret": "private"},
    }
    result = {"content": [{"type": "text", "text": answer(context)}]}
    command = {
        "type": "command_execution",
        "id": "c",
        "exit_code": 0,
        "command": f"/bin/zsh -lc 'sed -n 2,3p {PATH}'",
        "aggregated_output": "δ-private\nthree\n",
    }
    rows = stream(
        *START,
        {"type": "item.started", "item": item},
        {"type": "item.completed", "item": dict(item, result=result, status="completed")},
        {"type": "item.completed", "item": command},
        DONE,
    )
    row = collect(rows, context, tmp_path, codex=True)
    assert row["stream_complete"] and row["tool_calls"] == {READ: 1, "command_execution": 1}
    assert row["rereads"] == 1 and row["output_tokens"] == 15
    assert row["input_tokens"] == 13 and row["cache_read_input_tokens"] == 77
    for key in ("listed", "plugins", "dollars", "answered_requests", "cache_creation_input_tokens"):
        assert row[key] is None
    assert "private" not in json.dumps(row)


@pytest.mark.parametrize(
    "usage",
    [
        {},
        {"input_tokens": 30},
        {"input_tokens": 0, "cached_input_tokens": 2},
        {"input_tokens": True, "cached_input_tokens": 0},
    ],
)
def test_unknown_cache_is_not_a_zero(tmp_path: Path, context: Row, usage: Row) -> None:
    row = collect(stream(*START, dict(DONE, usage=usage)), context, tmp_path, codex=True)
    assert row["input_tokens"] is None
    assert row["tool_calls"] == {} and row["dollars"] is None


@pytest.mark.parametrize("bad", ["spill", "revision", "window", "external", "dirty"])
def test_incomplete_coverage_keeps_bill(tmp_path: Path, context: Row, bad: str) -> None:
    text = answer(context)
    path = PATH
    if bad == "spill":
        text = "saved to private"
    elif bad == "revision":
        text = text.replace(context["revision"], "b" * 40)
    elif bad == "window":
        text = text.replace("one", "different")
    elif bad == "external":
        path = "../" + PATH
    elif bad == "dirty":
        (tmp_path / PATH).write_text(SOURCE + "more\n")
    rows = stream(INIT, *call("1", READ, text), *call("2", "Read", "1→one", file_path=path), END)
    row = collect(rows, context, tmp_path, codex=False)
    assert row["rereads"] is None and row["unknown_spans"] == 1
    assert row["dollars"] == 0.2


def test_missing_result_bad_line_and_mixed_sessions(tmp_path: Path, context: Row) -> None:
    rows = stream(INIT, call("1", READ, "private")[0], END)
    row = collect(rows, context, tmp_path, codex=False)
    assert not row["stream_complete"] and row["dollars"] == 0.2
    row = collect(stream(INIT, MESSAGE) + [b'{"cut":"\xf0'], context, tmp_path, codex=False)
    assert not row["stream_complete"] and row["dollars"] is None
    assert row["answered_requests"] is None and row["rereads"] is None
    with pytest.raises(MixedSessions):
        collect(stream(INIT, MESSAGE, END, END), context, tmp_path, codex=False)
    with pytest.raises(MixedSessions):
        collect(
            stream(INIT, dict(MESSAGE, session_id="other"), END), context, tmp_path, codex=False
        )
    with pytest.raises(MixedSessions):
        collect(stream(*START, *START, DONE), context, tmp_path, codex=True)


def test_budgeted_edit_uses_verified_window_without_as_of(tmp_path: Path, context: Row) -> None:
    budget = {"indexed_commit": context["revision"], "omitted_lines": [[1, 1], [3, 3]]}
    unit = {
        "path": PATH,
        "start_line": 2,
        "end_line": 2,
        "body": "δ-private\n",
        "granularity": "window",
        "body_hash": "",
    }
    edit = {"definitions": [unit], "edit_budget": budget}

    def collect_edit(payload: Row) -> Row:
        rows = stream(
            INIT,
            *call("1", "loom_code_edit_context", json.dumps(payload)),
            *call("2", "Read", "1→one", file_path=PATH),
            *call("3", "Read", "2→δ-private", file_path=PATH),
            END,
        )
        return collect(rows, context, tmp_path, codex=False)

    row = collect_edit(edit)
    assert row["rereads"] == 1 and row["unknown_spans"] == 0
    assert row["spans"][0]["start"] == row["spans"][0]["end"] == 2
    for bad in (
        dict(edit, as_of={"commit": "c" * 40}),
        dict(edit, edit_budget={"source_unverified": True}),
        dict(edit, edit_budget={"indexed_commit": "e" * 40}),
        dict(edit, definitions=[dict(unit, body="different")]),
        dict(edit, definitions=[dict(unit, namespace="another")]),
        dict(edit, read_sources=[dict(unit, commit="e" * 40)]),
    ):
        assert collect_edit(bad)["rereads"] is None


def test_parallel_read_and_partial_hook_are_unknown(tmp_path: Path, context: Row) -> None:
    started = {"type": "system", "subtype": "hook_started", "hook_id": "h"}
    use, result = call("1", READ, answer(context))
    read, seen = call("2", "Read", "1→one", file_path=PATH)
    rows = stream(INIT, started, use, read, result, seen, END)
    row = collect(rows, context, tmp_path, codex=False, include_hooks=True)
    assert row["rereads"] is None and row["pointers_delivered"] is None
    assert row["dollars"] == 0.2


@pytest.mark.parametrize("codex", [True, False])
def test_failed_shell_may_still_show_source(tmp_path: Path, context: Row, codex: bool) -> None:
    command = f"sed -n 1p {PATH}; false"
    if codex:
        item = dict(
            id="f",
            type="command_execution",
            command=command,
            exit_code=1,
            status="failed",
            aggregated_output="one\n",
        )
        rows = stream(*START, {"type": "item.completed", "item": item}, DONE)
    else:
        use, reply = call("f", "Bash", "one\n", command=command)
        reply["message"]["content"][0]["is_error"] = True
        rows = stream(INIT, *call("1", READ, answer(context)), use, reply, END)
    row = collect(rows, context, tmp_path, codex=codex)
    assert row["rereads"] is None and row["unknown_spans"] == 1
    assert "private" not in json.dumps(row)


@pytest.mark.parametrize(("middle", "count"), [("defaults.ini:0", 3), ("unknown", None)])
def test_pointer_without_a_line_does_not_hide_the_next_pointer(
    tmp_path: Path, context: Row, middle: str, count: int | None
) -> None:
    text = f"Loom index pointers for this prompt, candidates:\n- a:3\n- {middle}\n- b:9 load"
    hook = dict(
        type="system",
        subtype="hook_response",
        hook_event="UserPromptSubmit",
        exit_code=0,
        stdout=json.dumps({"hookSpecificOutput": {"additionalContext": text}}),
    )
    row = collect(
        stream(INIT, hook, MESSAGE, END), context, tmp_path, codex=False, include_hooks=True
    )
    assert row["pointers_delivered"] == count


@pytest.mark.parametrize("via", [True, False])
def test_edit_example_delivery_needs_its_own_file_revision(
    tmp_path: Path, context: Row, via: bool
) -> None:
    span = dict(commit=context["revision"], start_line=2, end_line=2, text="δ-private\n")
    location: Row = {"path": "twin.py", "line": 2}
    example = {"path": PATH, "line": 1, "via": location} if via else location
    answer_row = {
        "definitions": [{"examples": [example]}],
        "edit_budget": {"indexed_commit": context["revision"]},
    }

    def read_after_edit() -> Row:
        rows = stream(
            INIT,
            *call("1", "loom_code_edit_context", json.dumps(answer_row)),
            *call("2", "Read", "2→δ-private", file_path="twin.py"),
            END,
        )
        return collect(rows, context, tmp_path, codex=False)

    assert read_after_edit()["rereads"] == 0
    location["context"] = span
    result = read_after_edit()
    assert result["rereads"] == 1
    assert "private" not in json.dumps(result) and "twin.py" not in json.dumps(result)
    for change in (dict(commit="e" * 40), dict(text="changed"), dict(path=PATH)):
        location["context"] = dict(span, **change)
        assert read_after_edit()["rereads"] is None


@pytest.mark.parametrize(
    ("lines", "count"),
    [
        (["2: δ-private"], 1),
        (["1: one", "3: three"], 0),
        (None, 0),
        (["δ-private"], None),
        (["2: δ"], None),
        (["3: δ-private"], None),
    ],
)
def test_search_counts_only_numbered_lines_matching_the_blob(
    tmp_path: Path, context: Row, lines: list[str] | None, count: int | None
) -> None:
    place: Row = dict(path=PATH, start_line=1, end_line=3)
    if lines is not None:
        place["lines"] = lines
    data = {"as_of": {"commit": context["revision"][:9]}, "results": [place]}
    rows = stream(
        INIT,
        *call("1", "loom_code_search", json.dumps(data)),
        *call("2", "Read", "2→δ-private", file_path=PATH),
        END,
    )
    row = collect(rows, context, tmp_path, codex=False)
    assert row["rereads"] == count
    assert "private" not in json.dumps(row)


def test_only_search_lines_can_drop_indentation(tmp_path: Path, context: Row) -> None:
    place: Row = dict(path="indent.py", start_line=1, end_line=1)

    def read_after(**source: object) -> int | None:
        data = {"as_of": {"commit": context["revision"]}, "results": [dict(place, **source)]}
        rows = stream(
            INIT,
            *call("1", "loom_code_search", json.dumps(data)),
            *call("2", "Read", "1→    w = 1", file_path="indent.py"),
            END,
        )
        rereads = collect(rows, context, tmp_path, codex=False)["rereads"]
        assert rereads is None or type(rereads) is int
        return rereads

    assert read_after(lines=["1: w = 1"]) == 1
    assert read_after(body="w = 1") is None
    assert read_after(lines=["1: w = 1"], start_line=2) is None


@pytest.mark.parametrize(
    ("status", "count"),
    [
        ("out_of_range", 1),
        ("unavailable", 1),
        ("not_indexed", 1),
        ("partial", None),
        ("complete", None),
    ],
)
def test_read_without_windows_before_valid_range(
    tmp_path: Path, context: Row, status: str, count: int | None
) -> None:
    data = json.loads(answer(context))
    data["results"].insert(0, {"path": PATH, "status": status})
    rows = stream(
        INIT,
        *call("1", READ, json.dumps(data)),
        *call("2", "Read", "2→δ-private", file_path=PATH),
        END,
    )
    assert collect(rows, context, tmp_path, codex=False)["rereads"] == count


def test_optional_file_pin_uses_empty_string_for_no_pin(tmp_path: Path, context: Row) -> None:
    for pin, expected in (("", 1), (context["revision"], 1), ("0" * 40, None)):
        rows = stream(
            INIT,
            *call("1", READ, answer(context), expected_commit=pin),
            *call("2", "Read", "2→δ-private", file_path=PATH),
            END,
        )
        assert collect(rows, context, tmp_path, codex=False)["rereads"] == expected


def _turns(tmp_path: Path, context: Row, *groups: list[Row], codex: bool = False) -> Row:
    from bench.client_receipts import collect_turns

    lines = stream(*(event for group in groups for event in group))
    return collect_turns(lines, context, tmp_path, codex=codex)


def test_prior_turn_delivery_is_distinct_from_repeats_inside_one_turn(
    tmp_path: Path, context: Row
) -> None:
    previous = [INIT, *call("1", READ, answer(context)), END]
    again = [
        INIT,
        *call("2", "Read", "2→δ-private", file_path=PATH),
        *call("3", "Read", "1→one", file_path="twin.py"),
        *call("4", READ, answer(context)),
        *call("5", "Read", "1→one", file_path=PATH),
        END,
    ]
    result = _turns(tmp_path, context, previous, again)
    assert result["coverage_complete"] and len(result["turns"]) == 2
    follow = result["turns"][1]
    assert follow["prior_turn_rereads"] == 2 and follow["same_turn_rereads"] == 1
    assert follow["rereads"] == 2
    assert follow["cache_read_input_tokens"] == 100
    assert follow["reported_dollars"] == 0.2 and "dollars" not in result
    assert "private" not in json.dumps(result)
    with pytest.raises(MixedSessions):
        collect(stream(*previous, *again), context, tmp_path, codex=False)


@pytest.mark.parametrize(
    "reset", ["compact_boundary", "permission_revoked", "context_reset", "edit"]
)
def test_next_turn_obeys_visibility_boundary(tmp_path: Path, context: Row, reset: str) -> None:
    events = (
        call("2", "Edit", "private") if reset == "edit" else [{"type": "system", "subtype": reset}]
    )
    result = _turns(
        tmp_path,
        context,
        [INIT, *call("1", READ, answer(context)), END],
        [INIT, *events, *call("3", "Read", "1→one", file_path=PATH), END],
    )
    assert result["turns"][1]["rereads"] == 0
    assert result["turns"][1]["prior_turn_rereads"] == 0


@pytest.mark.parametrize("second", [dict(INIT, session_id="alien"), dict(INIT, session_id=None)])
def test_turns_cannot_borrow_another_identity(tmp_path: Path, context: Row, second: Row) -> None:
    with pytest.raises(MixedSessions):
        _turns(tmp_path, context, [INIT, MESSAGE, END], [second, MESSAGE, END])


def test_missing_and_unfinished_turns_preserve_unknowns(tmp_path: Path, context: Row) -> None:
    result = _turns(
        tmp_path,
        context,
        [INIT, *call("1", "Bash", "private", command="private"), END],
        [INIT, MESSAGE, END],
        [INIT, MESSAGE],
    )
    assert not result["coverage_complete"]
    assert [turn["rereads"] for turn in result["turns"]] == [None, None, None]
    assert result["turns"][0]["reported_dollars"] == 0.2
    assert result["turns"][2]["reported_dollars"] is None
    assert not result["turns"][2]["stream_complete"]


def test_resumed_exec_turns_keep_cache_and_listing_unknowns(tmp_path: Path, context: Row) -> None:
    item = {
        "type": "mcp_tool_call",
        "server": "loom",
        "tool": "loom_code_read",
        "id": "1",
        "result": {"content": [{"type": "text", "text": answer(context)}]},
    }
    read = {
        "id": "2",
        "type": "command_execution",
        "exit_code": 0,
        "command": f"sed -n 2,3p {PATH}",
        "aggregated_output": "δ-private\nthree\n",
    }
    result = _turns(
        tmp_path,
        context,
        [*START, {"type": "item.completed", "item": item}, DONE],
        [*START, {"type": "item.completed", "item": read}, DONE],
        [
            *START,
            {"type": "item.completed", "item": {"type": "context_compaction"}},
            {"type": "item.completed", "item": dict(read, id="3")},
            DONE,
        ],
        codex=True,
    )
    assert [turn["prior_turn_rereads"] for turn in result["turns"]] == [0, 1, 0]
    for turn in result["turns"]:
        assert turn["input_tokens"] == 13 and turn["cache_read_input_tokens"] == 77
        assert turn["listed"] is None and turn["reported_dollars"] is None
        assert turn["cache_creation_input_tokens"] is None


def test_local_repeats_are_distinct_from_code_tool_delivery(tmp_path: Path, context: Row) -> None:
    first = [INIT, *call("a", "Read", "1→one", file_path=PATH), END]
    second = [INIT, *call("b", "Read", "1→one", file_path=PATH), END]
    reset = [
        INIT,
        {"type": "system", "subtype": "compact_boundary"},
        *call("c", "Read", "1→one", file_path=PATH),
        END,
    ]
    result = _turns(tmp_path, context, first, second, reset)
    assert [turn["local_repeats"] for turn in result["turns"]] == [0, 1, 0]
    assert [turn["rereads"] for turn in result["turns"]] == [0, 0, 0]


@pytest.mark.parametrize("codex", [False, True])
def test_planner_counts_need_the_same_session_and_one_record_per_turn(
    tmp_path: Path, context: Row, codex: bool
) -> None:
    import hashlib

    from bench.client_receipts import collect_turns

    group = [*START, DONE] if codex else [INIT, MESSAGE, END]

    def report() -> Row | None:
        return collect_turns(
            stream(*(group * 3)), context, tmp_path, codex=codex, prompt_receipt_dir=tmp_path
        )["prompt_plan"]

    assert report() is None
    key = hashlib.sha1(b"private").hexdigest()[:12]
    path = tmp_path / f"loom-prompt-decisions-{key}.jsonl"
    record = dict(
        client="codex" if codex else "claude-code",
        action="visible",
        route="symbol",
        recheck=False,
        bytes=0,
    )
    records = [
        record,
        dict(record, action="pointer", bytes=119, recheck=True),
        dict(record, action="pointer", route="edit", bytes=170),
    ]

    def write(rows: list[Row]) -> None:
        path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
        path.chmod(0o600)

    write(records)
    result = report()
    assert result == {
        "actions": {"visible": 1, "pointer": 2},
        "routes": {"symbol": 2, "edit": 1},
        "automatic_lookups_suppressed": 1,
        "read_or_recheck_prompts": 1,
        "pointer_bytes": 289,
    }
    for change in (
        dict(client="other"),
        dict(recheck=True),
        dict(route="private"),
        dict(bytes=1),
        dict(file="private"),
    ):
        write([record | change, *records[1:]])
        assert report() is None
    write(records[:2])
    assert report() is None
    write(records + [record])
    assert report() is None
    write(records)
    path.chmod(0o644)
    assert report() is None


def navigation_run(root: Path, *events: Row) -> Row:
    from bench.navigation_receipts import measure, pin

    return measure(b"".join(stream(INIT, *events)).decode(), root, pin(root), "scope", "repo")


def flow_answer(context: Row, **overrides: object) -> str:
    entry = dict(
        path=PATH,
        start_line=1,
        end_line=3,
        source="2\tδ-private\n3\tthree\n",
        indexed_commit=context["revision"],
    )
    entry.update(overrides)
    return json.dumps(
        {
            "flow": {"head": context["revision"], "status": "found", "symbols": [entry]},
            "definitions": [],
        }
    )


def test_navigation_charges_each_native_call_once_and_keeps_cache_split(
    tmp_path: Path, context: Row
) -> None:
    from bench.navigation_receipts import summarize_navigation

    report = navigation_run(
        tmp_path,
        *call("a", "mcp__loom__loom_code_edit_context", flow_answer(context)),
        *call("b", "Read", "1→one", file_path=PATH),
        *call("c", "Read", "2→δ-private\n3→three", file_path=PATH),
        *call("d", "Grep", f"{PATH}:2:δ-private\n{PATH}:3:three", output_mode="content"),
        *call("e", "Grep", PATH, output_mode="files_with_matches"),
        {"type": "system", "subtype": "compact_boundary"},
        *call("f", "Read", "2→δ-private", file_path=PATH),
        dict(END, num_turns=5),
    )
    assert report["verified"] and report["delivered"]
    assert report["calls"] == {"Read": 3, "Grep": 2}
    assert report["overlap"] == {"Read": 1, "Grep": 1}
    assert "private" not in json.dumps(report)
    row = {"arm": "with", "navigation": report}
    group = summarize_navigation([row, dict(row, error="incorrect")])["with"]
    assert group["failed"] == 1 and group["attempts"] == 2 and group["turns"] == 10
    assert group["cache_read_input_tokens"] == 200 and group["cache_creation_input_tokens"] == 4
    assert group["input_tokens"] == 24 and group["dollars"] == 0.4
    assert group["overlap"] == {"Read": 2, "Grep": 2}
    group = summarize_navigation([row, {"arm": "with", "error": "timeout"}])["with"]
    assert group["verified"] == 1 and group["turns"] is group["dollars"] is group["overlap"] is None


@pytest.mark.parametrize("op", ["symbol", "edit_context"])
def test_numbered_window_must_match_checkout_and_coordinates(
    tmp_path: Path, context: Row, op: str
) -> None:
    row = dict(path=PATH, start_line=2, end_line=3, body="2\tδ-private\n3\tthree")
    reply: Row = {"definitions": [row]}
    if op == "edit_context":
        reply["edit_budget"] = {"indexed_commit": context["revision"]}
    else:
        reply["as_of"] = {"commit": context["revision"]}

    def run() -> Row:
        return navigation_run(
            tmp_path,
            *call("a", "mcp__loom__loom_code_" + op, json.dumps(reply), source_mode="numbered"),
            *call("b", "Read", "2→δ-private", file_path=PATH),
            END,
        )

    assert run()["overlap"] == {"Read": 1, "Grep": 0}
    for invalid in [
        "2\tδ-private\n4\tthree",
        "2\tchanged\n3\tthree",
        "2\tδ-private",
        "1\tone\n2\tδ-private",
    ]:
        row["body"] = invalid
        assert run()["overlap"] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"indexed_commit": "f" * 40},
        {"source": "4\tbad"},
        {"source": "2\tbad"},
        {"outline_only": True},
    ],
)
def test_unverified_flow_does_not_manufacture_zero_overlap(
    tmp_path: Path, context: Row, overrides: Row
) -> None:
    report = navigation_run(
        tmp_path,
        *call("a", "mcp__loom__loom_code_edit_context", flow_answer(context, **overrides)),
        END,
    )
    assert report["overlap"] is None and report["dollars"] == 0.2


def test_parallel_grep_or_incomplete_output_stays_unknown(tmp_path: Path, context: Row) -> None:
    ask, answer_event = call("a", READ, answer(context))
    grep, lines = call("b", "Grep", f"{PATH}:1:one", output_mode="content")
    assert navigation_run(tmp_path, ask, grep, answer_event, lines, END)["overlap"] is None
    assert navigation_run(tmp_path, ask, answer_event, grep, END)["overlap"] is None
    partial = call("c", "Grep", "partial output", output_mode="content")
    assert navigation_run(tmp_path, ask, answer_event, *partial, END)["overlap"] is None


def test_a_location_without_a_body_is_not_delivery(tmp_path: Path, context: Row) -> None:
    report = navigation_run(
        tmp_path,
        *call("a", "mcp__loom__loom_code_edit_context", flow_answer(context, source="")),
        *call("b", "Read", "2→δ-private", file_path=PATH),
        END,
    )
    assert report["verified"] and not report["delivered"]
    assert report["overlap"] == {"Read": 0, "Grep": 0}


def _boundary(**changes: object) -> Row:
    return (
        dict(owner="s", path=PATH, line=2, form="keyed_dispatch", key="paid", snippet="δ-private")
        | changes
    )


@pytest.mark.parametrize(
    ("op", "args", "labels"),
    [
        ("callers", {"name": "f"}, {"edges": [], "seed_symbols": ["f"]}),
        (
            "callees",
            {"name": "f"},
            {"edges": [{"path": PATH, "line": 2, "from_symbol": "f"}], "seed": "g"},
        ),
        (
            "impact",
            {"name": "f"},
            {"impacted_symbols": [], "impacted_tests": [], "co_change_files": []},
        ),
        (
            "verify",
            {"kind": "unused", "subject": "f"},
            {"verdict": "not_established", "reason": "no_caller_edges", "evidence": []},
        ),
    ],
)
def test_graph_sites_count_whole_lines_only(
    tmp_path: Path, context: Row, op: str, args: Row, labels: Row
) -> None:
    def graph(**fields: object) -> list[Row]:
        return call("a", "mcp__loom__loom_code_" + op, json.dumps(labels | fields), **args)

    reads = [
        *call("b", "Read", "2→δ-private", file_path=PATH),
        *call("c", "Grep", f"{PATH}:2:δ-private", output_mode="content"),
        *call("d", "Read", "2→δ-private", file_path="twin.py"),
    ]
    pointers = navigation_run(tmp_path, *graph(), *reads, END)
    assert pointers["verified"] and not pointers["delivered"]
    assert pointers["overlap"] == {"Read": 0, "Grep": 0}
    sites = [_boundary(), _boundary(form="computed_call")]
    reported = navigation_run(tmp_path, *graph(boundaries=sites), *reads, END)
    assert reported["checkout_only"] and reported["delivered"]
    assert reported["overlap"] == {"Read": 1, "Grep": 1}
    assert "private" not in json.dumps(reported)
    strict = collect(
        stream(INIT, *graph(boundaries=sites), *reads[:2], END), context, tmp_path, codex=False
    )
    assert strict["rereads"] is None
    stamped = graph(boundaries=sites, as_of={"commit": context["revision"]})
    strict = collect(stream(INIT, *stamped, *reads[:2], END), context, tmp_path, codex=False)
    assert strict["rereads"] == 1


@pytest.mark.parametrize("op", ["callers", "callees"])
def test_graph_tier_shared_across_edges(tmp_path: Path, context: Row, op: str) -> None:
    from server.transport.code_lean import lean_code

    edges = [dict(path=PATH, line=i, from_symbol="f", tier="treesitter") for i in (1, 2, 3)]
    data = lean_code("code." + op, dict(edges=edges, boundaries=[_boundary()]))
    assert data["defaults"] == {"tier": "treesitter"}
    assert all("tier" not in row for row in data["edges"])
    graph = call("a", "loom_code_" + op, json.dumps(data), name="f")
    read = call("b", "Read", "2→δ-private", file_path=PATH)
    result = navigation_run(tmp_path, *graph, *read, END)
    assert result["overlap"] == {"Read": 1, "Grep": 0}


def test_graph_snippets_must_include_the_whole_line(tmp_path: Path, context: Row) -> None:
    def run(site: Row) -> Row:
        response = json.dumps(dict(edges=[], boundaries=[site]))
        return navigation_run(tmp_path, *call("a", "loom_code_callers", response, name="f"), END)

    whole = _boundary(path="wide.py", line=1, snippet="x" * 200)
    assert run(whole)["delivered"]
    for site in [
        whole | {"line": 2},
        _boundary(path="indent.py", line=1, snippet="w = 1"),
        _boundary(line=True),
        _boundary(line=0),
        _boundary(line=1),
        _boundary(snippet="δ-private\n"),
        _boundary(snippet="changed"),
        _boundary(snippet=""),
        _boundary(form="unknown"),
        _boundary(namespace="elsewhere"),
        _boundary(commit="f" * 40),
        _boundary(snippet=None),
    ]:
        report = run(site)
        assert report["overlap"] is report["delivered"] is None
        assert report["dollars"] == 0.2


def test_graph_summaries_cannot_hide_unmeasured_source(tmp_path: Path, context: Row) -> None:
    unsupported: list[tuple[str, Row, Row]] = [
        ("callers", {}, {"edges": [], "defaults": {"tier": 1}}),
        ("callers", {}, {"edges": [], "defaults": {"tier": "semantic", "text": "other"}}),
        ("callees", {}, {"edges": [], "defaults": {}}),
        (
            "impact",
            {},
            {
                "impacted_symbols": [],
                "impacted_tests": [],
                "co_change_files": [],
                "defaults": {"tier": "treesitter"},
            },
        ),
        ("callers", {}, {"note": "partial answer"}),
        ("callers", {}, {"edges": [], "ambiguous": True, "candidates": ["f", "g"]}),
        ("callers", {"pr_number": 1}, {"edges": []}),
        ("callees", {"commit": "f" * 40}, {"edges": []}),
        ("callees", {}, {"edges": [{"path": PATH, "line": 2, "body": "δ-private"}]}),
        ("impact", {}, {"impacted_symbols": []}),
        ("verify", {"kind": "contains"}, {"verdict": "confirmed", "evidence": []}),
        ("verify", {"kind": "reaches"}, {"verdict": "confirmed", "evidence": [{"line": 2}]}),
        ("verify", {"kind": "calls"}, {"verdict": "confirmed", "evidence": [{"excerpt": "one"}]}),
        ("callers", {}, {"edges": [], "cross_repo": {"other": []}}),
        ("callers", {}, {"edges": [], "overlay": True, "as_of": {"commit": context["revision"]}}),
        ("callers", {"working_files": {PATH: "new"}}, {"edges": []}),
        ("callers", {}, {"edges": [], "as_of": {"commit": "f" * 40}}),
        ("callers", {}, {"edges": [], "boundaries": "one"}),
        ("callees", {}, {"edges": [], "candidate_sites": {"groups": [{"sites": []}]}}),
    ]
    for op, args, data in unsupported:
        event = call("a", "loom_code_" + op, json.dumps(data), **args)
        assert navigation_run(tmp_path, *event, END)["overlap"] is None


def test_verified_call_chain_is_a_list_of_locations(tmp_path: Path, context: Row) -> None:
    edge = {"from": "f", "to": "g", "path": PATH, "line": 2, "tier": "scip"}
    data = json.dumps({"verdict": "confirmed", "evidence": [edge]})
    for kind in ("calls", "reaches"):
        graph = call("a", "loom_code_verify", data, kind=kind, subject="f", object="g")
        local = call("b", "Read", "2→δ-private", file_path=PATH)
        assert navigation_run(tmp_path, *graph, *local, END)["overlap"] == {"Read": 0, "Grep": 0}


def test_flow_boundary_outside_the_numbered_window(tmp_path: Path, context: Row) -> None:
    data = json.loads(flow_answer(context, id="s", source="3\tthree\n"))
    flow = data["flow"]
    read = call("b", "Read", "2→δ-private", file_path=PATH)

    def run(site: Row) -> Row:
        flow["boundaries"] = [site]
        return navigation_run(
            tmp_path, *call("a", "loom_code_edit_context", json.dumps(data)), *read, END
        )

    assert run(_boundary())["overlap"] == {"Read": 1, "Grep": 0}
    gap = dict(owner="s", path=PATH, line=2, form="source_unverified")
    assert run(gap)["overlap"] == {"Read": 0, "Grep": 0}
    for bad in [
        _boundary(owner="other"),
        _boundary(path="twin.py"),
        _boundary(snippet="δ"),
        gap | {"snippet": "δ-private"},
    ]:
        assert run(bad)["overlap"] is None
    flow["symbols"][0].update(indexed_commit="f" * 40, source="")
    assert run(_boundary())["overlap"] is None
    flow["frontier"] = [dict(flow["symbols"].pop(), indexed_commit=context["revision"])]
    flow["status"] = "no_path"
    assert run(_boundary(form="reflection"))["overlap"] == {"Read": 1, "Grep": 0}
    flow["frontier"][0]["start_line"] = 3
    assert run(_boundary())["overlap"] is None
    flow["frontier"][0]["start_line"] = 1
    data["overlay"] = True
    assert run(_boundary())["overlap"] is None


def test_navigation_runner_checks_checkout_outside_client_process(
    tmp_path: Path, context: Row, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argparse import Namespace

    from bench.agent_localization_ab import run_arm

    raw = b"".join(
        stream(
            INIT,
            *call("a", READ, answer(context)),
            *call("b", "Read", "2→δ-private", file_path=PATH),
            dict(END, num_turns=2, result='["cart.py"]'),
        )
    ).decode()
    run = subprocess.run

    def invoke(command: list[str], **kwargs: object):
        if command[0] == "claude":
            return subprocess.CompletedProcess(command, 0, raw, "")
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", invoke)
    args = Namespace(
        session="bare",
        model="m",
        max_turns=3,
        timeout_s=20,
        unique_prompts=False,
        code_repo="fixture",
        org="org",
        mcp_url="http://localhost/mcp",
        token_file=str(tmp_path / "test-token"),
        plugin_dir="",
    )
    (tmp_path / "test-token").write_text("test")
    trial = run_arm("with", tmp_path, "q", args, "scope", navigation=True)
    assert trial["navigation"]["overlap"] == {"Read": 1, "Grep": 0}
    assert trial["navigation"]["dollars"] == trial["cost_usd"] == 0.2
    assert trial["turns"] == 2
    assert "navigation" not in run_arm("without", tmp_path, "q", args, "scope")


def test_stale_numbered_source_cannot_prove_coverage(tmp_path: Path, context: Row) -> None:
    source = json.loads(answer(context))
    source["as_of"]["stale"] = True
    result = navigation_run(tmp_path, *call("a", READ, json.dumps(source)), END)
    assert result["overlap"] is None and not result["verified"]


def test_unstamped_symbol_only_establishes_localization_overlap(
    tmp_path: Path, context: Row
) -> None:
    row = dict(path=PATH, start_line=1, end_line=2, body="1\tone\n2\tδ-private")
    symbol = call(
        "a", "loom_code_symbol", json.dumps({"definitions": [row]}), source_mode="numbered"
    )
    read = call("b", "Read", "2→δ-private", file_path=PATH)
    data = navigation_run(tmp_path, *symbol, *read, END)
    assert data["checkout_only"] and data["overlap"] == {"Read": 1, "Grep": 0}
    strict = collect(stream(INIT, *symbol, *read, END), context, tmp_path, codex=False)
    assert strict["rereads"] is None
    for args in ({"at_commit": "a" * 40}, {"namespace": "somewhere-else"}):
        other = call(
            "a",
            "loom_code_symbol",
            json.dumps({"definitions": [row]}),
            source_mode="numbered",
            **args,
        )
        assert navigation_run(tmp_path, *other, *read, END)["overlap"] is None


@pytest.mark.parametrize("flag", ["deferred", "truncated", "isTruncated"])
def test_parseable_cut_tool_response_never_proves_overlap(
    tmp_path: Path, context: Row, flag: str
) -> None:
    ask, reply = call("r", READ, answer(context))
    reply["message"]["content"][0][flag] = True
    report = navigation_run(
        tmp_path, ask, reply, *call("g", "Grep", f"{PATH}:1:one", output_mode="content"), END
    )
    assert report["overlap"] is report["delivered"] is None
    assert report["dollars"] == 0.2 and report["calls"] == {"Read": 0, "Grep": 1}

    for on_result in (False, True):
        result = {"content": [{"type": "text", "text": answer(context)}]}
        item: Row = {
            "id": "r",
            "type": "mcp_tool_call",
            "server": "loom",
            "tool": "loom_code_read",
            "status": "completed",
            "result": result,
        }
        (result if on_result else item)[flag] = True
        rows = stream(*START, {"type": "item.completed", "item": item}, DONE)
        saved = collect(rows, context, tmp_path, codex=True)
        assert saved["rereads"] is None and saved["unknown_spans"] == 1
        assert saved["cache_read_input_tokens"] == 77
        assert not any(e["kind"] == "delivered" for e in saved["spans"])
