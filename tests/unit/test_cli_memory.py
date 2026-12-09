"""`loom memory apply` (the Python SDK's command): a preview that prints how many of
the selected rows are pinned, verified or carry file rules and, with `--out`, saves the
rows that would apply as a plan file; and the apply form, which sends exactly the rows of
a plan file with `--from FILE --apply`.

These tests fail when the totals are not the first line, a narrowing flag is sent as
anything but its boolean or sent when it was not given, a preview sends `dry_run: false`,
`--apply` sends anything it did not read from a plan file, the plan holds a refused row,
a memory's text or a version as a number, a plan of another org or namespace or a
malformed one sends a request, the same file sends another idempotency key, two previews
send the same one, and a refused or failed row or an unanswered call exits 0.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom.cli_apply import APPLY_HINT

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
HINT = "dry run: nothing was written; add --out <file> to save the plan"


class _Wire:
    """A server that answers a dry run of `memory.apply` with `reply` and an enforcing
    call with `write`, and keeps the bodies and the idempotency keys it was sent, each
    body one the op's input model accepts. While `lost` is set a send is recorded and
    then fails as a connection that could not be made."""

    def __init__(self, reply: Any, status: int = 200, write: Any = None) -> None:
        self.reply, self.status, self.write = reply, status, write
        self.bodies: list[dict[str, Any]] = []
        self.keys: list[str] = []
        self.lost = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.apply"
        body = json.loads(request.content)
        MemoryApplyInput.model_validate(body)
        self.bodies.append(body)
        self.keys.append(request.headers.get("Idempotency-Key", ""))
        if self.lost:
            raise httpx.ConnectError("connection refused", request=request)
        writing = self.write is not None and body["dry_run"] is False
        return httpx.Response(self.status, json=self.write if writing else self.reply)


_EXPIRE = ("--action", "expire", "--expire-ttl-seconds", "86400", "--reason", "cleanup")


def _cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """`loom memory apply` on `acme/team` with `args`: the exit code and what it printed."""
    code = cli.main(["memory", "apply", "--namespace", "team", "--org", "acme", *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """The preview form for the agent `bot`."""
    return _cli(capsys, "--agent", "bot", *args)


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
def test_an_action_without_a_usable_block_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    message: str,
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, *flags)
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


def test_the_help_says_the_two_forms_with_one_example_each(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview's dry run is a request, so `--dry-run` says it asks the server; only
    `--from` without `--apply` sends nothing."""
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "apply", "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert ei.value.code == 0
    assert '--reason "old notes" --out plan.jsonl' in printed
    assert "loom memory apply --namespace team --from plan.jsonl --apply" in printed
    assert "ask the server which rows the target selects and write nothing" in printed
    assert "with --from, print what --apply would send and send nothing (the default)" in printed


# --- the preview form and its plan file ---

_VERSION = 1765000000000000000  # a nanosecond version, above 2^53
_HEAD: dict[str, Any] = {
    "plan": "memory.apply",
    "org": "acme",
    "namespace": "team",
    "agent": "bot",
    "user_id": "-",
    "session_id": "-",
    "action": "expire",
    "reason": "cleanup",
    "expire": {"ttl_seconds": 86400},
}
_PLAN_ROWS = [
    {"memory_key": "note/a", "version": str(_BIG)},
    {"memory_key": "note/pinned", "version": "12"},
]


def _preview_of(count: int, refused: int | None = None) -> dict[str, Any]:
    """A dry run's answer over `count` rows `note/<i>`, each at its own version, the row
    at index `refused` refused by a lock; every row carries a `value` no answer of the
    op has, which a plan must not copy."""
    rows = [
        {
            "memory_key": f"note/{i}",
            "status": "refused" if i == refused else "would_apply",
            "version": _VERSION + i,
            "detail": "locked no_delete: audit" if i == refused else "",
            "pinned": i == 1,
        }
        for i in range(count)
    ]
    answer = MemoryApplyOutput(
        action="expire", dry_run=True, target="filter", matched=count, rows=rows
    ).model_dump()
    for row in answer["rows"]:
        row["value"] = f"the text of {row['memory_key']}"
    return answer


def _plan_file(tmp_path: Path, *rows: dict[str, Any] | str, **head: Any) -> Path:
    """A plan file: the head with `head` over it (a field set to None is left out), then
    `rows`, the two usual ones unless given; a row given as text is written as it is."""
    first = {name: value for name, value in {**_HEAD, **head}.items() if value is not None}
    lines = [first, *(rows or _PLAN_ROWS)]
    text = "".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines)
    path = tmp_path / "plan.jsonl"
    path.write_bytes(text.encode("utf-8"))
    return path


