"""code.symbol and code.outline of the edited files a request sends: a definition is the one
the text holds, its index row lends the ids that its history and callers are kept under, and
the answer says what the edits changed."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_symbol import CodeSymbolInput
from server.code.app.index import pr_overlay as po
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.treesitter import parse_cpp
from server.code.domain.index.overlay_merge import Definition, definition_changes
from server.code.store.index import collapse_outline_rows
from server.code.store.index.symbol_rank import _prefer_scip
from server.code.store.index.symbols import FUNCTION_KINDS
from server.settings import settings
from tests.unit.test_pr_post_image import (
    APP,
    APP_WAS,
    OTHER,
    OTHER_WAS,
    UTIL,
    UTIL_WAS,
    _Index,
)
from tests.unit.test_working_tree_input import (
    LOAD,
    NS,
    ORG,
    RUN,
    STORE,
    _answer,
    _changes,
    _checkout,
    _Graph,
)

__all__ = ["_checkout"]  # an autouse fixture: the namespace and its settings

CPP, CPP_NEW = "src/a.cpp", "src/b.cpp"
CPP_WAS = "namespace db\n{\n\nint size(int n)\n{\n    return n;\n}\n\n}\n"
# Two tools with one function: the index has one row for it, at the second's path
TOOL, TOOL_2 = "src/a.c", "src/b.c"
MAIN = "int main(int argc, char **argv)\n{\n    return 0;\n}\n"
STATIC = "static int\nusage(void)\n{\n    return 0;\n}\n"
UNNAMED = "namespace\n{\nint usage()\n{\n    return 0;\n}\n}\n"
HASH = "hash-of-the-indexed-chunk"


class _Repo(_Graph):
    """An index of `FILES` with the reads of a lookup and of an outline, which join the two
    tiers' rows in `symbols`. `lines` names the files whose chunks were read."""

    FILES: dict[str, str] = {UTIL: UTIL_WAS, APP: APP_WAS, OTHER: OTHER_WAS, CPP: CPP_WAS}
    NAMES_MAX = 50

    def __init__(self) -> None:
        super(_Graph, self).__init__(
            self.FILES,
            [(RUN, LOAD, APP, 5), (RUN, STORE, APP, 6), ("pkg.other::other", STORE, OTHER, 5)],
        )
        self.lines: list[str] = []
        self.history: list[list[str]] = []

    async def symbols_by_name(
        self, org: str, ns: str, name: str, *, path: str = "", **kw: Any
    ) -> Any:
        rows = await super().symbols_by_name(org, ns, name)
        return self._joined([r for r in rows if path in ("", r["path"])][: self.NAMES_MAX])

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> Any:
        return self._joined([r for r in self.symbols if r["symbol_id"] in ids])

    async def functions_for_paths(self, org: str, ns: str, paths: list[str], **kw: Any) -> Any:
        rows = self._joined([r for r in self.symbols if r["path"] in paths])
        return [{"extent_commit": "a", **r} for r in rows]

    async def live_symbols_for_paths(self, org: str, ns: str, paths: list[str], tier: str) -> Any:
        """In the order of the table's key, which is not that of `symbols_by_name`."""
        read = await super().live_symbols_for_paths(org, ns, paths, tier)
        return {p: sorted(rows, key=lambda r: r["qualified_name"]) for p, rows in read.items()}

    def _joined(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _prefer_scip([dict(r) for r in rows])

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
        return {r["path"]: {} for r in self.symbols if r["path"] in paths}

    async def paths_by_suffix(self, org: str, ns: str, ends: list[str], **kw: Any) -> Any:
        paths = {r["path"] for r in self.symbols}
        return {end: [p for p in paths if p.endswith(f"/{end}")] for end in ends}

    async def symbols_fuzzy(self, org: str, ns: str, needle: str, **kw: Any) -> Any:
        return [r for r in self.symbols if needle in r["name"]]

    async def outline_for_path(
        self, org: str, ns: str, path: str, *, kinds: Any = FUNCTION_KINDS
    ) -> Any:
        self.reads.append("outline_for_path")
        rows = [r for r in self.symbols if r["path"] == path and r["kind"] in kinds]
        return collapse_outline_rows(rows)

    async def source_chunks_for_span(
        self, org: str, ns: str, path: str, start: int, end: int, *a: Any, **kw: Any
    ) -> Any:
        self.lines.append(path)
        text = "".join(self.FILES.get(path, MAIN).splitlines(keepends=True)[start - 1 : end])
        return [{"content": text, "start_line": start, "end_line": end, "kind": "function"}]

    async def chunk_hashes_for_symbols(self, org: str, ns: str, ids: list[str], **kw: Any) -> Any:
        self.lines += [r["path"] for r in kw["rows"]]
        return dict.fromkeys(ids, HASH)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    from server.code.app.symbol import graph, outline, symbol

    index = _Repo()
    for module in (graph, outline, symbol):
        monkeypatch.setattr(module, "CodeRepo", lambda: index)
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram")
    return index


def _symbol(name: str = "", **kw: Any) -> dict[str, Any]:
    side = dict.fromkeys(("include_history", "include_examples", "include_lessons"), False)
    return _answer("code.symbol", name=name, **{"lead": False, **side, **kw})


def _found(answer: dict[str, Any]) -> list[tuple[str, str, int, int]]:
    return [(d["symbol"], d["path"], d["start_line"], d["end_line"]) for d in answer["definitions"]]


def _row(repo: _Repo, name: str) -> dict[str, Any]:
    return next(r for r in repo.symbols if r["qualified_name"] == name)


def _compiled(row: dict[str, Any], start: int, **kw: Any) -> dict[str, Any]:
    """The compiler tier's row of the definition `row`, at the line `start` of its name."""
    return {**row, "tier": "scip", "symbol_id": "c1", "start_line": start, "end_line": start, **kw}


def _known(answer: dict[str, Any]) -> bool:
    return bool(answer.get("overlay_changes_known"))


# ---- a definition --------------------------------------------------------------


def test_the_body_and_the_lines_come_from_the_sent_text(repo: _Repo) -> None:
    """`store` stands three lines lower with another parameter. No chunk of the file is read,
    and no hash of its indexed body is beside the sent one."""
    now = "import os\n\n\n" + UTIL_WAS.replace("store():\n", "store(key):\n    # kept\n")
    was = _symbol("store")
    assert _found(was) == [(STORE, UTIL, 5, 6)] and was["definitions"][0]["body_hash"] == HASH
    assert not [key for key in was if key.startswith("overlay")]

    repo.lines.clear()
    out = _symbol("store", working_files={UTIL: now})
    [d] = out["definitions"]
    assert _found(out) == [(STORE, UTIL, 8, 10)] and d["signature"] == "(key)"
    assert (
        d["body"] == "\n".join(now.split("\n")[7:10]) == "def store(key):\n    # kept\n    return 2"
    )
    assert d["tier"] == po.OVERLAY_TIER and "body_hash" not in d and repo.lines == []
    assert out["overlay"] is True and out["overlay_head_sha"].startswith("working:")
    assert _changes(out) == [("moved", UTIL, 5, 8, STORE)]
    assert out["overlay_changes_known"] is True


def test_the_body_in_a_sent_notebook_is_that_of_its_code_cells(repo: _Repo) -> None:
    """The lines of a notebook's definitions are those of its cells, not of the JSON sent."""
    cell = ["%matplotlib inline\n", "def clean(rows):\n", '    return rows or "none"']
    cells = [
        {"cell_type": "markdown", "source": ["# Clean"]},
        {"cell_type": "code", "source": cell},
    ]
    book = "pkg/clean.ipynb"
    out = _symbol("clean", working_files={book: json.dumps({"cells": cells}, indent=1)})
    assert _found(out) == [("pkg.clean.__notebook__::clean", book, 3, 4)]
    assert out["definitions"][0]["body"] == 'def clean(rows):\n    return rows or "none"'


def test_a_changed_signature_keeps_the_ids_of_the_index(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    """The history, the examples and the lessons are read for the indexed definition: its id,
    its lines."""
    from server.code.app.symbol import symbol

    read: list[dict[str, Any]] = []

    async def enrichment(*a: Any, **kw: Any) -> dict[str, Any]:
        read.extend(a[4])
        return {}

    monkeypatch.setattr(symbol, "_enrichment", enrichment)
    was = _row(repo, STORE)
    now = "\n" + UTIL_WAS.replace("store()", "store(key)")
    for asked in ({"name": "store"}, {"symbol_id": was["symbol_id"]}, {"name": f"{UTIL}:7"}):
        read.clear()
        out = _symbol(**asked, working_files={UTIL: now})
        assert [d["unit_id"] for d in out["definitions"]] == [was["symbol_id"]], asked
        assert _found(out) == [(STORE, UTIL, 6, 7)], asked
        assert [(r["symbol_id"], r["start_line"]) for r in read] == [(was["symbol_id"], 5)], asked


@pytest.mark.parametrize(
    ("name", "found", "resolved_by"),
    [
        (f"{UTIL}:6", (LOAD, UTIL, 1, 6), ""),
        (f"{UTIL}:store", (STORE, UTIL, 9, 10), "file_symbol"),
        ("util.store", (STORE, UTIL, 9, 10), "python_module"),
    ],
)
def test_a_name_with_its_file_is_read_in_the_sent_text(
    repo: _Repo, name: str, found: Any, resolved_by: str
) -> None:
    """Line 6 is in `store` in the index and in `load` in the text."""
    now = UTIL_WAS.replace(
        "    return 1\n", "    a = 1\n    b = 2\n    c = 3\n    d = 4\n    return a\n"
    )
    out = _symbol(name, working_files={UTIL: now})
    assert _found(out) == [found]
    assert out.get("resolved_by", "") == resolved_by


def test_a_name_in_a_sent_and_an_unsent_file_has_both(repo: _Repo) -> None:
    now = OTHER_WAS + "\n\ndef load():\n    return 3\n"
    out = _symbol("load", working_files={OTHER: now})
    assert _found(out) == [("pkg.other::load", OTHER, 8, 9), (LOAD, UTIL, 1, 2)]
    assert [d["tier"] for d in out["definitions"]] == ["overlay", "treesitter"]
    assert _changes(out) == [("added", OTHER, 0, 8, "pkg.other::load")]
    # and the id it is answered with names it again
    again = _symbol(symbol_id=out["definitions"][0]["unit_id"], working_files={OTHER: now})
    assert _found(again) == [("pkg.other::load", OTHER, 8, 9)]


def test_a_definition_that_moves_to_another_sent_file_has_one_row_there(repo: _Repo) -> None:
    sent = {CPP: "namespace db\n{\n}\n", CPP_NEW: "\n" + CPP_WAS}
    out = _symbol("db::size", working_files=sent)
    assert _found(out) == [("db::size", CPP_NEW, 5, 8)]
    assert out["definitions"][0]["unit_id"] == _row(repo, "db::size")["symbol_id"]
    assert _changes(out) == [
        ("removed", CPP, 4, 4, "db::size"),
        ("added", CPP_NEW, 0, 5, "db::size"),
    ]


def test_a_file_local_definition_is_not_followed_to_another_file(repo: _Repo) -> None:
    """The compiler tier writes the file of a `static`: one of its name elsewhere is another
    function, and gets none of its ids."""
    row = {**_row(repo, "db::size"), "name": "used", "tier": "scip", "symbol_id": "c1"}
    repo.symbols = [{**row, "qualified_name": f"{CPP}::used", "tier_ids": ["c1", "p1"]}]
    sent = {CPP: "\n", CPP_NEW: "static int used()\n{\n    return 1;\n}\n"}
    out = _symbol("used", working_files=sent)
    assert _found(out) == [("used", CPP_NEW, 1, 4)]
    assert out["definitions"][0]["unit_id"] not in ("c1", "p1")
    assert _changes(out) == [
        ("removed", CPP, 4, 4, f"{CPP}::used"),
        ("added", CPP_NEW, 0, 1, "used"),
    ]


@pytest.mark.parametrize("by_line", [False, True], ids=["name", "line"])
@pytest.mark.parametrize("fresh", [True, False], ids=["same_run", "older_run"])
def test_a_move_is_measured_from_the_line_the_index_row_gives(
    repo: _Repo, by_line: bool, fresh: bool
) -> None:
    """The parser starts the function at its type, the compiler tier one line lower at its
    name, and a move by one line puts the one where the other was. Where the compiler row is
    of an older file, the definition has the parser's start, and the row can be of another."""
    from server.code.store.index.symbol_rank import _prefer_scip

    text = "static int\nused(int n)\n{\n    return n;\n}\n"
    parser = {**_row(repo, "db::size"), "qualified_name": "used", "name": "used"}
    parser |= {"symbol_id": "p1", "start_line": 1, "end_line": 5, "extent_commit": "a"}
    at = 2 if fresh else 40
    compiler = {**parser, "tier": "scip", "symbol_id": "c1", "qualified_name": f"{CPP}::used"}
    repo.symbols = _prefer_scip([{**compiler, "start_line": at, "end_line": at}, parser])
    was = at if fresh else 1
    for lines in (0, 1, 2):
        asked = f"{CPP}:{4 + lines}" if by_line else "used"
        out = _symbol(asked, working_files={CPP: "\n" * lines + text})
        assert _found(out) == [("used", CPP, 1 + lines, 5 + lines)]
        assert _changes(out) == ([("moved", CPP, was, was + lines, "used")] if lines else [])
        assert _known(out) is fresh


def test_a_definition_past_the_cut_of_a_common_name_is_compared(repo: _Repo) -> None:
    """The read of the name stops before the row of the sent file. Its id does not find the
    row either once the signature is another."""
    row = _row(repo, STORE)
    common = [
        {
            **row,
            "qualified_name": f"tests.m{i}::store",
            "path": f"tests/m{i}.py",
            "symbol_id": f"{i}",
        }
        for i in range(repo.NAMES_MAX)
    ]
    repo.symbols = [*common, *repo.symbols]
    for now in (UTIL_WAS, UTIL_WAS.replace("store()", "store(key)")):
        out = _symbol("store", working_files={UTIL: "\n" + now})
        assert _found(out)[0] == (STORE, UTIL, 6, 7)
        assert out["definitions"][0]["unit_id"] == row["symbol_id"]
        assert _changes(out) == [("moved", UTIL, 5, 6, STORE)] and _known(out)
    out = _symbol("store", working_files={UTIL: UTIL_WAS.replace("store", "persist")})
    assert _changes(out) == [("removed", UTIL, 5, 5, STORE)] and _known(out)


def test_a_sent_definition_of_a_common_name_keeps_the_place_of_its_row(repo: _Repo) -> None:
    """The index ranks it first of more source files than an answer lists."""
    row = _row(repo, STORE)
    others = [
        {**row, "qualified_name": f"pkg.m{i}::store", "path": f"pkg/m{i}.py", "symbol_id": f"{i}"}
        for i in range(30)
    ]
    repo.symbols = [row, *others]
    out = _symbol("store", working_files={UTIL: "\n" + UTIL_WAS})
    assert _found(out)[0] == (STORE, UTIL, 6, 7)
    assert [d["path"] for d in out["definitions"]] == [UTIL, *(r["path"] for r in others[:9])]


def test_the_definitions_of_one_sent_file_keep_the_order_of_the_index(repo: _Repo) -> None:
    text = "".join(f"class C{i}:\n    def store(self):\n        return 1\n" for i in range(30))
    repo.symbols = _Index({UTIL: text}, []).symbols[::-1]
    repo.NAMES_MAX = 28  # the read is cut
    was, out = (_symbol(f"{UTIL}:store", working_files=sent) for sent in ({}, {UTIL: text}))
    assert out["overlay"] is True and len(out["definitions"]) == 10
    assert _found(out) == _found(was) and _changes(out) == [] and _known(out)


def test_a_new_member_is_not_joined_by_a_looser_match_of_its_name(repo: _Repo) -> None:
    """The index has no `Box`, so there the name binds the module's own `load`."""
    now = UTIL_WAS + "\n\nclass Box:\n    def load(self):\n        return 3\n"
    was = _symbol("pkg.util::Box::load")
    assert (_found(was), was["resolved_by"]) == ([(LOAD, UTIL, 1, 2)], "tail")
    out = _symbol("pkg.util::Box::load", working_files={UTIL: "\n" + now})
    assert _found(out) == [("pkg.util::Box::load", UTIL, 11, 12)]
    assert not out["ambiguous"] and "resolved_by" not in out
    assert _changes(out) == [("added", UTIL, 0, 11, "pkg.util::Box::load")]


def test_a_part_of_a_path_finds_a_definition_only_the_text_has(repo: _Repo) -> None:
    path = "pkg/deep/store.py"
    sent = {path: "def persist():\n    return 1\n"}
    for _ in range(2):  # a new file, then one the index has without the function
        out = _symbol("deep/store.py:persist", working_files=sent)
        assert _found(out) == [("pkg.deep.store::persist", path, 1, 2)]
        repo.symbols.append({**_row(repo, STORE), "path": path, "qualified_name": "pkg.deep::x"})
    # a whole path constrains the lookup, also to a file that lacks the function
    repo.symbols.append({**_row(repo, STORE), "path": "deep/store.py"})
    assert _symbol("deep/store.py:persist", working_files=sent)["definitions"] == []


def test_a_part_of_a_path_that_two_files_end_with_finds_neither(repo: _Repo) -> None:
    """As without the sent files. The answer does not say `added` for the function whose
    signature changed, nor that nothing did."""
    one, two = "pkg/a/util/store.py", "pkg/c/util/store.py"
    text = "def persist():\n    return 1\n"
    sent = {two: text.replace("()", "(key)")}
    for indexed, files in (({one: text, two: text}, sent), ({}, {one: text, **sent})):
        repo.symbols = _Index(indexed, []).symbols
        out = _symbol("util/store.py:persist", working_files=files)
        assert out["definitions"] == [] and _changes(out) == [] and not _known(out)


@pytest.mark.parametrize("more", ["", "# long\n" * 20], ids=["sent", "unused"])
def test_a_part_of_a_path_the_index_binds_leaves_a_second_edited_file_unknown(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo, more: str
) -> None:
    """The index has one of the two, so its definition is the answer. The function of the other
    is not listed as added, so the changes are unknown."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 100)
    one, two = "pkg/a/util/store.py", "pkg/c/util/store.py"
    text = "def persist():\n    return 1\n"
    repo.symbols = _Index({one: text}, []).symbols
    sent = {one: text, two: text.replace("()", "(key)") + more}
    out = _symbol("util/store.py:persist", working_files=sent)
    assert _found(out) == [("pkg.a.util.store::persist", one, 1, 2)]
    assert _changes(out) == [] and not _known(out)


def test_the_second_of_two_equal_definitions_is_no_added_one(repo: _Repo) -> None:
    """The index keeps the first."""
    text = "try:\n    import a\n\n    def load():\n        return a\n"
    text += "except ImportError:\n\n    def load():\n        return None\n"
    repo.symbols = [{**_row(repo, LOAD), "start_line": 4, "end_line": 5}]
    out = _symbol(f"{UTIL}:9", working_files={UTIL: text})
    assert _found(out) == [(LOAD, UTIL, 8, 9)]
    assert _changes(out) == [] and _known(out)


def test_each_overload_is_measured_from_its_own_line(repo: _Repo) -> None:
    """The compiler tier has one of them, which starts at its name; the other starts at its
    type."""
    text = "static int\nused(int n)\n{\n    return n;\n}\n\n"
    text += "static long\nused(long n)\n{\n    return n;\n}\n"
    parser = {**_row(repo, "db::size"), "qualified_name": "used", "name": "used"}
    first = {**parser, "symbol_id": "p1", "start_line": 1, "end_line": 5}
    second = {**parser, "symbol_id": "p2", "start_line": 7, "end_line": 11}
    repo.symbols = [_compiled(first, 2, qualified_name=f"{CPP}::used"), first, second]
    out = _symbol("used", working_files={CPP: text})
    assert len(out["definitions"]) == 2
    assert _changes(out) == [] and _known(out)


@pytest.mark.parametrize("asked", ["name", "path:name", "path:line", "outline"])
@pytest.mark.parametrize("text", [MAIN, STATIC, UNNAMED], ids=["main", "static", "unnamed"])
def test_a_file_local_name_the_index_has_in_another_file_is_not_said_to_be_added(
    repo: _Repo, text: str, asked: str
) -> None:
    """A C name holds no file, so one row stands for the `main` of every tool. That it leaves
    the row's file does not say that it came to this one."""
    repo.symbols = _Index({TOOL: text, TOOL_2: text}, []).symbols
    [row] = repo.symbols
    name, start = row["name"], row["start_line"]
    names = {"name": name, "path:name": f"{TOOL}:{name}", "path:line": f"{TOOL}:4"}

    def ask(**sent: Any) -> dict[str, Any]:
        return _symbol(names[asked], **sent) if asked in names else _outline(path=TOOL, **sent)

    edited = {TOOL: "\n" + text}
    for sent in ({}, {TOOL_2: text}):
        out = ask(working_files={**edited, **sent})
        assert out["overlay"] is True and _changes(out) == [] and not _known(out)
    gone = [("removed", TOOL_2, start, start, name)] if asked == "name" else []
    for out in (
        ask(working_files={**edited, TOOL_2: "\n"}),
        ask(working_files=edited, working_deleted=[TOOL_2]),
    ):
        assert _changes(out) == gone and not _known(out)


def test_a_name_of_the_whole_program_moves_with_the_row_that_leaves_its_file(repo: _Repo) -> None:
    """The unnamed namespace above it does not hold it."""
    usage = "int usage(void)\n{\n    return 0;\n}\n"
    repo.symbols = _Index({TOOL: UNNAMED.replace("usage", "own"), TOOL_2: usage}, []).symbols
    sent = {TOOL: UNNAMED.replace("usage", "own") + usage}
    out = _outline(path=TOOL, working_files=sent)
    assert _changes(out) == [] and not _known(out)  # the other file still has it
    out = _outline(path=TOOL, working_files={**sent, TOOL_2: "\n"})
    assert _changes(out) == [("added", TOOL, 0, 8, "usage")] and _known(out)


def test_a_static_member_moves_with_its_class(repo: _Repo) -> None:
    """Its name holds the class: only outside one does `static` make a name its file's own."""
    box = "struct Box\n{\n    static int size() { return 1; }\n};\n"
    repo.symbols = _Index({CPP: box}, []).symbols
    out = _symbol("Box::size", working_files={CPP: "\n", CPP_NEW: "\n" + box})
    assert _found(out) == [("Box::size", CPP_NEW, 4, 4)]
    assert _changes(out) == [
        ("removed", CPP, 3, 3, "Box::size"),
        ("added", CPP_NEW, 0, 4, "Box::size"),
    ]
    assert _known(out)


@pytest.mark.parametrize("at", [3, 40], ids=["same_run", "older_run"])
def test_a_static_function_is_known_by_its_compiler_row(repo: _Repo, at: int) -> None:
    """Its parser row is another file's. The compiler's can be of an older file, so a line it
    does not agree on says nothing."""
    text = "\nstatic void\nusage(void)\n{\n}\n\nint size(int n)\n{\n    return n;\n}\n"
    size = {**_row(repo, "db::size"), "qualified_name": "size", "start_line": 7, "end_line": 10}
    usage = _compiled({**size, "name": "usage"}, at, qualified_name=f"{CPP}::usage")
    repo.symbols = [size, usage]
    for out in (
        _symbol("usage", working_files={CPP: text}),
        _symbol(f"{CPP}:4", working_files={CPP: text}),
        _outline(path=CPP, working_files={CPP: text}),
    ):
        assert _changes(out) == [] and _known(out) is (at == 3)
        for d in out.get("definitions", []):
            assert (d["unit_id"], d["start_line"]) == ("c1", 2)


def test_a_renamed_function_abstains_and_names_the_new_one(repo: _Repo) -> None:
    now = "import os\n\n\n" + UTIL_WAS.replace("def store", "def persist")
    for asked in ({"name": "store"}, {"name": f"{UTIL}:store"}, {"name": STORE}):
        out = _symbol(**asked, working_files={UTIL: now})
        assert out["definitions"] == [] and out["overlay"] is True
        first = out["candidates"][0]
        assert (first["qualified_name"], first["path"]) == ("pkg.util::persist", UTIL)
        assert (first["start_line"], first["tier"]) == (8, "overlay")
        assert STORE not in [c["qualified_name"] for c in out["candidates"]]
        assert _changes(out) == [("removed", UTIL, 5, 5, STORE)]


def test_a_line_of_a_sent_file_in_no_function_names_the_nearest_sent_ones(repo: _Repo) -> None:
    out = _symbol(f"{UTIL}:1", working_files={UTIL: "import os\n\n\n" + UTIL_WAS})
    assert not _known(out)  # no definition was compared
    assert [(c["qualified_name"], c["start_line"]) for c in out["candidates"]] == [
        (LOAD, 4),
        (STORE, 8),
    ]


def test_a_renamed_function_is_named_for_the_id_of_either_tier(repo: _Repo) -> None:
    """The id of the compiler tier, which the answer gives, finds that tier's row alone."""
    row = _row(repo, STORE)
    repo.symbols.append(_compiled(row, 5))
    assert _symbol("store")["definitions"][0]["unit_id"] == "c1"
    for symbol_id in ("c1", row["symbol_id"]):
        now = UTIL_WAS.replace("def store", "def persist")
        out = _symbol(symbol_id=symbol_id, working_files={UTIL: now})
        assert out["candidates"][0]["qualified_name"] == "pkg.util::persist", symbol_id
        assert _changes(out) == [("removed", UTIL, 5, 5, STORE)] and _known(out), symbol_id


def test_the_changes_of_a_file_the_answer_could_not_use_are_unknown(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 100)
    sent = {UTIL: UTIL_WAS + "# long\n" * 20, OTHER: OTHER_WAS}
    for name in ("load", f"{UTIL}:load", f"{UTIL}:1", f"{UTIL}:absent"):
        out = _symbol(name, working_files=sent)
        assert out["overlay_unused"] == [{"path": UTIL, "reason": "too_large"}]
        assert _changes(out) == [] and not _known(out), name
    assert _known(_symbol("other", working_files=sent))
    # a new file, by its whole path and by a part of it
    path = "pkg/deep/store.py"
    sent = {path: "def persist():\n    return 1\n" + "# long\n" * 20, OTHER: OTHER_WAS}
    for name in (f"{path}:persist", "deep/store.py:persist"):
        out = _symbol(name, working_files=sent)
        assert out["definitions"] == [] and not _known(out), name


def test_a_definition_of_a_deleted_file_is_not_answered(repo: _Repo) -> None:
    for name in ("load", f"{UTIL}:1", f"{UTIL}:load"):
        out = _symbol(name, working_deleted=[UTIL])
        assert (out["definitions"], out["candidates"]) == ([], []), name
        assert _changes(out) == [("removed", UTIL, 1, 1, LOAD)], name


def test_a_definition_only_the_compiler_sees_leaves_the_changes_unknown(repo: _Repo) -> None:
    """A macro defines it: the parse of the text cannot say that it is gone."""
    row = {**_row(repo, "db::size"), "qualified_name": "db::made", "name": "made"}
    repo.symbols.append({**row, "symbol_id": "c1", "tier": "scip"})
    out = _symbol("made", working_files={CPP: "\n" + CPP_WAS})
    assert out["definitions"] == [] and out["overlay"] is True
    assert "overlay_changes" not in out and "overlay_changes_known" not in out
    # also beside one of its name that the parser has
    text = "struct Box\n{\n    int made(int n)\n    {\n        return n;\n    }\n};\n"
    parsed = {**row, "qualified_name": "Box::made", "start_line": 3, "end_line": 6}
    repo.symbols = [parsed, _compiled(row, 9)]
    out = _symbol("made", working_files={CPP: text})
    assert _found(out) == [("Box::made", CPP, 3, 6)] and not _known(out)
    assert not _known(_outline(path=CPP, working_files={CPP: text}, kinds=["function", "method"]))


@pytest.mark.parametrize("name", ["db::size", "outer::db::size"])
def test_a_second_definition_only_the_compiler_sees_leaves_the_changes_unknown(
    repo: _Repo, name: str
) -> None:
    """A macro can define it, or its row is the first one's in an older file. The text says of
    neither that it is gone, and one of its name there is not said to be new."""
    repo.symbols.append(_compiled(_row(repo, "db::size"), 20, qualified_name=name))
    second = "int size(int n, int m)\n{\n    return m;\n}\n"
    for text in (CPP_WAS, CPP_WAS.replace("}\n\n}", f"}}\n\n{second}\n}}")):
        sent = {"working_files": {CPP: text}}
        for out in (
            _symbol("size", **sent),
            _symbol(f"{CPP}:5", **sent),
            _outline(path=CPP, **sent),
        ):
            assert out["overlay"] is True and _changes(out) == [] and not _known(out)


def test_a_large_edited_class_lists_its_sent_members(repo: _Repo) -> None:
    methods = "".join(f"    def m{i}(self):\n" + "        x = 1\n" * 40 for i in range(6))
    out = _symbol("Box", token_budget=900, working_files={UTIL: f"class Box:\n{methods}"})
    [d] = out["definitions"]
    assert d["granularity"] == "skeleton" and d["body"].startswith(
        "class Box:\n    def m0(self):\n"
    )
    assert "x = 1" not in d["body"]
    assert [e["qualified_name"] for e in d["outline"]] == [f"pkg.util::Box::m{i}" for i in range(6)]
    assert {e["tier"] for e in d["outline"]} == {"overlay"} and repo.lines == []
    whole = _symbol("Box", working_files={UTIL: f"class Box:\n{methods}"})
    assert whole["definitions"][0]["body"] == f"class Box:\n{methods}".rstrip("\n")


def test_the_skeleton_of_a_sent_class_is_the_one_the_index_keeps(repo: _Repo) -> None:
    """The plugin compares the two answers for what an edit changed."""
    methods = "".join(
        f"    int m{i}()\n    {{\n" + "        work();\n" * 40 + "    }\n" for i in range(6)
    )
    text = f"/// Holds things.\nclass Box\n{{\npublic:\n{methods}}};\n"
    [d] = _symbol("Box", token_budget=900, working_files={CPP: text})["definitions"]
    chunks = chunk_file(parse_cpp(CPP, text.encode()))
    [kept] = [c.content for c in chunks if c.kind == "class_skeleton"]
    assert kept.startswith("/// Holds things.\nclass Box\n")
    assert (d["granularity"], d["body"]) == ("skeleton", kept)


def test_a_dependency_is_asked_without_the_sent_files(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    """They are of the addressed repository: another namespace would refuse them."""
    asked: list[tuple[Any, bool]] = []

    async def readable(*a: Any) -> bool:
        return True

    async def run(inp: Any, namespaces: list[str], sub_for: Any, *a: Any, **kw: Any) -> list[Any]:
        asked.append((po.post_image_of(sub_for(namespaces[0])), po.has_working()))
        return []

    cfg = SimpleNamespace(
        org=ORG, namespace=NS, depends_on=("code-dep",), path_prefixes=(), git_remote="", repo=""
    )
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr("server.auth.authz.row_reach", readable)
    monkeypatch.setattr("server.code.app.presence.run", run)
    assert _symbol("absent", working_files={UTIL: UTIL_WAS})["overlay"] is True
    assert asked == [(None, False)]


# ---- the lead ------------------------------------------------------------------


@pytest.mark.code_lead
def test_the_lead_counts_the_callers_of_the_sent_text(repo: _Repo) -> None:
    """`run` no longer calls `load`, `idle` does; a function only the text has is led with its
    callers there."""
    now = APP_WAS.replace("    load()\n", "") + "\n\ndef idle():\n    return load()\n"
    out = _symbol("load", lead=True, working_files={APP: now})
    [lead] = out["lead"]
    assert [(r["caller"], r["line"]) for r in lead["callers"]["top"]] == [("pkg.app::idle", 9)]
    assert _changes(out) == [("removed", APP, 5, 5, LOAD), ("added", APP, 0, 9, LOAD)]
    assert out["overlay_changes_known"] is True

    fresh = _symbol("idle", lead=True, working_files={APP: now + "\n\ndef top():\n    idle()\n"})
    [lead] = fresh["lead"]
    assert [r["caller"] for r in lead["callers"]["top"]] == ["pkg.app::top"]


@pytest.mark.code_lead
def test_the_lead_of_a_line_has_the_callers_of_both_tiers(repo: _Repo) -> None:
    """One call is an edge to the compiler's id, the other to the parser's."""
    row = _row(repo, STORE)
    repo.symbols.append(_compiled(row, 5, qualified_name="pkg.util.store"))
    [other] = [e for e in repo.edges if e["path"] == OTHER]
    other["to_symbol_id"] = "c1"
    callers = {"pkg.app::run", "pkg.other::other"}
    for sent in ({}, {"working_files": {UTIL: "\n\n" + UTIL_WAS}}):
        out = _symbol(f"{UTIL}:{8 if sent else 6}", lead=True, **sent)
        [lead] = out["lead"]
        assert {r["caller"] for r in lead["callers"]["top"]} == callers, sent
    assert _changes(out) == [("moved", UTIL, 5, 7, STORE)] and _known(out)


@pytest.mark.code_lead
def test_a_file_whose_calls_the_lead_could_not_use_is_named(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    from server.code.domain.extract import overlay_sites

    monkeypatch.setattr(overlay_sites, "sites_of", lambda *a: None)
    out = _symbol("load", lead=True, working_files={APP: APP_WAS.replace("    load()\n", "")})
    assert [r["caller"] for r in out["lead"][0]["callers"]["top"]] == [RUN]
    assert out["overlay_unused"] == [{"path": APP, "reason": "language"}]


@pytest.mark.code_lead
def test_a_lead_without_its_callers_leaves_the_changes_unknown(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    from server.code.app import lead

    monkeypatch.setattr(lead, "wall_s", lambda *a, **kw: 0.0)
    out = _symbol("load", lead=True, working_files={APP: APP_WAS})
    assert "lead" not in out and "overlay_changes_known" not in out


# ---- an outline ----------------------------------------------------------------


def test_a_definition_hands_the_sent_files_whose_registrations_it_could_not_read_to_the_lookup(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when code.symbol stops handing the sent tree's unread files to the
    registration lookup, which notes them (`overlay_registrations_unread`): the index's
    registrations of such a file answer for a text the request replaced, and nothing in
    `degraded` says so."""
    from server.code.app.registrations import SeedRegistrations
    from server.code.app.symbol import symbol

    def fails(pf: Any, path: str) -> list[Any]:
        raise RecursionError

    handed: list[list[str]] = []

    async def lookup(*a: Any, unread: Any = (), **kw: Any) -> SeedRegistrations:
        handed.append(sorted(unread))
        return SeedRegistrations()

    monkeypatch.setattr(symbol, "seed_registrations", lookup)
    _symbol("store", working_files={UTIL: UTIL_WAS + "\n"})
    monkeypatch.setattr(po, "registrations", fails)
    # another text: a sent file's parse is kept by its content
    _symbol("store", working_files={UTIL: UTIL_WAS + "\n\n"})
    _symbol("store")
    assert handed == [[], [UTIL], []]


def _outline(**kw: Any) -> dict[str, Any]:
    return _answer("code.outline", **{"path": UTIL, **kw})


def test_an_outline_of_a_sent_file_is_that_of_its_text(repo: _Repo) -> None:
    now = (
        '"""Doc."""\n'
        + UTIL_WAS.replace("def store", "def persist")
        + "\n\nclass Box:\n    n = 1\n"
    )
    out = _outline(working_files={UTIL: now})
    assert [(e["kind"], e["qualified_name"], e["start_line"]) for e in out["entries"]] == [
        ("function", LOAD, 2),
        ("function", "pkg.util::persist", 6),
        ("class", "pkg.util::Box", 10),
    ]
    assert {e["tier"] for e in out["entries"]} == {"overlay"} and out["indexed"] is True
    assert out["overlay"] is True and "overlay_note" not in out
    assert (out["total"], out["verdict"], repo.reads.count("outline_for_path")) == (3, "", 1)
    assert _changes(out) == [
        ("moved", UTIL, 1, 2, LOAD),
        ("removed", UTIL, 5, 5, STORE),
        ("added", UTIL, 0, 6, "pkg.util::persist"),
        ("added", UTIL, 0, 10, "pkg.util::Box"),
    ]


def test_an_outline_lists_every_kind_of_the_sent_text(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    path = "pkg/tables.sql"
    out = _outline(path=path, working_files={path: "CREATE TABLE t (a Int8);\nSELECT 1;\n"})
    assert {"table", "statement"} <= {e["kind"] for e in out["entries"]}


def test_an_outline_stands_when_the_index_is_unread(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    async def down(*a: Any, **kw: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(repo, "outline_for_path", down)
    out = _outline(working_files={UTIL: UTIL_WAS})
    assert [e["qualified_name"] for e in out["entries"]] == [LOAD, STORE]
    assert out["overlay"] is True and "overlay_changes_known" not in out


def test_an_outline_of_a_deleted_file_is_empty(repo: _Repo) -> None:
    out = _outline(working_deleted=[UTIL])
    assert (out["entries"], out["total"], out["indexed"]) == ([], 0, False)
    assert out["overlay_note"] == "deleted in the sent files"
    assert [c["change"] for c in out["overlay_changes"]] == ["removed", "removed"]


def test_an_outline_of_a_file_the_answer_cannot_use_is_the_indexes(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 10)
    out = _outline(working_files={UTIL: UTIL_WAS + "\n\ndef more(): ...\n"})
    assert [(e["qualified_name"], e["tier"]) for e in out["entries"]] == [
        (LOAD, "treesitter"),
        (STORE, "treesitter"),
    ]
    assert out["overlay_unused"] == [{"path": UTIL, "reason": "too_large"}]
    assert "overlay_changes_known" not in out


def test_an_outline_of_a_file_that_moved_without_its_text_is_the_indexes(repo: _Repo) -> None:
    new = "pkg/moved.py"
    diff = f"diff --git a/{UTIL} b/{new}\nrename from {UTIL}\nrename to {new}\n"
    out = _outline(working_files={OTHER: OTHER_WAS}, working_diff=diff)
    assert [e["tier"] for e in out["entries"]] == ["treesitter", "treesitter"]
    assert out["overlay_unused"] == [{"path": new, "reason": "not_parsed"}] and not _known(out)


def test_an_outline_reads_the_index_beside_the_parse(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    from server.code.app.symbol import outline

    parse, read = outline.sent_tree, repo.outline_for_path
    started = asyncio.Event()

    async def tree(org: str, ns: str) -> Any:
        await asyncio.wait_for(started.wait(), 5)
        return await parse(org, ns)

    async def rows(*a: Any, **kw: Any) -> Any:
        started.set()
        return await read(*a, **kw)

    monkeypatch.setattr(outline, "sent_tree", tree)
    monkeypatch.setattr(repo, "outline_for_path", rows)
    assert _known(_outline(working_files={UTIL: UTIL_WAS}))


def test_a_compiler_row_at_the_name_or_of_an_older_file_is_no_change(repo: _Repo) -> None:
    """The compiler tier starts a function at the line of its name, the parser at its type,
    and a row the compiler wrote before an edit has the line of then. With an id of its own,
    a row outside the parser's lines can be of another definition."""
    text = "\nstatic int\nsize(int n)\n{\n    return n;\n}\n"
    parser = _row(repo, "db::size")
    parser |= {"qualified_name": "size", "start_line": 2, "end_line": 6}
    shared = parser["symbol_id"]
    at_name, older = _compiled(parser, 3), _compiled(parser, 9)
    for rows, known in (
        ([_compiled(parser, 3, symbol_id=shared)], True),
        ([parser, at_name], True),
        ([parser, _compiled(parser, 9, symbol_id=shared)], True),
        ([parser, older], False),
    ):
        repo.symbols = rows
        out = _outline(path=CPP, working_files={CPP: text})
        assert [e["start_line"] for e in out["entries"]] == [2]
        assert "overlay_changes" not in out and _known(out) is known


# ---- the comparison ------------------------------------------------------------


def _defs(*rows: tuple[str, str, int]) -> list[Definition]:
    return [Definition(name, sid, "function", start, start + 1) for name, sid, start in rows]


def test_overloads_are_compared_by_their_lines() -> None:
    was = _defs(("f", "1", 10), ("f", "2", 20), ("g", "3", 30))
    now = _defs(("f", "2", 20), ("f", "9", 40), ("f", "8", 12), ("h", "3", 30))
    assert [
        (c.change, c.callee, c.was_line, c.line) for c in definition_changes("a", was, now)
    ] == [
        ("moved", "f", 10, 12),
        ("removed", "g", 30, 30),
        ("added", "h", 0, 30),
        ("added", "f", 0, 40),
    ]


def test_a_repeated_signature_is_the_one_row_the_index_keeps() -> None:
    twice = _defs(("f", "1", 3), ("f", "1", 9))
    assert definition_changes("a", twice[:1], twice) == ()


def test_an_input_without_files_asks_for_no_overlay() -> None:
    assert po.post_image_of(CodeSymbolInput(name="load")) is None
    assert asyncio.run(_no_tree()) is None


async def _no_tree() -> Any:
    from server.code.app.index.sent_text import sent_tree

    return await sent_tree(ORG, NS)
