"""Preserve absence from a parsed component through the guarded delimiter."""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import Mock, patch

import pytest
from loom.file_catalog import FileCatalog, from_files

from tests.unit import test_sdk_file_handoffs as handoffs
from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_LOADER = "lib/reader.py"
_WRITER = "lib/destination.py"
_VALUES = """from typing import NamedTuple

class Fields(NamedTuple):
    path: str
    fragment: str | None

def parse_address(fragment):
    end = None if fragment is None else escape(fragment)
    return Fields("/", end)
"""
_RENDER = """from .reader import parse_address

class Destination:
    def __init__(self, name):
        self.parts = parse_address(name)

    @property
    def raw(self):
        path = self.parts.path or "/"
        if self.parts.fragment is not None:
            path += "#" + self.parts.fragment
        return path.encode("ascii")
"""
_FROM_OPTIONS = _VALUES.replace(
    "def parse_address(fragment):",
    "def parse_address(path, **opts):\n"
    "    defaults = {'fragment': None}\n"
    "    fragment = opts.get('fragment', defaults['fragment'])",
)
_FORWARD = _RENDER.replace("self, name", "self, name, **options").replace(
    "parse_address(name)", "parse_address(name, **options)"
)
_FILES = {_WRITER: _RENDER, _LOADER: _VALUES}
_LINKS = ((0, 1, 1, 1),)
_EXPECT = (_LOADER, _WRITER)
_REPORT = "A trailing hash sign remains in the URL with no values. "
_PARSE = "How does the parser distinguish an empty fragment from a missing one"
_USE = "where does that difference affect the bytes returned for the URL"
_QUERY = _REPORT + _PARSE + ", and " + _USE + "?"


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _QUERY.replace("missing one", "omitted fragment"),
        _QUERY.replace("distinguish", "tell").replace("the parser", "parsing"),
        _QUERY.replace("hash sign", "number sign"),
        "With no parameters I see a hash sign at the end of my URL. "
        + _PARSE
        + " and "
        + _USE
        + "?",
    ],
)
def test_the_constructor_links_two_different_operations(query: str) -> None:
    _check(_FILES, query, _EXPECT, links=_LINKS)


def test_the_wire_question_can_come_first() -> None:
    _check(_FILES, _REPORT + _USE + " and " + _PARSE + "?", _EXPECT[::-1], links=_LINKS)


def test_a_keyword_result_can_keep_the_optional_part() -> None:
    sources = {
        _WRITER: _RENDER.replace("fragment", "query").replace("#", "?"),
        _LOADER: _VALUES.replace("fragment", "query").replace(
            'Fields("/", end)', 'Fields(path="/",query=end)'
        ),
    }
    query = _QUERY.replace("hash sign", "question mark").replace("fragment", "query")
    _check(sources, query, _EXPECT, links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("self.parts = parse_address(name)", "self.parts = parse_address(other)"),
        ("self.parts = parse_address(name)", "self.parts = parse_address(name, strict=True)"),
        ("self.parts = parse_address(name)", "self.other = parse_address(name)"),
        ("from .reader", "from .other"),
        ("class Destination", "parse_address=lambda s:s\nclass Destination"),
        ("class Destination", "@wrap\nclass Destination"),
        (
            "self.parts = parse_address(name)",
            "self.parts = parse_address(name)\n        self.parts = other",
        ),
        (
            "self.parts = parse_address(name)",
            "parse_address: object\n        self.parts = parse_address(name)",
        ),
        (
            "def parse_address(fragment):",
            "def parse_address(fragment):\n    return Fields('/', None)",
        ),
        ("def parse_address(fragment):", "def parse_address(url):\n    fragment = ''"),
        ("return Fields", "yield None\n    return Fields"),
        ("def raw(self)", "def raw(self, extra)"),
        ("@property", "@wrap"),
        ("if self.parts.fragment is not None", "if self.parts.fragment"),
        ("if self.parts.fragment is not None", "if self.parts.fragment is None"),
        ("if self.parts.fragment", "if self.parts.query"),
        ("self.parts.path", "self.other.path"),
        ('"#" + self.parts.fragment', '"?" + self.parts.fragment'),
        ('"#" + self.parts.fragment', '"#" + self.parts.path'),
        ("path +=", "other +="),
        ("return path.encode", "return name.encode"),
        ("return path.encode", "return path.decode"),
        ("end = None if", 'end = "" if'),
        ("if fragment is None", "if not fragment"),
        ("escape(fragment)", "escape(name)"),
        ('Fields("/", end)', "Fields(end, None)"),
        ("def parse_address", "@wrap\ndef parse_address"),
        ("return Fields", "end=None\n    return Fields"),
        ("    fragment: str", "    query: str"),
    ],
)
def test_the_component_must_survive_each_step(old: str, new: str) -> None:
    assert old in _VALUES + _RENDER
    sources = {k: v.replace(old, new) for k, v in _FILES.items()}
    _check(sources, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("fragment", "query"),
        _QUERY.replace("missing one", "missing query"),
        _QUERY.replace("hash sign", "question mark"),
        _QUERY.replace("returned for the URL", "returned for the path"),
        _QUERY.replace("empty", "invalid"),
        _QUERY.replace("URL?", "URL in another module?"),
        _QUERY.replace("URL?", "URL and what logs the URL?"),
    ],
)
def test_the_report_and_both_requests_must_agree(query: str) -> None:
    _check(_FILES, query, (), links=_LINKS)