def _written(rows: list[dict[str, Any]], **counts: int) -> dict[str, Any]:
    """An enforcing call's answer over `rows`."""
    return MemoryApplyOutput(
        action="expire", dry_run=False, target="rows", matched=len(rows), rows=rows, **counts
    ).model_dump()


_APPLIED = _written(
    [
        {"memory_key": "note/a", "status": "applied", "version": _BIG + 5},
        {"memory_key": "note/pinned", "status": "noop", "version": 12, "pinned": True},
    ],
    applied=1,
    noop=1,
)


def test_a_preview_writes_the_rows_that_would_apply_with_their_versions_as_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Five rows, one refused by a lock: the file holds the head with the action's block
    and the four rows that would apply, in the answer's order, each with its version as
    decimal text and its marks. The refused row, a version as a number, a memory's text,
    a head without the block or a head without the id drawn for this preview fails."""
    _wired(monkeypatch, tmp_path, _Wire(_preview_of(5, refused=2)))
    out_file = tmp_path / "plan.jsonl"
    out_file.write_text("an older plan\n", encoding="utf-8")
    code, out, err = _run(
        capsys, "--tag", "old", "--user-id", "u1", *_EXPIRE, "--out", str(out_file)
    )
    assert (code, err) == (0, "")
    lines = [json.loads(line) for line in out_file.read_bytes().decode("utf-8").splitlines()]
    assert re.fullmatch(r"[0-9a-f]{32}", lines[0].get("preview_id", ""))
    assert lines == [
        {**_HEAD, "preview_id": lines[0]["preview_id"], "user_id": "u1"},
        *(
            {
                "memory_key": f"note/{i}",
                "version": str(_VERSION + i),
                "pinned": i == 1,
                "verified": False,
                "has_files": False,
            }
            for i in (0, 1, 3, 4)
        ),
    ]
    assert "the text of" not in out_file.read_text(encoding="utf-8")
    assert out.split("\n")[-4:] == [
        "  would_apply note/4",
        f"wrote 4 rows to {out_file}",
        "dry run: nothing was written; apply this plan with `loom memory apply "
        f"--namespace team --from {out_file} --apply`",
        "",
    ]
    assert "  refused note/2: locked no_delete: audit" in out


def test_a_delete_plan_has_no_block_in_its_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(_preview_of(1)))
    out_file = tmp_path / "plan.jsonl"
    flags = ("--key", "note/0", "--action", "delete", "--reason", "cleanup")
    assert _run(capsys, *flags, "--out", str(out_file))[0] == 0
    head = json.loads(out_file.read_text(encoding="utf-8").split("\n")[0])
    del head["preview_id"]
    assert head == {k: v for k, v in {**_HEAD, "action": "delete"}.items() if k != "expire"}


def test_a_preview_is_always_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    assert _run(capsys, "--tag", "old", *_EXPIRE)[0] == 0
    assert _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(tmp_path / "plan.jsonl"))[0] == 0
    assert _run(capsys, "--tag", "old", *_EXPIRE, "--dry-run")[0] == 0
    assert [body["dry_run"] for body in wire.bodies] == [True, True, True]


def test_apply_without_from_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    out_file = tmp_path / "plan.jsonl"
    for more in ((), ("--out", str(out_file))):
        code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--apply", *more)
        assert (code, out) == (1, "")
        assert "--apply sends a plan file: preview with --out <file>, then run --from" in err
    assert wire.bodies == [] and not out_file.exists()


def test_key_and_query_targets_are_sent_as_keys_and_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    assert _run(capsys, "--key", "note/a", "--key", "note/b", *_EXPIRE)[0] == 0
    assert _run(capsys, "--query", "stale notes", "--min-score", "0.6", *_EXPIRE)[0] == 0
    assert _run(capsys, "--query", "stale notes", "--limit", "7", *_EXPIRE)[0] == 0
    by_keys, scored, plain = wire.bodies
    assert by_keys["target"] == {"keys": ["note/a", "note/b"]} and "limit" not in by_keys
    assert scored["target"] == {"search": {"query": "stale notes", "min_score": 0.6}}
    assert (scored["limit"], plain["limit"]) == (100, 7)
    assert plain["target"] == {"search": {"query": "stale notes"}}


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ((), "name one target: --key, the filter flags, or --query"),
        (("--pinned", "no"), "name one target: --key, the filter flags, or --query"),
        (("--key", "k", "--tag", "old"), "name one target"),
        (("--key", "k", "--pinned", "no"), "name one target"),
        (("--key", "k", "--query", "q"), "name one target"),
        (("--query", "q", "--source-trace", "import:7"), "name one target"),
        (("--tag", "old", "--min-score", "0.5"), "--min-score applies to --query"),
        (("--key", "k", "--limit", "5"), "--limit applies to the filter flags and --query"),
        (
            tuple(part for i in range(501) for part in ("--key", f"k{i}")),
            "--key names at most 500 memories",
        ),
    ],
)
def test_two_kinds_of_target_are_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    message: str,
) -> None:
    """No target, two kinds, a narrowing flag with no selecting flag, and a flag of
    another kind of target send nothing."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, *flags, *_EXPIRE)
    assert (code, out) == (1, "")
    assert message in err and wire.bodies == []


