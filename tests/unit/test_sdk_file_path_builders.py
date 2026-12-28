"""Only the caller joins a usable base directory with a field on its owner."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_CALLER = "lib/storage.py"
_TARGET = "lib/config.py"
_LINKS = ((0, 1, 1, 0),)
_FILES = {
    _CALLER: """import os
from .config import roots

class Queue:
    def default_cache_dir(self):
        root, local = roots(self.region)
        if root is None:
            return os.path.join(local, "cache")
        return os.path.join(root, "jobs", f"{self.label}-cache")
""",
    _TARGET: """def roots(region):
    local = region.location
    if region.mounted:
        return region.root, local
    return None, local
""",
    "lib/notes.py": "def describe_cache(): pass\n",
}
_QUERY = "Where does the queue build its default cache directory using the root and its label?"


@pytest.mark.parametrize(
    "question",
    [
        _QUERY,
        "With a root, where is the default cache folder constructed from that root and the queue label?",
        "Which method assembles the default cache path from the root and the queue's label?",
        "Our queue uses a different cache path. Given a root, where does the queue construct the default cache folder from the root and its label?",
    ],
)
def test_only_the_method_that_joins_the_path_is_requested(question: str) -> None:
    _check(_FILES, question, (_CALLER,), links=_LINKS)


def test_path_components_and_the_instance_field_can_be_separate() -> None:
    caller = (
        _FILES[_CALLER]
        .replace("default_cache_dir", "auto_select_cache_path")
        .replace("root,", "prefix,")
        .replace("if root", "if prefix")
        .replace('f"{self.label}-cache"', 'self.label, "cache"')
    )
    files = {**_FILES, _CALLER: caller}
    question = "Where does the queue build its default cache folder from the installation prefix and its label?"
    _check(files, question, (_CALLER,), links=_LINKS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if root is None", "if root is not None"),
        ("if root is None", "if not root"),
        ("if root is None", "if local is None"),
        ("if root is None", "root = other\n        if root is None"),
        ("root, local =", "local, root ="),
        ("roots(self.region)", "roots(other.region)"),
        ("roots(self.region)", "roots(self.zone)"),
        ("roots(self.region)", "elsewhere(self.region)"),
        ('join(local, "cache")', 'join(root, "cache")'),
        ('join(local, "cache")', 'join(local, "reports")'),
        ('join(root, "jobs"', 'join(local, "jobs"'),
        ('join(root, "jobs"', 'join("jobs", root'),
        ('"jobs"', '"/absolute"'),
        ('"jobs"', "extra"),
        ("self.label", "self.name"),
        ("self.label", "other.label"),
        ("self.label", "self.label!r"),
        ("self.label", "self.label}{extra"),
        ("}-cache", "}-archive"),
        ("os.path.join", "os.path.split"),
        ("from .config", "from .remote"),
        ("from .config", "from ..config"),
        ("import os", "from elsewhere import os"),
        ("class Queue", "roots = other\nclass Queue"),
        ("class Queue", "os = other\nclass Queue"),
        ("class Queue", "os.path.join = other\nclass Queue"),
        ("class Queue", "@decorate\nclass Queue"),
        ("class Queue", "class Worker"),
        ("def default_cache_dir", "def custom_cache_dir"),
        ("def default_cache_dir", "@decorate\n    def default_cache_dir"),
        ("def default_cache_dir", "def default_reports_dir"),
    ],
)
def test_both_join_calls_must_match_their_respective_tuple_items(old: str, new: str) -> None:
    assert old in _FILES[_CALLER]
    files = {**_FILES, _CALLER: _FILES[_CALLER].replace(old, new)}
    _check(files, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("def roots", "@decorate\ndef roots"),
        ("return None, local", "return local, None"),
        ("return None, local", "return None"),
        ("return None, local", "yield None, local"),
        ("return region.root, local", "return region.root"),
        ("return region.root, local", "return region.root, other"),
        ("return region.root, local", "return local, local"),
        ("return region.root, local", "return None, local"),
        ("if region.mounted:", "if False:"),
        ("if region.mounted:", "if 1 == 1:"),
        ("if region.mounted:", "if (yield region.mounted) == 1:"),
        ("if region.mounted:", "if region in ():"),
        ("if region.mounted:", "if 1 == 0 == region.mounted:"),
        ("if region.mounted:", "if (local := region.root):"),
        ("local = region.location", "local = region.location,"),
        (
            "local = region.location",
            "if region.mounted:\n        config = region.config\n    local = config.location",
        ),
        (
            "local = region.location",
            "if region.mounted:\n        config = region.config\n    local = locate(config)",
        ),
        ("if region.mounted:", "if 0 == 1:"),
        (
            "local = region.location\n    if region.mounted:",
            "if region.mounted:\n        local = region.location",
        ),
        ("return None, local", "local = False\n    return None, local"),
        ("local = region.location", "local = False"),
        ("return region.root, local", "return undefined_root, local"),
        ("return None, local", "else:\n        return region.other, local\n    return None, local"),
        ("if region.mounted:", "return None, local\n    if region.mounted:"),
    ],
)
def test_an_imported_name_does_not_establish_an_optional_root(old: str, new: str) -> None:
    assert old in _FILES[_TARGET]
    _check({**_FILES, _TARGET: _FILES[_TARGET].replace(old, new)}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("queue", "worker"),
        _QUERY.replace("root", "base"),
        _QUERY.replace("root", "local"),
        _QUERY.replace("label", "region"),
        _QUERY.replace("label", "name"),
        _QUERY.replace("its label", "the worker label"),
        _QUERY.replace("cache", "reports"),
        _QUERY.replace("using", "without"),
        _QUERY.replace("the root", "a missing root"),
        _QUERY.replace("?", " and the account id?"),
        _QUERY.replace("?", " in another package?"),
        _QUERY.replace("?", " and where is the helper?"),
        _QUERY + " Show its tests.",
        "Given a prefix, " + _QUERY.lower(),
        "My worker uses a different cache path. " + _QUERY,
        "My queue uses a different archive path. " + _QUERY,
        "My queue uses a different cache path in the legacy branch. " + _QUERY,
        "Locate the package first. " + _QUERY,
    ],
)
def test_other_owners_inputs_and_scopes_stay_open(query: str) -> None:
    _check(_FILES, query, (), links=_LINKS)


@pytest.mark.parametrize("links", [(), ((1, 0, 0, 1),)])
def test_a_missing_or_reversed_link_needs_no_read(
    links: tuple[tuple[int, int, int, int], ...],
) -> None:
    catalog = _catalog(_FILES, links)
    read = Mock(return_value=_FILES)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred
    assert not deferred.shortlist(_QUERY, expected_commit=_REV)
    read.assert_not_called()


def test_a_matching_filename_cannot_override_a_different_guard() -> None:
    caller = "lib/queue.py"
    files = {
        caller if p == _CALLER else p: text.replace("if root is None", "if root is not None")
        for p, text in _FILES.items()
    }
    catalog = _catalog(files, _LINKS)
    assert catalog.shortlist(_QUERY, expected_commit=_REV) == (caller,)
    _check(files, _QUERY, (), links=_LINKS)


def test_a_report_can_compare_two_installations() -> None:
    files = {"lib/queue.py" if p == _CALLER else p: text for p, text in _FILES.items()} | {
        "lib/local/queue.py": "class Reader: pass\n"
    }
    query = (
        "Our installed queue uses a different cache folder than the working tree. "
        "With a root, which method constructs the default cache folder from this root and the queue label?"
    )
    _check(files, query, ("lib/queue.py",), links=_LINKS)


@pytest.mark.parametrize("path", [_CALLER, _TARGET])
def test_stale_declaration_bounds_cannot_confirm_a_path(path: str) -> None:
    catalog = _catalog(_FILES, _LINKS)
    changed = {**_FILES, path: "\n" + _FILES[path].removesuffix("\n")}
    local = catalog.with_sources(changed, expected_commit=_REV)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_two_matching_calls_do_not_pick_one_from_word_counts() -> None:
    files = {
        **_FILES,
        "lib/mirror.py": _FILES[_CALLER].replace("default_cache_dir", "automatic_cache_folder"),
    }
    _check(files, _QUERY, (), links=(*_LINKS, (3, 1, 1, 0)))


def test_the_checkout_can_confirm_the_file_suggested_by_its_name() -> None:
    caller = "lib/queue.py"
    files = {caller if p == _CALLER else p: text for p, text in _FILES.items()}
    _check(files, _QUERY, (caller,), links=_LINKS)


def test_two_named_declarations_keep_their_precedence_without_reading_source() -> None:
    query = "Where does Queue.default_cache_dir build the default cache directory from the root and where does lib.config.roots select that root?"
    catalog = _catalog(_FILES, _LINKS)
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    local = catalog.with_sources(_FILES, expected_commit=_REV)
    assert lazy and local
    for lookup in (catalog, lazy, local):
        assert lookup.shortlist(query, expected_commit=_REV) == (_CALLER, _TARGET)
    read.assert_not_called()


@pytest.mark.parametrize("test", ["root is None", "None is root", "root == None"])
def test_a_name_known_to_be_missing_does_not_show_a_present_root(test: str) -> None:
    source = f"""def roots(region):
    local = region.location
    root = region.root
    if {test}:
        return root, local
    return None, local
