"""A symbol-shaped query that misses the symbol table is looked up as a file path, then
probed for the literal identifier; absent from every chunk, the search
abstains before any leg runs; present, the hybrid legs run."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app import search as cs
from server.code.app.search.symbol import _case_folded_symbol_spelling, _identifier_probe
from server.code.store.index.symbols import FUNCTION_PATHS
from server.settings import settings


def _lex(cid: str, score: float) -> dict[str, Any]:
    return {
        "chunk_id": cid,
        "score": score,
        "path": f"src/{cid}.go",
        "start_line": 1,
        "end_line": 5,
        "content": "x",
        "kind": "function",
        "scope": "",
        "symbol_ids": [],
        "lang": "go",
        "context_description": "",
        "embedding_model": "fake-embed",
    }


class _Repo:
    def __init__(
        self,
        *,
        files_mentioning: int,
        symbols: dict[str, str] | None = None,
        files: dict[str, list[tuple[str, str, int, int]]] | None = None,
    ) -> None:
        self.files_mentioning = files_mentioning
        self.calls: list[str] = []
        self.probe_scope: Any = None
        # name -> the kind of its row
        self.symbols = symbols or {}
        self.symbol_names: list[str] = []
        # path -> its chunks: (qualified name, kind, first line, last line), each a
        # definition too unless its kind is `other`
        self.files = files or {}

    async def live_paths_named(self, org, ns, name, limit=4000, *, prefix=""):
        assert (org, ns) == ("o", "n")
        self.calls.append("files")
        named = (p for p in self.files if p == name or p.endswith("/" + name))
        return sorted(p for p in named if p.startswith(prefix))

    async def functions_for_paths(self, org, ns, paths, *, kinds, **_kw):
        assert (org, ns) == ("o", "n")
        if paths:
            self.calls.append("definitions")
        return [
            {
                "symbol_id": f"{path}#{name}",
                "path": path,
                "qualified_name": name,
                "name": name.split("::")[-1],
                "kind": kind,
                "start_line": start,
                "end_line": end,
                "signature": "()",
                "tier": "treesitter",
            }
            for path in paths[:FUNCTION_PATHS]
            for name, kind, start, end in reversed(self.files[path])
            if kind in kinds
        ]

    async def live_chunks_for_paths(self, org, ns, paths, model):
        assert (org, ns, model) == ("o", "n", "fake-embed")
        if paths:
            self.calls.append("chunks")
        return {
            path: [
                {**_lex(f"{path}@{start}", 0.0), "path": path, "start_line": start, "end_line": end}
                for _name, _kind, start, end in reversed(self.files[path])
            ]
            for path in paths
        }

    async def symbols_by_name(self, org, ns, name, limit=10, *, path_prefix=""):
        self.calls.append("symbols")
        self.symbol_names.append(name)
        if name in self.symbols and "src/Common/ErrorCodes.cpp".startswith(path_prefix):
            return [
                {
                    "symbol_id": f"sym:{name}",
                    "path": "src/Common/ErrorCodes.cpp",
                    "qualified_name": f"DB::ErrorCodes::{name}",
                    "name": name,
                    "kind": self.symbols[name],
                    "start_line": 57,
                    "end_line": 57,
                    "signature": "= 49",
                    "tier": "fast",
                }
            ]
        return []

    async def symbols_fuzzy(self, *a, **k):
        return []

    async def scope_file_count(self, org, ns, model, scope, *, path_prefix=""):
        self.calls.append("probe")
        self.probe_scope = scope
        return self.files_mentioning

    async def code_corpus_stats(self, org, ns, tokens):
        self.calls.append("stats")
        return {t: 3 for t in tokens}, 100, 56.0

    async def lexical_search_chunks(self, *a, **k):
        self.calls.append("lexical")
        self.lexical_scope = k.get("scope")
        return [_lex("a", 40.0)]

    async def vector_search_chunks(self, *a, **k):
        self.calls.append("vector")
        return []

    async def unit_signals(self, *a, **k):
        return {}


class _Embedder:
    model_name = "fake-embed"

    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3]


def _search(repo: _Repo, query: str, *, top_k: int = 3, **kw: Any) -> cs.CodeSearchResult:
    with patch.object(settings, "code_fusion_signals", False):
        return asyncio.run(
            cs.search(repo, "o", "n", query=query, top_k=top_k, embedder=_Embedder(), **kw)
        )


def test_probe_literal_is_the_bare_member_without_call_parens() -> None:
    assert _identifier_probe("_FooService_Bar_Handler") == "_FooService_Bar_Handler"
    assert _identifier_probe("DB::IColumn::insert()") == "insert"
    assert _identifier_probe("pkg.Recv.getName") == "getName"
    assert _identifier_probe("a.b.util::Recv.Name") == "Name"
    assert _identifier_probe("two words") == ""


def test_the_probe_literal_is_never_the_ending_of_a_file() -> None:
    for path in ("src/Columns/IColumn.h", "IColumn.h", "app.py", "src/app.py:42", "web/a.tfVars"):
        assert _identifier_probe(path) == ""


def test_symbol_miss_with_no_mentioning_file_abstains_before_any_leg() -> None:
    repo = _Repo(files_mentioning=0)
    res = _search(repo, "_CITrendsService_GetFailingTests_Handler")
    assert res.abstain is True and res.abstain_code == "identifier_absent"
    assert res.route == "identifier_absent" and res.retrieval_risk == "abstain"
    assert res.retrieval_work["identifier_probe_files"] == 0
    assert "lexical" not in repo.calls and "vector" not in repo.calls
    assert repo.probe_scope.pattern == "_CITrendsService_GetFailingTests_Handler"
    assert repo.probe_scope.case_sensitive is True
    assert "generated" in res.abstain_reason


@pytest.mark.parametrize("name", ["/.stream::Reader::Read", "io-core.reader::Reader.run"])
@pytest.mark.parametrize("suffix", [True, False])
def test_package_lookup_miss_or_suffix_keeps_the_original_search(name: str, suffix: bool) -> None:
    # The fake stores matches under DB::ErrorCodes, never the requested scope.
    repo = _Repo(files_mentioning=0, symbols={name: "function"} if suffix else {})
    res = _search(repo, name)
    assert repo.symbol_names == [name]
    assert res.route.startswith("hybrid") and not res.constrained
    assert "probe" not in repo.calls and "lexical" in repo.calls and "vector" in repo.calls
    assert res.retrieval_work["embedding_calls"] == 1


@pytest.mark.parametrize(
    "query",
    ["where is io-core::Read", "io-core", "io-core:Read", "proj::try-it", "../io-core::Read"],
)
def test_punctuation_alone_never_triggers_a_package_read(query: str) -> None:
    repo = _Repo(files_mentioning=0)
    res = _search(repo, query)
    assert not repo.symbol_names
    assert res.route.startswith("hybrid")


@pytest.mark.parametrize(
    "options",
    [
        {"min_fan_in": 1},
        {"sort_by": "fan_in"},
        {"page_offset": 1},
        {"exclude_unit_ids": ["seen"]},
        {"focus_paths": ["one.go"]},
        {"report": "Which calls should I inspect?"},
    ],
)
def test_package_read_never_replaces_a_requested_ranking(options: dict[str, Any]) -> None:
    repo = _Repo(files_mentioning=0)
    _search(repo, "/.stream::Reader::Read", **options)
    assert not repo.symbol_names
    assert "lexical" in repo.calls and "vector" in repo.calls


class _QuestionRepo(_Repo):
    def __init__(self, *kinds: str) -> None:
        super().__init__(files_mentioning=0)
        self.kinds = kinds

    async def symbols_by_name(self, org, ns, name, limit=10, *, path_prefix=""):
        self.symbol_names.append(name)
        self.calls.append("symbols")
        return [
            {
                "symbol_id": f"def-{i}",
                "path": f"src/lib{i}.ts",
                "qualified_name": f"src.lib{i}::factory::readFrame",
                "name": "factory::readFrame" if kind == "local_function" else "readFrame",
                "kind": kind,
                "start_line": 2,
                "end_line": 6,
                "signature": "(io)",
                "tier": "treesitter",
            }
            for i, kind in enumerate(self.kinds)
        ]


@pytest.mark.parametrize(
    ("query", "name", "kind"),
    [
        ("Where is factory.readFrame implemented?", "factory.readFrame", "local_function"),
        (
            "Show the implementation of `factory::readFrame()`.",
            "factory::readFrame",
            "local_function",
        ),
        ("Which file declares factory.readFrame?", "factory.readFrame", "function"),
        (
            "Where is src.lib0::factory::readFrame defined?",
            "src.lib0::factory::readFrame",
            "function",
        ),
    ],
)
def test_a_qualified_definition_question_can_end_after_one_read(
    query: str, name: str, kind: str
) -> None:
    repo = _QuestionRepo(kind)
    result = _search(repo, query, bodies="none")
    assert repo.symbol_names == [name] and repo.calls == ["symbols"]
    assert result.route == "symbol_exact" and not result.abstain
    assert result.retrieval_work["embedding_calls"] == 0
    assert [r.symbol for r in result.units] == ["src.lib0::factory::readFrame"]


@pytest.mark.parametrize(
    "kinds",
    [
        (),
        ("local_function", "local_function"),
        ("local_function", "function"),
        ("function",),
        ("interface",),
        ("section",),
    ],
)
def test_partial_implementation_evidence_keeps_the_original_search(kinds: tuple[str, ...]) -> None:
    repo = _QuestionRepo(*kinds)
    result = _search(repo, "Where is factory.readFrame implemented?", bodies="none", top_k=1)
    assert repo.symbol_names == ["factory.readFrame"]
    assert result.route.startswith("hybrid") and not result.constrained
    assert "probe" not in repo.calls and "lexical" in repo.calls and "vector" in repo.calls
    assert result.retrieval_work["embedding_calls"] == 1


@pytest.mark.parametrize(
    "query",
    [
        "Where is readFrame implemented?",
        "Which file defines app.py?",
        "Where is factory.readFrame called?",
        "Which file implements factory.readFrame and why?",
        "Where is `factory.readFrame implemented?",
        "Which file defines factory.readFrame except tests?",
        "Which file defines factory.readFrame if decoded?",
        "Where is factory.readFrame defined? Include tests.",
    ],
)
def test_a_definition_hint_in_a_larger_request_does_not_start_an_exact_read(query: str) -> None:
    repo = _QuestionRepo("local_function")
    result = _search(repo, query, bodies="none")
    assert not repo.symbol_names and result.route.startswith("hybrid")


@pytest.mark.parametrize(
    "options",
    [
        {"exclude_unit_ids": ["def-0"]},
        {"page_offset": 1},
        {"focus_paths": ["src/lib0.ts"]},
        {"sort_by": "fan_in"},
        {"kind_prior": "functions_first"},
        {"extra_terms": ["decode"]},
        {"report": "An exception in the parser"},
        {"legs": "vector"},
        {"allow_source_pick": True},
        {"connectivity": "support"},
        {"path_prefix": "lib/"},
    ],
)
def test_a_definition_question_honors_search_options(options: dict[str, Any]) -> None:
    repo = _QuestionRepo("local_function")
    result = _search(repo, "Which file defines factory.readFrame?", bodies="none", **options)
    assert not repo.symbol_names and result.route != "symbol_exact"


@pytest.mark.parametrize("kind", ["type", "interface", "class", "struct", "enum"])
def test_only_a_callable_can_answer_a_call_spelling(kind: str) -> None:
    for token, exact in [("factory.readFrame()", False), ("factory.readFrame", True)]:
        repo = _QuestionRepo(kind)
        result = _search(repo, f"Which file declares {token}?", bodies="none")
        assert (result.route == "symbol_exact") is exact


def test_a_suffix_from_the_wrong_scope_does_not_end_a_question() -> None:
    repo = _QuestionRepo("local_function")
    result = _search(repo, "Where is socket.readFrame implemented?", bodies="none")
    assert repo.symbol_names == ["socket.readFrame"]
    assert "probe" not in repo.calls and result.route.startswith("hybrid")


def test_a_quoted_method_is_not_a_scope() -> None:
    class Literal(_QuestionRepo):
        async def symbols_by_name(self, *args, **kwargs):
            rows = await super().symbols_by_name(*args, **kwargs)
            rows[0].update(
                name="factory::readFrame", qualified_name="lib::Thing::factory::readFrame"
            )
            return rows

    repo = Literal("function")
    result = _search(repo, "Which file declares factory.readFrame?", bodies="none")
    assert result.route.startswith("hybrid")


def test_symbol_miss_with_a_mentioning_file_runs_the_hybrid_legs() -> None:
    repo = _Repo(files_mentioning=3)
    res = _search(repo, "_CITrendsService_GetFailingTests_Handler")
    assert res.abstain_code != "identifier_absent"
    assert res.route in (
        "symbol_miss_hybrid",
        "symbol_miss_scoped+pattern",
    ) or res.route.startswith("hybrid")
    assert "lexical" in repo.calls
    assert res.retrieval_work["identifier_probe_files"] == 3


# ------------------------------------------------------------------ scoped legs


def test_a_mentioned_identifier_scopes_the_hybrid_legs_to_its_chunks() -> None:
    """Present in 3 files (under the cap) → the legs run with a
    pattern scope on the literal, case-sensitive because the query has
    capitals; the route says so."""
    repo = _Repo(files_mentioning=3)
    res = _search(repo, "_CITrendsService_GetFailingTests_Handler")
    # the hybrid path suffixes "+pattern" for a constrained pool, as it does for a caller's pattern
    assert res.route == "symbol_miss_scoped+pattern" and res.constrained is True and not res.abstain
    assert repo.lexical_scope is not None
    assert repo.lexical_scope.pattern == "_CITrendsService_GetFailingTests_Handler"
    assert repo.lexical_scope.case_sensitive is True
    assert res.matched_files == 3 and "matched_files=3" in res.score_explanation


def test_a_lower_case_identifier_scopes_case_insensitively_after_a_recount() -> None:
    """`logical_error` means `LOGICAL_ERROR`: the scope is case-insensitive,
    and the pool is recounted under that scope before the cap is judged."""
    repo = _Repo(files_mentioning=2)
    res = _search(repo, "logical_error")
    assert res.route == "symbol_miss_scoped+pattern"
    assert repo.lexical_scope.case_sensitive is False
    assert repo.calls.count("probe") == 2  # the absent probe, then the case-insensitive recount
    assert res.retrieval_work["identifier_scope_files"] == 2


def test_an_identifier_in_more_files_than_the_cap_abstains_with_the_count() -> None:
    """Over the pattern cap the scoped pool would be a namespace-wide content
    scan per leg and the unscoped ranking its sub-words: the answer is the
    count and where to go instead. No leg runs."""
    repo = _Repo(files_mentioning=1518)
    res = _search(repo, "LOGICAL_ERROR", pattern_max_files=1500)
    assert res.abstain is True and res.abstain_code == "pattern_too_broad"
    assert res.route == "symbol_miss_hybrid" and res.retrieval_risk == "abstain"
    assert "1518 files" in res.abstain_reason and "code.grep" in res.abstain_reason
    assert "lexical" not in repo.calls and "vector" not in repo.calls


# ---- a lower-case query retries the exact read in upper case ----------------


def test_a_lower_case_query_retries_the_symbol_read_in_upper_case() -> None:
    repo = _Repo(files_mentioning=1532, symbols={"LOGICAL_ERROR": "constant"})
    out = _search(repo, "logical_error")
    assert repo.symbol_names == ["logical_error", "LOGICAL_ERROR"]
    assert out.route == "symbol_exact" and not out.abstain
    assert [u.symbol for u in out.units] == ["DB::ErrorCodes::LOGICAL_ERROR"]
    assert "'LOGICAL_ERROR'" in out.score_explanation
    assert "probe" not in repo.calls and "lexical" not in repo.calls  # no scoping, no legs


def test_mixed_case_and_qualified_queries_are_not_folded() -> None:
    assert _case_folded_symbol_spelling("logical_error") == "LOGICAL_ERROR"
    assert _case_folded_symbol_spelling(" abc_def ") == "ABC_DEF"
    assert _case_folded_symbol_spelling("LOGICAL_ERROR") == ""
    assert _case_folded_symbol_spelling("fooBar") == ""
    assert _case_folded_symbol_spelling("DB::ErrorCodes::logical_error") == ""
    assert _case_folded_symbol_spelling("src/a.cpp:12") == ""
    assert _case_folded_symbol_spelling("two words") == ""
    repo = _Repo(files_mentioning=3, symbols={"LOGICAL_ERROR": "constant"})
    out = _search(repo, "fooBar")
    assert repo.symbol_names == ["fooBar"] and out.route != "symbol_exact"


# ---- a file path is answered from the file table ----------------------------

_APP = [
    ("", "other", 1, 9),
    ("app::App", "class", 10, 60),
    ("app::App::run", "method", 40, 50),
    ("app::main", "function", 70, 80),
]
_FILES = {
    "src/server/app.py": _APP,
    "web/App.tsx": [("App", "function", 3, 9)],
    "web/api.ts": [
        ("Options", "interface", 1, 20),
        ("", "other", 21, 29),
        ("call", "function", 30, 40),
    ],
    "web/types.ts": [("Reply", "interface", 5, 20)],
    "src/Columns/IColumn.h": [("DB::IColumn", "class", 20, 400)],
}


@pytest.mark.parametrize(
    ("query", "served"),
    [
        ("src/server/app.py:42", ["app::App::run"]),
        ("app.py:12", ["app::App"]),  # a line of the class body, in no method
        ("src/server/app.py", ["app::App", "app::App::run", "app::main"]),
        ("./src/server/app.py", ["app::App", "app::App::run", "app::main"]),
        ("app.py", ["app::App", "app::App::run", "app::main"]),
        ("web/App.tsx:4", ["App"]),
        ("web/api.ts:10", ["Options"]),  # a container the outline leaves out
        ("types.ts:10", ["Reply"]),
        ("src/Columns/IColumn.h", ["DB::IColumn"]),
        ("IColumn.h", ["DB::IColumn"]),
    ],
)
def test_a_path_serves_the_definitions_of_its_file(query: str, served: list[str]) -> None:
    """A repository that mentions the ending's letters in 5,000 files answers with the file:
    no content is searched and nothing is embedded."""
    repo = _Repo(files_mentioning=5000, files=_FILES)
    out = _search(repo, query)
    assert [u.symbol for u in out.units] == served
    assert out.route == "symbol_exact" and not out.abstain and out.retrieval_risk == "low"
    assert set(repo.calls) <= {"symbols", "files", "definitions"}
    assert repo.calls.count("files") == repo.calls.count("definitions") == 1
    assert out.retrieval_work["embedding_calls"] == 0


@pytest.mark.parametrize(
    ("query", "served"),
    [
        ("server/app.py:2", [("", 1)]),  # above every definition
        ("web/api.ts:25", [("", 21)]),  # between two
        ("web/api.ts:900", [("call", 30)]),  # past the end: the file as its path alone
    ],
)
def test_a_line_in_no_definition_serves_the_text_around_it(
    query: str, served: list[tuple[str, int]]
) -> None:
    repo = _Repo(files_mentioning=5000, files=_FILES)
    out = _search(repo, query)
    assert [(u.symbol, u.start_line) for u in out.units] == served
    assert out.route == "symbol_exact" and "lexical" not in repo.calls


@pytest.mark.parametrize("query", ["src/big.py", "big.py", "big.py:42"])
def test_an_indexed_file_without_text_abstains_before_any_leg(query: str) -> None:
    repo = _Repo(files_mentioning=5000, files={"src/big.py": []})
    out = _search(repo, query)
    assert out.abstain and out.abstain_code == "no_match" and out.units == []
    assert repr(query) in out.abstain_reason and "no text" in out.abstain_reason
    assert out.retrieval_risk == "abstain" and out.retrieval_confidence == 0.0
    assert repo.calls[-3:] == ["files", "definitions", "chunks"]


def test_a_file_whose_every_definition_was_seen_abstains_before_any_leg() -> None:
    path = "src/server/app.py"
    seen = [f"{path}#{name}" for name, kind, *_ in _APP if kind != "other"]
    repo = _Repo(files_mentioning=5000, files=_FILES)
    out = _search(repo, path, exclude_unit_ids=seen)
    assert out.abstain and out.abstain_code == "no_match" and out.units == []
    assert repr(path) in out.abstain_reason and "exclude_unit_ids" in out.abstain_reason
    assert repo.calls == ["files", "definitions"]
    assert [u.symbol for u in _search(repo, path, exclude_unit_ids=seen[:2]).units] == ["app::main"]


@pytest.mark.parametrize("query", ["x/app.py", "app.py", "app.py:42", "src/Column.h", "Column.h"])
def test_a_path_of_no_indexed_file_runs_the_legs_unscoped(query: str) -> None:
    repo = _Repo(files_mentioning=5000)
    out = _search(repo, query)
    assert not out.abstain and out.constrained is False
    assert out.route == "symbol_miss_hybrid" and [u.path for u in out.units] == ["src/a.go"]
    assert "probe" not in repo.calls and {"lexical", "vector"} <= set(repo.calls)
    assert repo.lexical_scope is None


@pytest.mark.parametrize(
    ("query", "served"), [("values.yaml", [1, 121]), ("deploy/values.yaml:130", [121])]
)
def test_a_file_that_defines_nothing_serves_its_text(query: str, served: list[int]) -> None:
    files = {"deploy/values.yaml": [("", "other", 1, 120), ("", "other", 121, 200)]}
    repo = _Repo(files_mentioning=5000, files=files)
    out = _search(repo, query)
    assert [u.start_line for u in out.units] == served and all(u.body for u in out.units)
    assert out.route == "symbol_exact" and "lexical" not in repo.calls


@pytest.mark.parametrize("kind", ["section", "statement", "suite"])
def test_a_heading_spelled_like_a_file_gives_way_to_the_file(kind: str) -> None:
    files = {"deploy/values.yaml": [("", "other", 1, 120)]}
    out = _search(
        _Repo(files_mentioning=0, symbols={"values.yaml": kind}, files=files), "values.yaml"
    )
    assert [u.path for u in out.units] == ["deploy/values.yaml"]
    assert out.score_explanation.startswith("file-table match")
    # no file of the name: the heading is the answer, and no leg runs
    repo = _Repo(files_mentioning=0, symbols={"values.yaml": kind})
    out = _search(repo, "values.yaml")
    assert [u.unit_id for u in out.units] == ["sym:values.yaml"]
    assert out.score_explanation.startswith("exact symbol-table match")
    assert repo.calls == ["symbols", "files"]


def test_a_dotted_name_is_a_symbol_before_it_is_a_file() -> None:
    repo = _Repo(files_mentioning=3, symbols={"Foo.bar": "method"}, files={"Foo.bar": _APP})
    out = _search(repo, "Foo.bar")
    assert [u.unit_id for u in out.units] == ["sym:Foo.bar"] and repo.calls == ["symbols"]
    # neither a symbol nor a file: a member no file ending is spelled like still scopes the legs
    out = _search(repo, "Foo.wait_ready")
    assert out.route == "symbol_miss_scoped+pattern"
    assert repo.lexical_scope.pattern == "wait_ready"


def test_a_name_several_files_carry_serves_them_in_turn() -> None:
    one, two = [("a", "function", 1, 2), ("b", "function", 4, 5)], [("c", "function", 1, 2)]
    files = {"lib/x/app.py": one, "tests/app.py": two, "src/app.py": one}

    def paths(query: str, **kw: Any) -> list[tuple[str, str]]:
        out = _search(_Repo(files_mentioning=0, files=files), query, **kw)
        return [(u.path, u.symbol) for u in out.units]

    # the shallowest first and tests last, one definition of each before a second of any
    assert paths("app.py") == [("src/app.py", "a"), ("lib/x/app.py", "a"), ("tests/app.py", "c")]
    assert paths("app.py:4") == [("src/app.py", "b"), ("lib/x/app.py", "b")]
    # the scope and the seen-set of the request hold for a file found by its name
    assert paths("app.py", path_prefix="lib/") == [("lib/x/app.py", "a"), ("lib/x/app.py", "b")]
    assert paths("app.py", exclude_unit_ids=["src/app.py#a"])[0] == ("lib/x/app.py", "a")
    # a path written from the root names that file alone
    files["app.py"] = two
    assert paths("app.py") == [("app.py", "c")]


def test_a_line_is_looked_for_in_more_files_than_the_page_holds() -> None:
    files = {
        "web/app.py": [("short", "function", 1, 9)],
        "src/server/app.py": _APP,
    }
    out = _search(_Repo(files_mentioning=0, files=files), "app.py:42", top_k=1)
    assert [(u.path, u.symbol) for u in out.units] == [("src/server/app.py", "app::App::run")]


def test_a_name_more_files_carry_than_one_read_takes_serves_definitions_only() -> None:
    names = [f"m{i:03}/app.py" for i in range(FUNCTION_PATHS + 5)]
    files = {p: [("a", "function", 1, 2), ("b", "function", 4, 5)] for p in names}
    repo = _Repo(files_mentioning=0, files=files)
    seen = [f"{p}#a" for p in names[:FUNCTION_PATHS]]
    out = _search(repo, "app.py", exclude_unit_ids=seen)
    assert [u.unit_id for u in out.units] == [f"{p}#b" for p in names[:3]]
    assert "chunks" not in repo.calls


def test_a_file_that_defines_nothing_keeps_its_turn_beside_one_that_does() -> None:
    files = {
        "src/config.py": [("", "other", 1, 3), ("", "other", 4, 9)],
        "tests/config.py": [("helper", "function", 1, 2)],
    }

    def served(query: str) -> list[tuple[str, int]]:
        out = _search(_Repo(files_mentioning=0, files=files), query)
        return [(u.path, u.start_line) for u in out.units]

    assert served("config.py") == [
        ("src/config.py", 1),
        ("tests/config.py", 1),
        ("src/config.py", 4),
    ]
    assert served("config.py:5") == [("src/config.py", 4)]
    assert served("config.py:2") == [("src/config.py", 1), ("tests/config.py", 1)]
