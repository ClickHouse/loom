"""Locate the caller that groups operations and the callable that reports their failures."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_CALLER = """from dispatch.batch import Bundle

class Board:
    def __init__(self, jobs):
        self.jobs = self.prepare(jobs, ordered=True)

    @property
    def run(self):
        return Bundle(*self.jobs)
"""
_TARGET = """class Bundle(Worker):
    def __init__(self, *tasks):
        self.queue = tuple(tasks)

    def __call__(self, parcel):
        issues: list = []
        extra: dict = {}
        for job in self.queue:
            try:
                job(parcel)
            except Rejected as cause:
                extra.update(cause.details)
                if isinstance(cause.reasons, dict):
                    issues.append(cause.reasons)
                else:
                    issues.extend(cause.reasons)
        if issues:
            raise Rejected(issues, **extra)
        return parcel
"""
_PATHS = ("src/dispatch/board.py", "src/dispatch/batch.py")
_LINKS = ((0, 2, 1, 0),)
_QUERY = (
    "I gave multiple jobs to the Board. "
    "Could you show where it chains them together and where the Bundle worker "
    "combines their errors into a single exception?"
)


def _check(
    caller: str = _CALLER, target: str = _TARGET, query: str = _QUERY, *, match: bool = False
) -> None:
    sources = dict(zip(_PATHS, (caller, target), strict=True))
    catalog = _catalog(sources, _LINKS)
    assert not catalog.shortlist(query, expected_commit=_REV)
    eager = catalog.with_sources(sources, expected_commit=_REV)
    read = Mock(return_value=sources)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    for local in (eager, lazy):
        assert local.shortlist(query, expected_commit=_REV) == (_PATHS if match else ())
    if match:
        assert catalog.source_paths_for(query, expected_commit=_REV) == _PATHS
        read.assert_called_once_with(_REV, _PATHS)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "We passed several jobs to a Board. Where does it wire them up and where does Bundle collect their failures into one error?",
        "Where does Board group its jobs and where does Bundle aggregate exceptions into a single error?",
    ],
)
def test_a_property_can_construct_the_callable(query: str) -> None:
    _check(query=query, match=True)


def test_a_method_can_forward_a_sequence_to_a_callable_with_a_different_exception() -> None:
    caller = """from .batch import Chain

class Channel:
    def __init__(self, readers):
        self.readers = readers

    def build(self):
        return Chain(self.readers)
"""
    target = """class Chain:
    def __init__(self, items):
        self.items = items

    def __call__(self):
        errors = []
        for read in self.items:
            try:
                read()
            except OSError as failure:
                errors.append(failure)
        if errors:
            raise BatchError(errors)
