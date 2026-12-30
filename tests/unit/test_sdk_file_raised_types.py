"""Trace a raised Python exception through its local base classes."""

from __future__ import annotations

import ast
from dataclasses import replace
from unittest.mock import patch

import pytest
from loom import file_raised_types
from loom.file_sources import _digest
from loom.file_validators import _bindings

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_ACTION = "lib/updates.py"
_TYPES = "lib/errors.py"
_FILES = {
    _ACTION: (
        "from .errors import ReservedKeyError\n"
        "\n"
        "def prohibit(obj, key):\n"
        "    raise ReservedKeyError\n"
    ),
    _TYPES: (
        "class LockedError(KeyError):\n    pass\n\nclass ReservedKeyError(LockedError):\n    pass\n"
    ),
    "lib/__init__.py": "",
}
_QUERY = (
    "My handler for absent keys runs when a shared record changes. "
    "What does the update hook raise for a locked key? Why does my exception handler catch it?"
)


@pytest.mark.parametrize("suffix", ["", "()"])
def test_a_raised_type_can_explain_why_the_handler_runs(suffix: str) -> None:
    files = _FILES | {_ACTION: _FILES[_ACTION].rstrip() + suffix + "\n"}
    _check(files, _QUERY, (_ACTION, _TYPES), links=())


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_ACTION, "raise ReservedKeyError", "return ReservedKeyError"),
        (_ACTION, "raise ReservedKeyError", "raise ReservedKeyError from err"),
        (_ACTION, "def prohibit(obj, key):", "def prohibit(obj, ReservedKeyError):"),
        (_ACTION, ".errors import", ".remote import"),
        (_ACTION, ".errors import", "..errors import"),
        (_ACTION, ".errors import", "foreign.errors import"),
        (_ACTION, "import ReservedKeyError", "import Other as ReservedKeyError"),
        (_ACTION, "raise ReservedKeyError", "raise ReservedKeyError(reason)"),
        (_ACTION, "def prohibit", "ReservedKeyError = None\ndef prohibit"),
        (_ACTION, "def prohibit", "@wrapped\ndef prohibit"),
        (_ACTION, "raise ReservedKeyError", "if obj:\n        raise ReservedKeyError"),
        (_TYPES, "KeyError):", "RuntimeError):"),
        (_TYPES, "KeyError):", "Exception):"),
        (_TYPES, "KeyError):", "builtins.KeyError):"),
        (_TYPES, "KeyError):", "KeyError, metaclass=Custom):"),
        (_TYPES, "class LockedError", "KeyError = OSError\nclass LockedError"),
        (_TYPES, "class ReservedKeyError", "@mapped\nclass ReservedKeyError"),
        (_TYPES, "ReservedKeyError(LockedError)", "ReservedKeyError(LockedError, Custom)"),
        (_TYPES, "ReservedKeyError(LockedError)", "ReservedKeyError(ReservedKeyError)"),
    ],
)
def test_an_unverified_raise_or_ancestry_never_selects_the_pair(
    path: str, old: str, new: str
) -> None:
    files = _FILES | {path: _FILES[path].replace(old, new)}
    _check(files, _QUERY, (), links=())


def test_two_raised_classes_with_the_same_handler_topic_compete() -> None:
    files = _FILES | {
        "lib/deletes.py": _FILES[_ACTION]
        .replace("prohibit", "forbid")
        .replace("ReservedKeyError", "ProtectedKeyError"),
        _TYPES: _FILES[_TYPES] + "class ProtectedKeyError(KeyError): pass\n",
    }
    _check(files, _QUERY, (), links=())


def test_a_partial_topic_match_can_compete_but_cannot_select_a_raise() -> None:
    query = (
        "My handler for failed connections runs when a shared record changes. "
        "What does the update hook raise for a failed connection? "
        "Why does my exception handler catch it?"
    )
    files = _FILES | {
        _ACTION: _FILES[_ACTION].replace("ReservedKeyError", "RemoteConnectionRefusedError"),
        _TYPES: (
            "class RemoteConnectionRefusedError(ConnectionRefusedError): pass\n"
            "class InvalidConnectionError(ConnectionRefusedError): pass\n"
        ),
    }
    _check(files, query, (), links=())
    files["lib/deletes.py"] = (
        "from .errors import InvalidConnectionError\ndef forbid(): raise InvalidConnectionError\n"
    )
    _check(files, query, (), links=())


