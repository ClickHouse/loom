"""Check the branch and the call behind a qualified package attribute."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog
from tests.unit.test_sdk_file_result_preview import _choice, _row

pytestmark = pytest.mark.asyncio
_MODULE = "src/cargo/__init__.py"
_FORMAT = "src/cargo/codes.py"
_EXTRA = "src/labels.py"
_NOTES = "src/logging_tools.py"
_QUERY = (
    "A parcel is in transit. Where does cargo.tracking read its code? How is an empty code handled?"
)
_FILES = {
    _MODULE: """from .codes import normalize

def __getattr__(key):
    if key == "tracking":
        return normalize(lookup())
    raise AttributeError(key)
""",
    _FORMAT: """def normalize(value):
    if not value:
        return "missing"
    return value.strip()
""",
    _EXTRA: "def print_label(label):\n    return label.text\n",
    _NOTES: "def log(event):\n    return event.time\n",
}
_FACTORY = {
    _MODULE: """from .codes import Badge

def make_lookup(store):
    def __getattr__(name):
        if name == "tracking":
            return Badge.normalize(store())
        raise AttributeError(name)
    return __getattr__

__getattr__ = make_lookup(current)
""",
    _FORMAT: """class Badge:
    @classmethod
    def normalize(cls, value):
        if not value:
            return cls("missing")
        return cls(value)