def test_an_absent_or_ambiguous_call_never_loads_text() -> None:
    duplicate = {**_FILES, "lib/duplicate.py": _VALUES}
    for sources, links in ((_FILES, ()), (_FILES, ((1, 1, 0, 1),)), (duplicate, _LINKS)):
        catalog = _catalog(sources, links)
        read = Mock(side_effect=AssertionError)
        lazy = catalog.defer_sources(read, expected_commit=_REV)
        assert lazy and not lazy.shortlist(_QUERY, expected_commit=_REV)
        read.assert_not_called()


@pytest.mark.parametrize("path", [_LOADER, _WRITER])
def test_stale_bounds_do_not_confirm_the_transfer(path: str) -> None:
    catalog = _catalog(_FILES, _LINKS)
    changed = {**_FILES, path: "\n" + _FILES[path].removesuffix("\n")}
    local = catalog.with_sources(changed, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_conditional_constructor_can_pass_only_the_original_arguments() -> None:
    read = _VALUES.replace(
        "def parse_address(fragment):",
        "def parse_address(text, **opts):\n"
        "    source = {'fragment': text.partition('#')[2] if '#' in text else None}\n"
        "    fragment = opts.get('fragment', source['fragment'])",
    )
    write = _RENDER.replace("self, name", "self, name, **options").replace(
        "self.parts = parse_address(name)",
        "if isinstance(name, str):\n            self.parts = parse_address(name, **options)",
    )
    sources = {_WRITER: write, _LOADER: read}
    _check(sources, _QUERY, _EXPECT, links=_LINKS)
    # A copy constructor does not change the parse path for strings.
    copy = write.replace(
        "**options)\n\n", "**options)\n        else:\n            self.parts = name.parts\n\n"
    )
    assert "name.parts" in copy
    _check({_WRITER: copy, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)
    for path, step, new in (
        (_WRITER, "if isinstance", "options = {}\n        if isinstance"),
        (_LOADER, "fragment = opts.", "opts = {}\n    fragment = opts."),
        (_LOADER, "fragment = opts.", "source = {}\n    fragment = opts."),
    ):
        _check({**sources, path: sources[path].replace(step, new)}, _QUERY, (), links=_LINKS)
    _check(
        {**sources, _LOADER: read.replace("source['fragment']", "source['query']")},
        _QUERY,
        (),
        links=_LINKS,
    )
    _check(
        {**sources, _WRITER: write.replace("name, **options)\n", "name, **other)\n")},
        _QUERY,
        (),
        links=_LINKS,
    )


def test_nested_globals_cannot_supply_a_parser_or_constructor() -> None:
    for path, name in ((_WRITER, "parse_address"), (_LOADER, "Fields")):
        source = _FILES[path] + f"\nclass Other:\n    global {name}\n    {name} = other\n"
        _check({**_FILES, path: source}, _QUERY, (), links=_LINKS)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax")
def test_a_type_parameter_can_shadow_the_imported_parser() -> None:
    source = _RENDER.replace("class Destination", "class Destination[parse_address]")
    _check({**_FILES, _WRITER: source}, _QUERY, (), links=_LINKS)


def test_starred_arguments_can_move_the_component_to_another_field() -> None:
    source = _VALUES.replace(
        "fragment: str | None", "fragment: str | None\n    query: str | None"
    ).replace('return Fields("/", end)', 'base = ("/", None)\n    return Fields(*base, end)')
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("name", ["__init__", "raw"])
def test_a_replaced_method_cannot_supply_either_step(name: str) -> None:
    source = _RENDER + f"\nDestination.{name} = other\n"
    _check({**_FILES, _WRITER: source}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "file,change",
    [
        (0, {"kind": "fixture"}),
        (0, {"qualified_name": "lib.other::Destination::__init__"}),
        (1, {"qualified_name": "lib.other::parse_address"}),
    ],
)
def test_both_ends_of_the_call_must_match_before_reading(file: int, change: dict[str, str]) -> None:
    def changed(
        org: str, namespace: str, payload: dict[str, Any], *, include_links: bool
    ) -> FileCatalog | None:
        payload["files"][file]["declarations"][1].update(change)
        return from_files(org, namespace, payload, include_links=include_links)

    with patch.object(handoffs, "from_files", side_effect=changed):
        catalog = _catalog(_FILES, _LINKS)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_REV)
    reader = Mock(side_effect=AssertionError)
    deferred = catalog.defer_sources(reader, expected_commit=_REV)
    assert deferred and not deferred.shortlist(_QUERY, expected_commit=_REV)
    reader.assert_not_called()
    local = catalog.with_sources(_FILES, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_conditional_field_can_change_the_position_of_the_component() -> None:
    source = _VALUES.replace("import NamedTuple", "import NamedTuple, TYPE_CHECKING").replace(
        "    fragment: str | None",
        """    if TYPE_CHECKING:
        query: ParsedQuery | None
    else:
        query: str | None
    fragment: str | None = None""",
    )
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_a_parenthesized_annotation_declares_no_field() -> None:
    source = _VALUES.replace(
        "fragment: str | None", "(fragment): str | None\n    query: str | None"
    )
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_a_required_slot_cannot_be_left_unfilled() -> None:
    source = _VALUES.replace('Fields("/", end)', "Fields(fragment=end)")
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("guard", ["if not fragment", "if fragment is None"])
def test_an_early_parser_return_can_collapse_empty_and_missing(guard: str) -> None:
    source = _VALUES.replace("    end =", f'    {guard}: return Fields("/", None)\n    end =')
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "args", ["path, fragment=None", "path, *, fragment=None", "path, /, fragment=None"]
)
def test_the_single_constructor_argument_must_reach_the_component(args: str) -> None:
    source = _VALUES.replace("parse_address(fragment)", f"parse_address({args})")
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_an_early_constructor_return_can_skip_the_parser() -> None:
    source = _RENDER.replace(
        "        self.parts =", "        if not name: return\n        self.parts ="
    )
    _check({**_FILES, _WRITER: source}, _QUERY, (), links=_LINKS)


def test_a_constant_mapping_cannot_supply_an_unsent_option() -> None:
    source = _FROM_OPTIONS
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)
    writer = _FORWARD
    _check({_WRITER: writer, _LOADER: source}, _QUERY, _EXPECT, links=_LINKS)
    captured = writer.replace("name, **options):", "name, fragment=None, **options):")
    _check({_WRITER: captured, _LOADER: source}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "mutation",
    [
        "options.pop('fragment', None)",
        "dict.pop(options, 'fragment', None)",
        "dict.update(options, fragment=None)",
        "dict.__setitem__(options, 'fragment', None)",
        "dict.clear(options)",
        "options.clear()",
        "cfg = options; cfg.pop('fragment', None)",
        "options['fragment'] = None",
        "options.update(fragment=None)",
        "del options['fragment']",
        "if options: raise TypeError('unexpected options')",
        "if len(options) > 0: raise TypeError('unexpected options')",
        "assert not options",
        "if 'fragment' in options: assert False",
        "for key in options: raise TypeError(key)",
        "for key in options: assert False",
        "for key, value in options.items(): raise TypeError(key)",
        "options.setdefault('fragment', '')",
    ],
)
def test_the_call_and_the_parser_must_keep_the_supplied_option(mutation: str) -> None:
    read = _FROM_OPTIONS
    writer = _FORWARD
    changed = writer.replace("self.parts =", mutation + "\n        self.parts =")
    _check({_WRITER: changed, _LOADER: read}, _QUERY, (), links=_LINKS)
    before = read.replace(
        "fragment = opts.", mutation.replace("options", "opts") + "\n    fragment = opts."
    )
    _check({_WRITER: writer, _LOADER: before}, _QUERY, (), links=_LINKS)