@pytest.mark.parametrize("path", ["lib/deletes.py", "lib/__init__.py"])
@pytest.mark.parametrize("prefix", ["def ", "async def "])
def test_competing_raises_leave_the_choice_open(path: str, prefix: str) -> None:
    competitor = _FILES[_ACTION].replace("def prohibit", prefix + "forbid")
    files = _FILES | {path: competitor}
    _check(files, _QUERY, (), links=())


def test_an_initializer_or_async_raise_alone_cannot_select_the_pair() -> None:
    _check(_FILES | {"lib/__init__.py": _FILES[_ACTION], _ACTION: ""}, _QUERY, (), links=())
    _check(_FILES | {_ACTION: _FILES[_ACTION].replace("def ", "async def ")}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "action",
    [
        "from .errors import ReservedKeyError\ndef forbid(): print('locked'); raise ReservedKeyError",
        "from .errors import ReservedKeyError\nasync def forbid(): x = 2; raise ReservedKeyError",
        "def forbid():\n    from .errors import ReservedKeyError\n    raise ReservedKeyError",
        "from .errors import ReservedKeyError\ndef forbid(key):\n    if key: raise ReservedKeyError",
        "def forbid():\n    from .errors import ReservedKeyError as Denied\n    raise Denied()",
        (
            "try:\n    from .errors import ReservedKeyError\n"
            "except ImportError:\n    from errors import ReservedKeyError\n"
            "def forbid(): raise ReservedKeyError"
        ),
        "if enabled:\n    from .errors import ReservedKeyError\ndef forbid(): raise ReservedKeyError",
        "from .errors import ReservedKeyError\nif enabled:\n    def forbid(): raise ReservedKeyError",
        (
            "if enabled:\n    from .errors import ReservedKeyError\n"
            "    def forbid(): raise ReservedKeyError"
        ),
    ],
)
def test_a_more_complex_function_can_block_but_not_select_a_raise(action: str) -> None:
    _check(_FILES | {"lib/deletes.py": action + "\n"}, _QUERY, (), links=())
    _check(_FILES | {_ACTION: action + "\n"}, _QUERY, (), links=())


@pytest.mark.parametrize(
    ("statement", "expression"),
    [
        ("from .errors import *", "ReservedKeyError"),
        ("from .errors import *", "ReservedKeyError()"),
        ("if enabled:\n    from .errors import *", "ReservedKeyError"),
        ("from . import errors", "errors.ReservedKeyError"),
        ("from . import errors as local", "local.ReservedKeyError()"),
        ("from . import ReservedKeyError", "ReservedKeyError"),
        ("from ..lib.errors import ReservedKeyError", "ReservedKeyError()"),
    ],
)
def test_an_indirect_relative_import_cannot_decide_a_tie(statement: str, expression: str) -> None:
    source = f"{statement}\ndef forbid(): raise {expression}\n"
    _check(_FILES | {"lib/deletes.py": source}, _QUERY, (), links=())
    _check(_FILES | {_ACTION: source}, _QUERY, (), links=())


@pytest.mark.parametrize("declaration", ["class Worker", "def other()"])
def test_an_import_in_another_scope_does_not_supply_a_module_name(declaration: str) -> None:
    source = (
        f"{declaration}:\n    from .errors import ReservedKeyError\n"
        "from other import ReservedKeyError\ndef forbid(): raise ReservedKeyError\n"
    )
    _check(_FILES | {"lib/deletes.py": source}, _QUERY, (_ACTION, _TYPES), links=())


def test_a_conditional_raise_with_a_different_builtin_base_does_not_compete() -> None:
    files = _FILES | {
        "lib/deletes.py": (
            "from .errors import EmptyKeyError\n"
            "def update(obj, key): setattr(obj, key, 2)\n"
            "def forbid(key):\n    if not key: raise EmptyKeyError('empty')\n"
        ),
        _TYPES: _FILES[_TYPES] + "class EmptyKeyError(RuntimeError): pass\n",
    }
    _check(files, _QUERY, (_ACTION, _TYPES), links=())
    files[_TYPES] = files[_TYPES].replace("RuntimeError", "KeyError")
    _check(files, _QUERY, (), links=())
    files[_TYPES] = files[_TYPES].replace("EmptyKeyError(KeyError)", "EmptyKeyError(RuntimeError)")
    files["lib/deletes.py"] += "from . import errors\nerrors.EmptyKeyError = other\n"
    _check(files, _QUERY, (), links=())


def test_a_method_name_collision_cannot_hide_a_competing_raise() -> None:
    files = _FILES | {
        _ACTION: _FILES[_ACTION].replace("prohibit", "update"),
        "lib/deletes.py": _FILES[_ACTION].replace("prohibit", "deny_deletion"),
        "lib/worker.py": "class Worker:\n    def update(self): pass\n",
    }
    _check(files, _QUERY, (), links=())


