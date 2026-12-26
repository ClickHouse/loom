"""`loom compliance declassify`: the dry run's print ending with the command that applies
it, a stale confirm refused on standard error, a confirm that names the rows it left, an
item by the id a dry run shows, a review of one run, and usage errors."""

from __future__ import annotations

import argparse
from typing import Any

import pytest
from loom import cli_compliance, cli_declassify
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


def test_a_confirm_says_which_rows_it_left(capsys: pytest.CaptureFixture[str]) -> None:
    args = _args("--namespace", "team", "--run", "r1", "--drop", "legal", "--confirm", HASH)
    done = {**ANSWER, "dry_run": False, "declassified": 2, "moved_to_target": 1}
    assert cli_declassify.render(args, done) == [
        "declassified 2 of 3 rows (1 moved to the target)",
        "1 rows changed since the selection was read and were left as they were: run "
        "--dry-run again",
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
