"""A list built in one file runs in reverse order in another."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files

_COMMIT = "a" * 40
_BUILD = """from .runtime import FilterGroup

class Canvas:
    def make_filter(self):
        filters = []
        for effect in self.settings.read("image-effect"):
            filters.append(FILTERS[effect]())
        return FilterGroup(filters)
"""
_RUN = """class FilterGroup:
    def __init__(self, entries):
        self.steps = list(reversed(entries))

    def filter(self, layer):
        for item in self.steps:
            layer = item.filter(layer)
        return layer
"""
_REPORT = (
    "The canvas renders a blank image. Where does the canvas assemble a filtering pipeline "
    "from the image effects, and where does it reverse their order?"
)
_NAMED = (
    "For two Image-Effect values, show me the filter selection in Canvas "
    "and the code in FilterGroup that sets the order they run in."
)


def _files(first: str = _BUILD, second: str = _RUN) -> dict[str, str]:
    return {"src/drawing.py": first, "src/runtime.py": second}


def _listing(sources: dict[str, str]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for path, source in sources.items():
        rows = []
        module = path[:-3].replace("/", ".")
        for cls in ast.parse(source).body:
            if not isinstance(cls, ast.ClassDef):
                continue
            owner = f"{module}::{cls.name}"
            for stmt in (cls, *cls.body):
                if not isinstance(stmt, (ast.ClassDef, ast.FunctionDef)):
                    continue
                rows.append(
                    {
                        "name": stmt.name,
                        "qualified_name": owner if stmt is cls else f"{owner}::{stmt.name}",
                        "kind": "class" if stmt is cls else "function",
                        "start_line": stmt.lineno,
                        "end_line": stmt.end_lineno,
                        "tier": "treesitter",
                    }
                )
        files.append(
            {
                "path": path,
                "loc": source.count("\n") + 1,
                "size_bytes": len(source.encode()),
                "indexed_commit": _COMMIT,
                "declarations": rows,
                "links": [[1, 1, 0, "calls"]] if not files else [],
            }
        )
    return files


def _catalog(files: list[dict[str, Any]]) -> FileCatalog:
    catalog = from_files(
        "org",
        "code-a",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"status": "fresh", "stale": False, "commit": _COMMIT},
        },
        include_links=True,
    )
    assert catalog
    return catalog


@pytest.mark.parametrize("query", [_REPORT, _NAMED])
@pytest.mark.parametrize("deferred", [False, True])
def test_returns_builder_then_consumer(query: str, deferred: bool) -> None:
    sources = _files()
    catalog = _catalog(_listing(sources))
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    read = Mock(return_value=sources)
    local = (
        catalog.defer_sources(read, expected_commit=_COMMIT)
        if deferred
        else catalog.with_sources(sources, expected_commit=_COMMIT)
    )
    assert local
    assert not local.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    for _ in range(2):
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(sources)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == catalog.source_paths
    if deferred:
        read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(
    "limit",
    [
        "An answer that doesn't mention the canvas is enough.",
        "The scope doesn't mention the canvas.",
    ],
)
def test_a_limit_that_excludes_the_builder_gets_no_file(limit: str) -> None:
    sources = _files()
    local = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert local
    report, _, questions = _REPORT.partition(". ")
    assert report and questions
    assert not local.shortlist(f"{limit} {questions}", expected_commit=_COMMIT)


_CACHED = """from .runtime import FilterGroup

class Canvas:
    def make_filter(self):
        if not hasattr(self, "cache"):
            filters: list[object] = []
            options = self.settings.get_list("image-effect", expand=True)
            for effect in options:
                effect = effect.casefold()
                try:
                    factory = FILTERS[effect]
                    filters.append(factory())
                except LookupError:
                    continue
            if len(filters) == 1:
                self.cache = filters[0]
            elif len(filters) > 1:
                self.cache = FilterGroup(entries=filters)
            else:
                self.cache = Blank()
        return self.cache