_COMPETITORS = _FILES | {
    "lib/deletes.py": "from .denials import DeniedKeyError\ndef forbid(): raise DeniedKeyError\n",
    "lib/denials.py": "class DeniedKeyError(KeyError): pass\n",
}


@pytest.mark.parametrize(
    ("path", "addition"),
    [
        ("lib/worker.py", "class ReservedKeyError(IndexError): pass"),
        ("lib/worker.py", "class LockedError(IndexError): pass"),
        ("lib/worker.py", "from . import updates\nupdates.prohibit = other"),
        (_ACTION, "ReservedKeyError = other"),
        (_TYPES, "LockedError = other"),
        ("lib/errors/__init__.py", ""),
    ],
)
def test_an_unresolved_import_or_binding_cannot_break_a_tie(path: str, addition: str) -> None:
    files = _COMPETITORS | {path: _COMPETITORS.get(path, "") + addition + "\n"}
    _check(files, _QUERY, (), links=())


@pytest.mark.parametrize(
    "action",
    [
        "def prohibit(): raise ReservedKeyError\nfrom .errors import ReservedKeyError\n",
        "from .errors import ReservedKeyError as Denied\ndef prohibit(): raise Denied\n",
        _FILES[_ACTION].rstrip() + "('locked')\n",
        _FILES[_ACTION].rstrip() + " from None\n",
    ],
)
def test_a_less_direct_raise_cannot_leave_an_apparent_winner(action: str) -> None:
    _check(_COMPETITORS | {_ACTION: action}, _QUERY, (), links=())
    _check(_FILES | {_ACTION: action}, _QUERY, (), links=())


@pytest.mark.parametrize("name", ["prohibit", "ReservedKeyError", "LockedError"])
def test_a_stale_declaration_cannot_hide_a_competing_raise(name: str) -> None:
    catalog = _catalog(_COMPETITORS, links=())
    owners = dict(catalog._owners)
    (row,) = owners[name]
    owners[name] = (replace(row, start=row.start + 1),)
    stale = replace(catalog, _owners=owners)
    local = stale.with_sources(_COMPETITORS, expected_commit=_REV)
    lazy = stale.defer_sources(lambda *_: _COMPETITORS, expected_commit=_REV)
    for target in (local, lazy):
        assert target and not target.shortlist(_QUERY, expected_commit=_REV)


def test_a_collision_on_an_unrelated_exception_leaves_a_unique_match() -> None:
    files = _FILES | {
        "lib/worker.py": "class Worker:\n    def clean(self): pass\n",
        "lib/deletes.py": "from .errors import InvalidIndexError\ndef clean(): raise InvalidIndexError\n",
        _TYPES: _FILES[_TYPES] + "class InvalidIndexError(IndexError): pass\n",
    }
    _check(files, _QUERY, (_ACTION, _TYPES), links=())
    query = _QUERY.replace("absent keys", "an invalid index").replace(
        "a locked key", "an invalid index"
    )
    _check(files, query, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("absent keys", "missing records").replace("locked key", "blocked record"),
        _QUERY.replace("my exception handler catch it", "my cache retain the result"),
        _QUERY.replace("the update hook raise", "the service return"),
        _QUERY.replace("it?", "it, ignoring lib/errors.py?"),
    ],
)
def test_both_questions_must_concern_the_same_error(query: str) -> None:
    _check(_FILES, query, (), links=())


@pytest.mark.parametrize("name", ["LockedKeyIndexError", "LockedKeyError"])
def test_a_replaced_raise_can_compete_on_its_imported_name(name: str) -> None:
    files = _FILES | {
        "lib/deletes.py": f"from .denials import {name}\ndef forbid(): raise {name}\n",
        "lib/denials.py": f"class {name}(IndexError): pass\n",
    }
    _check(files, _QUERY, (_ACTION, _TYPES), links=())
    files["lib/patches.py"] = "from . import deletes\ndeletes.forbid = other\n"
    _check(files, _QUERY, (), links=())


def test_the_report_can_name_the_error_and_the_first_question_can_refer_back() -> None:
    files = {p: text.replace("KeyError", "IndexError") for p, text in _FILES.items()}
    query = (
        "Our handler for an invalid index runs when I remove a shared slot. "
        "What exception does the removal hook raise for that slot? "
        "Why does our error handler catch it?"
    )
    _check(files, query, (_ACTION, _TYPES), links=())


def test_the_handler_question_can_come_first() -> None:
    query = (
        "My handler for an absent key runs when a shared record changes. "
        "Why does my exception handler catch it? What does the update hook raise for a locked key?"
    )
    _check(_FILES, query, (_TYPES, _ACTION), links=())


