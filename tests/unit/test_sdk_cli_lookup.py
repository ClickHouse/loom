"""`loom lookup` (the Python SDK's command): what each lookup sends, the one line a place
it prints, and its exit code.

The server is an `httpx.MockTransport` that records each body and answers what the
server's own builders make of an index row (`unit_from_symbol`, `outline_entry`, the
output models), so a field the server names otherwise fails here. These fail when a
line loses a definition's name, when a lookup asks for a block it does not print, when
an ambiguous name or an empty answer exits 0, when a refusal exits 0, when a lookup in a
checkout reads another repository without saying so, and when it is silent about a file
whose lines moved.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import _checkout, cli, cli_lookup

from server.cli.login import SDK_COMMANDS
from server.code.api.models_navigation import CodeOutlineOutput
from server.code.api.models_repos import CodeRepoDocuments, CodeRepoSummary
from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.api.models_symbol import (
    CodeCallersOutput,
    CodeEdgeWire,
    CodeSymbolOutput,
    RegistrationWire,
)
from server.code.app.symbol.outline import outline_entry
from server.code.app.symbol.resolve import _parse_location
from server.code.domain.units import unit_from_symbol
from tests.unit.git_repo import git
from tests.unit.test_cli_curator import _wired

NS = "code-api"
# Index rows as the parser tier stores them: the signature is the parameter text alone.
PARSE = {
    "path": "src/parser.py",
    "qualified_name": "Parser::parse",
    "kind": "method",
    "start_line": 40,
    "end_line": 60,
    "tier": "treesitter",
    "signature": "(self, text)",
}
LEX = {**PARSE, "path": "src/lexer.py", "qualified_name": "Lexer::parse", "start_line": 7}
PARSER = {**PARSE, "qualified_name": "Parser", "kind": "class", "start_line": 10, "signature": ""}


def _symbols(*rows: dict[str, Any], **fields: Any) -> dict[str, Any]:
    units = [unit_from_symbol(r) for r in rows]
    return CodeSymbolOutput(definitions=units, **fields).model_dump(mode="json")


def _edge(path: str, line: int, caller: str, callee: str = "Parser::parse") -> CodeEdgeWire:
    return CodeEdgeWire(
        edge_kind="calls",
        from_symbol=caller,
        to_symbol=callee,
        from_symbol_id="a",
        to_symbol_id="b",
        path=path,
        line=line,
        tier="treesitter",
        confidence=1.0,
    )


def _edges(edges: list[CodeEdgeWire], seeds: list[str], **fields: Any) -> dict[str, Any]:
    return CodeCallersOutput(edges=edges, seed_symbols=seeds, **fields).model_dump(mode="json")


def _outline(path: str, rows: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    entries = [outline_entry(r) for r in rows]
    counts = {"total": len(entries), "returned": len(entries), "elided": 0}
    return CodeOutlineOutput(path=path, entries=entries, **counts, **fields).model_dump(mode="json")


class _Server:
    """Answers `code.repos` with `repos` and every other call with `reply` (each a body, or
    a `(status, body)` pair), and records the op and body of each."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.repos: Any = {"repos": []}
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content)))
        reply = self.repos if op == "code.repos" else self.reply
        status, answer = reply if isinstance(reply, tuple) else (200, reply)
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
    server = wired(_symbols(PARSE))
    assert _run(capsys, "def", "parse") == (0, "src/parser.py:40  Parser::parse(self, text)\n", "")
    ((op, body),) = server.sent
    assert (op, body["org"], body["namespace"], body["name"]) == (
        "code.symbol",
        "acme",
        NS,
        "parse",
    )
    assert not any(
        body[k]
        for k in ("include_body", "include_history", "include_examples", "include_lessons", "lead")
    )


def test_def_of_an_ambiguous_name_prints_each_and_exits_3(wired, capsys) -> None:
    wired(_symbols(PARSE, LEX, ambiguous=True))
    code, out, _ = _run(capsys, "def", "parse")
    assert code == cli_lookup.AMBIGUOUS
    assert out.splitlines() == [
        "src/parser.py:40  Parser::parse(self, text)",
        "src/lexer.py:7  Lexer::parse(self, text)",
    ]


def test_def_of_a_name_the_index_lacks_exits_4(wired, capsys) -> None:
    wired(_symbols(candidates=[{"path": "README.md"}]))
    assert _run(capsys, "def", "nope") == (4, "", "no definition of that name in the index\n")
    assert _run(capsys, "def", "a.py:9") == (4, "", "no definition at that line in the index\n")


def test_def_of_a_name_a_dependency_defines_names_the_namespace(wired, capsys) -> None:
    # The server's text reaches the terminal with its control characters escaped.
    wired(_symbols(summary={"present": ["code-lib\x1b[2J", "code-core"]}, resolved_by="dependency"))
    lines = "no definition of that name in the index\ndefined in: code-lib\\x1b[2J, code-core\n"
    assert _run(capsys, "def", "nope") == (4, "", lines)


