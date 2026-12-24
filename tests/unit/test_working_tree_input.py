"""The edited files of a checkout sent with a read (`working_files`, `working_deleted`,
`working_diff`): the answer is that of the text sent, it says what the edits changed and
which file it did not use, and nothing of the text is kept."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.session_protection import request_declaration
from server.code.api.models_common import _WorkingTree
from server.code.api.models_review import CodeReviewBriefInput
from server.code.api.models_symbol import CodeCallersInput, CodeImpactInput, CodeSymbolInput
from server.code.api.models_verify import CodeVerifyCitationsInput
from server.code.app.index import gitrepo, ingest_parse
from server.code.app.index import pr_overlay as po
from server.code.app.index.sent_text import SentTree, sent_tree
from server.code.domain.index.remote import repo_tag
from server.core.errors import SessionProtectionRequiredError, ValidationError, WrongRepositoryError
from server.memory.domain.request_repo import set_request_repo
from server.observability.event_args import project_args
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit.code_fixtures import repo_config
from tests.unit.test_code_verify_citations_resolve import _as_of
from tests.unit.test_code_verify_citations_resolve import _Repo as _CitedRepo
from tests.unit.test_pr_post_image import (
    APP,
    APP_WAS,
    OTHER,
    UTIL,
    UTIL_WAS,
    _BriefRepo,
    _Index,
    _move,
    _settled,
)

ORG, NS = "acme", "code-ch"
REMOTE = "https://github.com/acme/widgets.git"
RUN, LOAD, STORE = "pkg.app::run", "pkg.util::load", "pkg.util::store"
# every op that takes a working tree
OPS = [op for op in OPERATIONS_BY_NAME.values() if issubclass(op.input_model, _WorkingTree)]
MARKER = "zq_marker_7319"
NO_LOAD = APP_WAS.replace("    load()\n", "")
DIFF = f"diff --git a/{APP} b/{APP}\n--- a/{APP}\n+++ b/{APP}\n@@ -5 +4,0 @@\n-    load()\n"


class _Graph(_Index):
    """`run` calls `load` and `store`; the reads code.impact makes besides answer."""

    def __init__(self) -> None:
        super().__init__(
            {UTIL: UTIL_WAS, APP: APP_WAS}, [(RUN, LOAD, APP, 5), (RUN, STORE, APP, 6)]
        )

    async def functions_for_paths(self, org: str, ns: str, paths: list[str], **kw: Any) -> Any:
        return [r for r in self.symbols if r["path"] in paths]

    async def no_rows(self, *a: Any, **kw: Any) -> list[Any]:
        return []

    async def no_paths(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    grep_chunks = test_files_calling = test_map_for = test_paths_named = no_rows
    pr_history_for = top_reviewers = no_rows
    coverage_files_for = reviewers_by_pr = no_paths


@pytest.fixture(autouse=True)
def _checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace indexes `pkg/` of one repository and has no mirror on this host: a
    working tree is answered with no git read."""
    from server.code.app import citations, review_brief
    from server.code.app.symbol import graph, impact, outline, symbol

    async def refuse(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a working tree must not read git")

    async def no_dispatch(*a: Any, **kw: Any) -> list[Any]:
        return []

    index = _Graph()
    po.reset_cache_for_tests()
    for name in ("run", "show_file", "ref_tips", "merge_base", "diff_paths_renamed"):
        monkeypatch.setattr(gitrepo, name, refuse)
    cfg = repo_config(
        org=ORG, namespace=NS, git_dir="", git_remote=REMOTE, path_prefixes=("pkg/", "src/")
    )
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [cfg])
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    for module in (citations, graph, impact, outline, review_brief, symbol):
        monkeypatch.setattr(module, "schedule_code_trace", lambda **kw: None)
        monkeypatch.setattr(module, "CodeRepo", lambda: index)
    monkeypatch.setattr(impact, "_dispatch_seeds", no_dispatch)


def _input(model: type[Any], **kw: Any) -> Any:
    """An input of `model` with what it needs besides the working tree."""
    needed = {"name": "run", "text": "`run`", "path": APP}
    return model(
        org=ORG, namespace=NS, **{k: v for k, v in needed.items() if k in model.model_fields}, **kw
    )


