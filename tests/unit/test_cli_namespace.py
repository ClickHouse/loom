"""`loom namespace list` (the Python SDK's command): one line for each namespace
`namespace.list_mine` answers, with whether it is in the caller's sessions.

These tests fail when the last column says anything but the served `in_sessions`, when a
missing field is printed as `yes` or `no`, when a `no` names no way to take the namespace
up or offers one that cannot work for an inherited row, and when `--json` prints anything
but the served rows.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from server.cli.login import SDK_COMMANDS
from server.identity.api.models import NamespaceListMineOutput, _MineEntry
from tests.unit.test_cli_curator import _wired

# The header over rows whose widest role and kind are `viewer` and `memory`.
HEADER = "NAMESPACE  ROLE    KIND    IN YOUR SESSIONS"
TAKE_UP = "Take one up: loom call namespace.mark_seen namespace="
CREATOR = "A namespace this token inherits is taken up by the person who made the token."


def _row(namespace: str, in_sessions: bool | None, **more: Any) -> dict[str, Any]:
    """A row as the server's output model serves it."""
    fields = {"role": "viewer", **more}
    entry = _MineEntry(namespace=namespace, in_sessions=in_sessions, **fields)
    served: dict[str, Any] = NamespaceListMineOutput(rows=[entry]).model_dump(mode="json")
    row: dict[str, Any] = served["rows"][0]
    return row


class _Wire:
    """A server that answers every `namespace.list_mine` with `rows` and keeps the bodies
    it was sent."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/namespace.list_mine"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"rows": self.rows})


def _list(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str], str]:
    code = cli.main(["namespace", "list", "--org", "acme", *args])
    printed = capsys.readouterr()
    return code, printed.out.split("\n"), printed.err


def test_the_command_is_in_both_command_lists() -> None:
    assert "namespace" in cli.COMMANDS and "namespace" in SDK_COMMANDS


def test_list_prints_the_column_from_the_served_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`yes` for `true`, `no` for `false` and a dash for `null`, each cell on one line and
    the columns as wide as their widest cell."""
    rows = [
        _row("team-platform", True, role="admin"),
        _row("billing", False),
        _row("col-research", None, kind="collection", role="writer"),
        # The name is its creator's text: a line break in it stays on the row's line.
        _row("odd\nname", True),
    ]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert wire.bodies[0]["org"] == "acme"
    assert out == [
        "NAMESPACE      ROLE    KIND        IN YOUR SESSIONS",
        "team-platform  admin   memory      yes",
        "billing        viewer  memory      no",
        "col-research   writer  collection  -",
        "odd\\nname      viewer  memory      yes",
        TAKE_UP + "billing",
        "",
    ]


def test_a_row_that_reads_no_prints_the_take_up_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line names the first row the caller's own call takes up; with every row in
    the caller's sessions there is no such line."""
    rows = [_row("team", True), _row("billing", False), _row("support", False)]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-2:] == [TAKE_UP + "billing", ""]
    assert sum(line.startswith("Take one up") for line in out) == 1
    assert CREATOR not in out
    wire.rows = [_row("team", True)]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == [HEADER, "team       viewer  memory  yes", ""]


def test_an_inherited_row_that_reads_no_names_the_creator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token's own visit does not take up what its creator did not: an inherited `no`
    gets the creator's line and is never named in the take-up command."""
    rows = [_row("team", False, inherited=True), _row("billing", False)]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-3:] == [TAKE_UP + "billing", CREATOR, ""]
    wire.rows = [_row("team", False, inherited=True)]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-2:] == [CREATOR, ""]
    assert not any(line.startswith("Take one up") for line in out)


def test_a_missing_field_prints_a_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that serves no `in_sessions` states nothing: a dash, never `no`, and no
    line that tells the caller to take a namespace up."""
    row = _row("team", None)
    del row["in_sessions"]
    _wired(monkeypatch, tmp_path, _Wire([row]))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == [HEADER, "team       viewer  memory  -", ""]


def test_json_prints_the_rows_as_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("team", True), _row("billing", False), _row("shared", False, inherited=True)]
    _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys, "--json")
    assert (code, err) == (0, "")
    assert json.loads("\n".join(out)) == rows
    assert not any(line.startswith(("Take one up", "A namespace")) for line in out)


def test_no_row_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire([]))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == ["You reach no namespace in acme.", ""]
