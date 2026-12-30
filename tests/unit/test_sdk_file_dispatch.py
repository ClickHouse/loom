"""A callback registration and the loop that decides which result survives."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_SCOPE = "lib/parcel.py"
_BASE = "lib/rules.py"
_RUN = "lib/route.py"
_REGISTER = """\
class Parcel:
    def __init__(self):
        self.filters = []

    def add_once(self, action):
        self.filters.append(action)
        return action
"""
_SHARED = """\
class RuleBook:
    def __init__(self):
        self.policies = []

    def add_policy(self, policy):
        self.policies.append(policy)
        return policy
"""
_READER = """\
from .parcel import Parcel
from .rules import RuleBook

class Router(RuleBook):
    def prepare(self, parcel: Parcel, label):
        for fix in parcel.filters:
            label = fix(label)
        for policy in self.policies:
            label = policy(label)
        return label
"""
_FILES = {_SCOPE: _REGISTER, _BASE: _SHARED, _RUN: _READER}
_REPORT = "I use add_once for a parcel, but a global add_policy hook changes the label. "
_QUESTION = "Where is the local hook registered and what decides which one runs last?"
_QUERY = _REPORT + _QUESTION


def test_declaration_owners_do_not_prove_callback_order() -> None:
    catalog = _catalog(_FILES, links=())
    assert catalog.shortlist(_QUERY, expected_commit=_REV) == ()
    _check(_FILES, _QUERY, (_SCOPE, _RUN), links=())


def test_an_explicit_registration_pair_does_not_need_the_reader() -> None:
    catalog = _catalog(_FILES, links=())
    read = Mock(side_effect=AssertionError("declarations suffice"))
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    for query in (
        "Where are add_once and add_policy defined?",
        "Which files register add_once and add_policy?",
        _REPORT + "Where is each hook registered?",
    ):
        assert lazy.shortlist(query, expected_commit=_REV) == (_SCOPE, _BASE)
        assert not catalog.source_paths_for(query, expected_commit=_REV)
    read.assert_not_called()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Where is add_once registered and how is the callback order determined?", (_SCOPE, _RUN)),
        ("Where is the global hook stored and which callback runs first?", (_BASE, _RUN)),
        (
            "Which method decides the order of the hooks and where is add_once registered?",
            (_RUN, _SCOPE),
        ),
    ],
)
def test_use_the_requested_writer_and_output_order(
    question: str, expected: tuple[str, ...]
) -> None:
    _check(_FILES, _REPORT + question, expected, links=())


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_SCOPE, ".append(action)", ".append(other)"),
        (_SCOPE, ".append(action)", ".append(action())"),
        (_SCOPE, "self.filters.append", "return action\n        self.filters.append"),
        (_SCOPE, "self.filters.append", "if False:\n            self.filters.append"),
        (_BASE, "self.policies.append", "self.before.append"),
        (_BASE, "return policy", "self.policies.clear()\n        return policy"),
        (_RUN, "parcel: Parcel", "parcel: Other"),
        (_RUN, "from .parcel", "from .other"),
        (_RUN, "Router(RuleBook)", "Router(Other)"),
        (_RUN, "for fix in", "return label\n        for fix in"),
        (_RUN, "parcel.filters", "self.filters"),
        (_RUN, "parcel.filters", "lookup(parcel.filters)"),
        (_RUN, "fix(label)", "log(fix)"),
        (_RUN, "policy(label)", "another(label)"),
        (_RUN, "label = policy", "if enabled:\n                label = policy"),
        (_RUN, "label = policy", "policy = replacement\n            label = policy"),
        (_RUN, "label = policy", "unused = policy"),
        (_RUN, "return label", "return other"),
        (_RUN, "for policy in", "label = other\n        for policy in"),
        (_RUN, "class Router", "RuleBook = Other\nclass Router"),
    ],
)
def test_a_resemblance_cannot_replace_a_verified_dispatch(
    path: str, before: str, after: str
) -> None:
    assert before in _FILES[path]
    _check(_FILES | {path: _FILES[path].replace(before, after)}, _QUERY, (), links=())


def test_two_possible_dispatchers_are_ambiguous() -> None:
    other = _READER.replace("Router", "Alternative").replace("prepare", "route")
    _check(_FILES | {"lib/alternate.py": other}, _QUERY, (), links=())


def test_a_live_preview_of_two_writers_cannot_show_dispatch() -> None:
    from loom.file_selection import shortlist

    from tests.unit.test_sdk_file_selection import _preview

    preview = _preview(
        (_SCOPE, "lib.parcel::Parcel::add_once"), (_BASE, "lib.rules::RuleBook::add_policy")
    )
    assert shortlist(_QUERY, "code-parcel", preview) == ()
    assert shortlist("Where are add_once and add_policy defined?", "code-parcel", preview) == (
        _SCOPE,
        _BASE,
    )


_CONTEXT = "lib/active.py"
_KEYED = {
    _SCOPE: """\