@pytest.mark.parametrize(
    ("path", "addition"),
    [
        (_ACTION, "from .other import *"),
        (_ACTION, "def reset():\n    global ReservedKeyError\n    ReservedKeyError = ValueError"),
        (_ACTION, "globals()['ReservedKeyError'] = ValueError"),
        (_ACTION, "prohibit = replaced"),
        (_ACTION, "__package__ = 'other'"),
        (_TYPES, "del ReservedKeyError"),
        (_TYPES, "__builtins__ = other"),
        (_TYPES, "from .defaults import *"),
        (_TYPES, "LockedError = OSError"),
        (_TYPES, "class Other:\n    global KeyError\n    KeyError = OSError"),
        (_TYPES, "ReservedKeyError.__bases__ = (ValueError,)"),
        (_TYPES, "setattr(ReservedKeyError, '__bases__', (ValueError,))"),
        ("lib/__init__.py", "__path__ = []"),
        ("lib/__init__.py", "import sys\nsys.modules['lib.errors'] = other"),
        ("lib/__init__.py", "from . import errors\nerrors.ReservedKeyError = ValueError"),
        ("lib/other.py", "class ReservedKeyError(IndexError): pass"),
        ("lib/other.py", "class LockedError(IndexError): pass"),
        ("lib/other.py", "import builtins\nbuiltins.KeyError = OSError"),
        ("lib/other.py", "from . import updates\nupdates.prohibit = other"),
        ("lib/other.py", "from . import errors\nerrors.ReservedKeyError = IndexError"),
        ("lib/errors/__init__.py", ""),
        ("lib.py", ""),
    ],
)
def test_names_must_keep_their_original_bindings(path: str, addition: str) -> None:
    files = _FILES | {path: _FILES.get(path, "") + addition + "\n"}
    _check(files, _QUERY, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("my exception handler catch it", "my handler catch an unrelated error"),
        _QUERY.replace(
            "my exception handler catch it", "my handler catch it or raise another error"
        ),
        _QUERY.replace("raise for", "raise or catch an error for"),
        _QUERY.replace("the update hook", "Billing"),
        _QUERY.replace("My handler", "My BackupWorker handler"),
        _QUERY.replace("a locked key", "a locked invoice"),
        _QUERY.replace("a locked key", "an invoice when a key changes"),
        _QUERY.replace("keys runs", "keys was disabled"),
        _QUERY.replace("absent keys", "invalid values"),
        _QUERY.replace("absent keys", "keys or values"),
        _QUERY.replace("a locked key", "that missing field"),
        _QUERY.replace("it?", "it without checking tests?"),
    ],
)
def test_conflicting_names_roles_and_topics_leave_the_report_open(query: str) -> None:
    _check(_FILES, query, (), links=())


def test_a_single_direct_base_and_a_docstring_are_enough() -> None:
    files = _FILES | {
        _ACTION: _FILES[_ACTION].replace("    raise", '    """Reject this update."""\n    raise'),
        _TYPES: "class ReservedKeyError(KeyError): pass\n",
    }
    _check(files, _QUERY, (_ACTION, _TYPES), links=())


def test_an_import_needs_an_unambiguous_package() -> None:
    files = {path: text for path, text in _FILES.items() if path != "lib/__init__.py"}
    _check(files, _QUERY, (), links=())


@pytest.mark.parametrize("folder", ["lib/nested/", "app/reports/", ""])
def test_a_missing_initializer_cannot_hide_a_competing_relative_import(folder: str) -> None:
    files = _FILES | {
        folder + "denials.py": "class DeniedKeyError(KeyError): pass\n",
        folder + "deletes.py": (
            "from .denials import DeniedKeyError\ndef forbid(): raise DeniedKeyError\n"
        ),
    }
    _check(files, _QUERY, (), links=())
    _check(files | {_ACTION: ""}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "classes",
    [
        "class ReservedKeyError(LockedError): pass\nclass LockedError(KeyError): pass\n",
        "class A(KeyError): pass\nclass B(A): pass\nclass C(B): pass\n"
        "class D(C): pass\nclass ReservedKeyError(D): pass\n",
    ],
)
def test_only_earlier_classes_in_a_short_chain_can_establish_the_base(classes: str) -> None:
    _check(_FILES | {_TYPES: classes}, _QUERY, (), links=())


