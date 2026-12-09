"""`loom memory apply` (the Python SDK's command): a preview by default that prints how
many of the selected rows are pinned, verified or carry file rules, the three narrowing
flags, and the write with `--apply`.

These tests fail when the totals are not the first line, a narrowing flag is sent as
anything but its boolean or sent when it was not given, `--apply` writes by anything
but the rows its dry run showed at their versions, a command with no selecting flag
sends a request, a server that does not mark rows is printed as one whose rows carry no
mark, a failed row or a refusal exits 0, a dry run without versions is written from,
and `--help` says the dry run sends nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from server.cli.login import SDK_COMMANDS
from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput
from tests.unit.test_cli_curator import _wired

_BIG = 2**53 + 1  # a version a JSON number in JavaScript rounds
_ROWS = [
    {"memory_key": "note/a", "status": "would_apply", "version": _BIG},
    {"memory_key": "note/pinned", "status": "would_apply", "pinned": True, "version": 12},
    {
        "memory_key": "note/every\nmark",
        "status": "refused",
        "version": 13,
        "detail": "locked no_delete: audit",
        "pinned": True,
        "verified": True,
        "has_files": True,
    },
]
ANSWER: dict[str, Any] = MemoryApplyOutput(
    action="expire",
    dry_run=True,
    target="filter",
    matched=3,
    would_apply=2,
    refused=1,
    protected={"pinned": 2, "verified": 1, "has_files": 1},
    rows=_ROWS,
).model_dump()
HINT = "dry run: nothing was written; re-run with --apply to write it"


class _Wire:
    """A server that answers every `memory.apply` with one reply, or a dry run with
    `reply` and a writing call with `write`, and keeps the bodies it was sent, each one
    a body the op's input model accepts."""

    def __init__(self, reply: Any, status: int = 200, write: Any = None) -> None:
        self.reply, self.status, self.write = reply, status, write
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.apply"
        body = json.loads(request.content)
        MemoryApplyInput.model_validate(body)
        self.bodies.append(body)
        writing = self.write is not None and body["dry_run"] is False
        return httpx.Response(self.status, json=self.write if writing else self.reply)


_EXPIRE = ("--action", "expire", "--expire-ttl-seconds", "86400", "--reason", "cleanup")


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    argv = ["memory", "apply", "--namespace", "team", "--org", "acme", "--agent", "bot", *args]
    code = cli.main(argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_in_both_command_lists() -> None:
    assert "memory" in cli.COMMANDS and "memory" in SDK_COMMANDS


def test_the_dry_run_prints_the_totals_line_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "3 match: 2 pinned, 1 verified, 1 with file rules",
        "  would_apply note/a",
        "  would_apply note/pinned [pinned]",
        # A key is its writer's text: a line break in it stays on the row's line.
        "  refused note/every\\nmark [pinned, verified, files]: locked no_delete: audit",
        HINT,
        "",
    ]
    [body] = wire.bodies
    assert body == {
        "org": "acme",
        "namespace": "team",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "target": {"filter": {"tags_all": ["old"]}},
        "action": "expire",
        "expire": {"ttl_seconds": 86400},
        "reason": "cleanup",
        "limit": 100,
        "dry_run": True,
    }


def test_a_truncated_answer_says_more_match_than_the_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire({**ANSWER, "truncated": True}))
    code, out, _ = _run(capsys, "--tag", "old", "--limit", "3", *_EXPIRE)
    assert code == 0 and wire.bodies[0]["limit"] == 3
    assert out.split("\n")[0] == (
        "3 match: 2 pinned, 1 verified, 1 with file rules; more match than --limit 3"
    )


def test_nothing_matching_prints_zero_totals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = MemoryApplyOutput(action="delete", dry_run=True, target="filter").model_dump()
    _wired(monkeypatch, tmp_path, _Wire(empty))
    code, out, err = _run(capsys, "--tag", "old", "--action", "delete", "--reason", "cleanup")
    assert (code, err) == (0, "")
    assert out.split("\n") == ["0 match: 0 pinned, 0 verified, 0 with file rules", HINT, ""]