def test_a_positional_component_can_share_the_constructor_parameter_name() -> None:
    writer = _RENDER.replace("self, name", "self, fragment, **options").replace(
        "parse_address(name)", "parse_address(fragment, **options)"
    )
    source = _VALUES.replace("parse_address(fragment)", "parse_address(fragment, **opts)")
    _check({_WRITER: writer, _LOADER: source}, _QUERY, _EXPECT, links=_LINKS)


def test_the_parser_name_must_not_be_mangled_by_the_calling_class() -> None:
    sources = {k: v.replace("parse_address", "__parse_address") for k, v in _FILES.items()}
    sources[_WRITER] += "\n_Destination__parse_address = lambda arg: __parse_address(None)\n"
    _check(sources, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("field", ["path", "fragment"])
def test_replacing_a_named_tuple_field_invalidates_the_result(field: str) -> None:
    source = _VALUES + f"\nFields.{field} = other\n"
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_other_components_and_a_byte_conversion_can_leave_the_option_intact() -> None:
    read = _VALUES.replace(
        "def parse_address(fragment):",
        "def parse_address(path, **opts):\n"
        "    if 'address' in opts:\n"
        "        opts['fragment'] = opts.pop('address')\n"
        "    defaults = {'fragment': None}\n"
        "    fragment = opts.get('fragment', defaults['fragment'])",
    )
    writer = _RENDER.replace("self, name", "self, name, **options").replace(
        "self.parts = parse_address(name)",
        """for key, value in options.items():
            if isinstance(value, bytes):
                options[key] = value.decode('utf-8')
        self.parts = parse_address(name, **options)""",
    )
    _check({_WRITER: writer, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)
    for other in (
        writer.replace("value.decode", "key.decode"),
        writer.replace("options[key] =", "options['fragment'] ="),
    ):
        _check({_WRITER: other, _LOADER: read}, _QUERY, (), links=_LINKS)
    changed = read.replace("if 'address' in opts:", "if 'fragment' in opts:")
    _check({_WRITER: writer, _LOADER: changed}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "reject",
    [
        "if not fragment: raise ValueError()",
        "if fragment is None: raise ValueError()",
        "assert fragment",
        "if not fragment: assert False",
    ],
)
def test_the_component_must_reach_the_conversion(reject: str) -> None:
    source = _VALUES.replace("    end =", f"    {reject}\n    end =")
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_the_converted_value_must_reach_the_return() -> None:
    source = _VALUES.replace(
        "    return Fields", "    if not end: raise ValueError()\n    return Fields"
    )
    _check({**_FILES, _LOADER: source}, _QUERY, (), links=_LINKS)


def test_the_string_branch_cannot_pass_a_missing_positional_component() -> None:
    writer = _RENDER.replace("self.parts =", "if isinstance(name, str):\n            self.parts =")
    _check({**_FILES, _WRITER: writer}, _QUERY, (), links=_LINKS)


def test_the_property_setter_can_discard_the_parsed_component() -> None:
    writer = _RENDER.replace(
        "    @property",
        """    @property
    def parts(self):
        return self._parts

    @parts.setter
    def parts(self, value):
        self._parts = value._replace(fragment=None)

    @property""",
    )
    _check({**_FILES, _WRITER: writer}, _QUERY, (), links=_LINKS)


def test_a_field_annotation_can_describe_the_stored_component() -> None:
    writer = _RENDER.replace("class Destination:", "class Destination:\n    parts: object")
    _check({**_FILES, _WRITER: writer}, _QUERY, _EXPECT, links=_LINKS)


@pytest.mark.parametrize("caller", [True, False])
def test_a_key_inserted_before_the_guard_can_enable_a_destructive_branch(caller: bool) -> None:
    read = _VALUES.replace(
        "def parse_address(fragment):",
        "def parse_address(text, **opts):\n"
        "    if 'path' in opts: opts.pop('fragment', None)\n"
        "    defaults = {'fragment': None}\n"
        "    fragment = opts.get('fragment', defaults['fragment'])",
    )
    writer = _FORWARD
    if caller:
        writer = writer.replace("self.parts =", "options['path'] = name\n        self.parts =")
    else:
        read = read.replace("if 'path'", "opts['path'] = text\n    if 'path'")
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("reject", ["if opts: raise TypeError()", "assert not opts"])
def test_rejection_after_conversion_can_prevent_the_parser_from_returning(reject: str) -> None:
    read = _FROM_OPTIONS.replace("return Fields", f"{reject}\n    return Fields")
    writer = _FORWARD
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "target", ["key in options", "key in options.keys()", "key, value in options.items()"]
)
@pytest.mark.parametrize(
    "condition",
    [
        "if key not in ('path', 'fragment'): raise TypeError(key)",
        "if key in ['path', 'query']: raise TypeError(key)",
        "assert key in {'fragment', 'path'}",
        "if not (key in ('path', 'fragment')): raise TypeError(key)",
        "assert not (key not in ('path', 'fragment'))",
        "if not not (key == 'query'): raise TypeError(key)",
        "assert key in ('fragment')",
        "if 'query' in key: raise TypeError(key)",
        "assert 'fragment' in key",
        "if key == 'query': raise TypeError(key)",
        "if key != 'fragment': raise TypeError(key)",
        "if 'query' == key: raise TypeError(key)",
        "if 'fragment' != key: raise TypeError(key)",
    ],
)
def test_key_validation_must_allow_the_supplied_component(target: str, condition: str) -> None:
    read = _FROM_OPTIONS
    writer = _FORWARD.replace(
        "self.parts =", f"for {target}:\n            {condition}\n        self.parts ="
    )
    _check({_WRITER: writer, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)
    rejected = (
        condition.replace("query", "fragment")
        if "query" in condition
        else condition.replace("fragment", "query")
    )
    _check({_WRITER: writer.replace(condition, rejected), _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("post_conversion", [True, False])
def test_a_rejected_sibling_option_can_also_stop_the_parse(post_conversion: bool) -> None:
    read = _FROM_OPTIONS
    writer = _FORWARD.replace("self.parts =", "options['format'] = 'ascii'\n        self.parts =")
    guard = "if key not in ('path', 'fragment'): raise TypeError(key)"
    if post_conversion:
        read = read.replace(
            "return Fields", f"for key in opts:\n        {guard}\n    return Fields"
        )
    else:
        writer = writer.replace(
            "self.parts =", f"for key in options:\n            {guard}\n        self.parts ="
        )
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)
    accepted = guard.replace("'path'", "'format'")
    _check(
        {_WRITER: writer.replace(guard, accepted), _LOADER: read.replace(guard, accepted)},
        _QUERY,
        _EXPECT,
        links=_LINKS,
    )


@pytest.mark.parametrize("positional", [False, True])
def test_forwarding_cannot_supply_the_positional_argument_twice(positional: bool) -> None:
    if positional:
        read = _VALUES.replace("parse_address(fragment)", "parse_address(fragment, **opts)")
        parameter = "fragment"
    else:
        read = _FROM_OPTIONS
        parameter = "path"
    writer = _FORWARD.replace(
        "self.parts =", f"options['{parameter}'] = name\n        self.parts ="
    )
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)


def test_a_nested_key_check_can_reject_the_component() -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        "for key in options:\n"
        "            if key == 'query': continue\n"
        "            elif key == 'fragment': raise TypeError(key)\n"
        "        self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "change", ["opts.setdefault('format', 'ascii')", "opts.update(format='ascii')"]
)
def test_a_key_added_after_conversion_can_stop_the_return(change: str) -> None:
    read = _FROM_OPTIONS.replace(
        "return Fields",
        f"{change}\n    for key in opts:\n        if key != 'fragment': raise TypeError(key)\n    return Fields",
    )
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)