def test_callers_prints_one_call_site_a_line_and_asks_for_bound_calls(wired, capsys) -> None:
    edges = [_edge("src/main.py", 12, "main"), _edge("tests/test_parser.py", 30, "test_parse")]
    server = wired(_edges(edges, ["Parser::parse"], truncated=True))
    code, out, err = _run(capsys, "callers", "Parser::parse")
    assert code == 0
    assert out.splitlines() == ["src/main.py:12  main", "tests/test_parser.py:30  test_parse"]
    assert err == "the list was cut short: more callers are recorded\n"
    ((op, body),) = server.sent
    assert (op, body["name"]) == ("code.callers", "Parser::parse")
    assert (body["edge_kinds"], body["include_ambiguous"]) == (["calls"], False)


def test_callers_of_a_few_definitions_names_the_one_each_line_calls_and_exits_3(
    wired, capsys
) -> None:
    edges = [_edge("src/main.py", 12, "main"), _edge("src/repl.py", 3, "loop", "Lexer::parse")]
    wired(_edges(edges, ["Parser::parse", "Lexer::parse"]))
    code, out, err = _run(capsys, "callers", "parse")
    assert code == cli_lookup.AMBIGUOUS
    assert out.splitlines() == [
        "src/main.py:12  main  -> Parser::parse",
        "src/repl.py:3  loop  -> Lexer::parse",
    ]
    assert err.splitlines() == ["ambiguous: the callers of", "  Parser::parse", "  Lexer::parse"]


def test_callers_of_a_registered_name_is_one_answer(wired, capsys) -> None:
    seeds = ["AggSum::add", "AggSum::merge"]
    wired(_edges([_edge("src/run.cpp", 5, "run", seeds[0])], seeds, resolved_by="registration"))
    assert _run(capsys, "callers", "sum") == (0, "src/run.cpp:5  run  -> AggSum::add\n", "")


def test_callers_of_a_name_too_many_hold_names_the_choices_and_exits_3(wired, capsys) -> None:
    wired(_edges([], [], ambiguous=True, candidates=["A::parse", "B::parse"], note="pass id"))
    code, out, err = _run(capsys, "callers", "parse")
    assert (code, out) == (3, "")
    # The refusal's note names a field the command has no flag for, and is left out.
    assert err.splitlines() == [
        "ambiguous: name one of (at most 20 are listed)",
        "  A::parse",
        "  B::parse",
    ]


def test_callers_of_a_path_and_line_is_one_answer(wired, capsys) -> None:
    # A line inside a nested function seeds the inner definition and the one around it.
    seeds = ["Parser::parse::inner", "Parser::parse"]
    wired(_edges([_edge("src/main.py", 12, "main")], seeds))
    line = "src/main.py:12  main  -> Parser::parse\n"
    assert _run(capsys, "callers", "src/parser.py:44") == (0, line, "")


def test_a_name_with_a_colon_and_digits_is_no_path_and_line(wired, capsys) -> None:
    wired(_edges([_edge("src/main.py", 12, "main")], ["Parser::parse", "Lexer::parse"]))
    assert _run(capsys, "callers", "parse:12")[0] == cli_lookup.AMBIGUOUS


def test_a_signature_that_is_no_parameter_text_follows_the_name_after_a_space(
    wired, capsys
) -> None:
    query = {**PARSE, "qualified_name": "q1", "kind": "statement", "signature": "SELECT 1"}
    wired(_outline("schema.sql", [query]))
    assert _run(capsys, "outline", "schema.sql")[1] == "schema.sql:40  statement  q1 SELECT 1\n"


def test_an_outline_leaves_out_a_signature_that_restates_kind_and_name(wired, capsys) -> None:
    # A SQL object's signature is its kind and its name as written: quoted, or under a
    # database the file names with a macro.
    named = {
        "mod::db.events": "table db.events",
        "mod::Users": 'table "Users"',
        "mod::t": "table {CLICKHOUSE_DATABASE:Identifier}.t",
    }
    rows = [
        {**PARSE, "qualified_name": name, "kind": "table", "signature": signature}
        for name, signature in named.items()
    ]
    wired(_outline("schema.sql", rows))
    out = _run(capsys, "outline", "schema.sql")[1]
    assert out.splitlines() == [f"schema.sql:40  table  {name}" for name in named]


def test_callers_names_a_definition_that_is_not_the_one_asked_for(wired, capsys) -> None:
    # A base declaration an override stands for, then a member of a class. The walk's
    # note names wire fields and is left out: the line's `-> definition` says the same.
    edges = [_edge("src/main.py", 12, "main", "Base::run"), _edge("src/b.py", 3, "go", "Sub::run")]
    server = wired(_edges(edges, ["Sub::run"], note="callers of the base are included"))
    lines = "src/main.py:12  main  -> Base::run\nsrc/b.py:3  go\n"
    assert _run(capsys, "callers", "Sub::run") == (0, lines, "")
    member = _edge("src/main.py", 7, "main", "Sub::run")
    server.reply = _edges([member], ["Sub"], note="tagged via: member")
    assert _run(capsys, "callers", "Sub") == (0, "src/main.py:7  main  -> Sub::run\n", "")