def _answer(op: str, **kw: Any) -> dict[str, Any]:
    """The answer of `op`, as it goes on the wire."""
    operation = OPERATIONS_BY_NAME[op]
    out = asyncio.run(operation.handler(operation.input_model(org=ORG, namespace=NS, **kw)))
    return out.model_dump(mode="json")


def _changes(answer: dict[str, Any]) -> list[tuple[str, str, int, int, str]]:
    return [
        (c["change"], c["path"], c["was_line"], c["line"], c["callee"])
        for c in answer.get("overlay_changes", [])
    ]


# ---- the input -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "kw", "said"),
    [
        (CodeCallersInput, {"working_files": {APP: ""}, "pr_number": 7}, "leave out pr_number"),
        (CodeImpactInput, {"working_deleted": [APP], "pr_number": 7}, "leave out pr_number"),
        (CodeReviewBriefInput, {"working_files": {APP: ""}, "merge_sha": "ab" * 20}, "merge_sha"),
        (CodeSymbolInput, {"working_files": {APP: ""}, "presence": True}, "leave out presence"),
        (
            CodeVerifyCitationsInput,
            {"working_files": {APP: ""}, "at_commit": "ab" * 20},
            "leave out at_commit",
        ),
        (CodeCallersInput, {"working_diff": DIFF}, "send the files the diff changes"),
        (CodeCallersInput, {"working_files": {"../x.py": ""}}, "not a repo-relative path"),
        (CodeCallersInput, {"working_deleted": ["/x.py"]}, "not a repo-relative path"),
        (CodeCallersInput, {"working_files": {APP: ""}, "working_deleted": [APP]}, "in both"),
        (CodeCallersInput, {"working_files": {f"{i}.py": "" for i in range(51)}}, "at most 50"),
    ],
)
def test_a_working_tree_is_checked_as_sent(model: Any, kw: dict[str, Any], said: str) -> None:
    with pytest.raises(ValueError, match=said):
        _input(model, **kw)


# ---- the repository ------------------------------------------------------------


@pytest.mark.parametrize("op", OPS, ids=lambda op: op.name)
@pytest.mark.parametrize(
    ("sent", "header", "said"),
    [
        ({"working_files": {"docs/a.py": "x = 1\n"}}, "", "outside the paths"),
        ({"working_files": {APP: NO_LOAD}, "working_deleted": ["b.py"]}, "", "outside the paths"),
        (
            {"working_files": {APP: NO_LOAD}},
            repo_tag("https://github.com/acme/other.git"),
            "from another repository",
        ),
    ],
)
def test_files_of_another_repository_are_refused_before_a_parse(
    monkeypatch: pytest.MonkeyPatch, op: Any, sent: dict[str, Any], header: str, said: str
) -> None:
    def refuse(*a: Any) -> Any:
        raise AssertionError("parsed before the check")

    monkeypatch.setattr(po, "_parsed_facts", refuse)

    async def ask() -> None:
        set_request_repo(header)
        await op.handler(_input(op.input_model, **sent, working_diff=DIFF))

    with pytest.raises(WrongRepositoryError, match=said) as refused:
        asyncio.run(ask())
    assert (refused.value.status_code, refused.value.code) == (403, "WRONG_REPOSITORY")


def test_the_checkout_of_the_namespaces_own_repository_is_read() -> None:
    async def ask(header: str) -> Any:
        set_request_repo(header)
        handler = OPERATIONS_BY_NAME["code.callees"].handler
        return await handler(_input(CodeCallersInput, working_files={APP: NO_LOAD}))

    for header in (repo_tag(REMOTE), ""):
        assert asyncio.run(ask(header)).overlay is True


# ---- what the answer did not use -----------------------------------------------


@po.reads_post_image
async def _tree_of(inp: Any) -> SentTree:
    tree = await sent_tree(ORG, NS)
    assert tree is not None
    return tree


@po.reads_post_image
async def _overlay_of(inp: Any) -> po.PrOverlay:
    from server.code.app.symbol import graph

    return await po.overlay_for_namespace(graph.CodeRepo(), ORG, NS, 0)


READS = pytest.mark.parametrize("read", [_overlay_of, _tree_of], ids=["edges", "text"])