def test_a_validator_can_use_the_key_without_comparing_it() -> None:
    read = _FROM_OPTIONS.replace(
        "fragment = opts.",
        "for key, value in opts.items():\n"
        "        if value is not None:\n"
        "            if len(value) > 500: raise ValueError(f'{key} too long')\n"
        "            if not validators[key].accepts(value): raise ValueError(key)\n"
        "    fragment = opts.",
    )
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)


@pytest.mark.parametrize(
    "lookup",
    [
        "options.get('fragment')",
        "options['fragment']",
        "dict.get(options, 'fragment')",
        "dict.__getitem__(options, 'fragment')",
        "options.__getitem__('fragment')",
    ],
)
@pytest.mark.parametrize("local", ["fragment", "supplied"])
def test_a_guard_can_reject_a_component_read_from_options(lookup: str, local: str) -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        f"{local} = {lookup}\n        if {local} is None: raise ValueError()\n        self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)
    other = writer.replace(" = " + lookup, " = options.get('format', 'ascii')")
    _check({_WRITER: other, _LOADER: _FROM_OPTIONS}, _QUERY, _EXPECT, links=_LINKS)


@pytest.mark.parametrize(
    "change", ["options.update(fragment=name)", "options.setdefault('fragment', name)"]
)
def test_a_mapping_method_can_also_duplicate_the_positional_argument(change: str) -> None:
    read = _VALUES.replace("parse_address(fragment)", "parse_address(fragment, **opts)")
    writer = _FORWARD.replace("self.parts =", f"{change}\n        self.parts =")
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)