"""
    question = "Which method assembles the default cache path from the root and the queue's label?"
    _check({**_FILES, _TARGET: source}, question, (), links=_LINKS)


@pytest.mark.parametrize(
    ("assignment", "guard"),
    [
        ("root, local = None, region.location", "region.mounted"),
        ("root, local = region.root, region.location", "root in (None,)"),
        ("root, local = region.root, region.location", "root in [None]"),
    ],
)
def test_a_tuple_can_hide_a_missing_root(assignment: str, guard: str) -> None:
    src = f"""def roots(region):
    {assignment}
    if {guard}:
        return root, local
    return None, local
"""
    _check({**_FILES, _TARGET: src}, _QUERY, (), links=_LINKS)


def test_the_fallback_may_be_a_parameter_or_come_from_destructuring() -> None:
    for assignment, name in (
        ("", "region"),
        ("    root, local = region.root, region.location\n", "local"),
    ):
        source = f"""def roots(region):
{assignment}    if region.mounted:
        return region.root, {name}
    return None, {name}
"""
        _check({**_FILES, _TARGET: source}, _QUERY, (_CALLER,), links=_LINKS)


@pytest.mark.parametrize("arms,expected", [(63, (_CALLER,)), (64, ())])
def test_a_generated_branch_table_does_not_expand_the_source_index(
    arms: int, expected: tuple[str, ...]
) -> None:
    # Each if and its return count as two statements, plus setup and the fallback.
    body = "".join(f"    if region.mounted{i}: return region.root, local\n" for i in range(arms))
    source = "def roots(region):\n    local = region.location\n" + body + "    return None, local\n"
    _check({**_FILES, _TARGET: source}, _QUERY, expected, links=_LINKS)


@pytest.mark.parametrize(
    "guards",
    [
        'alias = mode\n    if mode == "remote":\n        if alias != "remote":\n            return region.root, local',
        'alias = mode\n    if mode == "remote":\n        return region.root, local\n    if alias != "remote":\n        return region.other, local',
        'if mode == "remote":\n        if mode != "remote":\n            return region.root, local',
        'if mode == "remote":\n        return region.root, local\n    if mode != "remote":\n        return region.remote, local',
        'if region.mode == "remote":\n        if region.mode == "local":\n            return region.root, local',
    ],
)
def test_repeated_checks_cannot_prove_both_return_paths(guards: str) -> None:
    helper = f"""def roots(region):
    local = region.location
    mode = str(region.mode)
    {guards}
    return None, local