@READS
def test_each_unused_file_says_why(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    """The edges and the citations read the same files and give each the same reason."""
    unsent = "pkg/unsent.py"
    named = f"diff --git a/{unsent} b/{unsent}\n--- a/{unsent}\n+++ b/{unsent}\n@@ -1 +1 @@\n+x\n"
    parse = ingest_parse.parse_with_outcome

    def broken(path: str, source: bytes) -> Any:
        return (None, "parse: ValueError", True) if path == "pkg/broken.py" else parse(path, source)

    monkeypatch.setattr(ingest_parse, "parse_with_outcome", broken)
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 200)
    files = {
        APP: NO_LOAD,
        "pkg/large.py": "x = 1\n" * 100,
        "pkg/broken.py": "def f(): ...\n",
        "pkg/notes.txt": "text\n",
    }
    inp = _input(CodeCallersInput, working_files=files, working_diff=named)
    assert dict(asyncio.run(read(inp)).unused) == {
        "pkg/large.py": po.TOO_LARGE,
        "pkg/broken.py": po.NOT_PARSED,
        "pkg/notes.txt": po.LANGUAGE,
        unsent: po.NOT_PARSED,
    }


@READS
def test_a_parse_past_the_window_is_busy_and_kept_for_the_next_ask(
    monkeypatch: pytest.MonkeyPatch, read: Any
) -> None:
    parse = po._parsed_facts
    parsed: list[str] = []

    def slow(path: str, source: bytes) -> Any:
        parsed.append(path)
        time.sleep(0.4)
        return parse(path, source)

    monkeypatch.setattr(po, "_parsed_facts", slow)
    monkeypatch.setattr(po, "WORKING_PARSE_WINDOW_S", 0.05)
    inp = _input(CodeCallersInput, working_files={APP: NO_LOAD})

    async def twice() -> tuple[Any, float, Any]:
        started = time.monotonic()
        first = await read(inp)
        waited = time.monotonic() - started
        await _settled()
        monkeypatch.setattr(po, "WORKING_PARSE_WINDOW_S", 5.0)
        return first, waited, await read(inp)

    first, waited, second = asyncio.run(twice())
    assert dict(first.unused) == {APP: po.BUSY} and waited < 0.3
    assert not second.unused and parsed == [APP]


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "running"])
def test_a_binding_past_the_window_is_busy_and_answers_the_next_ask(
    monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    """The next ask reads the result of a binding that ended and waits for one that still
    runs: it neither parses nor binds the file again."""
    bind, release = po._file_edges, threading.Event()
    bound: list[str] = []
    parsed_again: list[str] = []

    def slow(pf: Any, names: Any) -> Any:
        bound.append(pf.path)
        release.wait(10)
        return bind(pf, names)

    monkeypatch.setattr(po, "_file_edges", slow)
    monkeypatch.setattr(po, "_parsed_edges", lambda path, *_: parsed_again.append(path))
    monkeypatch.setattr(po, "WORKING_PARSE_WINDOW_S", 0.5)
    files = {APP: NO_LOAD, "pkg/new.py": "x = len('')\n"}
    inp = _input(CodeCallersInput, working_files=files)

    async def twice() -> tuple[Any, Any]:
        first = await asyncio.wait_for(_overlay_of(inp), 5)
        monkeypatch.setattr(po, "WORKING_PARSE_WINDOW_S", 5.0)
        if ended:
            release.set()
            await asyncio.wrap_future(po._BIND_POOL.submit(lambda: None))
            await asyncio.sleep(0)  # the callbacks that keep the results
        else:
            asyncio.get_running_loop().call_later(0.3, release.set)
        return first, await _overlay_of(inp)

    first, second = asyncio.run(twice())
    assert set(first.unused.values()) == {po.BUSY} and APP in first.unused
    assert not first.edges and not second.unused and second.edges
    assert sorted(bound) == sorted(files) and not parsed_again


def test_an_ask_that_parses_no_file_again_counts_as_a_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import sent_text

    counted: list[str] = []
    monkeypatch.setattr(
        sent_text, "record_code_overlay", lambda *, kind, outcome: counted.append(outcome)
    )
    for files in (
        {APP: NO_LOAD},
        {APP: NO_LOAD},
        {APP: NO_LOAD, UTIL: UTIL_WAS},
        {APP: NO_LOAD, "pkg/notes.txt": ""},
    ):
        asyncio.run(_tree_of(_input(CodeCallersInput, working_files=files)))
    assert counted == ["built", "hit", "built", "partial"]


def test_an_answer_names_its_unused_files_and_reads_the_index_for_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 10)
    out = _answer("code.callees", name=RUN, working_files={APP: NO_LOAD})
    assert out["overlay"] is True
    assert out["overlay_unused"] == [{"path": APP, "reason": "too_large"}]
    assert sorted(e["to_symbol"] for e in out["edges"]) == [LOAD, STORE]
    assert "overlay_changes" not in out and "overlay_changes_known" not in out