def test_the_three_flags_send_the_three_predicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(
        capsys, "--tag", "old", "--pinned", "no", "--verified", "no", "--has-files", "yes", *_EXPIRE
    )
    assert (code, err) == (0, "")
    assert wire.bodies[0]["target"] == {
        "filter": {"tags_all": ["old"], "pinned": False, "verified": False, "has_files": True}
    }


def test_no_flag_sends_no_predicate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A flag left out sends no predicate: `false` would leave the marked rows out of a
    selection whose caller did not ask for that."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, _ = _run(
        capsys,
        "--tag",
        "old",
        "--tag",
        "infra",
        "--any-tag",
        "q3",
        "--type",
        "semantic",
        "--key-prefix",
        "note/",
        "--created-before",
        "2030-01-01T00:00:00Z",
        "--created-after",
        "2029-01-01",
        "--confidence-lte",
        "0.4",
        "--source-trace",
        "import:7",
        "--user-id",
        "u1",
        "--session-id",
        "s1",
        *_EXPIRE,
    )
    assert code == 0
    [body] = wire.bodies
    # Every selecting flag under its predicate, times as they were given.
    assert body["target"] == {
        "filter": {
            "tags_all": ["old", "infra"],
            "tags_any": ["q3"],
            "memory_type": "semantic",
            "key_prefix": "note/",
            "created_before": "2030-01-01T00:00:00Z",
            "created_after": "2029-01-01",
            "confidence_lte": 0.4,
            "source_trace": "import:7",
        }
    }
    assert (body["user_id"], body["session_id"]) == ("u1", "s1")


def _write_answer(rows: list[dict[str, Any]], **counts: int) -> dict[str, Any]:
    """A writing call's answer over `rows`."""
    return MemoryApplyOutput(
        action="expire", dry_run=False, target="rows", matched=len(rows), rows=rows, **counts
    ).model_dump()