""",
}
_MATCH = ((_MODULE, (4, 5)), (_FORMAT, (1, 2, 3)))
_NESTED = ((0, 1, 1, 1),)


async def _inspect(
    query: str = _QUERY,
    *,
    edits: dict[str, str] | None = None,
    links: tuple[tuple[int, int, int, int], ...] = ((0, 0, 1, 0),),
    texts: dict[str, str] | None = None,
    hits: list[dict[str, Any]] | None = None,
    commit: str = _REV,
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    files = _FILES | (edits or {})
    catalog = _catalog(files, links, nested=True)
    visible = {p: files[p] for p in catalog.source_paths}
    source = catalog.with_sources(visible, expected_commit=_REV)
    assert source
    choice = await _choice(query, hits or [_row(p, files[p]) for p in (_EXTRA, _NOTES)])
    kwargs: dict[str, Any] = {
        "sources": source,
        "expected_commit": commit,
        "texts": visible if texts is None else texts,
    }
    lines = choice.candidate_lines(query, **kwargs)
    assert choice.inspect_preview(query, **kwargs) == (None, lines)
    return lines


async def test_the_named_branch_can_recover_two_omitted_files() -> None:
    assert await _inspect() == _MATCH
    factory = {p: s.replace("normalize", "process_code") for p, s in _FACTORY.items()}
    assert await _inspect(edits=factory, links=_NESTED) == (
        (_MODULE, (5, 6)),
        (_FORMAT, (3, 4, 5)),
    )
    assert not await _inspect(links=())


@pytest.mark.parametrize("owner", ["Badge", "_Badge"])
@pytest.mark.parametrize("method", ["__normalize", "_Badge__normalize"])
async def test_a_private_method_can_bind_under_another_spelling(owner: str, method: str) -> None:
    edits = {
        path: source.replace("Badge", owner).replace("normalize", method)
        for path, source in _FACTORY.items()
    }
    if method.startswith("_Badge"):
        edits[_FORMAT] += "    __normalize = str\n"
    assert not await _inspect(edits=edits, links=_NESTED)


@pytest.mark.parametrize("path", list(_FILES))
async def test_every_opening_and_endpoint_needs_the_same_source(path: str) -> None:
    assert not await _inspect(texts=_FILES | {path: _FILES[path].replace("e", "a")})
    assert not await _inspect(texts={p: v for p, v in _FILES.items() if p != path})


async def test_a_stale_opening_or_checkout_prevents_the_comparison() -> None:
    stale = _row(_NOTES, _FILES[_NOTES].replace("time", "date"))
    assert not await _inspect(hits=[_row(_EXTRA, _FILES[_EXTRA]), stale])
    assert not await _inspect(commit="c" * 40)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("tracking", "missing"),
        _QUERY.replace("cargo.", "other."),
        _QUERY.replace("cargo.", "cargo::"),
        _QUERY.replace("cargo.", "nested.cargo."),
        _QUERY.replace("cargo.", ""),
        _QUERY.replace("its code", "store.default_code"),
        _QUERY.replace("in transit", "missing a label"),
        _QUERY.replace("Where", "In which test files"),
        _QUERY.replace("Where", "In which single file"),
        "In one file, where does cargo.tracking read its code?",
        "In a single file, where does cargo.tracking read its code?",
        "In the same file, where does cargo.tracking read its code?",
        "I need a single-file answer. Where does cargo.tracking read its code?",
        "In a single  file, where does cargo.tracking read its code?",
        "Where is cargo.tracking used?",
        "Where do we use cargo.tracking?",
        "Which file defines cargo.tracking?",
        "What source file provides cargo.tracking?",
        "Where in src/other is cargo.tracking defined?",
        "Where is cargo.tracking implemented under billing/?",
        r"Where in src\other is cargo.tracking defined?",
        "Where is cargo.tracking set? What calls it? What happens next?",
        "Where was cargo.tracking referenced?",
    ],
)
async def test_a_different_owner_or_request_does_not_select_the_branch(query: str) -> None:
    assert not await _inspect(query)


@pytest.mark.parametrize(
    ("needle", "replacement"),
    [
        ("from .codes", "from .missing"),
        ('"tracking"', '"shipping"'),
        ('key == "tracking"', 'flag == "tracking"'),
        ("return normalize", "return other"),
        ("return normalize", "return cache or normalize"),
        ("def __getattr__", "tracking = 0\ndef __getattr__"),
        ("def __getattr__", "from overrides import *\ndef __getattr__"),
        ("def __getattr__", "normalize = other\ndef __getattr__"),
        ("def __getattr__", "@replace\ndef __getattr__"),
        ("    if key", "    normalize = other\n    if key"),
        ("    if key", "    key = alias\n    if key"),
        (
            "    if key",
            "    class Override:\n        nonlocal key\n        key = 'other'\n    if key",
        ),
        ("    if key", "    return None\n    if key"),
        ("    if key", '    if key == "tracking":\n        return cached\n    if key'),
        ("lookup()", "lookup('" + "z" * 125 + "')"),
    ],
)
async def test_only_a_direct_guarded_call_provides_evidence(needle: str, replacement: str) -> None:
    assert not await _inspect(edits={_MODULE: _FILES[_MODULE].replace(needle, replacement)})


@pytest.mark.parametrize(
    "replacement", ["other = make_lookup(current)", "__getattr__ = other(current)"]
)
async def test_a_nested_getter_must_be_bound_to_the_package(replacement: str) -> None:
    changed = _FACTORY[_MODULE].replace("__getattr__ = make_lookup(current)", replacement)
    assert not await _inspect(edits=_FACTORY | {_MODULE: changed}, links=_NESTED)


@pytest.mark.parametrize(
    "path",
    [
        "src/cargo/tracking.py",
        "src/cargo/__getattr__.py",
        "cargo/__init__.py",
        "src/cargo/codes/__init__.py",
    ],
)
async def test_another_module_can_change_the_binding(path: str) -> None:
    assert not await _inspect(edits={path: "def other(): pass\n"})


@pytest.mark.parametrize("tail", [".py", "/__init__.py"])
async def test_importing_a_child_can_replace_the_helper(tail: str) -> None:
    changed = _FILES[_MODULE] + "import cargo.normalize\nlookup = lambda: 'parcel'\n"
    assert not await _inspect(edits={_MODULE: changed, "src/cargo/normalize" + tail: "code = 1\n"})


@pytest.mark.parametrize(
    "name",
    [
        "__file__",
        "__doc__",
        "__name__",
        "__path__",
        "__spec__",
        "__dir__",
        "__repr__",
        "__str__",
        "__getattribute__",
    ],
)
async def test_an_existing_package_attribute_can_bypass_the_getter(name: str) -> None:
    assert not await _inspect(
        _QUERY.replace("tracking", name),
        edits={_MODULE: _FILES[_MODULE].replace("tracking", name)},
    )


@pytest.mark.parametrize(
    "suffix", ["normalize = other", "from extra import *", "def normalize(): pass"]
)
async def test_another_definition_can_hide_the_indexed_target(suffix: str) -> None:
    assert not await _inspect(edits={_FORMAT: _FILES[_FORMAT] + suffix + "\n"})


async def test_a_second_target_needs_a_more_specific_link() -> None:
    assert not await _inspect(links=((0, 0, 1, 0), (0, 0, 2, 0)))


@pytest.mark.parametrize("where", ["origin", "target", "getter", "origin_class", "target_class"])
@pytest.mark.parametrize(
    "change",
    [
        "Badge.normalize = str",
        "del Badge.normalize",
        'setattr(Badge, "normalize", str)',
        'delattr(Badge, "normalize")',
    ],
)
async def test_a_replaced_class_member_is_not_the_indexed_helper(where: str, change: str) -> None:
    files = _FACTORY.copy()
    if where == "getter":
        files[_MODULE] = files[_MODULE].replace(
            "        if name", f"        {change}\n        if name"
        )
    else:
        path = _MODULE if where.startswith("origin") else _FORMAT
        if where.endswith("_class"):
            change = f"class Override:\n    {change}"
        files[path] += change + "\n"
    assert not await _inspect(edits=files, links=_NESTED)


@pytest.mark.parametrize(
    "suffix",
    [
        'globals()["tracking"] = "done"',
        'globals()["normalize"] = str',
        'del vars()["__getattr__"]',
        'scope = globals()\nscope["tracking"] = "done"',
        "globals().update(normalize=str)",
        "globals()[other] = str",
        "import sys\nsys.modules[__name__].__dict__.update(normalize=str)",
        "import sys\nvars(sys.modules[__name__]).update(normalize=str)",
        "import sys\nsys.modules[__name__].__dict__[other] = str",
    ],
)
async def test_package_dictionary_writes_can_bypass_the_branch(suffix: str) -> None:
    assert not await _inspect(edits={_MODULE: _FILES[_MODULE] + suffix + "\n"})


@pytest.mark.parametrize(
    ("path", "name"),
    [(_MODULE, "normalize"), (_MODULE, "tracking"), (_FORMAT, "normalize")],
)
async def test_a_class_can_write_to_the_module_namespace(path: str, name: str) -> None:
    suffix = f"class Setup:\n    global {name}\n    {name} = str\n"
    assert not await _inspect(edits={path: _FILES[path] + suffix})


@pytest.mark.parametrize("name", ["__getattr__", "make_lookup"])
async def test_a_type_parameter_can_hide_the_import(name: str) -> None:
    text = _FACTORY[_MODULE].replace(f"def {name}(", f"def {name}[Badge](")
    assert not await _inspect(edits=_FACTORY | {_MODULE: text}, links=_NESTED)


@pytest.mark.parametrize("name", ["normalize", "tracking"])
async def test_another_class_can_write_a_mangled_global(name: str) -> None:
    alias = "_Override__" + name
    edits = {p: s.replace(name, alias) for p, s in _FILES.items()}
    edits[_MODULE] += f"class Override:\n    global __{name}\n    __{name} = str\n"
    assert not await _inspect(_QUERY.replace(name, alias), edits=edits)


async def test_another_class_can_write_a_mangled_attribute() -> None:
    edits = {p: s.replace("normalize", "_Override__normalize") for p, s in _FACTORY.items()}
    edits[_MODULE] += "class Override:\n    Badge.__normalize = str\n"
    assert not await _inspect(edits=edits, links=_NESTED)


@pytest.mark.parametrize(
    ("name", "child"),
    [("test_tracking", "test_tracking.py"), ("__tests__", "__tests__/__init__.py")],
)
async def test_an_excluded_child_can_still_set_a_package_attribute(name: str, child: str) -> None:
    text = _FILES[_MODULE].replace("tracking", name) + f"import cargo.{name}\n"
    assert not await _inspect(
        _QUERY.replace("tracking", name),
        edits={_MODULE: text, "src/cargo/" + child: "item = 1\n"},
    )


async def test_a_child_package_outside_the_source_set_can_replace_an_import() -> None:
    files = {p: s.replace("normalize", "test") for p, s in _FILES.items()}
    files[_MODULE] += "import cargo.test\nlookup = lambda: 'X'\n"
    files["src/cargo/test/__init__.py"] = "def utility(): pass\n"
    assert not await _inspect(edits=files)


@pytest.mark.parametrize("path", [_MODULE, _FORMAT])
@pytest.mark.parametrize("statement", ["yield 'other'", "yield from ()"])
async def test_a_generator_does_not_run_the_returned_call_immediately(
    path: str, statement: str
) -> None:
    assert not await _inspect(edits={path: _FILES[path] + f"    {statement}\n"})


async def test_a_generator_returned_by_the_factory_also_waits_for_iteration() -> None:
    text = _FACTORY[_MODULE].replace(
        "    return __getattr__", "        yield 'other'\n    return __getattr__"
    )
    assert not await _inspect(edits=_FACTORY | {_MODULE: text}, links=_NESTED)


@pytest.mark.parametrize("name", ["globals", "locals", "vars"])
async def test_qualified_namespace_access_can_override_the_attribute(name: str) -> None:
    text = _FILES[_MODULE] + f"import builtins as b\nb.{name}()['tracking'] = 4\n"
    assert not await _inspect(edits={_MODULE: text})


@pytest.mark.parametrize("name", ["release", "extern"])
async def test_an_excluded_package_can_take_precedence_over_the_source_root(name: str) -> None:
    files = {path.replace("cargo", name): _FILES[path] for path in (_MODULE, _FORMAT)}
    start = len(_FILES)
    links = ((start, 0, start + 1, 0),)
    query = _QUERY.replace("cargo", name)
    assert await _inspect(query, edits=files, links=links) == tuple(
        (p.replace("cargo", name), lines) for p, lines in _MATCH
    )
    files[f"{name}/__init__.py"] = "tracking = 123\n"
    assert not await _inspect(query, edits=files, links=links)


async def test_an_excluded_module_can_redirect_an_absolute_import() -> None:
    files = {
        _MODULE: _FILES[_MODULE].replace(".codes", "setup"),
        "src/setup.py": _FILES[_FORMAT],
    }
    links = ((0, 0, len(_FILES), 0),)
    assert await _inspect(edits=files, links=links) == (_MATCH[0], ("src/setup.py", (1, 2, 3)))
    files["setup.py"] = "def normalize(value): return None\n"
    catalog = _catalog(_FILES | files, links, nested=True)
    assert "setup.py" not in catalog.source_paths
    assert not await _inspect(edits=files, links=links)


async def test_an_excluded_package_can_hide_the_target_module() -> None:
    files = {
        _MODULE: _FILES[_MODULE].replace(".codes", ".test"),
        "src/cargo/test.py": _FILES[_FORMAT],
        "src/cargo/test/__init__.py": "def normalize(value): return None\n",
    }
    assert not await _inspect(edits=files, links=((0, 0, len(_FILES), 0),))


async def test_a_cache_in_a_returning_branch_cannot_fall_through() -> None:
    text = _FILES[_MODULE].replace(
        '    if key == "tracking":',
        '    if key == "parcel":\n'
        "        package.__dict__[key] = current\n"
        "        return current\n"
        '    if key == "tracking":',
    )
    assert await _inspect(edits={_MODULE: text}) == ((_MODULE, (7, 8)), _MATCH[1])
    for change in (text.replace("return current", "pass"), text.replace("[key]", "[other]")):
        assert not await _inspect(edits={_MODULE: change})


async def test_a_match_in_the_preview_still_needs_its_own_opening() -> None:
    hits = [_row(_MODULE, _FILES[_MODULE]), _row(_NOTES, _FILES[_NOTES])]
    assert await _inspect(hits=hits) == _MATCH
    hits[0] = _row(_MODULE, _FILES[_MODULE].replace("tracking", "shipping"))
    assert not await _inspect(hits=hits)