# ---- the graph -----------------------------------------------------------------


def test_the_graph_answers_name_what_the_edits_changed() -> None:
    """`load` is no longer called, `store` is called two lines lower, and `idle` is a new
    caller of `load`."""
    now = APP_WAS.replace("    load()\n", "    a = 1\n    b = 2\n    c = 3\n") + (
        "\n\ndef idle():\n    return load()\n"
    )
    sent = {"working_files": {APP: now}}
    callees = _answer("code.callees", name=RUN, **sent)
    assert [(e["to_symbol"], e["line"]) for e in callees["edges"]] == [(STORE, 8)]
    assert callees["overlay_head_sha"].startswith("working:")
    assert callees["overlay_changes_known"] is True and "overlay_unused" not in callees
    assert _changes(callees) == [("removed", APP, 5, 5, LOAD), ("moved", APP, 6, 8, STORE)]

    impact = _answer("code.impact", name=LOAD, **sent)
    assert [s["qualified_name"] for s in impact["impacted_symbols"]] == ["pkg.app::idle"]
    assert _changes(impact) == [("removed", APP, 5, 5, LOAD), ("added", APP, 0, 12, LOAD)]

    without = _answer("code.callees", name=RUN)
    assert not [key for key in without if key.startswith("overlay")]


def test_impact_of_a_function_only_the_sent_file_defines() -> None:
    now = APP_WAS + "\n\ndef fresh():\n    return run()\n\n\ndef top():\n    return fresh()\n"
    out = _answer("code.impact", name="fresh", working_files={APP: now})
    assert out["overlay_added"] == 2
    assert [s["qualified_name"] for s in out["impacted_symbols"]] == ["pkg.app::top"]


def test_impact_of_a_name_follows_a_function_the_edits_move() -> None:
    """The index still resolves `load` to the old module, which nothing calls any more."""
    sent = {
        UTIL: "def store():\n    return 2\n",
        "pkg/fast.py": "def load():\n    return 1\n",
        APP: "from pkg.fast import load\n" + APP_WAS.replace("import load, ", "import "),
    }
    out = _answer("code.impact", name="load", working_files=sent)
    assert [s["qualified_name"] for s in out["impacted_symbols"]] == [RUN]


def test_impact_of_the_edits_alone_starts_from_the_functions_they_touch() -> None:
    now = UTIL_WAS.replace("return 2", "return 3")
    diff = f"diff --git a/{UTIL} b/{UTIL}\n--- a/{UTIL}\n+++ b/{UTIL}\n@@ -6 +6 @@\n+    return 3\n"
    out = _answer("code.impact", working_files={UTIL: now}, working_diff=diff)
    assert [t["qualified_name"] for t in out["touched_symbols"]] == [STORE]


def test_impact_of_the_edits_alone_starts_from_every_deleted_file_it_can_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No hunk names them when no `working_diff` was sent; the note counts those past the
    files one request reads."""
    from server.code.app.symbol import impact

    index = _Graph()
    gone = [f"pkg/gone{i}.py" for i in range(200)]
    index.symbols += [
        {**index.symbols[0], "symbol_id": p, "qualified_name": p, "name": p, "path": p}
        for p in gone
    ]
    index.edges.append(
        {**index.edges[0], "to_symbol_id": gone[120], "to_qualified_name": gone[120]}
    )
    monkeypatch.setattr(impact, "CodeRepo", lambda: index)
    out = _answer("code.impact", working_deleted=gone)
    assert [s["qualified_name"] for s in out["impacted_symbols"]] == [RUN]
    assert out["overlay_note"] == ""
    out = _answer("code.impact", working_deleted=gone, working_files={"pkg/new.py": "x = 1\n"})
    assert out["overlay_note"] == "functions of 1 changed file(s) not read: past the first 200"


def test_unread_index_rows_leave_the_changes_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `overlay_changes` then means "not compared", which the answer must not read as
    "no difference"."""
    from server.code.app.symbol import graph

    class _Unread(_Index):
        async def live_edges_for_paths(self, *a: Any, **kw: Any) -> Any:
            raise ConnectionError("down")

    monkeypatch.setattr(graph, "CodeRepo", lambda: _Unread({UTIL: UTIL_WAS, APP: APP_WAS}, []))
    out = _answer("code.callees", name=RUN, working_files={APP: NO_LOAD})
    assert out["overlay_note"] == po.INDEX_ROWS_UNREAD
    assert "overlay_changes_known" not in out and "overlay_changes" not in out