def test_a_class_and_its_own_constructor_are_one_name(wired, capsys) -> None:
    seeds = ["DB::Widget", "DB::Widget::Widget"]
    server = wired(_edges([_edge("src/w.cpp", 11, "DB::use", seeds[1])], seeds))
    line = "src/w.cpp:11  DB::use  -> DB::Widget::Widget\n"
    assert _run(capsys, "callers", "Widget") == (0, line, "")
    rows = [{**PARSER, "qualified_name": name} for name in seeds]
    server.reply = _symbols(*rows, ambiguous=True)
    assert _run(capsys, "def", "Widget")[0] == 0
    # A name joined with a dot is a second name: a table under a database of its name.
    dotted = ["mod::test", "mod::test.test"]
    server.reply = _edges([_edge("a.sql", 11, "mod::v", dotted[1])], dotted)
    assert _run(capsys, "callers", "test")[0] == cli_lookup.AMBIGUOUS
    server.reply = _symbols(*({**PARSER, "qualified_name": n} for n in dotted), ambiguous=True)
    assert _run(capsys, "def", "test")[0] == cli_lookup.AMBIGUOUS
    # A class beside another class's constructor is still two names.
    other = ["DB::Gadget", "DB::Widget::Widget"]
    server.reply = _edges([_edge("src/w.cpp", 11, "DB::use", other[1])], other)
    code, _, err = _run(capsys, "callers", "x")
    assert code == cli_lookup.AMBIGUOUS
    assert err.splitlines() == ["ambiguous: the callers of", *(f"  {name}" for name in other)]
    # Two classes with their constructors are named once each.
    both = ["A::W", "A::W::W", "B::W", "B::W::W"]
    server.reply = _edges([_edge("src/w.cpp", 11, "DB::use", both[1])], both)
    assert _run(capsys, "callers", "W")[2].splitlines()[1:] == ["  A::W", "  B::W"]


def test_def_of_a_registered_name_is_one_answer(wired, capsys) -> None:
    rows = [{**PARSE, "qualified_name": f"DB::SumMap::{m}"} for m in ("create", "execute")]
    wired(_symbols(*rows, ambiguous=True, resolved_by="registration"))
    assert _run(capsys, "def", "sumMap")[0] == 0


def test_def_of_two_names_the_server_calls_one_answer_exits_0(wired, capsys) -> None:
    # A `path:line` inside a nested function answers that function and the one around it.
    wired(_symbols(PARSE, {**PARSE, "qualified_name": "Parser::parse::inner"}))
    assert _run(capsys, "def", "src/parser.py:44")[0] == 0


def test_def_of_overloads_of_one_name_is_one_answer(wired, capsys) -> None:
    wired(_symbols(PARSE, {**PARSE, "start_line": 70, "signature": "(self)"}, ambiguous=True))
    code, out, _ = _run(capsys, "def", "Parser::parse")
    assert code == 0
    assert out.splitlines() == [
        "src/parser.py:40  Parser::parse(self, text)",
        "src/parser.py:70  Parser::parse(self)",
    ]


def test_callers_says_why_the_lines_are_a_floor(wired, capsys) -> None:
    # The walk's note is not printed; its caveats are worded from the answer's fields.
    floor = {"unresolved_calls": 2, "ambiguous_calls": 1, "note": "3 call site(s) were declined"}
    causes = ["unresolved_calls", "scip_stale_files", "ctor_edges_absent"]
    server = wired(_edges([_edge("src/main.py", 12, "main")], ["Parser::parse"], **floor))
    code, out, err = _run(capsys, "callers", "Parser::parse")
    assert (code, out) == (0, "src/main.py:12  main\n")
    assert err == "call sites that name it and were left unbound: 3. Search the name too\n"
    server.reply = _edges([], ["DB::Widget", "DB::Widget::Widget"], causes=causes)
    code, out, err = _run(capsys, "callers", "Widget")
    assert (code, out) == (4, "")
    assert err.splitlines() == [
        "files changed since their calls were read: a caller in them may be missing or stale "
        "(see --json)",
        "calls of a constructor through a factory may be missing: search the class name too",
        "no caller recorded in the index",
    ]


def test_several_definitions_with_no_recorded_caller_exit_4(wired, capsys) -> None:
    wired(_edges([], ["Parser::parse", "Lexer::parse"]))
    code, out, err = _run(capsys, "callers", "parse")
    assert (code, out) == (4, "") and err.endswith("no caller recorded in the index\n")


@pytest.mark.parametrize(
    "target",
    [
        "src/a.py:3",
        "Foo:12",
        "a/b.c:x",
        "pages/[id]/index.ts:9",
        "@scope/x.js:1",
        "x.py:1:2",
        "",
        " src\\a.py:3 ",
        "././src/a.py:3",
        "/src/a.py:3",
        "./.py:3",
        "ns::f",
    ],
)
def test_a_path_and_line_is_what_the_server_reads_as_one(target: str) -> None:
    path, _ = _parse_location(target) or ("", 0)
    assert cli_lookup._file_at_line(target) == path


def test_a_path_with_backslashes_is_a_path_and_line(wired, capsys) -> None:
    wired(_edges([_edge("src/main.py", 12, "main")], ["Parser::parse::inner", "Parser::parse"]))
    assert _run(capsys, "callers", " src\\parser.py:44")[0] == 0


def test_callers_with_none_recorded_exits_4(wired, capsys) -> None:
    wired(_edges([], ["Parser::parse"]))
    assert _run(capsys, "callers", "Parser::parse") == (4, "", "no caller recorded in the index\n")