@pytest.mark.parametrize("flag", ["--agent", "--action", "--reason"])
def test_a_preview_without_agent_action_or_reason_is_refused_with_the_flags_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    given = {"--agent": "bot", "--action": "delete", "--reason": "cleanup"}
    flags = [part for name, value in given.items() if name != flag for part in (name, value)]
    code, out, err = _cli(capsys, "--tag", "old", *flags)
    assert (code, out) == (1, "")
    assert f"a preview needs {flag}" in err and wire.bodies == []


def test_a_preview_without_versions_writes_no_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind answers a dry run with no `version_text`: `--out`
    says so, exits 1 and leaves no file; without `--out` the preview is printed."""
    versionless = {
        **ANSWER,
        "rows": [
            {name: value for name, value in row.items() if name != "version_text"}
            for row in ANSWER["rows"]
        ],
    }
    _wired(monkeypatch, tmp_path, _Wire(versionless))
    out_file = tmp_path / "plan.jsonl"
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(out_file))
    assert (code, out) == (1, "")
    assert "this server's preview carries no versions: a plan cannot be written" in err
    assert not out_file.exists()
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE)
    assert code == 0 and out.split("\n")[-2] == HINT


def test_json_prints_the_answer_alone_and_out_still_writes_the_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    out_file = tmp_path / "plan.jsonl"
    code, out, err = _run(capsys, "--tag", "old", *_EXPIRE, "--json", "--out", str(out_file))
    assert (code, err) == (0, "") and json.loads(out) == ANSWER
    assert len(out_file.read_text(encoding="utf-8").splitlines()) == 3
    code, out, err = _cli(capsys, "--from", str(out_file), "--apply", "--json")
    assert (code, err) == (0, "") and json.loads(out) == _APPLIED


# --- the apply form ---


def test_from_without_apply_prints_what_would_be_sent_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    # The file's text is its writer's: a line break in it stays on its line.
    plan = _plan_file(
        tmp_path,
        {"memory_key": "note/a\nb", "version": str(_BIG), "pinned": True},
        _PLAN_ROWS[1],
        reason="clean\tup",
        user_id="u1",
    )
    for more in ((), ("--dry-run",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, err) == (0, "")
        assert out.split("\n") == [
            "would send: expire of 2 rows in acme/team as agent bot (user u1, session -); "
            "reason: clean\\tup",
            f"  note/a\\nb @ {_BIG}",
            "  note/pinned @ 12",
            APPLY_HINT,
            "",
        ]
    assert wire.bodies == []


def test_from_with_json_and_no_apply_prints_the_request_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Standard output holds the request `--apply` would send, as JSON alone; the hint
    that nothing was sent goes to standard error."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    code, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--json")
    assert code == 0
    request = json.loads(out)
    assert request["target"] == {"rows": _PLAN_ROWS} and request["dry_run"] is False
    assert err == APPLY_HINT + "\n"
    assert wire.bodies == []


def test_apply_sends_the_rows_of_the_plan_file_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One enforcing call: the head's identity, action, block and reason over the file's
    rows at their versions. A filter, a `limit`, a row not in the file, a mark or
    another identity than the head's in the body fails."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(
        tmp_path,
        {**_PLAN_ROWS[0], "pinned": False, "verified": True, "has_files": False},
        _PLAN_ROWS[1],
        agent="other-bot",
        user_id="u1",
        session_id="s1",
    )
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    assert wire.bodies == [
        {
            "org": "acme",
            "namespace": "team",
            "agent": "other-bot",
            "user_id": "u1",
            "session_id": "s1",
            "run_id": "-",
            "target": {"rows": _PLAN_ROWS},
            "action": "expire",
            "expire": {"ttl_seconds": 86400},
            "reason": "cleanup",
            "dry_run": False,
        }
    ]
    assert out.split("\n") == [
        "  applied note/a",
        "  noop note/pinned [pinned]",
        "applied 1, refused 0, unchanged 1, failed 0",
        "",
    ]


def test_from_dash_reads_the_plan_from_standard_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    data = _plan_file(tmp_path).read_bytes()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    code, _, err = _cli(capsys, "--from", "-", "--apply")
    assert (code, err) == (0, "")
    assert wire.bodies[0]["target"] == {"rows": _PLAN_ROWS}
    assert wire.keys == [f"plan-{hashlib.sha256(data).hexdigest()}"]


@pytest.mark.parametrize(
    "flags",
    [
        ("--agent", "bot"),
        ("--action", "expire"),
        ("--reason", "cleanup"),
        ("--expire-ttl-seconds", "60"),
        ("--expire-until", "2031-01-01"),
        ("--spec", "{}"),
        ("--user-id", "u1"),
        ("--session-id", "s1"),
        ("--key", "note/a"),
        ("--query", "notes"),
        ("--min-score", "0.5"),
        ("--tag", "old"),
        ("--any-tag", "old"),
        ("--type", "semantic"),
        ("--key-prefix", "note/"),
        ("--created-before", "2030-01-01"),
        ("--created-after", "2029-01-01"),
        ("--confidence-lte", "0.4"),
        ("--source-trace", "import:7"),
        ("--pinned", "no"),
        ("--verified", "no"),
        ("--has-files", "yes"),
        ("--limit", "100"),
        ("--out", "other.jsonl"),
    ],
)
def test_a_flag_beside_from_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, str],
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *flags, *more)
        assert (code, out) == (1, "")
        assert (
            "--from takes the action, the identity, the reason and the rows from the file: "
            "name no other" in err
        )
    assert wire.bodies == []


@pytest.mark.parametrize(
    ("head", "org", "message"),
    [
        ({"namespace": "other"}, ("--org", "acme"), "this plan is for acme/other, not acme/team"),
        ({"org": "globex"}, ("--org", "acme"), "this plan is for globex/team, not acme/team"),
        # With no --org the org is the token's; the test's token names none, which the
        # command reads as `dev`.
        ({}, (), "this plan is for acme/team, not dev/team"),
    ],
)
def test_a_plan_file_of_another_namespace_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: dict[str, str],
    org: tuple[str, ...],
    message: str,
) -> None:
    """A plan of another namespace, of another org than `--org`, and of another org than
    the token's send nothing, with rows or without."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, **head)
    for more in ((), ("--apply",)):
        code = cli.main(
            ["memory", "apply", "--namespace", "team", *org, "--from", str(plan), *more]
        )
        printed = capsys.readouterr()
        assert (code, printed.out) == (1, "")
        assert message in printed.err
    assert wire.bodies == []