from .active import current

def add_once(action):
    parcel = current.get(None)
    if parcel is None or not parcel.enabled:
        raise ValueError()
    parcel.filters.append(action)
    return action

class Parcel:
    def __init__(self):
        self.filters = []
""",
    _CONTEXT: """\
from contextvars import ContextVar
import typing as types

if types.TYPE_CHECKING:
    from .parcel import Parcel

current: ContextVar[Parcel] = ContextVar("parcel")
""",
    _BASE: """\
from collections import defaultdict
from functools import update_wrapper
import typing as types

def configure(action):
    label = action.__name__
    def setup(self, *args, **kwargs):
        self.check(label)
        return action(self, *args, **kwargs)
    return types.cast(object, update_wrapper(setup, action))

class RuleBook:
    def __init__(self):
        self.policies = defaultdict(list)

    @configure
    def add_policy(self, policy):
        self.policies.setdefault(None, []).append(policy)
        return policy
""",
    "lib/service.py": """\
from .rules import RuleBook

class Service(RuleBook):
    def __init__(self):
        super().__init__()
""",
    _RUN: """\
from inspect import iscoroutinefunction
from itertools import chain
from .parcel import Parcel
from .service import Service

class Router(Service):
    def to_sync(self, action):
        return action

    def adapt(self, action):
        if iscoroutinefunction(action):
            return self.to_sync(action)
        return action

    def prepare(self, parcel: Parcel, label):
        for check in parcel.filters:
            label = self.adapt(check)(label)
        for group in chain(parcel.plan.groups, (None,)):
            if group in self.policies:
                for check in reversed(self.policies[group]):
                    label = self.adapt(check)(label)
        if not self.history.empty():
            self.history.save(label)
        return label