def test_a_parser_can_reject_an_option_alongside_a_positional_component() -> None:
    read = _VALUES.replace("parse_address(fragment)", "parse_address(fragment, **opts)").replace(
        "return Fields",
        "for key in opts:\n        if key == 'format': raise TypeError(key)\n    return Fields",
    )
    writer = _FORWARD.replace("self.parts =", "options['format'] = 'ascii'\n        self.parts =")
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)
    _check(
        {_WRITER: writer, _LOADER: read.replace("'format'", "'scheme'")},
        _QUERY,
        _EXPECT,
        links=_LINKS,
    )


@pytest.mark.parametrize("caller", [True, False])
@pytest.mark.parametrize("exit_statement", ["assert False", "raise TypeError()"])
def test_the_absent_sibling_branch_can_raise(caller: bool, exit_statement: str) -> None:
    guard = f"if 'address' in options: options['fragment'] = None\nelse: {exit_statement}"
    writer, read = _FORWARD, _FROM_OPTIONS
    if caller:
        body = guard.replace("\n", "\n        ")
        writer = writer.replace("self.parts =", body + "\n        self.parts =")
    else:
        body = guard.replace("options", "opts").replace("\n", "\n    ")
        read = read.replace("fragment = opts.", body + "\n    fragment = opts.")
    _check({_WRITER: writer, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("guard", ["if not end: assert False", "if not end: raise ValueError()"])
def test_nested_exits_can_block_the_encoded_result(guard: str) -> None:
    read = _VALUES.replace("return Fields", f"{guard}\n    return Fields")
    caller_guard = guard.replace("end", "name")
    writer = _RENDER.replace("self.parts =", f"{caller_guard}\n        self.parts =")
    _check({**_FILES, _LOADER: read}, _QUERY, (), links=_LINKS)
    _check({**_FILES, _WRITER: writer}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("value", ["''", "'default'", "False", "0", "[]", "{}"])
def test_missing_means_absent_in_the_literal_fallback(value: str) -> None:
    read = _FROM_OPTIONS.replace("{'fragment': None}", "{'fragment': " + value + "}")
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "change",
    [
        "defaults['fragment'] = ''",
        "del defaults['fragment']",
        "defaults.update(fragment='')",
        "defaults.clear()",
        "dict.pop(defaults, 'fragment', None)",
        "dict.update(defaults, fragment='')",
        "dict.__setitem__(defaults, 'fragment', '')",
        "data = defaults; data['fragment'] = ''",
    ],
)
def test_a_mutated_default_can_lose_the_distinction(change: str) -> None:
    read = _FROM_OPTIONS.replace("fragment = opts.", f"{change}\n    fragment = opts.")
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)


def test_a_literal_dict_call_must_preserve_a_missing_field() -> None:
    read = _FROM_OPTIONS.replace("{'fragment': None}", "dict(fragment=None)")
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)
    changed = read.replace("dict(fragment=None)", "dict(fragment='')")
    _check({_WRITER: _FORWARD, _LOADER: changed}, _QUERY, (), links=_LINKS)


