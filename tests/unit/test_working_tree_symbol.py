"""code.symbol and code.outline of the edited files a request sends: a definition is the one
the text holds, its index row lends the ids that its history and callers are kept under, and
the answer says what the edits changed."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_symbol import CodeSymbolInput
from server.code.app.index import pr_overlay as po
from server.code.domain.index.overlay_merge import Definition, definition_changes
from server.code.store.index import collapse_outline_rows
from server.settings import settings
from tests.unit.test_pr_post_image import APP, APP_WAS, OTHER, OTHER_WAS, UTIL, UTIL_WAS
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
HASH = "hash-of-the-indexed-chunk"


class _Repo(_Graph):
    """An index of `FILES` with the reads of a lookup and of an outline. `lines` names the
    files whose chunks were read."""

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
        return [r for r in rows if path in ("", r["path"])][: self.NAMES_MAX]

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> Any:
        return [r for r in self.symbols if r["symbol_id"] in ids]

    async def symbols_fuzzy(self, org: str, ns: str, needle: str, **kw: Any) -> Any:
        return [r for r in self.symbols if needle in r["name"]]

    async def outline_for_path(self, org: str, ns: str, path: str, *, kinds: Any) -> Any:
        self.reads.append("outline_for_path")
        rows = [r for r in self.symbols if r["path"] == path and r["kind"] in kinds]
        return collapse_outline_rows(rows)

    async def source_chunks_for_span(
        self, org: str, ns: str, path: str, start: int, end: int, *a: Any, **kw: Any
    ) -> Any:
        self.lines.append(path)
        text = "".join(self.FILES[path].splitlines(keepends=True)[start - 1 : end])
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
    of an older file, the definition has the parser's start."""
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
        assert out["overlay_changes_known"] is True


def test_a_definition_past_the_cut_of_a_common_name_is_not_an_added_one(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    monkeypatch.setattr(repo, "NAMES_MAX", 0)
    out = _symbol("store", working_files={UTIL: UTIL_WAS + "\n"})
    assert _found(out) == [(STORE, UTIL, 5, 6)] and "overlay_changes" not in out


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
    assert [(c["qualified_name"], c["start_line"]) for c in out["candidates"]] == [
        (LOAD, 4),
        (STORE, 8),
    ]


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
def test_a_lead_without_its_callers_leaves_the_changes_unknown(
    monkeypatch: pytest.MonkeyPatch, repo: _Repo
) -> None:
    from server.code.app import lead

    monkeypatch.setattr(lead, "wall_s", lambda *a, **kw: 0.0)
    out = _symbol("load", lead=True, working_files={APP: APP_WAS})
    assert "lead" not in out and "overlay_changes_known" not in out


# ---- an outline ----------------------------------------------------------------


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


def test_a_compiler_row_at_the_name_or_of_an_older_file_is_no_change(repo: _Repo) -> None:
    """The compiler tier starts a function at the line of its name, the parser at its type,
    and a row the compiler wrote before an edit has the line of then."""
    text = "\nstatic int\nsize(int n)\n{\n    return n;\n}\n"
    parser = _row(repo, "db::size")
    parser |= {"qualified_name": "size", "start_line": 2, "end_line": 6}
    compiler = {**parser, "tier": "scip", "start_line": 3, "end_line": 3}
    older = {**compiler, "symbol_id": "c2", "start_line": 9, "end_line": 9}
    for rows in ([parser, compiler, older], [compiler]):
        repo.symbols = rows
        out = _outline(path=CPP, working_files={CPP: text})
        assert [e["start_line"] for e in out["entries"]] == [2]
        assert out["overlay_changes_known"] is True and "overlay_changes" not in out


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
