"""Only a package hook that returns the requested submodule proves its binding."""

from __future__ import annotations

import ast

import pytest

from server.code.app.search.lazy_module import loads_submodule

_INIT = "src/stream/__init__.py"
_OWNER = "src/common/__init__.py"
_DIRECT = """\
import importlib
def __getattr__(key):
    if key in ("codec", "config"):
        return importlib.import_module(f".{key}", __name__)
    raise AttributeError(key)
"""
_FACTORY = """\
import sys
NAMES = {"codec", "config"}
def make(package):
    '''Build a package hook.'''
    def resolve(key):
        if key in NAMES:
            import importlib
            result = importlib.import_module(f".{key}", package)
            sys.modules[package].__dict__[key] = result
            return result
        return metadata(key)
    return resolve
"""
_LOCAL = "__getattr__ = make(__name__)\n"
_IMPORTED = "from common import make as build\n__getattr__ = build(__name__)\n"


def _loads(source: str, others: dict[str, str] | None = None, module: str = "codec") -> bool:
    trees = {path: ast.parse(text) for path, text in {_INIT: source, **(others or {})}.items()}
    return loads_submodule(_INIT, trees[_INIT], module, trees)


def test_the_first_branch_loads_only_the_listed_submodules() -> None:
    assert _loads(_DIRECT)
    assert _loads(_FACTORY + _LOCAL)
    assert _loads(_IMPORTED, {_OWNER: _FACTORY})
    assert not _loads(_DIRECT, module="storage")
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY}, module="storage")


@pytest.mark.parametrize(
    "extra",
    [
        "codec = other",
        "globals()['codec'] = other",
        "__getattr__ = other",
        "__name__ = 'common'",
        "importlib = other",
        "importlib.import_module = other",
        "from other import *",
        "def swap():\n    global __getattr__\n    __getattr__ = other",
    ],
)
def test_the_package_must_keep_its_original_bindings(extra: str) -> None:
    assert not _loads(_DIRECT + extra)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("import importlib", "from helpers import importlib"),
        ("def __getattr__", "@redirect\ndef __getattr__"),
        ("if key in", "if key == 'codec': return other\n    if key in"),
        ("if key in", "if key not in"),
        ('"config"', "other"),
        ('f".{key}"', "'.config'"),
        ("{key}", "{key!r}"),
        ("__name__", "other"),
        ("raise AttributeError(key)", "importlib = other"),
        ("raise AttributeError(key)", "yield None"),
    ],
)
def test_other_return_paths_and_shadowed_imports_do_not_count(before: str, after: str) -> None:
    assert not _loads(_DIRECT.replace(before, after))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("def make", "NAMES.clear()\ndef make"),
        ("def make", "NAMES = {'codec'}\ndef make"),
        ("def make", "@redirect\ndef make"),
        ("def resolve", "package = 'other'\n    def resolve"),
        ("def resolve", "@redirect\n    def resolve"),
        ("[package]", "[__name__]"),
        ("[key] = result", "[key] = other"),
        ("return result", "return other"),
        ("return resolve", "return redirect(resolve)"),
        (", package)", ", __name__)"),
    ],
)
def test_an_imported_factory_must_pass_the_callers_package_through(before: str, after: str) -> None:
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY.replace(before, after)})


def test_one_explicit_import_must_lead_to_one_factory() -> None:
    assert not _loads("")
    assert not _loads(_IMPORTED)
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY, "common/__init__.py": _FACTORY})
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY, "src/common.py": _FACTORY})
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY + "make = other"})
    assert not _loads(_IMPORTED + "build = other", {_OWNER: _FACTORY})
    assert not _loads(_IMPORTED.replace("__name__", "'other'"), {_OWNER: _FACTORY})


def test_an_absolute_import_cannot_bind_a_sibling_or_a_shadowed_package() -> None:
    assert not _loads(_IMPORTED, {"src/stream/common.py": _FACTORY})
    assert not _loads(_IMPORTED, {_OWNER: _FACTORY, "src/common/make.py": ""})
    assert not _loads(_DIRECT, {"src/importlib.py": ""})
    assert not _loads(_DIRECT, {"stream/__init__.py": ""})


def test_the_hook_can_cache_its_return_in_its_own_namespace() -> None:
    cached = _FACTORY.replace("sys.modules[package].__dict__", "globals()")
    assert _loads(cached + _LOCAL)
    assert not _loads(_IMPORTED, {_OWNER: cached})
    assert not _loads(cached + _LOCAL + "globals = other")