def test_a_bare_annotation_does_not_supply_the_default() -> None:
    read = _FROM_OPTIONS.replace("defaults =", "defaults: dict\n    defaults =")
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, _EXPECT, links=_LINKS)
    changed = read.replace("{'fragment': None}", "{'fragment': ''}")
    _check({_WRITER: _FORWARD, _LOADER: changed}, _QUERY, (), links=_LINKS)


def test_a_direct_failed_assertion_blocks_the_parser_or_its_return() -> None:
    writer = _RENDER.replace("self.parts =", "assert False\n        self.parts =")
    read = _VALUES.replace("return Fields", "assert False\n    return Fields")
    _check({**_FILES, _WRITER: writer}, _QUERY, (), links=_LINKS)
    _check({**_FILES, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "initial", ["{'fragment': None, 'query': None}", "dict(fragment=None, query=None)"]
)
def test_a_key_in_the_initializer_can_enable_a_write_to_the_default(initial: str) -> None:
    read = _FROM_OPTIONS.replace("{'fragment': None}", initial).replace(
        "fragment = opts.",
        "if 'query' in defaults: defaults['fragment'] = ''\n    fragment = opts.",
    )
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)
    allowed = read.replace("'query' in defaults", "'address' in defaults")
    _check({_WRITER: _FORWARD, _LOADER: allowed}, _QUERY, _EXPECT, links=_LINKS)