def test_the_same_binding_cannot_be_supplied_by_a_stale_declaration() -> None:
    catalog = _catalog(_FILES, links=())
    owners = dict(catalog._owners)
    (row,) = owners["LockedError"]
    owners["LockedError"] = (replace(row, start=row.start + 1),)
    local = replace(catalog, _owners=owners).with_sources(_FILES, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_malformed_initializer_cannot_supply_a_package() -> None:
    files = _FILES | {"lib/__init__.py": "pass"}
    catalog = _catalog(files, links=())
    files["lib/__init__.py"] = "x = "
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_malformed_competitor_cannot_leave_one_apparent_winner() -> None:
    files = _FILES | {"lib/other.py": _FILES[_ACTION].replace("prohibit", "forbid")}
    catalog = _catalog(files, links=())
    files["lib/other.py"] = files["lib/other.py"].replace("def ", "def,")
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_the_site_keeps_only_paths_and_digests() -> None:
    catalog = _catalog(_FILES, links=())
    local = catalog.with_sources(_FILES, expected_commit=_REV)
    assert local
    assert local._raised_types == (
        file_raised_types.Site(_ACTION, _TYPES, frozenset({_digest("key")})),
    )


def test_two_raises_share_syntax_trees_and_module_bindings() -> None:
    files = _FILES | {
        _ACTION: _FILES[_ACTION] + "def forbid(): raise ReservedKeyError\n",
    }
    catalog = _catalog(files, links=())
    trees = {p: ast.parse(text) for p, text in files.items()}
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)
    with (
        patch("ast.parse", side_effect=AssertionError("reparsed source")),
        patch.object(file_raised_types, "_bindings", wraps=_bindings) as bindings,
    ):
        sites = file_raised_types.sites(catalog, files, trees, local._passage_docs, _digest)
    assert len(sites) == 2
    checked = [call.args[0] for call in bindings.call_args_list]
    assert checked.count(trees[_ACTION]) == checked.count(trees[_TYPES]) == 1


def test_a_cut_scan_cannot_hide_a_second_match(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _FILES | {
        _ACTION: _FILES[_ACTION] + "def forbid(): raise ReservedKeyError\n",
    }
    monkeypatch.setattr(file_raised_types, "_MAX_RAISES", 1)
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local._raised_types


def test_large_and_incomplete_snapshots_skip_parsing() -> None:
    catalog = _catalog(_FILES, links=())
    local = catalog.with_sources(_FILES, expected_commit=_REV)
    assert local
    large = _FILES | {f"lib/extra{i}.py": "#" + "é" * 110_000 for i in range(5)}
    with patch.object(file_raised_types, "source_tree") as tree:
        assert not file_raised_types.sites(
            _catalog(large, links=()), large, {}, local._passage_docs, _digest
        )
        assert not file_raised_types.sites(
            replace(catalog, _links_omitted=True), _FILES, {}, local._passage_docs, _digest
        )
    tree.assert_not_called()


@pytest.mark.parametrize(
    "constructor",
    [
        "def __new__(cls): return ValueError()",
        "def __init__(self, reason): super().__init__(reason)",
        "def __init__(self, *, reason): super().__init__(reason)",
        "def __init__(self): raise ValueError()",
        "def __init__(self): return 1",
        "__init__ = make_error",
    ],
)
def test_a_constructor_cannot_require_more_arguments_or_replace_the_error(constructor: str) -> None:
    files = _FILES | {_TYPES: _FILES[_TYPES].replace("pass", constructor, 1)}
    _check(files, _QUERY, (), links=())


@pytest.mark.parametrize("suffix", ["", "()"])
@pytest.mark.parametrize(
    ("topic", "base"),
    [
        ("decode", "UnicodeDecodeError"),
        ("encode", "UnicodeEncodeError"),
        ("translate", "UnicodeTranslateError"),
        ("group", "ExceptionGroup"),
    ],
)
def test_inherited_builtin_constructors_can_require_arguments(
    topic: str, base: str, suffix: str
) -> None:
    name = f"Payload{topic.title()}Error"
    files = _FILES | {
        _ACTION: f"from .errors import {name}\ndef prohibit(): raise {name}{suffix}\n",
        _TYPES: f"class {name}({base}): pass\n",
    }
    query = (
        f"My handler for {topic} errors runs when a shared record changes. "
        f"What does the update hook raise for a payload {topic} failure? "
        "Why does my exception handler catch it?"
    )
    _check(files, query, (), links=())


def test_a_base_can_supply_its_own_default_message() -> None:
    init = "def __init__(self):\n        super().__init__('record locked')"
    files = _FILES | {_TYPES: _FILES[_TYPES].replace("pass", init, 1)}
    _check(files, _QUERY, (_ACTION, _TYPES), links=())