"""
    _check(
        caller,
        target,
        "I supplied two readers to Channel. Where does Channel combine the readers and where does Chain gather errors into one exception?",
        match=True,
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("from dispatch.batch", "from dispatch.other"),
        ("class Board:", "property = replace\nclass Board:"),
        ("class Board:", "class Board:\n    property = replace"),
        ("@property", "@replace"),
        ("@property", "@property\n    @replace"),
        ("def run(self)", "def run(self, Bundle)"),
        ("self.prepare(jobs, ordered=True)", "[]"),
        ("self.jobs =", "self.other ="),
        ("ordered=True)", "ordered=True)\n        self.jobs = []"),
        ("ordered=True)", "ordered=True)\n        self.jobs.clear()"),
        ("*self.jobs", "self.jobs"),
        ("*self.jobs", "*self.files"),
        ("*self.jobs", "*other.jobs"),
        ("return Bundle(*self.jobs)", "return None  # Bundle(*self.jobs)"),
    ],
)
def test_the_reported_inputs_must_reach_the_imported_constructor(before: str, after: str) -> None:
    _check(caller=_CALLER.replace(before, after))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("(Worker)", "(Helper)"),
        ("*tasks", "tasks"),
        ("tuple(tasks)", "tuple(other)"),
        ("class Bundle", "tuple = ignore\nclass Bundle"),
        ("self.queue:", "self.archive:"),
        ("job(parcel)", "send(parcel)"),
        ("job(parcel)", "job = send\n                job(parcel)"),
        ("issues: list = []", "issues = previous"),
        ("issues.append(cause.reasons)", "issues.append(other.reasons)"),
        ("issues.extend", "others.extend"),
        ("extra.update(cause.details)", "issues.clear()"),
        ("extra.update(cause.details)", "extra.update(other.details)"),
        ("**extra", "**other"),
        ("extra: dict = {}", "extra = issues"),
        ("if issues:", "if not issues:"),
        ("if issues:", "issues = []\n        if issues:"),
        ("raise Rejected(issues", "raise Rejected(other"),
        ("raise Rejected(issues", "return Rejected(issues"),
        ("def __call__", "@decorate\n    def __call__"),
        ("def __call__", "def report"),
    ],
)
def test_the_same_operations_and_failures_must_reach_the_raise(before: str, after: str) -> None:
    _check(target=_TARGET.replace(before, after))


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("jobs", "messages"),
        ("Board", "Screen"),
        ("Bundle", "Group"),
        ("worker", "helper"),
        ("chains", "discards"),
        ("chains", "never chains"),
        ("combines", "logs"),
        ("combines", "does not combine"),
        ("errors", "results"),
        ("single exception?", "single exception and retries?"),
    ],
)
def test_an_unrelated_request_cannot_borrow_the_pair(before: str, after: str) -> None:
    _check(query=_QUERY.replace(before, after))


def test_no_source_read_without_the_constructor_link() -> None:
    sources = dict(zip(_PATHS, (_CALLER, _TARGET), strict=True))
    catalog = _catalog(sources, ())
    reader = Mock(return_value=sources)
    lazy = catalog.defer_sources(reader, expected_commit=_REV)
    assert lazy and not lazy.shortlist(_QUERY, expected_commit=_REV)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "assignment",
    [
        "self.jobs = backup\n        self.backup = jobs",
        "from .defaults import jobs\n        self.jobs = jobs",
        "self.jobs = jobs\n        jobs.clear()",
        "self.jobs = jobs\n        del jobs[:]",
        "self.jobs = jobs\n        jobs[0] = replacement",
        "self.jobs = jobs\n        reset(jobs)",
        "self.jobs = jobs\n        setattr(self, 'jobs', [])",
        "self.jobs = jobs\n        alias = self\n        alias.jobs.clear()",
        "self.jobs = jobs\n        self.__dict__['jobs'] = []",
        "self.jobs = jobs\n        self.__setattr__('jobs', [])",
        "self.jobs = jobs\n        self.__getattribute__('jobs').clear()",
        "self.jobs = jobs\n        super().__setattr__('jobs', [])",
        "items = jobs\n        items.clear()\n        self.jobs = jobs",
    ],
)
def test_the_supplied_collection_must_reach_the_group(assignment: str) -> None:
    caller = _CALLER.replace("self, jobs", "self, jobs, backup").replace(
        "self.jobs = self.prepare(jobs, ordered=True)", assignment
    )
    _check(caller=caller)


@pytest.mark.parametrize("name", ["list", "tuple"])
def test_builtin_collection_conversion_cannot_be_shadowed(name: str) -> None:
    caller = _CALLER.replace("self.prepare(jobs, ordered=True)", f"{name}(jobs)")
    _check(caller=caller, match=True)
    _check(caller=f"{name} = lambda _: []\n" + caller)
    _check(caller=caller.replace("self, jobs", f"self, jobs, {name}"))


@pytest.mark.parametrize("annotation", ["", ": list"])
def test_a_processor_may_keep_the_original_alongside_the_normalized_collection(
    annotation: str,
) -> None:
    caller = _CALLER.replace("self, jobs", "self, task").replace(
        "self.jobs = self.prepare(jobs,",
        f"self.task{annotation} = task\n        self.jobs = self.prepare(task,",
    )
    _check(caller=caller, match=True)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Type parameter syntax")
@pytest.mark.parametrize(
    ("site", "shadow"),
    [
        ("class Bundle", "tuple"),
        ("def __init__", "tuple"),
        ("def __call__", "isinstance"),
        ("class Bundle", "dict"),
        ("class Bundle", "Rejected"),
        ("def __call__", "Rejected"),
    ],
)
def test_receiver_type_parameters_may_shadow_builtins(site: str, shadow: str) -> None:
    _check(target=_TARGET.replace(site, f"{site}[Other]"), match=True)
    _check(target=_TARGET.replace(site, f"{site}[{shadow}]"))


@pytest.mark.parametrize("argument", ["jobs", "list(jobs)", "tuple(jobs)"])
def test_spreading_a_keyword_mapping_would_invoke_the_keys(argument: str) -> None:
    caller = _CALLER.replace("self, jobs", "self, **jobs").replace(
        "self.prepare(jobs, ordered=True)", argument
    )
    _check(caller=caller)


def test_a_keyword_mapping_named_for_the_collection_cannot_be_replaced_by_a_default() -> None:
    caller = _CALLER.replace("self, jobs", "self, backup=(), **jobs").replace(
        "self.prepare(jobs, ordered=True)", "backup\n        self.discarded = jobs"
    )
    _check(caller=caller)


def test_an_instance_attribute_can_hide_the_method_that_groups_the_operations() -> None:
    caller = _CALLER.replace("    @property\n", "")
    _check(caller=caller, match=True)
    _check(
        caller=caller.replace(
            "self.prepare(jobs, ordered=True)", "jobs\n        self.run = lambda: None"
        )
    )