# ---- citations -----------------------------------------------------------------


PARTS = "pkg/parts.py"
PARTS_WAS = "def loadParts():\n    return 1\n\n\ndef dropParts():\n    return 2\n"


class _Cited(_CitedRepo):
    """The branch's namespace and its base hold the same file."""

    def __init__(self) -> None:
        rows = _Index({PARTS: PARTS_WAS}, []).symbols
        super().__init__(
            files={PARTS: {"lang": "python", "loc": 7, "indexed_commit": "abc"}},
            spans=rows,
            names={r["name"]: [r] for r in rows},
        )


def _cited(
    monkeypatch: pytest.MonkeyPatch, text: str, repo: Any = _Cited, git_dir: str = "", **sent: Any
) -> dict[str, Any]:
    from server.code.app import citations

    async def readable(org: str, ns: str, base: str) -> list[str]:
        return [ns, "code-base"]

    async def mirror(cfg: Any, **kw: Any) -> tuple[str, str]:
        return git_dir, "" if git_dir else "no_git_mirror: cloning"

    monkeypatch.setattr(citations, "CodeRepo", repo)
    monkeypatch.setattr(citations, "_readable_namespaces", readable)
    monkeypatch.setattr(citations, "history_dir", mirror)
    return _answer("code.verify_citations", text=text, **sent)


def _verdicts(answer: dict[str, Any]) -> dict[str, str]:
    return {c["text"]: c["verdict"] for c in answer["citations"]}


def test_a_citation_of_an_edited_line_is_judged_on_the_sent_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`dropParts` starts three lines lower: a line past the end of the indexed file is
    inside it, and the function is found where the sent text has it."""
    text = f"{PARTS}:9 and `dropParts`"
    was = _verdicts(_cited(monkeypatch, text))
    assert was == {f"{PARTS}:9": "stale", "dropParts": "resolved"}
    now = _cited(monkeypatch, text, working_files={PARTS: "import os\n\n\n" + PARTS_WAS})
    [line, name] = now["citations"]
    assert line["verdict"] == name["verdict"] == "resolved"
    assert line["target"]["symbol"] == "pkg.parts::dropParts"
    assert name["target"]["start_line"] == 8
    assert now["overlay"] is True and now["overlay_changes_known"] is True
    assert _changes(now) == [
        ("added", PARTS, 0, 9, f"{PARTS}:9"),
        ("moved", PARTS, 5, 8, "dropParts"),
    ]


def test_a_line_after_a_function_of_a_sent_notebook_is_a_line_of_its_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The JSON sent has more than 9 lines, its one code cell has two."""
    source = ["def cleanRows(rows):\n", "    return rows"]
    sent = json.dumps({"cells": [{"cell_type": "code", "source": source}]}, indent=1)
    book = "pkg/clean.ipynb"
    text = "`cleanRows` at line 2 and at line 9"
    out = _cited(monkeypatch, text, working_files={book: sent})
    assert _verdicts(out) == {
        "cleanRows": "resolved",
        f"{book}:2": "resolved",
        f"{book}:9": "stale",
    }


def test_a_deleted_file_the_base_namespace_still_has_does_not_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = f"{PARTS}:2 and `loadParts`"
    assert set(_verdicts(_cited(monkeypatch, text)).values()) == {"resolved"}
    out = _cited(monkeypatch, text, working_deleted=[PARTS])
    assert set(_verdicts(out).values()) == {"unresolved"}
    assert _changes(out) == [
        ("unresolved", PARTS, 2, 2, f"{PARTS}:2"),
        ("unresolved", PARTS, 1, 1, "loadParts"),
    ]


