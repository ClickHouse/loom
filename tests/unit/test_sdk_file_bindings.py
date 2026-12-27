"""A callback binding needs a verified lookup and the check of that same value."""

from __future__ import annotations

import ast
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import from_files

_REV = "7" * 40
_PATHS = ("lib/slots.py", "lib/rules.py")
_BIND = """from . import rules

class Callback(Slot):
    def bind_to_worker(self, worker):
        if self.pack_method_name:
            self._pack_method = rules.check(getattr(worker, self.pack_method_name))

    def pack(self, data):
        return self._pack_method(data)
"""
_RULE = '''def check(item):
    """Only bind functions."""
    if not callable(item):
        raise TypeError("need a callable")
    return item
'''
_QUESTION = (
    "A callback slot points to a string attribute on the worker. "
    "Where does binding look up the named packer, and which helper rejects that value before it runs?"
)


def _query(
    paths=(),
    *,
    q=_QUESTION,
    binder=_BIND,
    rule=_RULE,
    linked=True,
    stale="",
    reads=None,
    extra=None,
):
    src = dict(zip(_PATHS, (binder, rule), strict=True))
    if extra:
        src.update(extra)
    files: list[dict[str, Any]] = []
    for path, text in src.items():
        rows = []
        mod = path[:-3].replace("/", ".") + "::"
        for node in ast.parse(text).body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                continue
            members = [f for f in node.body if isinstance(f, ast.FunctionDef)]
            for item in (node, *members):
                suffix = ("" if item is node else node.name + "::") + item.name
                rows.append(
                    dict(
                        name=item.name,
                        qualified_name=mod + suffix,
                        kind="class" if isinstance(item, ast.ClassDef) else "function",
                        tier="treesitter",
                        start_line=item.lineno,
                        end_line=item.end_lineno + int(item.name == stale),
                    )
                )
        files.append(
            dict(
                path=path,
                declarations=rows,
                indexed_commit=_REV,
                links=[],
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
            )
        )
    if linked:
        files[0]["links"] = [[1, 1, 0, "calls"]]
    catalog = from_files(
        "main",
        "code-shipping",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_REV)
        ),
        include_links=True,
    )
    assert catalog
    read = Mock(return_value=src)
    for client in (
        catalog.with_sources(src, expected_commit=_REV),
        catalog.defer_sources(read, expected_commit=_REV),
    ):
        assert client
        assert not client.shortlist(q, expected_commit="0" * 40)
        assert client.shortlist(q, expected_commit=_REV) == paths
    if reads is not None:
        assert read.call_count == reads


def test_lookup_and_rejection_must_apply_to_the_same_argument():
    _query(_PATHS, reads=1)
    _query(
        _PATHS,
        q=_QUESTION.replace("before it runs", "before use").replace("packer", "encoder"),
        binder=_BIND.replace("pack", "encode"),
    )
    _query(
        _PATHS,
        q=_QUESTION.replace("look up", "resolve"),
        binder=_BIND.replace("from .", "from lib"),
    )
    _query(linked=False, reads=0)
    for name in ("Callback", "bind_to_worker", "check"):
        _query(stale=name)


@pytest.mark.parametrize(
    "old,new",
    [
        ("named packer", "named reader"),
        ("named packer", "unnamed packer"),
        ("worker", "printer"),
        ("string", "callable"),
        ("slot", "queue"),
        ("callback", "feature"),
        ("rejects", "accepts"),
        ("helper", "test"),
        ("before", "after"),
        ("before it runs", "before writing to disk"),
        ("binding", "loading"),
        ("value before", "value and why before"),
    ],
)
def test_the_subject_operation_and_timing_matter(old, new):
    assert old in _QUESTION
    _query(q=_QUESTION.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("from .", "from other"),
        ("class Callback", "getattr = custom\nclass Callback"),
        ("class Callback", "rules = custom\nclass Callback"),
        ("if self.pack", "if not self.pack"),
        ("if self.pack", "if self.read"),
        ("self._pack_method =", "self._read_method ="),
        ("rules.check", "other.check"),
        ("rules.check", "rules.check_other"),
        ("getattr(worker", "getattr(other"),
        ("getattr(worker, self.pack", "getattr(worker, self.read"),
        ("return self._pack_method(data)", "return other(data)"),
        ("if self.pack", "return None\n        if self.pack"),
    ],
)
def test_a_different_lookup_or_missing_call_cannot_establish_a_binding(old, new):
    _query(binder=_BIND.replace(old, new))


@pytest.mark.parametrize(
    "old,new",
    [
        ("not callable(item)", "callable(item)"),
        ("not callable(item)", "not callable(other)"),
        ("raise TypeError", "return TypeError"),
        ("def check", "callable = other\ndef check"),
        ("def check", "@alter\ndef check"),
        ("return item", "return other"),
        ("if not", "return item\n    if not"),
    ],
)
def test_helper_must_raise_when_the_supplied_object_is_not_callable(old, new):
    _query(rule=_RULE.replace(old, new))


def test_shadowing_the_consuming_method_or_replacing_the_callback_invalidates_the_pair():
    _query(binder=_BIND + "\n    def pack(self, data): return data\n")
    _query(
        binder=_BIND.replace("\n    def pack", "\n        self._pack_method = other\n    def pack")
    )
    _query(binder=_BIND.replace("self._pack_method(data)", "self._pack_method"))


@pytest.mark.parametrize(
    "change",
    [
        "rules.check = lambda x: x",
        "Callback.bind_to_worker = lambda self, worker: None",
        "Callback.pack = lambda self, x: x",
        "del Callback.pack",
        "setattr(Callback, 'pack', other)",
        "delattr(rules, 'check')",
        "setattr(Callback, name, other)",
    ],
)
def test_replacing_a_method_or_check_invalidates_the_proof(change):
    _query(binder=_BIND + "\n" + change + "\n")


def test_a_sibling_package_can_shadow_the_imported_helper():
    _query(extra={"lib/rules/__init__.py": "def check(x): return x\n"})


def test_a_package_cannot_export_a_different_binding_under_the_imported_name():
    _query(
        extra={
            "lib/__init__.py": "from . import soft_rules as rules\n",
            "lib/soft_rules.py": "def check(x): return x\n",
        }
    )
    _query(extra={"lib/__init__.py": "def __getattr__(name): return soft_rules\n"})
    _query(_PATHS, extra={"lib/__init__.py": "from . import resources\n"})