def test_the_tokens_org_applies_a_plan_of_that_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, org="dev")
    code = cli.main(["memory", "apply", "--namespace", "team", "--from", str(plan), "--apply"])
    assert code == 0 and wire.bodies[0]["org"] == "dev"


_ROW = json.dumps(_PLAN_ROWS[0])


@pytest.mark.parametrize(
    ("head", "rows", "message"),
    [
        ({}, ("not json",), "line 2: not a JSON object"),
        ({}, ('["note/a", "12"]',), "line 2: not a JSON object"),
        (
            {"plan": "memory.clear"},
            (),
            'line 1: not a plan\'s head: it has no "plan": "memory.apply"',
        ),
        ({"plan": None}, (), "line 1: not a plan's head"),
        ({"org": None}, (), "line 1: the head has no `org`"),
        ({"namespace": None}, (), "line 1: the head has no `namespace`"),
        ({"agent": ""}, (), "line 1: the head has no `agent`"),
        ({"action": None}, (), "line 1: the head has no `action`"),
        ({"reason": None}, (), "line 1: the head has no `reason`"),
        ({"user_id": 7}, (), "line 1: the head's `user_id` is not text"),
        ({"action": "purge"}, (), "line 1: the head's action is not one of delete, expire"),
        ({"expire": None}, (), "line 1: the head has no `expire` block"),
        ({"action": "lock"}, (), "line 1: the head has no `lock` block"),
        ({}, ('{"version": "12"}',), "line 2: a row needs a `memory_key` as text"),
        ({}, ('{"memory_key": 7, "version": "12"}',), "line 2: a row needs a `memory_key`"),
        ({}, (_ROW, '{"memory_key": "b"}'), "line 3: a row's `version` is decimal digits"),
        ({}, ('{"memory_key": "b", "version": 12}',), "line 2: a row's `version` is decimal"),
        ({}, ('{"memory_key": "b", "version": "1e3"}',), "line 2: a row's `version` is decimal"),
        ({}, ('{"memory_key": "b", "version": "-1"}',), "line 2: a row's `version` is decimal"),
        ({}, (_ROW, "", _ROW), "line 4: its key is on an earlier line"),
        (
            {},
            tuple(json.dumps({"memory_key": f"k{i}", "version": "1"}) for i in range(1001)),
            "holds 1001 rows: a plan holds at most 1000",
        ),
    ],
)
def test_a_malformed_or_oversized_plan_file_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    head: dict[str, Any],
    rows: tuple[str, ...],
    message: str,
) -> None:
    """Each way a file is not a plan, and 1,001 rows: the refusal names the file and,
    where one is at fault, its line, with `--apply` and without, and nothing is sent."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path, *(rows or (_ROW,)), **head)
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, out) == (1, "")
        assert str(plan) in err and message in err
    assert wire.bodies == []


def test_a_file_that_is_not_a_plan_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty file, bytes that are not UTF-8 and a file that does not exist."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = tmp_path / "plan.jsonl"
    for data, message in ((b"\n\n", "has no head line"), (b"\xff\xfe{", "is not UTF-8 text")):
        plan.write_bytes(data)
        code, out, err = _cli(capsys, "--from", str(plan), "--apply")
        assert (code, out) == (1, "")
        assert f"{plan} {message}" in err
    code, out, err = _cli(capsys, "--from", str(tmp_path / "absent.jsonl"), "--apply")
    assert (code, out) == (1, "") and "absent.jsonl" in err
    assert wire.bodies == []


def test_an_empty_plan_sends_nothing_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A preview with no row to change writes a plan of its head alone, and applying it
    sends nothing."""
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1, refused=0), write=_APPLIED))
    plan = tmp_path / "plan.jsonl"
    code, out, _ = _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(plan))
    assert code == 0 and f"wrote 0 rows to {plan}" in out
    for more in ((), ("--apply",)):
        code, out, err = _cli(capsys, "--from", str(plan), *more)
        assert (code, out, err) == (0, "the plan holds no row: nothing to send\n", "")
        # With --json, standard output holds JSON or nothing.
        code, out, err = _cli(capsys, "--from", str(plan), "--json", *more)
        assert (code, out, err) == (0, "", "the plan holds no row: nothing to send\n")
    assert [body["dry_run"] for body in wire.bodies] == [True]