def test_a_renamed_files_old_path_is_judged_on_the_index_until_its_new_text_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As in the graph answers: nothing else holds the rows of a moved file not sent."""
    new = "pkg/pieces.py"
    text, diff = f"{PARTS}:2 and `loadParts`", _move(PARTS, new)
    unsent = _cited(monkeypatch, text, working_deleted=[PARTS], working_diff=diff)
    assert set(_verdicts(unsent).values()) == {"resolved"}
    assert unsent["overlay_unused"] == [{"path": new, "reason": "not_parsed"}]
    sent = _cited(monkeypatch, text, working_files={new: PARTS_WAS}, working_diff=diff)
    assert _verdicts(sent) == {f"{PARTS}:2": "unresolved", "loadParts": "resolved"}
    assert sent["citations"][1]["target"]["path"] == new


@pytest.mark.parametrize(
    ("path", "text", "name", "line", "one_id"),
    [
        (
            "src/foo.c",
            "typedef int readAll_t;\n\nstatic readAll_t\nreadAll(void)\n{\n    return 1;\n}\n",
            "src/foo.c::readAll",
            4,
            False,
        ),
        (
            "src/foo.cpp",
            "namespace DB\n{\nnamespace\n{\nint readAll()\n{\n    return 1;\n}\n}\n}\n",
            "DB::$anonymous_namespace_src/foo.cpp::readAll",
            5,
            False,
        ),
        (
            "src/box.h",
            "namespace DB\n{\ntemplate <typename T>\nint Box<T>::readAll()\n{\n    return 1;\n}\n}\n",
            "DB::Box::readAll",
            4,
            False,
        ),
        (
            "src/box.cpp",
            "namespace DB\n{\nint\nBox::readAll()\n{\n    return 1;\n}\n}\n",
            "DB::Box::readAll",
            4,
            False,
        ),
        (
            "src/box.ts",
            'class Box {\n  @readAll("readAll")\n  readAll(limit: number) {\n    return limit;\n  }\n}\n',
            "src.box::Box::readAll",
            3,
            False,
        ),
        (
            "src/Box.java",
            'class Box {\n  @Query("""\n    select readAll\n    """)\n  /* readAll */\n'
            "  int readAll(int limit) {\n    return limit;\n  }\n}\n",
            "src.Box::Box.readAll",
            6,
            False,
        ),
        (
            "src/Box.java",
            "class Box {\n  @A\n  @B\n  @C\n  @D\n  int readAll(int limit) {\n    return limit;\n  }\n"
            "  int readAll(long limit) {\n    return 1;\n  }\n}\n",
            "src.Box::Box.readAll",
            6,
            False,
        ),
        (
            "src/box.ts",
            "class Box {\n  @Get()\n  readAll() {\n    return 1;\n  }\n}\n",
            "src.box::Box::readAll",
            3,
            True,
        ),
        (
            "src/Box.java",
            "class Box {\n  @Check(with = @With(readAll.class), by = readAll.class)\n"
            "  int readAll(int limit) {\n    return limit;\n  }\n}\n",
            "src.Box::Box.readAll",
            3,
            False,
        ),
        (
            "src/box.ts",
            'class Box {\n  @routes.readAll("/x")\n  @Of<readAll>(() => readAll)\n'
            "  readAll(limit: number) {\n    return limit;\n  }\n}\n",
            "src.box::Box::readAll",
            4,
            False,
        ),
    ],
    ids=[
        "static",
        "anonymous",
        "template",
        "same_name",
        "decorator",
        "text_block",
        "overload",
        "same_id",
        "annotation_argument",
        "decorator_member",
    ],
)
def test_a_cited_definition_is_followed_from_the_line_its_index_row_gives(
    monkeypatch: pytest.MonkeyPatch, path: str, text: str, name: str, line: int, one_id: bool
) -> None:
    """The compiler tier spells some names its own way and starts at the line of the name.
    Its row keeps that line, unless both tiers have one id: then it has the parser's start.
    A move by one line puts the one where the other was."""
    from server.code.store.index.symbol_rank import _prefer_scip

    [parser, *_] = [r for r in _Index({path: text}, []).symbols if r["name"] == "readAll"]
    compiler = {**parser, "tier": "scip", "qualified_name": name, "start_line": line}
    compiler |= {"end_line": line} | ({} if one_id else {"symbol_id": "c", "signature": "(scip:c)"})
    [row] = _prefer_scip([compiler, parser])
    was = row["start_line"]
    assert not one_id or parser["start_line"] < line
    assert was == (parser["start_line"] if one_id else line)
    repo = _CitedRepo(names={"readAll": [row]})

    def changes(now: str) -> Any:
        out = _cited(monkeypatch, "`readAll`", lambda: repo, working_files={path: now})
        assert out["overlay_changes_known"] is True
        return _changes(out)

    assert changes(text + "// the end\n" if path.startswith("src/") else text + "\n") == []
    for lines in (1, 2):
        moved = ("moved", path, was, was + lines, "readAll")
        assert changes("\n" * lines + text) == [moved]


@pytest.mark.parametrize(
    ("name", "text", "moved"),
    [
        (
            "DB::readAll",
            "namespace DB\n{\n\nint readAll()\n{\n    return 1;\n}\n}\n",
            [("moved", "src/b.cpp", 3, 4, "src/a.cpp:4")],
        ),
        (
            "DB::$anonymous_namespace_src/a.cpp::readAll",
            "namespace DB\n{\nnamespace\n{\nint readAll()\n{\n    return 1;\n}\n}\n}\n",
            [],
        ),
        ("src/a.cpp::readAll", "static int readAll()\n{\n    return 1;\n}\n", []),
    ],
    ids=["shared", "anonymous", "static"],
)
def test_a_file_local_definition_is_not_followed_to_another_file(
    monkeypatch: pytest.MonkeyPatch, name: str, text: str, moved: list[Any]
) -> None:
    """The edits delete the cited one: a function of its name in another file is not it."""
    path = "src/a.cpp"
    row = {"qualified_name": name, "name": "readAll", "kind": "function", "path": path}
    row |= {"tier": "scip", "start_line": 3, "end_line": 6}
    files = {path: {"lang": "cpp", "loc": 9, "indexed_commit": "abc"}}
    repo = _CitedRepo(files=files, spans=[row])
    sent = {path: "\n" * 9, "src/b.cpp": text}
    out = _cited(monkeypatch, f"{path}:4", lambda: repo, working_files=sent)
    assert out["overlay_changes_known"] is True and _changes(out) == moved


def test_unread_error_codes_leave_the_changes_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sent table alone does not say which of its codes the edits add."""
    from server.code.app import message_grep

    class _Unread(_CitedRepo):
        async def chunks_of_path(self, *a: Any, **kw: Any) -> Any:
            raise ConnectionError("down")

    message_grep._ERROR_CODES_CACHE.clear()
    codes = {"src/Common/ErrorCodes.cpp": "#define APPLY(M) \\\n    M(36, BAD_ARGUMENTS) \\\n\n"}
    text = "`ErrorCodes::BAD_ARGUMENTS`"
    out = _cited(monkeypatch, text, _Unread, working_files=codes)
    assert set(_verdicts(out).values()) == {"resolved"}
    assert "overlay_changes_known" not in out and "overlay_changes" not in out