def test_a_compound_literal_key_check_can_reject_the_requested_option() -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        "for key in options:\n"
        "            if key != 'path' and key != 'query': raise TypeError(key)\n"
        "        self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize(
    "guard",
    [
        "if 'fragment' in defaults: raise TypeError()",
        "for key in defaults:\n        if not (key != 'fragment'): raise TypeError(key)",
    ],
)
def test_a_default_key_check_can_reject_the_component_before_return(guard: str, late: bool) -> None:
    anchor = "return Fields" if late else "fragment = opts."
    read = _FROM_OPTIONS.replace(anchor, guard + "\n    " + anchor)
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)


def test_a_bare_local_annotation_can_hide_the_named_tuple() -> None:
    read = _VALUES.replace("return Fields", "Fields: type\n    return Fields")
    _check({**_FILES, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("name", ["str", "isinstance"])
def test_an_annotation_can_shadow_a_builtin_in_the_string_check(name: str) -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        f"{name}: object\n        if isinstance(name, str):\n            self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("binding", ["dict: object", "dict = build"])
def test_a_shadowed_dict_call_cannot_confirm_a_default(binding: str) -> None:
    read = _FROM_OPTIONS.replace(
        "defaults = {'fragment': None}", f"{binding}\n    defaults = dict(fragment=None)"
    )
    _check({_WRITER: _FORWARD, _LOADER: read}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("caller", [False, True])
@pytest.mark.parametrize(
    "binding", ["bytes: object", "isinstance: object", "bytes = str", "isinstance = other"]
)
def test_check_the_builtins_before_treating_byte_decoding_as_a_conversion(
    caller: bool, binding: str
) -> None:
    lines = [
        "for key, value in options.items():",
        "    if isinstance(value, bytes):",
        "        options[key] = value.decode('ascii')",
    ]
    target, anchor, space = (
        (_WRITER, "self.parts =", "\n        ") if caller else (_LOADER, "defaults =", "\n    ")
    )
    files = {_WRITER: _FORWARD, _LOADER: _FROM_OPTIONS}
    loop = space.join(lines + [anchor])
    if not caller:
        loop = loop.replace("options", "opts")
    source = files[target]
    files[target] = source.replace(anchor, loop)
    _check(files, _QUERY, _EXPECT, links=_LINKS)
    files[target] = source.replace(anchor, binding + space + loop)
    _check(files, _QUERY, (), links=_LINKS)
    if " = " in binding:
        files[target] = binding + "\n" + source.replace(anchor, loop)
        _check(files, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "target",
    [
        "key in dict.keys(options)",
        "key, value in dict.items(options)",
        "[key, value] in options.items()",
        "[key, value] in dict.items(options)",
    ],
)
def test_literal_key_checks_in_equivalent_option_loops(target: str) -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        f"for {target}:\n            if key == 'fragment': raise TypeError(key)\n        self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)
    other = writer.replace("key == 'fragment'", "key == 'query'")
    _check({_WRITER: other, _LOADER: _FROM_OPTIONS}, _QUERY, _EXPECT, links=_LINKS)


@pytest.mark.parametrize("collection", ["sorted(options)", "options.copy()"])
def test_unknown_iteration_cannot_prove_the_option_reaches_the_parser(collection: str) -> None:
    writer = _FORWARD.replace(
        "self.parts =",
        f"for key in {collection}:\n            if key == 'fragment': raise TypeError(key)\n        self.parts =",
    )
    _check({_WRITER: writer, _LOADER: _FROM_OPTIONS}, _QUERY, (), links=_LINKS)
