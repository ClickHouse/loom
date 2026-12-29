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