def test_the_edits_that_decide_a_registration_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name no symbol has is looked for as a registration string: in the sent files as
    sent, in every other file at the indexed commit. A name that was not looked for leaves
    the changes unknown, and the rows of the others stand."""
    old, new, kept = (f"src/Functions/{n}.cpp" for n in ("old", "new", "kept"))
    at_head = {"dictGone": [old], "dictMoved": [old], "dictKept": [kept], "dictTwice": [kept, old]}

    async def grep(git_dir: str, rev: str, literal: str, *a: Any, **kw: Any) -> list[str]:
        return at_head.get(literal.strip('"'), [])

    async def failed(*a: Any, **kw: Any) -> list[str]:
        raise gitrepo.GitError("timed out")

    async def stem_alone(git_dir: str, rev: str, literal: str, *a: Any, **kw: Any) -> list[str]:
        if literal == '"dictMap"':
            raise gitrepo.GitError("timed out")
        return [old] if literal == '"dict"' else []

    def ask(*more: str, git_dir: str = "/mirror") -> dict[str, Any]:
        text = " ".join(f"`{n}`" for n in [*at_head, "dictFresh", "dictNowhere", *more])
        files = {old: "\n", new: 'f("dictMoved");\nf("dictFresh");\n'}
        return _cited(monkeypatch, text, _CitedRepo, git_dir, working_files=files)

    monkeypatch.setattr(gitrepo, "grep_paths", grep)
    changed = [
        ("unresolved", old, 0, 0, "dictGone"),
        ("moved", new, 0, 0, "dictMoved"),
        ("added", new, 0, 0, "dictFresh"),
    ]
    out = ask("dictSeventh", "dictEighth")
    assert _changes(out) == changed and out["overlay_changes_known"] is True
    out = ask("dictSeventh", "dictEighth", "dictNinth")  # past the names one request looks for
    assert _changes(out) == changed and "overlay_changes_known" not in out
    assert "overlay_changes_known" not in ask(git_dir="")
    with monkeypatch.context() as spent:
        spent.setattr(settings, "code_citations_git_call_cap", 2)
        out = ask()
    assert _changes(out) == changed[:2] and "overlay_changes_known" not in out
    monkeypatch.setattr(gitrepo, "grep_paths", failed)
    assert "overlay_changes_known" not in ask()
    # the edits drop the stem's registration, which does not say where the name has its own
    monkeypatch.setattr(gitrepo, "grep_paths", stem_alone)
    out = ask("dictMap")
    assert "dictMap" not in [c[-1] for c in _changes(out)] and "overlay_changes_known" not in out


# ---- the brief -----------------------------------------------------------------


def test_the_brief_of_a_working_tree_is_built_from_it_and_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is no pull request: no stored brief is read, no title looked up, and the trace
    names the label of what was sent."""
    from server.code.app import review_brief
    from server.code.app.index import review_brief_build

    class _NoPr(_BriefRepo):
        async def review_brief(self, *a: Any, **kw: Any) -> None:
            raise AssertionError("a working tree has no stored brief")

        async def gh_pr_head(self, *a: Any) -> dict[str, str]:
            raise AssertionError("a working tree is no pull request")

    built: list[Any] = []
    traced: list[dict[str, Any]] = []

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        built.append(inp)
        changes = [{"change": "removed", "path": APP, "line": 5, "was_line": 5}]
        return {"pr_number": 0, "sections": {}, "overlay_changes": changes}

    repo = _NoPr()
    monkeypatch.setattr(review_brief, "CodeRepo", lambda: repo)
    monkeypatch.setattr(review_brief, "schedule_code_trace", lambda **kw: traced.append(kw))
    monkeypatch.setattr(review_brief_build, "build_brief", build_brief)
    sent = {"working_files": {APP: NO_LOAD}, "working_deleted": [OTHER]}
    out = _answer("code.review_brief", store=True, working_diff=DIFF, **sent)
    [inp] = built
    assert inp.open and inp.diff == DIFF and inp.changed_paths == [APP, OTHER]
    assert (out["source"], out["stored"], out["ledger"]) == ("built", False, "")
    assert out["overlay"] is True and out["overlay_head_sha"].startswith("working:")
    assert _changes(out) == [("removed", APP, 5, 5, "")] and repo.inserted == []
    assert traced[0]["query"] == out["overlay_head_sha"] and traced[0]["returned_ids"] == []
    with pytest.raises(ValidationError, match="a brief needs working_diff"):
        _answer("code.review_brief", **sent)
    with pytest.raises(ValidationError, match="not with open: true or working_files"):
        _answer("code.review_brief", history_at_merge=True, working_diff=DIFF, **sent)