def test_apply_previews_and_sends_the_previewed_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--apply` sends the dry run, then one writing call that names the rows the dry run
    answered as `would_apply`, each with its version as text, with no `limit`. A write
    sent by filter, a refused row sent, or a version sent as a rounded number fails."""
    write = _write_answer(
        [
            {**_ROWS[0], "status": "applied", "version": _BIG + 5},
            {**_ROWS[1], "status": "noop"},
        ],
        applied=1,
        noop=1,
    )
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=write))
    flags = ("--tag", "old", "--pinned", "no", *_EXPIRE)
    assert _run(capsys, *flags)[0] == 0
    code, out, err = _run(capsys, *flags, "--apply")
    assert (code, err) == (0, "")
    dry_run, preview, sent = wire.bodies
    # The dry run of `--apply` is the request a plain dry run sends.
    assert preview == dry_run and preview["dry_run"] is True
    assert sent == {
        **{name: value for name, value in preview.items() if name != "limit"},
        "target": {
            "rows": [
                {"memory_key": "note/a", "version": str(_BIG)},
                {"memory_key": "note/pinned", "version": "12"},
            ]
        },
        "dry_run": False,
    }
    # Each row once, with what the write did; the row the dry run refused was not sent.
    assert out.split("\n") == [
        "3 match: 2 pinned, 1 verified, 1 with file rules",
        "  applied note/a",
        "  noop note/pinned [pinned]",
        "  refused note/every\\nmark [pinned, verified, files]: locked no_delete: audit",
        "applied 1, refused 1, unchanged 1, failed 0",
        "",
    ]
    assert HINT not in out


def test_apply_prints_a_row_that_changed_since_the_dry_run_as_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = "PRECONDITION_FAILED: the row changed since the preview"
    write = _write_answer(
        [
            {**_ROWS[0], "status": "refused", "detail": changed},
            {**_ROWS[1], "status": "applied", "version": 14},
        ],
        applied=1,
        refused=1,
    )
    _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=write))
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, "--apply", "--json")
    assert code == 0
    answer = json.loads(out)
    assert [(r["memory_key"], r["status"]) for r in answer["rows"]] == [
        ("note/a", "refused"),
        ("note/pinned", "applied"),
        ("note/every\nmark", "refused"),
    ]
    assert answer["rows"][0]["detail"] == changed
    counts = {name: answer[name] for name in ("applied", "would_apply", "refused", "noop")}
    assert counts == {"applied": 1, "would_apply": 0, "refused": 2, "noop": 0}
    assert (answer["dry_run"], answer["matched"], answer["protected"]["pinned"]) == (False, 3, 2)


def test_apply_with_nothing_to_change_sends_no_second_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = {**ANSWER, "matched": 1, "would_apply": 0, "rows": [ANSWER["rows"][2]]}
    wire = _wired(monkeypatch, tmp_path, _Wire(refused))
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, "--apply")
    assert code == 0 and [body["dry_run"] for body in wire.bodies] == [True]
    assert out.split("\n")[-2] == "applied 0, refused 1, unchanged 0, failed 0"


def test_apply_refuses_a_preview_without_versions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers a dry run with no `version_text`: `--apply`
    says so and exits 1 after the dry run alone, so nothing is written."""
    versionless = {
        **ANSWER,
        "rows": [
            {name: value for name, value in row.items() if name != "version_text"}
            for row in ANSWER["rows"]
        ],
    }
    wire = _wired(monkeypatch, tmp_path, _Wire(versionless))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--apply")
    assert (code, out) == (1, "")
    assert "this server cannot apply a reviewed preview" in err
    assert [body["dry_run"] for body in wire.bodies] == [True]


def test_a_failed_row_exits_1_after_printing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = {"pinned": 0, "verified": 0, "has_files": 0}
    preview = {**ANSWER, "matched": 1, "would_apply": 1, "refused": 0, "protected": plain}
    preview["rows"] = [ANSWER["rows"][0]]
    failed = _write_answer(
        [{"memory_key": "note/a", "status": "failed", "detail": "TimeoutError: see log"}],
        failed=1,
    )
    _wired(monkeypatch, tmp_path, _Wire(preview, write=failed))
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, "--apply")
    assert code == 1
    assert out.split("\n") == [
        "1 match: 0 pinned, 0 verified, 0 with file rules",
        "  failed note/a: TimeoutError: see log",
        "applied 0, refused 0, unchanged 0, failed 1",
        "",
    ]


def test_json_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == ANSWER and HINT not in out


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (
            ("--pinned", "no", *_EXPIRE),
            "name at least one of --tag, --any-tag, --type, --key-prefix, --created-before, "
            "--created-after, --confidence-lte, --source-trace",
        ),
        (("--tag", "old", "--action", "expire", "--reason", "r"), "--action expire needs"),
        (("--tag", "old", "--action", "lock", "--reason", "r"), "--action lock needs --spec"),
        (("--tag", "old", "--action", "label", "--reason", "r"), "--action label needs --spec"),
        (("--tag", "old", "--action", "demote", "--reason", "r"), "--action demote needs --spec"),
        (
            ("--tag", "old", "--action", "label", "--reason", "r", "--spec", '["ops"]'),
            "--spec takes a JSON object",
        ),
        (
            ("--tag", "old", "--action", "label", "--reason", "r", "--spec", "{tags"),
            "--spec takes a JSON object",
        ),
        (
            ("--tag", "old", *_EXPIRE, "--expire-until", "2031-01-01"),
            "one of --expire-ttl-seconds and --expire-until",
        ),
        (
            ("--tag", "old", *_EXPIRE, "--spec", '{"ttl_seconds": 60}'),
            "--spec replaces --expire-ttl-seconds and --expire-until",
        ),
        (
            ("--tag", "old", "--action", "delete", "--reason", "r", "--spec", "{}"),
            "--action delete takes no --spec",
        ),
        (
            ("--tag", "old", "--action", "delete", "--reason", "r", "--expire-until", "2031-01-01"),
            "apply to --action expire",
        ),
    ],
)
def test_no_selecting_flag_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    message: str,
) -> None:
    """A command that selects nothing, or whose action has no usable block, is refused
    before a request: with `--apply` too."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    for more in ((), ("--apply",)):
        code, out, err = _run(capsys, *flags, *more)
        assert (code, out) == (1, "")
        assert message in err
    assert wire.bodies == []


@pytest.mark.parametrize(
    ("flags", "sent"),
    [
        (("--action", "delete"), {}),
        (
            ("--action", "expire", "--expire-until", "2031-01-01T00:00:00Z"),
            {"expire": {"until": "2031-01-01T00:00:00Z"}},
        ),
        (
            ("--action", "expire", "--spec", '{"ttl_seconds": 60, "on_expire": "demote"}'),
            {"expire": {"ttl_seconds": 60, "on_expire": "demote"}},
        ),
        (
            ("--action", "lock", "--spec", '{"mode": "no_delete"}'),
            {"lock": {"mode": "no_delete"}},
        ),
        (
            ("--action", "label", "--spec", '{"tags": ["ops"], "mode": "add"}'),
            {"label": {"tags": ["ops"], "mode": "add"}},
        ),
        (
            ("--action", "demote", "--spec", '{"confidence_factor": 0.5}'),
            {"demote": {"confidence_factor": 0.5}},
        ),
    ],
)
def test_each_action_sends_its_block_under_its_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    sent: dict[str, Any],
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, _, err = _run(capsys, "--tag", "old", "--reason", "r", *flags)
    assert (code, err) == (0, "")
    [body] = wire.bodies
    blocks = {k: v for k, v in body.items() if k in ("expire", "lock", "label", "demote")}
    assert blocks == sent and body["action"] == flags[1]


def test_an_answer_without_protected_says_the_server_does_not_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers no `protected` and no mark on a row. That is
    printed as not stated, never as rows that carry no mark."""
    older = {k: v for k, v in ANSWER.items() if k != "protected"}
    older["rows"] = [
        {k: v for k, v in row.items() if k not in ("pinned", "verified", "has_files")}
        for row in ANSWER["rows"]
    ]
    _wired(monkeypatch, tmp_path, _Wire(older))
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "3 match; this server does not mark protected rows",
        "  would_apply note/a",
        "  would_apply note/pinned",
        "  refused note/every\\nmark: locked no_delete: audit",
        HINT,
        "",
    ]


def test_a_refusal_is_printed_as_the_server_words_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not know a narrowing predicate refuses it with 422: the
    command prints the refusal with the path it names and exits 1."""
    refusal = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "request body failed validation",
            "errors": [
                {
                    "type": "extra_forbidden",
                    "loc": ["target", "filter", "pinned"],
                    "msg": "Extra inputs are not permitted",
                }
            ],
        }
    }
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _run(capsys, "--tag", "old", "--pinned", "no", *_EXPIRE)
    assert (code, out) == (1, "")
    assert err.startswith("loom memory: ")
    assert "target.filter.pinned: Extra inputs are not permitted" in err


@pytest.mark.parametrize("limit", ["0", "1001", "many"])
def test_a_limit_outside_the_ops_bounds_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    with pytest.raises(SystemExit) as ei:
        _run(capsys, "--tag", "old", "--limit", limit, *_EXPIRE)
    assert ei.value.code == 2 and wire.bodies == []
    assert "--limit" in capsys.readouterr().err


def test_the_help_says_the_dry_run_asks_the_server(capsys: pytest.CaptureFixture[str]) -> None:
    """This command's dry run is a request, so `--dry-run` is not described as sending
    nothing."""
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "apply", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    assert "ask the server which rows the filter selects, write nothing (the default)" in printed
    assert "send nothing" not in printed
