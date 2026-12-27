"""`loom compliance declassify`: the dry run's print ending with the command that applies
it, which parses back to the dry run's request, a stale confirm refused on standard error,
a confirm that names the rows it left, the answer's notes on standard error, an item by
the id a dry run shows, a review of one run, an answer without a field the command sent
exiting 1, and usage errors."""

from __future__ import annotations

import argparse
import json
import shlex
from typing import Any

import pytest
from loom import cli_compliance, cli_declassify, cli_output
from loom.errors import LoomError

HASH = "b" * 64
ANSWER = {
    "dry_run": True,
    "count": 3,
    "titles": [{"kind": "memory", "id": "m1", "title": "Pricing notes"}],
    "titles_truncated": False,
    "unreadable": [{"unreadable_namespaces": 1, "rows": 2}],
    "dropped_namespaces": ["legal"],
    "preview_sha256": HASH,
    "declassified": 0,
    "moved_to_target": 0,
}


def _args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    cli_compliance.add_parser(sub)
    return parser.parse_args(["compliance", "declassify", *argv])


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []

    async def call(args: argparse.Namespace, base_url: str | None, request: dict[str, Any]) -> Any:
        requests.append(request)
        if request.get("preview_sha256") == "c" * 64:
            error = LoomError("stale")
            error.code = "PRECONDITION_FAILED"
            error.detail = {"code": "PRECONDITION_FAILED", "reason": "preview_changed"}
            raise error
        return {**ANSWER, "dry_run": request["dry_run"]}

    monkeypatch.setattr(cli_declassify, "_call", call)
    return requests