# ---- what is kept, and who may send it -----------------------------------------


@pytest.mark.parametrize("op", OPS, ids=lambda op: op.name)
def test_no_working_field_reaches_the_ledgers_arguments(op: Any) -> None:
    sent = {
        "working_files": {f"pkg/{MARKER}.py": MARKER},
        "working_deleted": [f"src/{MARKER}.py"],
        "working_diff": f"+{MARKER}",
    }
    assert MARKER not in json.dumps(project_args({"namespace": NS, **sent}, op.input_model))


@pytest.mark.parametrize("op", OPS, ids=lambda op: op.name)
async def test_session_protection_covers_a_call_that_sends_files(
    monkeypatch: pytest.MonkeyPatch, op: Any
) -> None:
    """A client that declares no protection is refused with files; without them, an op that
    carries no other session content is answered as before."""
    from server.knowledge.store import mirror_latch

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    fields = {"working_files": {APP: "x"}, "working_deleted": [APP], "working_diff": DIFF}
    with request_declaration({"headers": []}):
        for name, value in fields.items():
            with pytest.raises(SessionProtectionRequiredError):
                await gates.session_content(op, None, {"namespace": NS, name: value})
        if not op.session_content:
            await gates.session_content(op, None, {"namespace": NS, "working_files": {}})