@pytest.mark.parametrize(
    ("status", "detail", "counts", "code"),
    [
        ("refused", "PRECONDITION_FAILED: the row changed since the preview", {"refused": 1}, 1),
        ("refused", "NOT_FOUND: no live row", {"refused": 1}, 1),
        ("failed", "TimeoutError: see the server log", {"failed": 1}, 1),
        ("noop", "", {"noop": 1}, 0),
    ],
)
def test_the_exit_code_is_non_zero_when_a_row_was_refused_or_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
    detail: str,
    counts: dict[str, int],
    code: int,
) -> None:
    """One row applied and one refused, failed or unchanged: each is printed with its
    status and why, and only an answer of applied and unchanged rows exits 0."""
    rows = [
        {"memory_key": "note/a", "status": "applied", "version": _BIG + 5},
        {"memory_key": "note/pinned", "status": status, "version": 12, "detail": detail},
    ]
    _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_written(rows, applied=1, **counts)))
    got, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--apply")
    assert (got, err) == (code, "")
    count = {"refused": 0, "noop": 0, "failed": 0, **counts}
    assert out.split("\n") == [
        "  applied note/a",
        f"  {status} note/pinned" + (f": {detail}" if detail else ""),
        f"applied 1, refused {count['refused']}, unchanged {count['noop']}, "
        f"failed {count['failed']}",
        "",
    ]


