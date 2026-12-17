"""`loom lookup` (the Python SDK's command): what each lookup sends, the one line a place
it prints, and its exit code.

The server is an `httpx.MockTransport` that records each body. These fail when a lookup
asks for a block it does not print, when an ambiguous name or an empty answer exits 0,
and when a refusal exits 0.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_lookup

from server.cli.login import SDK_COMMANDS
from tests.unit.test_cli_curator import _wired

NS = "code-api"
DEFINITIONS = [
    {"path": "src/parser.py", "start_line": 40, "kind": "function", "symbol": "Parser.parse"},
    {"path": "src/lexer.py", "start_line": 7, "kind": "function", "symbol": "Lexer.parse"},
]
EDGES = [
    {"path": "src/main.py", "line": 12, "from_symbol": "main", "to_symbol": "Parser.parse"},
    {"path": "tests/test_parser.py", "line": 30, "from_symbol": "test_parse"},
]
ENTRIES = [
    {"kind": "class", "qualified_name": "Parser", "start_line": 10, "end_line": 90},
    {"kind": "function", "signature": "def parse(self, text)", "start_line": 40, "end_line": 60},
]


class _Server:
    """Answers every call with `reply` (a body, or a `(status, body)` pair) and records
    the op and body of each."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        status, answer = self.reply if isinstance(self.reply, tuple) else (200, self.reply)
        return httpx.Response(status, json=answer)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[Any], _Server]:
    def wire(reply: Any) -> _Server:
        return _wired(monkeypatch, tmp_path, _Server(reply))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["lookup", *argv, "--org", "acme", "--namespace", NS])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_registered() -> None:
    assert ("lookup", cli_lookup) in cli.FAMILIES and "lookup" in cli.COMMANDS
    assert len(SDK_COMMANDS["lookup"]) <= 200


def test_def_prints_one_definition_a_line_and_asks_for_no_source(wired, capsys) -> None:
    server = wired({"definitions": DEFINITIONS[:1]})
    assert _run(capsys, "def", "parse") == (0, "src/parser.py:40  function  Parser.parse\n", "")
    ((op, body),) = server.sent
    assert (op, body["org"], body["namespace"], body["name"]) == (
        "code.symbol",
        "acme",
        NS,
        "parse",
    )
    assert not any(body[k] for k in cli_lookup._PLACES_ONLY)


def test_def_of_an_ambiguous_name_prints_each_and_exits_3(wired, capsys) -> None:
    wired({"definitions": DEFINITIONS, "ambiguous": True})
    code, out, _ = _run(capsys, "def", "parse")
    assert code == cli_lookup.AMBIGUOUS
    assert out.splitlines() == [
        "src/parser.py:40  function  Parser.parse",
        "src/lexer.py:7  function  Lexer.parse",
    ]


def test_def_of_a_name_the_index_lacks_exits_4(wired, capsys) -> None:
    wired({"definitions": [], "candidates": [{"path": "README.md"}]})
    assert _run(capsys, "def", "nope") == (4, "", "no definition of that name in the index\n")


def test_callers_prints_one_call_site_a_line(wired, capsys) -> None:
    server = wired({"edges": EDGES, "seed_symbols": ["Parser.parse"], "truncated": True})
    code, out, err = _run(capsys, "callers", "Parser.parse")
    assert code == 0
    assert out.splitlines() == ["src/main.py:12  main", "tests/test_parser.py:30  test_parse"]
    assert err == "the list was cut short: more callers are recorded\n"
    ((op, body),) = server.sent
    assert (op, body["name"]) == ("code.callers", "Parser.parse")


def test_callers_of_an_ambiguous_name_names_the_choices_and_exits_3(wired, capsys) -> None:
    wired(
        {"edges": [], "seed_symbols": [], "ambiguous": True, "candidates": ["A.parse", "B.parse"]}
    )
    code, out, err = _run(capsys, "callers", "parse")
    assert (code, out) == (3, "")
    assert err.splitlines() == ["ambiguous: name one of", "  A.parse", "  B.parse"]


@pytest.mark.parametrize(
    ("seeds", "line"),
    [(["Parser.parse"], "no caller recorded in the index"), ([], "no definition of that name")],
)
def test_callers_with_nothing_to_print_exits_4(wired, capsys, seeds, line) -> None:
    wired({"edges": [], "seed_symbols": seeds, "note": "a note\x1b[2J"})
    code, out, err = _run(capsys, "callers", "Parser.parse")
    assert (code, out) == (4, "")
    # The server's text reaches the terminal with its control characters escaped.
    assert err.splitlines()[0] == "a note\\x1b[2J" and err.splitlines()[1].startswith(line)


def test_outline_prints_one_declaration_a_line(wired, capsys) -> None:
    server = wired({"path": "src/parser.py", "entries": ENTRIES, "elided": 2})
    code, out, err = _run(capsys, "outline", "src/parser.py")
    assert code == 0
    assert out.splitlines() == ["10-90  class  Parser", "40-60  function  def parse(self, text)"]
    assert err == "2 more not listed\n"
    ((op, body),) = server.sent
    assert (op, body["path"]) == ("code.outline", "src/parser.py")


def test_outline_of_a_file_the_index_lacks_exits_4(wired, capsys) -> None:
    wired({"path": "x.md", "entries": [], "indexed": False, "verdict": "not_covered"})
    assert _run(capsys, "outline", "x.md") == (4, "", "no declaration in the index: not_covered\n")


def test_json_prints_the_answer_and_keeps_the_exit_code(wired, capsys) -> None:
    answer = {"definitions": DEFINITIONS, "ambiguous": True}
    wired(answer)
    code, out, err = _run(capsys, "def", "parse", "--json")
    assert (code, json.loads(out), err) == (3, answer, "")


def test_a_refusal_exits_1(wired, capsys) -> None:
    wired((403, {"detail": {"code": "FORBIDDEN", "message": "no role on the namespace"}}))
    code, out, err = _run(capsys, "def", "parse")
    assert (code, out) == (1, "") and err.startswith("loom lookup: ")