""",
}
_GROUP = "My tool calls add_once to mark a label, but an application-wide add_policy callback changes it. "
_ORDER = "Where is the temporary callback registered and what determines which one runs last?"


def test_a_typed_context_and_an_inherited_keyed_list_share_the_result() -> None:
    _check(_KEYED, _GROUP + _ORDER, (_SCOPE, _RUN), links=())


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_SCOPE, "from .active", "from .other"),
        (_SCOPE, "if parcel is None", "if parcel is not None"),
        (_CONTEXT, "from .parcel", "from .other"),
        (_CONTEXT, "import typing", "import untrusted"),
        (_CONTEXT, "ContextVar[Parcel]", "ContextVar[Other]"),
        (_BASE, "update_wrapper(setup", "update_wrapper(other"),
        (_BASE, "return action(self", "return other(self"),
        (_BASE, "types.cast(", "unknown.cast("),
        (_BASE, "setdefault(None", "setdefault('x'"),
        (_BASE, "defaultdict(list)", "defaultdict(set)"),
        (_BASE, "def __init__(self)", "def __init__(self, defaultdict=lambda factory: None)"),
        (_BASE, "action", "types"),
        (_RUN, "action", "iscoroutinefunction"),
        (_RUN, "if group in self.policies", "if group in self.other"),
        (_RUN, "reversed(self.policies[group])", "reversed(self.policies[None])"),
        (_RUN, "from itertools", "from other"),
        (_RUN, "(None,)", "('another',)"),
        (_RUN, "return action\n\n    def prepare", "return other\n\n    def prepare"),
        (_RUN, "return self.to_sync(action)", "return self.to_sync(other)"),
        (_RUN, "class Router", "reversed = partial\nclass Router"),
        (_RUN, "class Router", "Service.add_policy = unknown\nclass Router"),
        ("lib/service.py", "super().__init__()", "pass"),
        ("lib/service.py", "super().__init__()", "super().__init__()\n        self.policies = {}"),
        (
            "lib/service.py",
            "super().__init__()",
            "super().__init__()\n        setattr(self, key, value)",
        ),
    ],
)
def test_match_the_key_class_and_function_on_both_sides(path: str, before: str, after: str) -> None:
    assert before in _KEYED[path]
    _check(_KEYED | {path: _KEYED[path].replace(before, after)}, _GROUP + _ORDER, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("global", "local"),
        _QUERY.replace("global", "extra"),
        _QUERY.replace("global", "not a global"),
        _QUERY + " Where is the header parsed?",
        _QUERY.replace("registered", "registered in the tests"),
        _QUERY.replace("runs last", "runs last if both throw"),
        _QUERY.replace("add_policy", "missing_policy"),
    ],
)
def test_an_unresolved_order_question_cannot_fall_back_to_the_named_owners(query: str) -> None:
    _check(_FILES, query, (), links=())


def test_source_and_index_must_identify_the_same_registration() -> None:
    catalog = _catalog(_FILES, links=())
    other = _REGISTER.replace("add_once", "run_once")
    local = catalog.with_sources(_FILES | {_SCOPE: other}, expected_commit=_REV)
    assert local is not None
    assert local.shortlist(_QUERY, expected_commit=_REV) == ()


def test_an_unrelated_class_can_have_an_attribute_with_the_same_name() -> None:
    other = "class Data:\n    def __init__(self):\n        self.filters = []\n"
    _check(_FILES | {"lib/data.py": other}, _QUERY, (_SCOPE, _RUN), links=())


def test_named_definitions_in_an_order_processing_report_still_win() -> None:
    catalog = _catalog(_FILES, links=())
    query = "I use add_once and add_policy. Where is each order hook registered?"
    assert catalog.shortlist(query, expected_commit=_REV) == (_SCOPE, _BASE)


def test_a_shared_registration_and_its_reader_can_share_one_file() -> None:
    files = {_SCOPE: _REGISTER, _BASE: _SHARED + _READER.replace("from .rules import RuleBook", "")}
    _check(files, _QUERY.replace("local hook", "global hook"), (_BASE,), links=())
    _check(files, _QUERY, (_SCOPE, _BASE), links=())


def test_another_language_cannot_turn_registrations_into_ordering_evidence() -> None:
    from loom.file_selection import shortlist

    from tests.unit.test_sdk_file_selection import _preview

    preview = _preview(
        (_SCOPE, "lib.parcel::Parcel::add_once"),
        (_BASE, "lib.rules::RuleBook::add_policy"),
        ("lib/other.ts", "other"),
    )
    assert not shortlist(_QUERY, "code-parcel", preview)
    files = {_SCOPE: _REGISTER, _BASE: _SHARED, "lib/other.ts": "\n"}
    _check(files, _QUERY, (), links=())
    _check({**files, _RUN: _READER}, _QUERY, (_SCOPE, _RUN), links=())


@pytest.mark.parametrize(("count", "letter"), [(10, "x"), (5, "α")])
def test_budget_is_in_bytes_before_a_callback_read(count: int, letter: str) -> None:
    files = {**_FILES, **{f"lib/extra{i}.py": "#" + letter * 110_000 + "\n" for i in range(count)}}
    catalog = _catalog(files, links=())
    assert catalog.source_paths
    read = Mock(return_value=files)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    eager = catalog.with_sources(files, expected_commit=_REV)
    assert deferred and eager
    for query in (
        _QUERY,
        _REPORT + "Where is the local hook registered and where is the order decided?",
    ):
        assert not deferred.shortlist(query, expected_commit=_REV)
        assert not catalog.source_paths_for(query, expected_commit=_REV)
        assert not eager.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


@pytest.mark.parametrize(
    "second",
    [
        "where is the invocation order selected",
        "where does the hook run first",
        "where is the order reversed",
        "where is their order configured",
        "where is the order selected",
        "where is the order of add_once and add_policy decided",
    ],
)
def test_unsupported_dispatch_question_cannot_request_a_live_pair(second: str) -> None:
    query = _REPORT + f"Where is the local hook registered and {second}?"
    catalog = _catalog(_FILES, links=())
    read = Mock(return_value=_FILES)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred and not deferred.shortlist(query, expected_commit=_REV)
    read.assert_not_called()
    assert not catalog.source_paths_for(query, expected_commit=_REV)


def test_a_class_can_hide_the_forwarding_decorator() -> None:
    shared = "def configure(fn): return fn\n" + _SHARED.replace(
        "    def add_policy",
        "    configure = lambda fn: lambda self, cb: cb\n    @configure\n    def add_policy",
    )
    _check({**_FILES, _BASE: shared}, _QUERY, (), links=())


@pytest.mark.parametrize("binding", ["RuleBook", "Router"])
def test_a_computed_attribute_can_replace_a_writer(binding: str) -> None:
    code = _READER + f'\nname = "add_policy"\nsetattr({binding}, name, lambda self, cb: cb)\n'
    _check({**_FILES, _RUN: code}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("add_policy hook", "add_policy").replace("the local hook", "add_once"),
        _QUERY.replace("runs last", "will be invoked last"),
    ],
)
def test_asking_for_order_does_not_require_naming_the_callback_type(query: str) -> None:
    catalog = _catalog(_FILES, links=())
    assert not catalog.shortlist(query, expected_commit=_REV)
    _check(_FILES, query, (_SCOPE, _RUN), links=())


def test_unused_members_do_not_trigger_repeated_class_scans() -> None:
    import ast
    from unittest.mock import patch

    from loom import file_dispatch
    from loom.file_validators import _bindings

    extra = "".join(f"    def with_{i}(self, cb): print(cb); return cb\n" for i in range(64))
    files = {**_FILES, _BASE: _SHARED + extra}
    catalog = _catalog(files, links=())
    with patch.object(file_dispatch, "_bindings", wraps=_bindings) as scan:
        trees: dict[str, ast.Module] = {}
        assert len(file_dispatch.sites(catalog, files, trees)) == 1
    visits = [
        c.args[0]
        for c in scan.call_args_list
        if isinstance(c.args[0], ast.ClassDef) and c.args[0].name == "RuleBook"
    ]
    assert len(visits) == 1


def test_order_processing_is_not_callback_order() -> None:
    query = "Where are add_once and add_policy registered for order processing?"
    catalog = _catalog(_FILES, links=())
    assert catalog.shortlist(query, expected_commit=_REV) == (_SCOPE, _BASE)
    eager = catalog.with_sources(_FILES, expected_commit=_REV)
    assert eager and eager.shortlist(query, expected_commit=_REV) == (_SCOPE, _BASE)


@pytest.mark.parametrize("detail", ["for an order of physical goods", "on the order"])
def test_sales_order_registration_needs_only_the_declarations(detail: str) -> None:
    files = {
        path: text.replace("add_once", "order_placed").replace("add_policy", "order_paid")
        for path, text in _FILES.items()
    }
    query = f"Where are order_placed and order_paid registered {detail}?"
    catalog = _catalog(files, links=())
    assert catalog.shortlist(query, expected_commit=_REV) == (_SCOPE, _BASE)
    assert not catalog.source_paths_for(query, expected_commit=_REV)


def test_the_reader_can_mask_a_parameter_type() -> None:
    code = _READER.replace(
        "class Router(RuleBook):",
        "class Other:\n    filters=[str.upper]\nclass Router(RuleBook):\n    Parcel=Other",
    )
    _check({**_FILES, _RUN: code}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "parent",
    [
        "    def __getattribute__(self, name):\n        return []",
        "    @property\n    def filters(self): return []",
    ],
)
def test_inherited_access_can_override_a_callback_list(parent: str) -> None:
    writer = _REGISTER.replace(
        "class Parcel:", "class Holder:\n" + parent + "\nclass Parcel(Holder):"
    )
    _check({**_FILES, _SCOPE: writer}, _QUERY, (), links=())


@pytest.mark.parametrize("jump", ["if True: return", "if ready(): raise RuntimeError()", "yield 1"])
def test_the_initializer_can_fail_to_create_the_list(jump: str) -> None:
    base = _SHARED.replace("self.policies = []", jump + "\n        self.policies = []")
    _check({**_FILES, _BASE: base}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "parent",
    [
        "    def __init__(self):\n        key='add_policy'\n        setattr(self, key, lambda *args: args[-1])",
        "    def __init__(self):\n        self.prepare = lambda *args: args[-1]",
        "    def __init__(self):\n        self.add_policy = lambda cb: cb",
        "    def __init__(self): self.__dict__ = {'prepare': lambda parcel, label: label}",
        "    def __init__(self): self.__class__ = Config",
        "    @property\n    def policies(self):return []\n    @policies.setter\n    def policies(self, value): pass",
    ],
)
def test_inherited_writes_can_mask_the_shared_list_or_an_operation(parent: str) -> None:
    base = _SHARED.replace(
        "class RuleBook:", "class Config:\n" + parent + "\nclass RuleBook(Config):"
    ).replace("self.policies = []", "super().__init__()\n        self.policies = []")
    _check({**_FILES, _BASE: base}, _QUERY, (), links=())


def test_harmless_base_class_can_initialize_a_separate_field() -> None:
    base = _SHARED.replace(
        "class RuleBook:",
        "class Config:\n    def __init__(self): self.version = 1\nclass RuleBook(Config):",
    ).replace("self.policies = []", "super().__init__()\n        self.policies = []")
    _check({**_FILES, _BASE: base}, _QUERY, (_SCOPE, _RUN), links=())


def test_replacing_attribute_access_can_hide_callbacks() -> None:
    base = _SHARED + (
        "\nRuleBook.__getattribute__ = lambda self, name: "
        "[] if name == 'policies' else object.__getattribute__(self, name)\n"
    )
    _check({**_FILES, _BASE: base}, _QUERY, (), links=())


def test_a_module_can_replace_the_imported_base_before_the_reader_is_declared() -> None:
    patch = "from . import rules\nclass Other:\n    policies = []\nrules.RuleBook = Other\n"
    _check({**_FILES, _RUN: patch + _READER}, _QUERY, (), links=())


@pytest.mark.parametrize(
    "write",
    ["parcel.add_once = lambda cb: cb", "setattr(parcel, 'add_once', lambda cb: cb)"],
)
def test_a_module_can_replace_a_free_registration(write: str) -> None:
    reader = _KEYED[_RUN] + f"\nfrom . import parcel\n{write}\n"
    _check({**_KEYED, _RUN: reader}, _GROUP + _ORDER, (), links=())


@pytest.mark.parametrize(
    ("path", "before", "write"),
    [
        (_BASE, "class RuleBook", "globals()['configure'] = lambda fn: lambda self, cb: cb"),
        (_BASE, "class RuleBook", "types.cast = lambda t, fn: lambda self, cb: cb"),
        (_BASE, "from functools", "import functools\nfunctools.update_wrapper = replacement"),
        (_CONTEXT, "from contextvars", "import contextvars\ncontextvars.ContextVar = other"),
        (_RUN, "from itertools", "import itertools\nitertools.chain = lambda seq, default: seq"),
    ],
)
def test_changes_to_a_decorator_or_import_invalidate_the_dispatch(
    path: str, before: str, write: str
) -> None:
    text = _KEYED[path].replace(before, write + "\n" + before)
    _check({**_KEYED, path: text}, _GROUP + _ORDER, (), links=())


def test_an_unrelated_instance_attribute_does_not_replace_a_free_registration() -> None:
    extra = "class Data:\n    def __init__(self): self.add_once = None\n"
    _check({**_KEYED, "lib/data.py": extra}, _GROUP + _ORDER, (_SCOPE, _RUN), links=())
