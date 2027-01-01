"""A Python factory and the methods of its returned objects can land far apart."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.domain.units import CodeUnit
from tests.unit.test_code_python_behavior import _state, _unit, _verified_repo, _window

_API = "src/stream/filters.py"
_HELPER = "src/stream/_many.py"
_PUBLIC = "src/pipes/filters.py"
_QUERY = "I use pipes.filters.wrap((clean, save)). What happens if the input is empty?"
_FUNC = (
    "def wrap(func):\n"
    "    if isinstance(func, tuple):\n"
    "        return Guard(Sequence(func))\n"
    "    return Guard(func)\n"
)
_OUTER = (
    "    def __call__(self, value):\n        if value is not None:\n            self.func(value)\n"
)
_INNER = (
    "    def __call__(self, value):\n        for func in self.funcs:\n            func(value)\n"
)


def _rows() -> list[CodeUnit]:
    root = _unit("wrap", 2, _API, _FUNC)
    outer = _unit("Guard::__call__", 6, _API, _OUTER)
    inner = _unit("Sequence::__call__", 9, _HELPER, _INNER)
    for unit, line in ((root, 3), (outer, 9), (inner, 3)):
        unit.start_line = line
        unit.end_line = line + unit.body.count("\n") - 1
    return [
        _unit("dispatch", 1),
        root,
        _unit("start", 3, "src/stream/start.py"),
        _unit("wrap", 4, "src/stream/end.py").model_copy(update={"unit_id": "other"}),
        _unit("commit", 5, "src/stream/save.py"),
        outer,
        *(_unit(f"later_{i}", 10 + i, "src/stream/events.py") for i in range(100)),
        inner,
    ]


def _sources() -> dict[str, str]:
    return {
        _PUBLIC: "from stream.filters import *\n",
        "src/pipes/__init__.py": "from . import filters\n",
        "src/stream/__init__.py": "from . import filters\n",
        _API: "from ._many import Sequence\n__all__ = ['wrap']\n"
        + _FUNC
        + "\nclass Guard:\n"
        + _OUTER,
        _HELPER: "\nclass Sequence:\n" + _INNER,
    }


def _index(
    monkeypatch: pytest.MonkeyPatch, texts: dict[str, str], *, moved: bool = False
) -> SimpleNamespace:
    return _verified_repo(
        monkeypatch,
        {path: source.encode() for path, source in texts.items()},
        case="moved" if moved else "bound",
    )


@pytest.mark.parametrize("package", ["pipes", "stream"])
async def test_the_factory_keeps_its_returned_callables_on_the_same_page(
    monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    rows = _rows()
    query = _QUERY.replace("pipes", package)
    before = await _window(_state(), rows, query, allow=False)
    assert all("__call__" not in u.symbol for u in before[:5])
    for size in (2, 5):
        st = _state()
        repo = _index(monkeypatch, _sources())
        after = await _window(st, rows, query, top_k=size, repo=repo)
        assert [u.unit_id for u in after[:5]] == [
            "dispatch",
            "wrap",
            "Guard::__call__",
            "Sequence::__call__",
            "start",
        ]
        assert [u.score for u in before] == [u.score for u in after]
        assert st.body_group == ("wrap", "Guard::__call__", "Sequence::__call__")
        assert len({u.unit_id for u in st.result.pool}) == len(st.result.pool)
        assert repo.file_rows_for_paths.await_count == 1


@pytest.mark.parametrize(
    "export", ["from stream.filters import wrap\n", "from stream.filters import *\n"]
)
async def test_follow_a_direct_wrapper_without_requiring_a_second_object(
    monkeypatch: pytest.MonkeyPatch, export: str
) -> None:
    rows, texts = _rows(), _sources()
    texts[_PUBLIC] = export
    texts["src/stream/__init__.py"] = ""
    source = _FUNC.replace("Sequence(func)", "func")
    rows[1].body = source
    texts[_API] = texts[_API].replace(_FUNC, source)
    repo = _index(monkeypatch, texts)
    st = _state()
    after = await _window(st, rows, _QUERY, repo=repo)
    assert [u.unit_id for u in after[:4]] == ["dispatch", "wrap", "Guard::__call__", "start"]
    assert st.body_group == ("wrap", "Guard::__call__")
    assert _HELPER not in repo.file_rows_for_paths.await_args.args[2]


@pytest.mark.parametrize("module", ["dataclasses", "importlib"])
@pytest.mark.parametrize("root", ["src/", ""])
@pytest.mark.parametrize("suffix", [".py", "/__init__.py"])
async def test_a_local_module_can_change_a_decorator_or_lazy_import(
    monkeypatch: pytest.MonkeyPatch, module: str, root: str, suffix: str
) -> None:
    rows, texts = _rows(), _sources()
    if module == "dataclasses":
        texts[_HELPER] = "from dataclasses import dataclass\n@dataclass" + texts[_HELPER]
        rows[-1].start_line += 1
        rows[-1].end_line += 1
    else:
        texts["src/pipes/__init__.py"] = (
            "import importlib\n"
            "def __getattr__(key):\n"
            "    if key in ('filters', 'other'):\n"
            "        return importlib.import_module(f'.{key}', __name__)\n"
            "    raise AttributeError(key)\n"
        )
    after = await _window(_state(), rows, _QUERY, repo=_index(monkeypatch, texts))
    assert after[3].unit_id == "Sequence::__call__"
    texts[root + module + suffix] = (
        "def dataclass(cls): return tuple\ndef import_module(*a): return None\n"
    )
    after = await _window(_state(), rows, _QUERY, repo=_index(monkeypatch, texts))
    assert after[2].unit_id == "start"


async def test_an_unrelated_instance_can_store_its_own_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = _sources()
    texts[_HELPER] += (
        "class Converter:\n    def __init__(self, convert):\n        self.__call__ = convert\n"
    )
    rows = await _window(_state(), _rows(), _QUERY, repo=_index(monkeypatch, texts))
    assert [u.unit_id for u in rows[1:4]] == ["wrap", "Guard::__call__", "Sequence::__call__"]


@pytest.mark.parametrize(
    "declaration, verified",
    [
        ("from dataclasses import dataclass\n@dataclass(frozen=True)", True),
        ("from dataclasses import dataclass\n@dataclass", True),
        ("from other import dataclass\n@dataclass", False),
        ("from dataclasses import dataclass\ndataclass = replace\n@dataclass", False),
        ("from dataclasses import dataclass\n@redirect\n@dataclass", False),
    ],
)
async def test_decorators_must_leave_the_declared_call_method_available(
    monkeypatch: pytest.MonkeyPatch, declaration: str, verified: bool
) -> None:
    texts, rows = _sources(), _rows()
    texts[_HELPER] = declaration + texts[_HELPER]
    rows[-1].start_line += declaration.count("\n")
    rows[-1].end_line += declaration.count("\n")
    after = await _window(_state(), rows, _QUERY, repo=_index(monkeypatch, texts))
    assert (after[3].unit_id == "Sequence::__call__") is verified


@pytest.mark.parametrize(
    "mode",
    [
        "builder",
        "dual",
        "different_input",
        "redirect",
        "reassigned",
        "absent",
        "other_class",
        "indirect",
        "replaced_builder",
    ],
)
async def test_a_record_builder_must_take_the_declared_class(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    texts, rows = _sources(), _rows()
    factory = (
        "def record(target=None, repr=True, init=True, slots=False):\n"
        "    def apply(cls):\n"
        "        build = Builder(cls, slots=slots)\n"
        "        return build.build_class()\n"
        "    return apply\n"
    )
    if mode == "dual":
        factory = factory.replace(
            "    return apply\n",
            "    if target is None:\n        return apply\n    return apply(target)\n",
        )
    if mode == "different_input":
        factory = factory.replace("Builder(cls", "Builder(other")
    if mode == "redirect":
        factory = factory.replace("return apply", "return alternate")
    if mode == "reassigned":
        factory += "record = alternate\n"
    builder = (
        "class Builder:\n"
        "    def __init__(self, cls, slots):\n        self.cls = cls\n"
        "    def build_class(self):\n        return self.cls\n"
    )
    if mode == "absent":
        builder = ""
    if mode == "other_class":
        builder = builder.replace("return self.cls", "return tuple")
    if mode == "indirect":
        builder = builder.replace("return self.cls", "result = tuple\n        return result")
    if mode == "replaced_builder":
        builder += "Builder = other\n"
    factory = builder + factory
    decorator = "@record(slots=True)"
    texts[_HELPER] = factory + decorator + texts[_HELPER]
    rows[-1].start_line += factory.count("\n")
    rows[-1].end_line += factory.count("\n")
    texts[_API] = (
        texts[_API]
        .replace("import Sequence", "import Sequence, record")
        .replace("\n\nclass Guard:", "\n" + decorator + "\nclass Guard:")
    )
    after = await _window(_state(), rows, _QUERY, repo=_index(monkeypatch, texts))
    assert (after[3].unit_id == "Sequence::__call__") is (mode in {"builder", "dual"})


async def test_a_word_in_the_setup_can_describe_an_input_instead_of_the_leading_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _rows()
    query = "I use pipes.filters.wrap(values) on a dispatch. What happens with empty input?"
    after = await _window(_state(), rows, query, repo=_index(monkeypatch, _sources()))
    assert after[3].unit_id == "Sequence::__call__"


@pytest.mark.parametrize(
    "case",
    [
        "unrelated",
        "absent",
        "shadow",
        "lost_export",
        "rebound_export",
        "hidden_import",
        "other_binding",
        "new_method",
        "shadow_module",
        "missing_class",
        "fake_receiver",
        "conditional",
        "rebound_inner",
        "replaced_call",
        "changed_body",
        "moved_head",
        "replaced_root",
        "empty_export",
        "different_module",
        "package_assignment",
        "global_import",
        "global_hook",
        "lost_wildcard",
        "remove_export",
        "redirect_module",
        "unbound_redirect",
        "unbound_assignment",
        "redirect_decorator",
        "unknown_decorator",
        "redirect_decorator_call",
        "global_call",
        "custom_new",
        "rebound_new",
        "nested_write",
        "nested_update",
        "method_alias",
        "nested_alias",
        "missing_helper",
        "shifted_factory",
        "ambiguous_receiver",
    ],
)
async def test_a_missing_ambiguous_or_stale_binding_keeps_the_ordinary_order(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rows, texts = _rows(), _sources()
    if case == "absent":
        del texts[_PUBLIC]
    if case == "unrelated":
        texts[_PUBLIC] = "from other.filters import *\n"
    if case == "shadow":
        texts["pipes/filters.py"] = "from other import wrap\n"
    if case == "empty_export":
        texts[_PUBLIC] = ""
    if case == "lost_export":
        texts[_API] = texts[_API].replace("['wrap']", "['other']")
    if case == "rebound_export":
        texts[_API] += "__all__.remove('wrap')\n"
    if case == "hidden_import":
        texts[_PUBLIC] = "if choose:\n    from stream.filters import wrap\n"
    if case == "other_binding":
        texts[_API] = texts[_API].replace("._many", "other")
    if case == "new_method":
        texts[_API] += "    def __call__(self, value): return value\n"
    if case == "shadow_module":
        texts["src/stream/_many/__init__.py"] = "from other import Sequence\n"
    if case == "missing_class":
        texts[_HELPER] = texts[_HELPER].replace("class Sequence", "class Collection")
    if case == "fake_receiver":
        texts[_HELPER] += "Sequence = FakeSequence\n"
    if case == "conditional":
        texts[_API] = texts[_API].replace("from ._many", "if choose: from ._many")
    if case == "rebound_inner":
        texts[_API] += "Sequence = list\n"
    if case == "replaced_call":
        texts[_HELPER] += "Sequence.__call__ = invoke\n"
    if case == "rebound_new":
        texts[_API] += "Guard.__new__ = lambda cls, fn: fn\n"
    if case == "nested_write":
        texts[_API] += "def configure():\n    globals()['wrap'] = lambda fn: fn\nconfigure()\n"
    if case == "nested_update":
        texts[_API] += "def configure():\n    globals().update(wrap=other)\nconfigure()\n"
    if case == "changed_body":
        texts[_HELPER] = texts[_HELPER].replace("func(value)", "return func(value)")
    if case == "replaced_root":
        texts[_API] += "wrap = replacement\n"
    if case == "different_module":
        texts["src/pipes/__init__.py"] = "from other import filters\n"
    if case == "package_assignment":
        texts["src/pipes/__init__.py"] += "filters = replacement\n"
    if case == "global_import":
        texts["src/pipes/__init__.py"] += (
            "def configure():\n    global filters\n    from other import filters\nconfigure()\n"
        )
    if case == "global_hook":
        texts["src/pipes/__init__.py"] = (
            "def configure():\n    global __getattr__\n"
            "    __getattr__ = lambda name: alternate\nconfigure()\nfrom . import filters\n"
        )
    if case == "lost_wildcard":
        texts[_API] += "from ._many import __all__\n"
        texts[_HELPER] += "__all__ = ['Sequence']\n"
    if case == "remove_export":
        texts["src/stream/__init__.py"] += "filters.__all__.remove('wrap')\n"
    if case == "redirect_module":
        texts["src/pipes/__init__.py"] = (
            "def __getattr__(name): return alternate\nfrom . import filters\n"
        )
    if case == "unbound_redirect":
        texts["src/pipes/__init__.py"] = "def __getattr__(name): return alternate\n"
    if case == "unbound_assignment":
        texts["src/pipes/__init__.py"] = "__getattr__ = lambda name: alternate\n"
    if case == "redirect_decorator":
        texts[_HELPER] = "@(lambda cls: tuple)" + texts[_HELPER]
    if case == "unknown_decorator":
        texts[_HELPER] = "@redirect" + texts[_HELPER]
    if case == "redirect_decorator_call":
        texts[_HELPER] = "@redirect(slots=True)" + texts[_HELPER]
    if case in {"global_call", "custom_new"}:
        extra = (
            "    global __call__\n"
            if case == "global_call"
            else "    def __new__(cls, *args): return None\n"
        )
        texts[_HELPER] = texts[_HELPER].replace(_INNER, extra + _INNER)
        rows[-1].start_line += 1
        rows[-1].end_line += 1
    if case == "nested_alias":
        texts["src/pipes/__init__.py"] += (
            "def configure():\n    filters.Guard.__call__ = replacement\nconfigure()\n"
        )
    if case == "method_alias":
        texts["src/pipes/__init__.py"] += "filters.Guard.__call__ = replacement\n"
    if case == "missing_helper":
        del texts[_HELPER]
    if case == "shifted_factory":
        texts[_API] = "\n" + texts[_API]
    if case == "ambiguous_receiver":
        texts[_API] += "def replace():\n    global Guard\n    Guard = replacement\n"
    repo = _index(monkeypatch, texts, moved=case == "moved_head")
    state = _state()
    before = await _window(_state(), rows, _QUERY, allow=False)
    assert await _window(state, rows, _QUERY, repo=repo) == before
    assert not state.body_group


@pytest.mark.parametrize(
    "query",
    [
        "How does pipes.filters.wrap(items) work " + "given " * 530 + "the tests?",
        "Where is pipes.filters.wrap(items) defined?",
        "How do I test pipes.filters.wrap(items)?",
        "How does pipes.filters.wrap(items) compare with pipes.other.wrap(items)?",
        "How does pipes.filters.wrap(factory()) handle invalid arguments?",
        "What does an empty input produce in wrap(items)?",
        "How does the finish method handle pipes.filters.wrap(items) and commit?",
        "I use pipes.filters.wrap(values). What does the start method do?",
        "I use pipes.filters.wrap(values). What does the dispatch method do?",
        "How does pipes.filters.wrap(values) work? What calls it?",
        "How does pipes.filters.wrap(values) work? Which functions change values?",
        "Which callers supply a value to pipes.filters.wrap(items)?",
        "What does `other.helper` do after calling pipes.filters.wrap(items)?",
        "What changes if I pass ```pipes.filters.wrap(items)``` instead?",
    ],
)
async def test_another_subject_does_not_open_a_source_reader(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    rows = _rows()
    repo = _index(monkeypatch, _sources())
    assert await _window(_state(), rows, query, repo=repo) == await _window(
        _state(), rows, query, allow=False
    )
    repo.get_state.assert_not_awaited()


@pytest.mark.parametrize(
    "source",
    [
        "def wrap(Guard):\n    return Guard(Guard)\n",
        "def wrap(func):\n    Guard = other\n    return Guard(func)\n",
        "def wrap(func):\n    return Guard(func)\n    func = other\n",
        "def wrap(func):\n    def make():\n        return Guard(func)\n    return make\n",
        "def wrap(func):\n    if enabled:\n        return Guard(func)\n    return Other(func)\n",
        "def wrap(func):\n    if func is None:\n        return Guard(func)\n",
        "def wrap(func):\n    return Guard(Sequence(More(func)))\n",
        "def wrap(func):\n    return Guard(self.func)\n",
        "def wrap(func):\n    yield Guard(func)\n    return Guard(func)\n",
        "def wrap(func):\n    return system.Guard(func)\n",
        "@redirect\ndef wrap(func):\n    return Guard(func)\n",
    ],
)
async def test_require_a_direct_return_with_stable_names(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    rows = _rows()
    rows[1].body = source
    rows[1].end_line = rows[1].start_line + source.count("\n") - 1
    repo = _index(monkeypatch, _sources())
    assert await _window(_state(), rows, _QUERY, repo=repo) == await _window(
        _state(), rows, _QUERY, allow=False
    )
    repo.get_state.assert_not_awaited()