def test_the_dry_run_prints_its_apply_command(
    sent: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args("--namespace", "team", "--filter", "tags=x y", "--drop", "legal", "--dry-run")
    assert cli_compliance.run(args, None) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "3 rows"
    assert "memory m1  Pricing notes" in out
    assert "2 rows you cannot read (1 label namespaces you cannot read)" in out
    assert "dropping: legal" in out
    assert out[-1] == (
        "apply: loom compliance declassify --namespace team --filter 'tags=x y' --drop legal "
        f"--confirm {HASH}"
    )
    assert sent == [
        {
            "namespace": "team",
            "dry_run": True,
            "filter": {"tags": ["x y"]},
            "drop_namespaces": ["legal"],
        }
    ]


def test_the_apply_command_parses_back_to_the_dry_runs_request(
    sent: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    """Split as a shell splits it, the printed command parses to the dry run's request with
    its preview: a value that starts with `-` prints as `--flag=value`, which the parser
    reads back, and the server prints without its query or fragment."""
    args = _args(
        "--namespace",
        "team",
        "--run",
        "r1",
        "--reviewed",
        "--reason",
        "-checked by ops",
        "--server",
        "https://loom.example.com/?token=t#frag",
        "--dry-run",
    )
    assert cli_compliance.run(args, None) == 0
    line = capsys.readouterr().out.splitlines()[-1]
    words = shlex.split(line.removeprefix("apply: "))
    assert words[:3] == ["loom", "compliance", "declassify"]
    assert "--reason=-checked by ops" in words
    assert "token=t" not in line and "frag" not in line
    again = _args(*words[3:])
    assert again.server == "https://loom.example.com/"
    assert cli_declassify.body(again) == {**sent[0], "dry_run": False, "preview_sha256": HASH}


@pytest.mark.parametrize("as_json", [False, True])
def test_the_answers_notes_go_to_standard_error_after_a_text_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    answer = {**ANSWER, "ignored_args": ["limit"], "degraded": ["titles"]}

    async def call(args: argparse.Namespace, base_url: str | None, request: dict[str, Any]) -> Any:
        return answer

    monkeypatch.setattr(cli_declassify, "_call", call)
    argv = ["--namespace", "team", "--run", "r1", "--reason", "r", "--dry-run"]
    assert cli_compliance.run(_args(*argv, *(["--json"] if as_json else [])), None) == 0
    out, err = capsys.readouterr()
    if as_json:
        assert json.loads(out) == answer and err == ""
    else:
        assert out.splitlines()[0] == "3 rows"
        assert err.splitlines() == [
            cli_output.ignored_line(answer),
            "degraded: titles",
        ]


def test_a_stale_confirm_exits_1(
    sent: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args("--namespace", "team", "--run", "r1", "--drop", "legal", "--confirm", "c" * 64)
    assert cli_compliance.run(args, None) == 1
    assert capsys.readouterr().err.startswith("PRECONDITION_FAILED (preview_changed)")


def test_a_review_sends_no_drop(
    sent: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args("--namespace", "team", "--run", "r1", "--reviewed", "--dry-run")
    assert cli_compliance.run(args, None) == 0
    assert sent == [{"namespace": "team", "dry_run": True, "run": "r1", "reviewed": True}]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "3 Declared complete writes of this run"
    assert out[-1].endswith(f"--run r1 --reviewed --confirm {HASH}")


def test_a_reviewed_confirm_says_writes_may_wait_for_the_next_review() -> None:
    """Fails when a review's answer reads as settling the run: it marks a bounded number
    of writes and none of the last minute, and the answer does not say whether it left
    any."""
    args = _args("--namespace", "team", "--run", "r1", "--reviewed", "--confirm", HASH)
    done = {**ANSWER, "dry_run": False}
    assert cli_declassify.render(args, done) == [
        "marked 3 Declared complete writes of run r1 reviewed",
        "writes past the review's bound or from the last minute wait for the next review: "
        "run --dry-run again to see them",
    ]


def test_a_confirm_says_which_rows_it_left(capsys: pytest.CaptureFixture[str]) -> None:
    args = _args("--namespace", "team", "--run", "r1", "--drop", "legal", "--confirm", HASH)
    done = {**ANSWER, "dry_run": False, "declassified": 2, "moved_to_target": 1}
    assert cli_declassify.render(args, done) == [
        "declassified 2 of 3 rows (1 moved to the target)",
        "1 rows changed since the selection was read, or another write held them, and were "
        "left as they were: run --dry-run again",
    ]
    assert cli_declassify.render(args, {**done, "declassified": 3}) == [
        "declassified 3 of 3 rows (1 moved to the target)"
    ]


def test_an_item_takes_the_id_a_dry_run_shows() -> None:
    item = f"document:{'d' * 64}"
    args = _args("--namespace", "team", "--item", item, "--drop", "legal", "--dry-run")
    assert cli_declassify.body(args)["items"] == [{"kind": "document", "id": "d" * 64}]


@pytest.mark.parametrize(
    "argv",
    [
        ("--namespace", "team", "--drop", "legal", "--dry-run"),
        ("--namespace", "team", "--run", "r1", "--item", "memory:m1", "--dry-run"),
        ("--namespace", "team", "--item", "row:m1", "--drop", "legal", "--dry-run"),
        ("--namespace", "team", "--filter", "colour=red", "--dry-run"),
        ("--namespace", "team", "--run", "r1", "--reviewed", "--drop", "legal", "--dry-run"),
    ],
)
def test_a_usage_error_exits_2(
    sent: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    assert cli_compliance.run(_args(*argv), None) == 2
    assert sent == []
    assert capsys.readouterr().err.startswith("loom compliance: ")


def test_the_mode_is_required() -> None:
    with pytest.raises(SystemExit) as e:
        _args("--namespace", "team", "--run", "r1")
    assert e.value.code == 2


def _answering(monkeypatch: pytest.MonkeyPatch, ignored: list[str], declassified: int = 0) -> None:
    """Answer each call as a server that did not apply `ignored` and names it, with
    `declassified` rows rewritten on a confirm."""

    async def call(args: argparse.Namespace, base_url: str | None, request: dict[str, Any]) -> Any:
        done = 0 if request["dry_run"] else declassified
        return {
            **ANSWER,
            "dry_run": request["dry_run"],
            "declassified": done,
            "ignored_args": ignored,
        }

    monkeypatch.setattr(cli_declassify, "_call", call)


@pytest.mark.parametrize("as_json", [False, True])
def test_a_dry_run_the_server_answered_without_a_sent_field_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    """A preview made without a field the command sent is no preview of the request: no
    preview and no apply command are printed, and nothing was stored, so the line asks
    for the same call after the upgrade."""
    _answering(monkeypatch, ["reviewed"])
    argv = ["--namespace", "team", "--run", "r1", "--reviewed", "--dry-run"]
    assert cli_compliance.run(_args(*argv, *(["--json"] if as_json else [])), None) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "not applied by this server: reviewed; try again after the upgrade\n"


_DROP = ("--run", "r1", "--drop", "legal", "--reason", "why")
_REVIEW = ("--run", "r1", "--reviewed", "--reason", "why")
_STORED_IT = "not applied by this server: reason; the server stored the call without it"


@pytest.mark.parametrize(
    ("selector", "declassified", "ignored", "line"),
    [
        (_DROP, 2, ["reason"], _STORED_IT),
        (
            _DROP,
            2,
            ["reason", "drop_namespaces", "limit"],
            "not applied by this server: drop_namespaces, reason; the server stored the call "
            "without them",
        ),
        # No row rewritten: no audit row or journal record was written, so the same confirm
        # is asked for after the upgrade.
        (_DROP, 0, ["reason"], "not applied by this server: reason; try again after the upgrade"),
        # A review rewrites no row and writes its audit row: it stands.
        (_REVIEW, 0, ["reason"], _STORED_IT),
        # A server that did not read `reviewed` recorded no review: nothing stands.
        (
            _REVIEW,
            0,
            ["reviewed"],
            "not applied by this server: reviewed; try again after the upgrade",
        ),
    ],
    ids=["one-field", "two-fields", "no-row-rewritten", "review", "review-ignored"],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_a_confirm_the_server_answered_without_a_sent_field_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selector: tuple[str, ...],
    declassified: int,
    ignored: list[str],
    line: str,
    as_json: bool,
) -> None:
    """A confirm that stood without a field it sent, one that rewrote rows or marked a run
    reviewed, says the server stored it and never asks for the write again; one that
    rewrote no row, a review whose `reviewed` the server ignored included, stored nothing
    and is asked for after the upgrade. A field the command did not send (`limit`) is not
    named."""
    _answering(monkeypatch, ignored, declassified)
    argv = ["--namespace", "team", *selector, "--confirm", HASH]
    assert cli_compliance.run(_args(*argv, *(["--json"] if as_json else [])), None) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"{line}\n"