"""
    _check({**_FILES, _TARGET: helper}, _QUERY, (), links=_LINKS)


def test_spacing_does_not_let_a_filename_override_the_condition() -> None:
    files = {"lib/queue.py" if p == _CALLER else p: text for p, text in _FILES.items()}
    question = _QUERY.replace(" and ", "  and ")
    _check(files, question, ("lib/queue.py",), links=_LINKS)
    files["lib/queue.py"] = files["lib/queue.py"].replace("root is None", "root is not None")
    _check(files, question, (), links=_LINKS)


@pytest.mark.parametrize("space", ["\u00a0", "\x1f", "\t", "\n"])
def test_normalization_does_not_hide_unsupported_input(space: str) -> None:
    query = _QUERY.replace("default cache", f"default{space}cache")
    catalog = _catalog(_FILES, _LINKS)
    assert not catalog.source_paths_for(query, expected_commit=_REV)
    _check(_FILES, query, (), links=_LINKS)


_COMPARE = "Our cache folder differs between the development tree and the installed queue. "
_JOIN = "When there's a root, where does the code combine it with the queue label to get the default cache directory?"


@pytest.mark.parametrize(
    "query",
    [
        _JOIN,
        _COMPARE + _JOIN,
        _JOIN.replace("there's", "there’s"),
        _JOIN.replace("When there's", "If there is").replace("combine", "merge"),
        _JOIN.replace("When there's", "Given").replace("to get", "to form"),
        _JOIN.replace("the code combine", "the queue join").replace("the queue label", "its label"),
        _COMPARE.replace(
            "the development tree and the installed queue",
            "my installed queue and a source checkout",
        )
        + _JOIN,
    ],
)
def test_an_explicit_root_can_be_the_first_join_operand(query: str) -> None:
    _check(_FILES, query, (_CALLER,), links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("the installed queue", "the installed worker"),
        ("cache folder", "archive folder"),
        ("the development tree", "tests"),
        ("When there's a root, ", ""),
        ("a root", "no root"),
        ("a root", "a prefix"),
        ("a root", "a root and a base"),
        ("the code", "the worker"),
        ("queue label", "queue region"),
        ("the queue label", "its label"),
        ("combine it", "combine the local folder"),
        ("to get", "to ignore"),
        ("directory?", "directory in a different module?"),
        ("directory?", "directory and which helper returns the root?"),
    ],
)
def test_a_join_needs_one_consistent_condition_and_owner(old: str, new: str) -> None:
    question = _COMPARE + _JOIN
    assert old in question
    _check(_FILES, question.replace(old, new), (), links=_LINKS)


def test_a_matching_owner_file_cannot_confirm_the_join() -> None:
    files = {
        "lib/queue.py" if p == _CALLER else p: text.replace("self.label", "self.user")
        for p, text in _FILES.items()
    }
    question = "Given a root, where does the code join it with the queue label to build the default cache path?"
    assert _catalog(files, _LINKS).shortlist(question, expected_commit=_REV) == ("lib/queue.py",)
    _check(files, question, (), links=_LINKS)
    _check(_FILES, _JOIN, (), links=())


@pytest.mark.parametrize("actor", ["Code", "the Code", "code"])
def test_a_class_called_code_is_still_an_explicit_owner(actor: str) -> None:
    files = {
        **_FILES,
        "lib/other.py": "class Code:\n    def join(self, root, label):\n        return root, label\n",
    }
    _check(files, _JOIN.replace("the code", actor), (), links=_LINKS)