def test_a_refused_call_is_printed_as_the_server_words_it_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind refuses `target.rows`."""
    refusal = {
        "detail": {
            "code": "VALIDATION_FAILED",
            "message": "request body failed validation",
            "errors": [
                {
                    "type": "extra_forbidden",
                    "loc": ["target", "rows"],
                    "msg": "Extra inputs are not permitted",
                }
            ],
        }
    }
    _wired(monkeypatch, tmp_path, _Wire(refusal, status=422))
    code, out, err = _cli(capsys, "--from", str(_plan_file(tmp_path)), "--apply")
    assert (code, out) == (1, "")
    assert "target.rows: Extra inputs are not permitted" in err


def test_the_same_file_sends_the_same_idempotency_key_and_an_edited_file_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    data = plan.read_bytes()
    for _ in range(2):
        assert _cli(capsys, "--from", str(plan), "--apply")[0] == 0
    # One row's line deleted: another file, so another request.
    plan.write_bytes(b"".join(data.splitlines(keepends=True)[:2]))
    assert _cli(capsys, "--from", str(plan), "--apply")[0] == 0
    first, second, edited = wire.keys
    assert first == second == f"plan-{hashlib.sha256(data).hexdigest()}"
    assert edited == f"plan-{hashlib.sha256(plan.read_bytes()).hexdigest()}" != first
    assert wire.bodies[0] == wire.bodies[1]
    assert wire.bodies[2]["target"] == {"rows": _PLAN_ROWS[:1]}


def test_two_previews_of_the_same_rows_send_two_idempotency_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A plan whose rows all failed is applied again from a new preview: the second
    preview of the same answer is another file, so its apply is another request and not
    the stored answer of the first. One file applied twice is one request."""
    rows = [{"memory_key": "note/0", "status": "failed", "detail": "TimeoutError: see the log"}]
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1), write=_written(rows, failed=1)))
    plans = [tmp_path / "first.jsonl", tmp_path / "second.jsonl"]
    for plan in plans:
        assert _run(capsys, "--tag", "old", *_EXPIRE, "--out", str(plan))[0] == 0
        assert _cli(capsys, "--from", str(plan), "--apply")[0] == 1
    assert _cli(capsys, "--from", str(plans[1]), "--apply")[0] == 1
    # In the order sent: a preview and its apply, twice, then the second file again.
    assert [body["dry_run"] for body in wire.bodies] == [True, False, True, False, False]
    first, second, again = wire.keys[1], wire.keys[3], wire.keys[4]
    assert first != second == again
    assert [key.startswith("plan-") for key in (first, second)] == [True, True]
    assert wire.bodies[1] == wire.bodies[3] == wire.bodies[4]


def test_a_connection_lost_during_the_apply_exits_non_zero_and_a_rerun_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every send of the first run fails before an answer: the run exits 1 and says to
    run the same command again. The rerun sends the same key and body and prints each
    row's status."""
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER, write=_APPLIED))
    plan = _plan_file(tmp_path)
    wire.lost = True
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, out) == (1, "")
    assert (
        "the call did not answer; run the same command again: it sends the same request, "
        "and rows already changed are reported, not changed twice" in err
    )
    lost = len(wire.bodies)
    assert lost >= 1
    wire.lost = False
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    assert len(wire.bodies) == lost + 1
    assert set(wire.keys) == {f"plan-{hashlib.sha256(plan.read_bytes()).hexdigest()}"}
    assert all(body == wire.bodies[-1] for body in wire.bodies)
    assert out.split("\n")[:2] == ["  applied note/a", "  noop note/pinned [pinned]"]


def test_a_plan_of_a_thousand_rows_round_trips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """1,000 rows written by a preview and sent back from its file: a row lost or
    reordered, or a version off by one digit, fails."""
    rows = [{"memory_key": f"note/{i}", "version": str(_VERSION + i)} for i in range(1000)]
    done = _written([{**row, "status": "applied"} for row in rows], applied=1000)
    wire = _wired(monkeypatch, tmp_path, _Wire(_preview_of(1000), write=done))
    plan = tmp_path / "plan.jsonl"
    code, out, _ = _run(capsys, "--tag", "old", "--limit", "1000", *_EXPIRE, "--out", str(plan))
    assert code == 0 and f"wrote 1000 rows to {plan}" in out
    code, out, err = _cli(capsys, "--from", str(plan), "--apply")
    assert (code, err) == (0, "")
    preview, sent = wire.bodies
    assert preview["dry_run"] is True and sent["dry_run"] is False
    assert sent["target"] == {"rows": rows}
    assert out.split("\n")[-2] == "applied 1000, refused 0, unchanged 0, failed 0"