"""


def _assert_abstains(sources: dict[str, str], listing: list[dict[str, Any]] | None = None) -> None:
    catalog = _catalog(listing or _listing(sources))
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    for query in (_REPORT, _NAMED):
        assert not local.shortlist(query, expected_commit=_COMMIT)


def test_cache_is_returned_and_the_input_description_matches_the_lookup() -> None:
    sources = _files(_CACHED)
    catalog = _catalog(_listing(sources))
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    query = _REPORT.replace("canvas assemble", "caller build").replace(
        "the image effects", "the listed image effects"
    )
    for question in (_NAMED, _REPORT, query):
        assert local.shortlist(question, expected_commit=_COMMIT) == tuple(sources)
    assert not local.shortlist(query.replace("listed", "sorted"), expected_commit=_COMMIT)
    assert not local.shortlist(query.replace("canvas", "page"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "first",
    [
        _BUILD.replace(".runtime", ".elsewhere"),
        _BUILD.replace("(self)", "(self, FilterGroup)"),
        _BUILD.replace("image-effect", "image-contrast"),
        _BUILD.replace("image-effect", "image-effect2"),
        _BUILD.replace("image-effect", "image-effect-off"),
        _BUILD.replace("image-effect", "imageEffect-off"),
        _BUILD.replace("image-effect", "imageOff-effect"),
        _BUILD.replace('self.settings.read("image-effect")', "self.imageEffects_off"),
        _BUILD.replace("FILTERS[effect]", "FILTERS[default]"),
        _BUILD.replace("filters.append", "other.append"),
        _BUILD.replace("(filters)", "(another,)"),
        _BUILD.replace("(filters)", "(other=filters)"),
        _BUILD.replace("(filters)", "(entries=filters, other=filters)"),
        _BUILD.replace("return FilterGroup(filters)", "FilterGroup(filters)\n        return None"),
        _BUILD.replace("return FilterGroup", "filters.clear()\n        return FilterGroup"),
        _BUILD.replace("return FilterGroup", "def unused():\n            return FilterGroup"),
        _BUILD.replace("return FilterGroup", "if flag:\n            return FilterGroup"),
        _CACHED.replace("not hasattr", "hasattr"),
        _CACHED.replace("class Canvas:", "class Canvas:\n    cache = None"),
        _CACHED.replace("len(filters) > 1", "len(options) > 1"),
        _CACHED.replace("len(filters) > 1", "len(filters) < 1"),
        _CACHED.replace("len(filters) == 1", "len(filters) >= 1"),
        _CACHED.replace("self.cache = FilterGroup", "self.unused = FilterGroup"),
        _CACHED.replace("return self.cache", "return self.other"),
        _CACHED.replace("entries=filters", "entries=options"),
        _CACHED.replace("FILTERS[effect]", "FILTERS[options]"),
        _CACHED.replace("effect.casefold()", "other.casefold()"),
        _CACHED.replace("factory()", "unrelated()"),
        _CACHED.replace("Blank()", "FilterGroup(entries=options)"),
        "len = size_hint\n" + _CACHED,
    ],
)
def test_the_selected_items_must_reach_the_returned_instance(first: str) -> None:
    _assert_abstains(_files(first))


@pytest.mark.parametrize(
    "second",
    [
        _RUN.replace("reversed(entries)", "entries"),
        _RUN.replace("reversed(entries)", "reversed(other)"),
        _RUN.replace("self.steps =", "discarded ="),
        _RUN.replace("self.steps", "self.filter"),
        _RUN.replace("in self.steps", "in self.other"),
        _RUN.replace("in self.steps", "in reversed(self.steps)"),
        _RUN.replace("layer = item", "item"),
        _RUN.replace("item.filter", "other.filter"),
        _RUN.replace("item.filter(layer)", "item.filter(other)"),
        _RUN.replace("return layer", "return None"),
        _RUN.replace("self.steps =", "if flag:\n            self.steps ="),
        _RUN.replace("self.steps =", "def unused():\n            self.steps ="),
        _RUN.replace("for item", "self.steps = []\n        for item"),
        _RUN.replace("for item", "self.steps.reverse()\n        for item"),
        _RUN.replace("for item", "if enabled:\n            for item").replace(
            "layer =", "    layer ="
        ),
        _RUN.replace("entries):", "entries, other):"),
        "list = wrap\n" + _RUN,
        "from helpers import reversed\n" + _RUN,
    ],
)
def test_the_same_argument_must_be_reversed_stored_and_used_in_order(second: str) -> None:
    _assert_abstains(_files(second=second))


@pytest.mark.parametrize(
    "question",
    [
        _REPORT.replace("filtering", "shading"),
        _REPORT.replace("image effects", "image labels"),
        _REPORT.replace("reverse", "preserve"),
        _REPORT.replace("reverse", "not reverse"),
        _REPORT.replace("the canvas", "the brush"),
        _REPORT.replace("The canvas", "The brush"),
        _REPORT.replace("The canvas renders a blank image.", "Show the scheduling rule."),
        _REPORT.replace("order?", "order and delete them?"),
        _NAMED.replace("Canvas", "Document"),
        _NAMED.replace("FilterGroup", "FilterBank"),
        _NAMED.replace("Image-Effect", "Image-Overlay"),
        _NAMED.replace("filter selection", "shape selection"),
        _NAMED.replace("sets the order", "preserves the order"),
        _NAMED.replace("the code", "the tests"),
        _NAMED + " Show a second caller too.",
    ],
)
def test_both_requests_need_the_right_owners_action_and_input(question: str) -> None:
    sources = _files()
    local = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_omitted_link_does_not_trigger_a_read() -> None:
    listing = _listing(_files())
    listing[0]["links"] = []
    _assert_abstains(_files(), listing)
    reader = Mock(side_effect=AssertionError("no constructor link"))
    local = _catalog(listing).defer_sources(reader, expected_commit=_COMMIT)
    assert local
    for query in (_REPORT, _NAMED):
        assert not local.shortlist(query, expected_commit=_COMMIT)
    reader.assert_not_called()


@pytest.mark.parametrize(("file", "row"), [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2)])
def test_declaration_ranges_must_agree(file: int, row: int) -> None:
    listing = _listing(_files())
    listing[file]["declarations"][row]["end_line"] -= 1
    _assert_abstains(_files(), listing)


@pytest.mark.parametrize("other", ["other_filter", "build_pipeline"])
def test_two_supported_calls_are_ambiguous_even_in_one_file(other: str) -> None:
    second_method = _BUILD[_BUILD.index("    def") :].replace("make_filter", other)
    sources = _files(_BUILD + second_method)
    listing = _listing(sources)
    listing[0]["links"].append([2, 1, 0, "calls"])
    _assert_abstains(sources, listing)


def test_a_competing_builder_can_have_an_unrelated_name() -> None:
    other = _BUILD[_BUILD.index("    def") :].replace("make_filter", "build_pipeline")
    sources = _files(
        "from .extra import FilterChain\n" + _BUILD + other.replace("FilterGroup", "FilterChain")
    )
    sources["src/extra.py"] = _RUN.replace("FilterGroup", "FilterChain")
    listing = _listing(sources)
    listing[0]["links"].append([2, 2, 0, "calls"])
    local = _catalog(listing).with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(_REPORT, expected_commit=_COMMIT)
    assert local.shortlist(_NAMED, expected_commit=_COMMIT) == tuple(_files())


def test_a_direct_return_can_depend_on_the_item_count() -> None:
    first = _BUILD.replace('self.settings.read("image-effect")', "self.image_effects")
    first = first.replace("FILTERS[effect]()", "create_filter(effect)")
    first = first.replace(
        "return FilterGroup(filters)",
        "if len(filters) >= 2:\n            return FilterGroup(filters)\n        else:\n            return None",
    )
    sources = _files(first)
    local = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert local
    for query in (
        _REPORT.partition(". ")[2],
        _NAMED.replace("the order they run in", "execution order"),
    ):
        assert local.shortlist(query, expected_commit=_COMMIT) == tuple(sources)


@pytest.mark.parametrize("related", [True, False])
def test_only_candidate_links_count_toward_the_limit(related: bool) -> None:
    stem = "other_filter" if related else "unrelated"
    more = "".join(f"    def {stem}{i}(self):\n        return FilterGroup([])\n" for i in range(64))
    sources = _files(_BUILD + more)
    listing = _listing(sources)
    listing[0]["links"].extend([i, 1, 0, "calls"] for i in range(2, 66))
    catalog = _catalog(listing)
    read = Mock(return_value=sources)
    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local
    result = local.shortlist(_NAMED, expected_commit=_COMMIT)
    if related:
        assert not result
        read.assert_not_called()
    else:
        assert result == tuple(sources)
        read.assert_called_once_with(_COMMIT, catalog.source_paths)


@pytest.mark.parametrize(("source", "prefix"), [(_BUILD, "Read"), (_CACHED, "List")])
def test_named_inputs_cannot_include_terms_from_the_accessor(source: str, prefix: str) -> None:
    sources = _files(source)
    c = _catalog(_listing(sources))
    for local in (
        c.with_sources(sources, expected_commit=_COMMIT),
        c.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local
        assert not local.shortlist(
            _NAMED.replace("Image-Effect", prefix + "-Image-Effect"), expected_commit=_COMMIT
        )
        assert local.shortlist(_NAMED, expected_commit=_COMMIT) == tuple(sources)


@pytest.mark.parametrize(
    "assignment",
    [
        "self.cache = None",
        "self.cache: object = None",
        "self.cache, self.other = None, None",
        "first, [self.cache] = 0, [None]",
        'setattr(self, "cache", None)',
        'self.__setattr__("cache", None)',
        'object.__setattr__(self, "cache", None)',
        'self.__dict__["cache"] = None',
        'vars(self)["cache"] = None',
        'builtins.vars(self)["cache"] = None',
    ],
)
@pytest.mark.parametrize("receiver", ["self", "obj"])
def test_a_cache_initialized_on_construction_suppresses_the_builder(
    assignment: str, receiver: str
) -> None:
    sources = _files(
        "import builtins\n"
        + _CACHED.replace(
            "class Canvas:",
            f"class Canvas:\n    def __init__(self):\n        {assignment}".replace(
                "self", receiver
            ),
        )
    )
    rows = _listing(sources)
    rows[0]["links"] = [[2, 1, 0, "calls"]]
    _assert_abstains(sources, rows)


@pytest.mark.parametrize("key", ["image-state", "image_stat", "image-stats"])
def test_prose_stemming_does_not_identify_a_literal_key(key: str) -> None:
    sources = _files(_BUILD.replace("image-effect", key))
    catalog = _catalog(_listing(sources))
    for local in (
        catalog.with_sources(sources, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local
        assert not local.shortlist(
            _NAMED.replace("Image-Effect", "Image-Stat"), expected_commit=_COMMIT
        )
        if key == "image-state":
            assert local.shortlist(
                _NAMED.replace("Image-Effect", "Image-State"), expected_commit=_COMMIT
            ) == tuple(sources)


def test_named_field_allows_a_plural_but_no_stem_collision() -> None:
    first = _BUILD.replace('self.settings.read("image-effect")', "self.image_states")
    sources = _files(first)
    local = _catalog(_listing(sources)).with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(
        _NAMED.replace("Image-Effect", "Image-Stat"), expected_commit=_COMMIT
    )
    assert local.shortlist(
        _NAMED.replace("Image-Effect", "Image-State"), expected_commit=_COMMIT
    ) == tuple(sources)
