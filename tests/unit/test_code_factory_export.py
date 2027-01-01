"""An exported factory must still construct the class that declares the decorator."""

from __future__ import annotations

import pytest

from server.code.app.search.factory_export import _verified_method
from server.code.domain.units import CodeUnit

_FACTORY = "def option():\n    return Setting()\n"
_METHOD = "    def check(self, fn):\n        self._check = fn\n        return fn\n"
_SOURCE = _FACTORY + "class Setting:\n" + _METHOD
_WRAPPERS = """
def describe(cls, fields=None):
    cls.description = fields
    return cls

def compare(cls):
    cls.__eq__ = equal
    return cls

Setting = compare(describe(Setting))
"""


def _declared(source: str) -> bool:
    def unit(name: str, start: int, body: str) -> CodeUnit:
        return CodeUnit(
            path="forms/model.py",
            symbol="forms.model::" + name,
            start_line=start,
            end_line=start + len(body.splitlines()) - 1,
            body=body,
            kind="function",
        )

    return (
        _verified_method(
            source,
            unit("option", 1, _FACTORY),
            unit("Setting::check", 4, _METHOD),
            {"option", "Setting", "check"},
            (),
        )
        is not None
    )


def test_a_local_wrapper_can_return_the_original_class() -> None:
    assert _declared(_SOURCE)
    assert _declared(_SOURCE + _WRAPPERS)


@pytest.mark.parametrize(
    "statement",
    [
        "cls = replacement",
        "cls.check = replacement",
        "cls.__new__ = replacement",
        "cls.__bases__ = (other,)",
        "setattr(cls, name, value)",
        "if condition: return replacement",
        "yield cls",
    ],
)
def test_a_wrapper_must_preserve_the_class_and_method(statement: str) -> None:
    assert not _declared(_SOURCE + _WRAPPERS.replace("cls.__eq__ = equal", statement))


@pytest.mark.parametrize(
    "change",
    [
        "describe = replacement",
        "def describe(cls): return replacement",
        "Setting = other",
        "Setting.check = replacement",
        "Setting.__getattribute__ = replacement",
        "def patch(): Setting.__new__ = other\npatch()",
        "if condition: Setting = other",
    ],
)
def test_a_second_binding_invalidates_the_wrapper(change: str) -> None:
    assert not _declared(_SOURCE + _WRAPPERS + change)