def test_callers_of_a_name_the_index_lacks_exits_4_with_the_refusal(wired, capsys) -> None:
    refusal = {"code": "RESOURCE_NOT_FOUND", "message": "symbol not found: nope"}
    wired((404, {"detail": refusal}))
    code, out, err = _run(capsys, "callers", "nope")
    assert (code, out) == (4, "")
    assert err == "loom lookup: [RESOURCE_NOT_FOUND] symbol not found: nope\n"
    # With --json too: the refusal is no answer to print.
    assert _run(capsys, "callers", "nope", "--json") == (4, "", err)


@pytest.mark.parametrize(
    ("lookup", "answer"),
    [
        ("callers", {"detail": {"code": "UNKNOWN_BRANCH", "message": "no such branch"}}),
        ("callers", {"detail": "Not Found"}),
        ("def", {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "no such thing"}}),
        ("outline", {"detail": {"code": "UNKNOWN_BRANCH", "message": "no such branch"}}),
    ],
)
def test_any_other_404_is_a_refusal_and_exits_1(wired, capsys, lookup, answer) -> None:
    wired((404, answer))
    code, out, err = _run(capsys, lookup, "parse")
    assert (code, out) == (1, "") and err.startswith("loom lookup: ")


def test_outline_prints_one_declaration_a_line_with_its_name(wired, capsys) -> None:
    server = wired(_outline("src/parser.py", [PARSER, PARSE]))
    code, out, err = _run(capsys, "outline", "./src/parser.py")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "src/parser.py:10  class  Parser",
        "src/parser.py:40  method  Parser::parse(self, text)",
    ]
    ((op, body),) = server.sent
    assert (op, body["path"]) == ("code.outline", "./src/parser.py")


def test_an_empty_outline_says_why_and_exits_4(wired, capsys) -> None:
    server = wired(_outline("x.py", [], indexed=False, verdict="not_covered"))
    assert _run(capsys, "outline", "x.py") == (4, "", "the index does not hold that file\n")
    server.reply = _outline("x.md", [], verdict="no_indexed_paths")
    line = "the index lists none of those declarations for that path\n"
    assert _run(capsys, "outline", "x.md") == (4, "", line)
    server.reply = _outline("x.py", [], verdict="no_match")
    line = "the index could not read that file's declarations\n"
    assert _run(capsys, "outline", "x.py") == (4, "", line)
    # A reference fixture answers its head and no verdict.
    server.reply = _outline("x.json", [], head="1\n")
    assert _run(capsys, "outline", "x.json") == (4, "", "the outline is empty\n")


def test_json_prints_the_answer_and_keeps_the_exit_code(wired, capsys) -> None:
    answer = _symbols(PARSE, LEX, ambiguous=True)
    wired(answer)
    code, out, err = _run(capsys, "def", "parse", "--json")
    assert (code, json.loads(out), err) == (3, answer, "")


def test_a_refusal_exits_1(wired, capsys) -> None:
    wired((403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "no role on the namespace"}}))
    code, out, err = _run(capsys, "def", "parse")
    assert (code, out) == (1, "") and err.startswith("loom lookup: ")


def test_no_session_and_no_org_exits_2(monkeypatch, tmp_path, capsys) -> None:
    _wired(monkeypatch, tmp_path, _Server({}))
    monkeypatch.delenv("LOOM_API_KEY")
    code = cli.main(["lookup", "def", "parse"])
    printed = capsys.readouterr()
    assert (code, printed.out) == (2, "") and "not signed in" in printed.err


# ---- in a checkout ------------------------------------------------------------------

DEFAULT = (
    "answered from the server's default repository: this checkout's is not indexed here, or "
    "could not be read. Name one with --namespace\n"
)
CALLED = _edges([_edge("src/main.py", 12, "main")], ["Parser::parse"])


def _row(head: str = "", key: str = "github.com/acme/api", **fields: Any) -> dict[str, Any]:
    named = {"org": "code-org", "namespace": NS, "primary_namespace": NS, **fields}
    docs = CodeRepoDocuments(repo_id=hashlib.sha256(key.encode()).hexdigest()[:10])
    row = CodeRepoSummary(
        repo="acme/api", repo_key=key, branch="main", git_head=head, documents=docs, **named
    )
    return row.model_dump(mode="json")


@pytest.fixture
def checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The root of a checkout of acme/api, with the current directory its `src`."""
    root = tmp_path / "work"
    git(tmp_path, "init", "-b", "main", str(root))
    (root / "src").mkdir()
    for name in ("parser.py", "main.py", "table.py"):
        (root / "src" / name).write_text("one\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "first")
    git(root, "remote", "add", "origin", "https://ci:made-up@github.com/Acme/Api.git")
    monkeypatch.chdir(root / "src")
    return root


def _head(root: Path) -> str:
    return git(root, "rev-parse", "HEAD").strip()


def _here(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["lookup", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_checkout_reads_the_repository_its_origin_names(wired, capsys, checkout) -> None:
    server = wired(_symbols(PARSE))
    server.repos = {"repos": [_row(_head(checkout))]}
    line = "src/parser.py:40  Parser::parse(self, text)\n"
    assert _here(capsys, "def", "parse") == (0, line, "")
    (listed, asked), (op, body) = server.sent
    assert (listed, asked["repo"]) == ("code.repos", "github.com/acme/api")
    assert (op, body["org"], body["namespace"]) == ("code.symbol", "code-org", NS)


@pytest.mark.parametrize(
    "repos",
    [
        {"repos": []},
        {"repos": [_row(key="git.example/acme/api")]},
        {"repos": [_row(), _row(namespace="code-b", primary_namespace="code-b")]},
        (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "no code namespace"}}),
    ],
)
def test_the_default_repository_answers_a_checkout_not_indexed_and_says_so(
    wired, capsys, checkout, repos
) -> None:
    server = wired(_edges([], ["Parser::parse"]))
    server.repos = repos
    none = "no caller recorded in the index\n"
    # A path is one of the default repository: a file of this checkout does not resolve it.
    assert _here(capsys, "callers", "parser.py:4") == (4, "", DEFAULT + none)
    body = server.sent[-1][1]
    assert "namespace" not in body and body["name"] == "parser.py:4"
    # The answer names no repository, so a script that reads it is told too.
    code, out, err = _here(capsys, "callers", "parse", "--json")
    assert (code, json.loads(out), err) == (4, server.reply, DEFAULT)
    server.reply = (404, {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "not found"}})
    refusal = "loom lookup: [RESOURCE_NOT_FOUND] not found\n"
    assert _here(capsys, "callers", "nope") == (4, "", DEFAULT + refusal)


def test_a_server_with_no_default_prints_its_refusal_alone(wired, capsys, checkout) -> None:
    wired((422, {"detail": {"code": "NO_CODE_NAMESPACE", "message": "no code namespace given"}}))
    code, out, err = _here(capsys, "def", "parse")
    assert (code, out) == (1, "") and err.startswith("loom lookup: ") and DEFAULT not in err


def test_a_namespace_or_no_checkout_sends_the_target_as_typed(
    wired, capsys, checkout, monkeypatch
) -> None:
    server = wired(_outline("parser.py", [PARSER]))
    (checkout / "src" / "parser.py").write_text("two\n")
    assert _run(capsys, "outline", "parser.py")[2] == ""
    git(checkout, "remote", "remove", "origin")
    assert _here(capsys, "outline", "parser.py")[2] == ""
    monkeypatch.chdir(checkout.parent)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(checkout.parent))
    assert _here(capsys, "outline", "parser.py")[2] == ""
    sent = [(op, body.get("namespace"), body["path"]) for op, body in server.sent]
    assert sent == [("code.outline", ns, "parser.py") for ns in (NS, None, None)]


def test_a_path_is_read_from_the_current_directory(wired, capsys, checkout) -> None:
    server = wired(_outline("src/parser.py", [PARSER]))
    server.repos = {"repos": [_row(_head(checkout))]}
    line = "src/parser.py:10  class  Parser\n"
    assert _here(capsys, "outline", "parser.py") == (0, line, "")
    assert server.sent[-1][1]["path"] == "src/parser.py"
    server.reply = _symbols(PARSE)
    # A path that names no file from here is one from the root already.
    for typed in ("parser.py:44", "src/parser.py:44", str(checkout / "src" / "parser.py") + ":44"):
        assert _here(capsys, "def", typed)[0] == 0
        assert server.sent[-1][1]["name"] == "src/parser.py:44"


def test_an_outline_of_a_path_outside_the_checkout_exits_2(wired, capsys, checkout) -> None:
    server = wired({})
    server.repos = {"repos": [_row(_head(checkout))]}
    line = (
        "loom lookup: ../../x.py is outside this checkout; name its repository with --namespace\n"
    )
    assert _here(capsys, "outline", "../../x.py") == (2, "", line)
    assert [op for op, _ in server.sent] == ["code.repos"]


def test_callers_lists_where_a_function_is_registered(wired, capsys) -> None:
    text = "registered in `commands` (field `run` of `struct cmd`) at `src/table.c:{}`"
    found = [
        RegistrationWire(
            text=text.format(n), role="table", key="cmd.run", path="src/table.c", line=n
        )
        for n in (4, 9)
    ]
    listed = [f"  {r.text}" for r in found]
    server = wired(_edges([], ["run"], registrations=found, registrations_more=3))
    code, out, err = _run(capsys, "callers", "run")
    assert (code, out) == (4, "")
    assert err.splitlines() == [
        "no direct call recorded; the function is registered, so it can be called indirectly:",
        *listed,
        "  and 3 more",
    ]
    server.reply = _edges([_edge("src/a.c", 5, "main", "run")], ["run"], registrations=found)
    code, out, err = _run(capsys, "callers", "run")
    assert (code, out) == (0, "src/a.c:5  main\n")
    assert err.splitlines() == ["also registered, so it can be called indirectly:", *listed]


def test_a_checkout_names_the_files_whose_lines_moved(wired, capsys, checkout) -> None:
    head = _head(checkout)
    server = wired(CALLED)
    server.repos = {"repos": [_row(head)]}
    line = "src/main.py:12  main\n"
    assert _here(capsys, "callers", "parse") == (0, line, "")
    (checkout / "src" / "main.py").write_text("two\n")
    moved = (
        f"the lines for src/main.py are from the indexed commit {head[:10]}; this checkout has "
        "another version\n"
    )
    assert _here(capsys, "callers", "parse") == (0, line, moved)
    # A changed file the list does not name; one without calls is not among them.
    (checkout / "src" / "table.py").write_text("two\n")
    (checkout / "README.md").write_text("two\n")
    unread = (
        "calls in 1 file changed since the indexed commit may be missing or listed at an old "
        "line: src/table.py\n"
    )
    assert _here(capsys, "callers", "parse") == (0, line, moved + unread)
    # The bytes of --json are the server's answer; what the checkout says is beside them.
    answer = json.dumps(CALLED, indent=2) + "\n"
    assert _here(capsys, "callers", "parse", "--json") == (0, answer, moved + unread)
    # The other lookups name the files they print alone.
    server.reply = _symbols(PARSE)
    assert _here(capsys, "def", "parse")[2] == ""


def test_a_checkout_names_the_changed_file_of_the_line_typed(wired, capsys, checkout) -> None:
    head = _head(checkout)
    (checkout / "src" / "parser.py").write_text("two\n")
    server = wired(_symbols())
    server.repos = {"repos": [_row(head)]}
    moved = (
        f"the lines for src/parser.py are from the indexed commit {head[:10]}; this checkout "
        "has another version\n"
    )
    none = "no definition at that line in the index\n"
    # `./src/parser.py` is no file from `src`: the server reads it from the root.
    for typed in ("parser.py:44", "./src/parser.py:44"):
        assert _here(capsys, "def", typed) == (4, "", moved + none)
    # The callers of the function the indexed commit has at that line.
    server.reply = CALLED
    assert _here(capsys, "callers", "parser.py:44") == (0, "src/main.py:12  main\n", moved)
    server.reply = (404, {"detail": {"code": "RESOURCE_NOT_FOUND", "message": "not found"}})
    refusal = "loom lookup: [RESOURCE_NOT_FOUND] not found\n"
    assert _here(capsys, "callers", "parser.py:44") == (4, "", moved + refusal)
    # The comparison lists no file git does not track: the line about calls names it.
    (checkout / "src" / "parser.py").write_text("one\n")
    (checkout / "src" / "new.py").write_text("one\n")
    unread = (
        "calls in 1 file changed since the indexed commit may be missing or listed at an old "
        "line: src/new.py\n"
    )
    assert _here(capsys, "callers", "new.py:3") == (4, "", unread + refusal)


@pytest.mark.parametrize("options", [(), ("--json",)])
def test_the_answer_is_printed_before_git_compares_the_checkout(
    wired, capsys, checkout, monkeypatch, options
) -> None:
    server = wired(CALLED)
    server.repos = {"repos": [_row(_head(checkout))]}
    printed: list[str] = []

    def differing(*_: object) -> list[str]:
        printed.append(capsys.readouterr().out)
        return []

    monkeypatch.setattr(_checkout, "differing", differing)
    assert _here(capsys, "callers", "parse", *options) == (0, "", "")
    answer = json.dumps(CALLED, indent=2) if options else "src/main.py:12  main"
    assert printed == [answer + "\n"]


def test_callers_with_no_line_name_the_changed_source_files(wired, capsys, checkout) -> None:
    server = wired(_edges([], ["Parser::parse"]))
    server.repos = {"repos": [_row(_head(checkout))]}
    for n in range(8):
        (checkout / f"new{n}.py").write_text("one\n")
    unread = (
        "calls in 8 files changed since the indexed commit may be missing or listed at an old "
        "line: new0.py, new1.py, new2.py, new3.py, new4.py, new5.py and 2 more\n"
    )
    none = "no caller recorded in the index\n"
    assert _here(capsys, "callers", "parse") == (4, "", unread + none)
    # An ambiguous name is not walked: there is no list a call could be missing from.
    server.reply = _edges([], [], ambiguous=True, candidates=["A::parse", "B::parse"])
    assert "changed since" not in _here(capsys, "callers", "parse")[2]


@pytest.mark.parametrize("head", ["", "f" * 40, "--output=x"])
def test_a_commit_the_checkout_lacks_is_not_compared(wired, capsys, checkout, head) -> None:
    (checkout / "src" / "main.py").write_text("two\n")
    server = wired(CALLED)
    server.repos = {"repos": [_row(head)]}
    assert _here(capsys, "callers", "parse") == (0, "src/main.py:12  main\n", "")
    assert not (checkout / "x").exists()


def _search(*paths: str, **fields: Any) -> dict[str, Any]:
    fields.setdefault("as_of", {"commit": "a" * 40, "status": "fresh", "stale": False})
    hits = [unit_from_symbol({**PARSE, "path": p}) for p in paths]
    return CodeSearchOutput(results=hits, route="hybrid", trace_run_id="run", **fields).model_dump(
        mode="json"
    )


def test_paths_prints_only_ranked_names_and_keeps_the_whole_answer_as_json(wired, capsys):
    answer = _search("src/z [1].py", "src/a.py", note="More hits with bodies=auto.")
    server = wired(answer)
    question = "where do we parse tokens?"
    assert _run(capsys, "paths", question) == (0, "src/z [1].py\nsrc/a.py\n", "")
    ((op, body),) = server.sent
    request = CodeSearchInput.model_validate(body)
    assert (op, request.namespace, request.query) == ("code.search", NS, question)
    assert (request.bodies, request.top_k) == ("paths", 8)
    assert not request.include_lessons and not request.annotate
    assert not {"llm_legs", "rerank", "embedding_model", "vector_model"} & body.keys()
    code, out, err = _run(capsys, "paths", question, "--json")
    assert code == 0 and not err and json.loads(out) == answer


@pytest.mark.parametrize("reason", ["empty", "abstain", "risk"])
def test_paths_no_answer_prints_no_paths_and_exits_four(wired, capsys, reason):
    answer = _search()
    if reason == "abstain":
        answer = _search("src/a.py", abstain=True, abstain_reason="weak\x1b[2J\nanswer")
    if reason == "risk":
        answer = _search("src/a.py", retrieval_risk="abstain")
    wired(answer)
    code, out, err = _run(capsys, "paths", "what calls parse?")
    assert code == 4 and not out and err and "\x1b" not in err
    assert len(err.splitlines()) == 1
    code, out, err = _run(capsys, "paths", "what calls parse?", "--json")
    assert code == 4 and json.loads(out) == answer and not err


def test_paths_warns_of_weak_partial_and_stale_evidence(wired, capsys):
    wired(
        _search(
            "src/a.py",
            retrieval_risk="high",
            partial=True,
            partial_reason="deadline\x1b",
            as_of={"status": "behind", "commit": "b" * 40},
            note="coverage\nwarning",
        )
    )
    code, out, err = _run(capsys, "paths", "what calls parse?")
    assert code == 0 and out == "src/a.py\n"
    assert all(word in err for word in ("high", "partial", "deadline", "behind", "coverage"))
    assert "\x1b" not in err and "coverage\n" not in err


@pytest.mark.parametrize(
    "path",
    ["../outside", "src/../bad", "/absolute", r"C:\bad", "a\nb", "a\x1b[2J", "a\u202eb", "-flag"],
)
def test_paths_rejects_the_whole_list_before_printing_an_unsafe_path(wired, capsys, path):
    wired(_search("src/a.py", path))
    code, out, err = _run(capsys, "paths", "parser")
    assert code == 1 and not out and err and path not in err


def test_paths_refuses_results_from_another_repository_even_with_json(wired, capsys):
    answer = _search("src/parser.py")
    answer["results"][0]["namespace"] = "code-other"
    wired(answer)
    code, out, err = _run(capsys, "paths", "parser", "--json")
    assert code == 1 and not out and err


def test_paths_requires_one_indexed_checkout_or_a_namespace(wired, capsys, checkout):
    server = wired(_search("other.py"))
    code, out, err = _here(capsys, "paths", "what calls parse?")
    assert code and not out and "--namespace" in err
    assert [op for op, _ in server.sent] == ["code.repos"]


def test_paths_preserves_the_query_and_compares_the_search_revision(wired, capsys, checkout):
    commit = _head(checkout)
    (checkout / "src/parser.py").write_text("changed\n")
    server = wired(_search("src/parser.py", as_of={"status": "fresh", "commit": commit}))
    server.repos = {"repos": [_row("f" * 40)]}
    code, out, err = _here(capsys, "paths", "parser.py:1")
    assert code == 0 and out == "src/parser.py\n" and commit[:10] in err
    op, body = server.sent[-1]
    assert (op, body["namespace"], body["org"], body["query"]) == (
        "code.search",
        NS,
        "code-org",
        "parser.py:1",
    )


def test_paths_rejects_a_checkout_link_to_another_tree(wired, capsys, checkout):
    (checkout / "src/link").symlink_to(checkout.parent, target_is_directory=True)
    server = wired(_search("src/link/outside.py"))
    server.repos = {"repos": [_row(_head(checkout))]}
    code, out, err = _here(capsys, "paths", "parser")
    assert code == 1 and not out and err


@pytest.mark.parametrize("namespace", ["-", " - ", " "])
def test_paths_refuses_the_default_namespace_before_search(wired, capsys, namespace):
    server = wired(_search("other.py"))
    code, out, err = _here(capsys, "paths", "parser", "--org", "acme", "--namespace", namespace)
    assert code == 2 and not out and "--namespace" in err
    assert not server.sent


def test_paths_warns_of_a_failing_tier_even_when_the_head_is_fresh(wired, capsys):
    state = {"status": "fresh", "commit": "a" * 40, "failing_tiers": [{"tier": "fetch"}]}
    wired(_search("src/a.py", as_of=state))
    code, out, err = _run(capsys, "paths", "parser")
    assert code == 0 and out == "src/a.py\n" and "tier" in err and "--json" in err


def _preview_answer(*paths: str, **fields: Any) -> dict[str, Any]:
    answer = _search(*paths, **fields)
    for row in answer["results"]:
        row.update(
            granularity="preview",
            body="40\tdef parse(text):\r\n42\t    return text",
            elided=False,
            next="code.read expected_commit=" + "b" * 40,
        )
    return answer


def test_preview_asks_once_for_verified_lines_in_rank_order_and_keeps_json(wired, capsys):
    answer = _preview_answer("src/z.py", "src/a.py")
    server = wired(answer)
    question = "where do we parse tokens?"
    code, out, err = _run(capsys, "preview", question)
    assert code == 0 and not err
    assert out == (
        "src/z.py\nlines 40-60\n40  def parse(text):\n42      return text\n"
        "src/a.py\nlines 40-60\n40  def parse(text):\n42      return text\n"
        f"code.read expected_commit={'b' * 40}\n"
    )
    ((op, body),) = server.sent
    request = CodeSearchInput.model_validate(body)
    assert (op, request.namespace, request.query) == ("code.search", NS, question)
    assert (request.bodies, request.top_k) == ("preview", 8)
    assert not request.include_lessons and not request.annotate
    assert request.rerank == request.llm_legs == "none"
    code, out, err = _run(capsys, "preview", question, "--json")
    assert code == 0 and not err and json.loads(out) == answer


def test_preview_keeps_file_pins_locations_warnings_and_escapes_terminal_text(wired, capsys):
    answer = _preview_answer(
        "a.py",
        "b.py",
        "c.py",
        note='Preview omits results. Use bodies="auto" to page the ranking.',
        retrieval_risk="high",
        partial=True,
        partial_reason="deadline",
        as_of={"status": "behind", "commit": "d" * 40},
    )
    a, b, c = answer["results"]
    a["body"] = "40\t\tpass\x1b[2J\u2028\u202e\n41\t\n"
    b.update(granularity="card", body="", elided=True, next="code.read")
    c["next"] = "code.read expected_commit=" + "c" * 40
    wired(answer)
    code, out, err = _run(capsys, "preview", "parser")
    assert code == 0
    assert out == (
        f"a.py\nlines 40-60\n40  \\tpass\\x1b[2J\\u2028\\u202e\n41  \n{a['next']}\n"
        "b.py\nlines 40-60\n[location only] code.read\n"
        f"c.py\nlines 40-60\n40  def parse(text):\n42      return text\n{c['next']}\n"
    )
    assert all(s in err for s in ("high", "partial", "deadline", "behind", answer["note"]))


@pytest.mark.parametrize("reason", ["empty", "abstain", "risk"])
def test_preview_does_not_quote_an_abstention(wired, capsys, reason):
    answer = _preview_answer()
    if reason == "abstain":
        answer = _preview_answer("src/a.py", abstain=True, abstain_reason="weak\x1b[2J\nanswer")
    if reason == "risk":
        answer = _preview_answer("src/a.py", retrieval_risk="abstain")
    wired(answer)
    code, out, err = _run(capsys, "preview", "parser")
    assert code == 4 and not out and err and "\x1b" not in err
    code, out, err = _run(capsys, "preview", "parser", "--json")
    assert code == 4 and json.loads(out) == answer and not err


@pytest.mark.parametrize(
    "invalid",
    [
        {"namespace": "code-other"},
        {"path": "../outside.py"},
        {"path": "a.py"},
        {"path": "a\x1b.py"},
        {"start_line": True},
        {"start_line": 0},
        {"end_line": 39},
        {"end_line": 2**32},
        {"next": "code.read"},
        {"next": "code.read expected_commit=" + "a" * 39},
        {"next": "code.read expected_commit=" + "a" * 40 + " --extra"},
        {"granularity": "unit"},
        {"elided": True},
        {"body": "40\tfirst\nunquoted"},
        {"body": "40\ta\n40\tb"},
        {"body": "40\ta\n43\tb"},
        {"body": "40\t" + "x" * 145},
    ],
)
def test_preview_rejects_bad_rows_before_printing_any_result(wired, capsys, invalid):
    answer = _preview_answer("a.py", "b.py")
    answer["results"][1].update(invalid)
    wired(answer)
    for args in ([], ["--json"]):
        code, out, err = _run(capsys, "preview", "parser", *args)
        assert code == 1 and not out and err


def test_preview_rejects_too_many_files_and_fanout(wired, capsys):
    server = wired(_preview_answer("a.py", "b.py", "c.py", "d.py"))
    assert _run(capsys, "preview", "parser")[:2] == (1, "")
    server.reply = _preview_answer("a.py")
    server.reply["fanout"] = {"code-other": {}}
    assert _run(capsys, "preview", "parser")[:2] == (1, "")


def test_preview_in_a_checkout_checks_quoted_files_at_their_own_revisions(wired, capsys, checkout):
    pin = _head(checkout)
    (checkout / "src/parser.py").write_text("two\n")
    git(checkout, "commit", "-am", "edit parser")
    head = _head(checkout)
    (checkout / "src/main.py").write_text("two\n")
    answer = _preview_answer(
        "src/parser.py", "src/main.py", as_of={"status": "fresh", "commit": head}
    )
    answer["results"][0]["next"] = f"code.read expected_commit={pin}"
    answer["results"][1].update(granularity="card", elided=True, body="", next="code.read")
    server = wired(answer)
    server.repos = {"repos": [_row("f" * 40)]}
    code, out, err = _here(capsys, "preview", "parser.py:1")
    assert code == 0 and "[location only]" in out
    assert f"src/parser.py are from the indexed commit {pin[:10]}" in err
    assert f"src/main.py are from the indexed commit {head[:10]}" in err
    (_, _), (op, body) = server.sent
    assert (op, body["namespace"], body["org"], body["query"]) == (
        "code.search",
        NS,
        "code-org",
        "parser.py:1",
    )


def test_preview_never_uses_the_default_repository_or_follows_an_outside_link(
    wired, capsys, checkout
):
    server = wired(_preview_answer("src/link/outside.py"))
    assert _here(capsys, "preview", "parser", "--namespace", "-")[0] == 2
    assert not server.sent
    assert _here(capsys, "preview", "parser")[0] == 2
    assert [op for op, _ in server.sent] == ["code.repos"]
    (checkout / "src/link").symlink_to(checkout.parent, target_is_directory=True)
    server.repos = {"repos": [_row(_head(checkout))]}
    assert _here(capsys, "preview", "parser")[:2] == (1, "")
