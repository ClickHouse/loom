"""Check both ends of an imported predicate or a checked attribute lookup."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_HELPER = "src/parcels/rules.py"
_CLIENT = "src/parcels/receive.py"
_PAIR = (_HELPER, _CLIENT)
_LINK = ((1, 1, 0, 0),)
_INPUT = {
    _HELPER: """\
from collections.abc import Sequence

def valid_sequence(items):
    return isinstance(items, Sequence) and not isinstance(items, (bytes, str))
""",
    _CLIENT: """\
from .rules import valid_sequence

class Reader:
    def read(self, parcels, *, failures, bulk=False):
        if bulk:
            if not valid_sequence(parcels):
                failures.record_error([self.messages["type"]])
                return []
            else:
                return [self.read(item, failures=failures) for item in parcels]

        def unpack():
            return parcels.address
        return unpack()
""",
}
_BATCH = (
    "Our bulk reader rejects a generator, but a list works. "
    "Which predicate checks whether an input is a sequence, and where does the reader "
    "use the result to record a bulk type error?"
)
_BEFORE_READ = (
    "The reader accepts a list but rejects an iterator of parcels without reading even one. "
    "How does the code tell whether a value counts as a sequence, and where does the reader "
    "rely on that check to flag a bulk type error?"
)
_SETTINGS = {
    _HELPER: """\
def require_callable(value):
    if not callable(value):
        raise TypeError("invalid operation")
    return value
""",
    _CLIENT: """\
from parcels import rules

class OutputColumn(Column):
    def bind(self, record):
        if self.encode_name:
            self.encoder = rules.require_callable(getattr(record, self.encode_name))
        if self.decode_name:
            self.decoder = rules.require_callable(getattr(record, self.decode_name))

    def encode(self, item):
        if self.encoder is not None:
            return self.encoder(item)
        return item

    def decode(self, item):
        return self.decoder(item)
""",
}
_NAMED = (
    "A named record method broke my output column. "
    "Where is the attribute checked for callability, and where does the column "
    "store the validated method for encoding?"
)
_SWAPPED = (
    "Our computed output column fails at setup after we swapped a named record callback "
    "for a constant. Where does the code verify that the attribute is callable, "
    "and where does the column keep the verified callback for encoding later?"
)


@pytest.mark.parametrize(
    ("files", "query"),
    [
        (_INPUT, _BATCH),
        (_INPUT, _BEFORE_READ),
        (
            _INPUT,
            "How is it determined whether an object qualifies as a sequence, "
            "and how does the reader apply that result to record a batch type error?",
        ),
        (
            _INPUT,
            "A batch reader rejects a generator before processing the first item, though a tuple works. "
            "What test determines which values count as sequences, and where does the reader "
            "use this check to report a batch type error?",
        ),
        (
            _INPUT,
            "Which check decides whether the value is a sequence and where does the reader use "
            "that result to report a batch type error?",
        ),
        (_SETTINGS, _NAMED),
        (_SETTINGS, _SWAPPED),
        (
            _SETTINGS,
            "The input column failed during binding after I replaced the record method with a number. "
            "How does the helper check whether a property is callable, and how does the column "
            "save that verified method for decoding?",
        ),
        (
            _SETTINGS,
            "Changing a record callback to a number broke the output column during setup. "
            "Where is the named attribute checked for callability and where does the column "
            "keep the checked callback for later encoding?",
        ),
        (
            _SETTINGS,
            "Which helper checks whether an attribute is callable and where does the column "
            "save that checked callback for decoding?",
        ),
    ],
)
def test_both_the_guard_and_the_use_decide_the_pair(files: dict[str, str], query: str) -> None:
    _check(files, query, _PAIR, links=_LINK)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_HELPER, "isinstance(items, Sequence)", "isinstance(unrelated, Sequence)"),
        (_HELPER, "isinstance(items, (bytes", "isinstance(other, (bytes"),
        (_HELPER, "(bytes, str)", "(tuple, list)"),
        (_HELPER, "and not", "or not"),
        (_HELPER, "collections.abc", "external"),
        (_HELPER, "def valid", "isinstance = pretend\ndef valid"),
        (_CLIENT, "if bulk:", "if self.valid:"),
        (_CLIENT, "if bulk:", "return []\n        if bulk:"),
        (_CLIENT, "if bulk:", "parcels = old\n        if bulk:"),
        (_CLIENT, "if not valid", "if valid"),
        (_CLIENT, "valid_sequence(parcels)", "valid_sequence(failures)"),
        (_CLIENT, "in parcels]", "in failures]"),
        (_CLIENT, "record_error", "drop_error"),
        (_CLIENT, '["type"]', '["length"]'),
        (_CLIENT, "failures.record_error", "def unused(): failures.record_error"),
        (_CLIENT, "if bulk:", "def unused():"),
    ],
)
def test_a_batch_error_must_follow_the_failed_check(path: str, old: str, new: str) -> None:
    assert old in _INPUT[path]
    files = {**_INPUT, path: _INPUT[path].replace(old, new)}
    _check(files, _BATCH, (), links=_LINK)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_HELPER, "not callable(value)", "callable(value)"),
        (_HELPER, "callable(value):\n        ", "callable(other):\n        "),
        (_HELPER, "raise TypeError", "return TypeError"),
        (_HELPER, "return value", "return other"),
        (_HELPER, "def require", "callable = stub\ndef require"),
        (_CLIENT, "getattr(record, self.encode_name)", "getattr(other, self.encode_name)"),
        (_CLIENT, "getattr(record, self.encode_name)", "getattr(record, self.decode_name)"),
        (_CLIENT, "if self.encode_name:", "if False:"),
        (_CLIENT, "self.encoder =", "self.other ="),
        (_CLIENT, "self.encoder =", "self.encoder = False and"),
        (_CLIENT, "self.encoder(item)", "self.decoder(item)"),
        (_CLIENT, "if self.encoder is", "self.encoder = other\n        if self.encoder is"),
        (_CLIENT, "if self.encoder is", "if self.decoder is"),
        (_CLIENT, "if self.encode_name:", "return\n        if self.encode_name:"),
        (_CLIENT, "def encode(", "def render("),
        (_CLIENT, "def encode(", "    self.encoder = other\n\n    def encode("),
        (_CLIENT, "class Output", "getattr = foreign\nclass Output"),
        (_CLIENT, "class Output", "rules.require_callable = foreign\nclass Output"),
    ],
)
def test_only_the_checked_callback_can_reach_the_named_operation(
    path: str, old: str, new: str
) -> None:
    assert old in _SETTINGS[path]
    files = {**_SETTINGS, path: _SETTINGS[path].replace(old, new)}
    _check(files, _NAMED, (), links=_LINK)


@pytest.mark.parametrize(
    ("files", "query", "name"), [(_INPUT, _BATCH, "valid_sequence"), (_SETTINGS, _NAMED, "rules")]
)
def test_imports_and_call_links_must_identify_one_real_pair(
    files: dict[str, str], query: str, name: str
) -> None:
    reader = Mock(return_value=files)
    lazy = _catalog(files, links=()).defer_sources(reader, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    reader.assert_not_called()
    for change in [
        files[_CLIENT].replace("from .rules", "from .other").replace("from parcels", "from other"),
        files[_CLIENT].replace("class ", f"{name} = other\nclass "),
        files[_CLIENT].replace("(self, ", f"(self, {name}, "),
        files[_CLIENT] + f"class Override:\n    global {name}\n    {name} = other\n",
    ]:
        _check({**files, _CLIENT: change}, query, (), links=_LINK)
    rival = "src/parcels/other.py"
    _check({**files, rival: files[_CLIENT]}, query, (), links=(*_LINK, (2, 1, 0, 0)))


@pytest.mark.parametrize(
    ("files", "query", "old", "new"),
    [
        (_INPUT, _BATCH, "reader use", "writer use"),
        (_INPUT, _BATCH, "sequence", "mapping"),
        (_INPUT, _BATCH, "a generator", "a tuple"),
        (_INPUT, _BATCH, "a list works", "a generator works"),
        (_INPUT, _BATCH, "record", "ignore"),
        (_INPUT, _BATCH, "type error", "length error"),
        (_INPUT, _BEFORE_READ, "accepts a list", "accepts a generator"),
        (_INPUT, _BEFORE_READ, "rejects an iterator", "rejects a tuple"),
        (_INPUT, _BEFORE_READ, "without reading", "after reading"),
        (_INPUT, _BEFORE_READ, "without reading even one", "without checking the iterator"),
        (_INPUT, _BEFORE_READ, "reader rely", "writer rely"),
        (_INPUT, _BEFORE_READ, "that check", "a different check"),
        (_INPUT, _BEFORE_READ, "flag", "suppress"),
        (_SETTINGS, _NAMED, "column store", "widget store"),
        (_SETTINGS, _NAMED, "record method", "document method"),
        (_SETTINGS, _NAMED, "encoding", "rendering"),
        (_SETTINGS, _NAMED, "store", "delete"),
        (_SETTINGS, _NAMED, "callability", "equality"),
        (_SETTINGS, _SWAPPED, "record callback", "invoice callback"),
        (_SETTINGS, _SWAPPED, "output column", "input column"),
        (_SETTINGS, _SWAPPED, "output column", "output widget"),
        (_SETTINGS, _SWAPPED, "after we swapped", "before we swapped"),
        (_SETTINGS, _SWAPPED, "for a constant", "for a function"),
        (_SETTINGS, _SWAPPED, "is callable", "is not callable"),
        (_SETTINGS, _SWAPPED, "verified callback", "unchecked callback"),
    ],
)
def test_conflicting_reports_and_operations_cannot_borrow_another_call(
    files: dict[str, str], query: str, old: str, new: str
) -> None:
    assert old in query
    _check(files, query.replace(old, new), (), links=_LINK)


@pytest.mark.parametrize(
    ("files", "query"),
    [(_INPUT, _BATCH), (_INPUT, _BEFORE_READ), (_SETTINGS, _NAMED), (_SETTINGS, _SWAPPED)],
)
def test_an_extra_request_or_checkout_constraint_blocks_the_pair(
    files: dict[str, str], query: str
) -> None:
    for suffix in (
        " in tests",
        " under billing",
        " on another branch",
        " and show all callers",
        " without helpers",
    ):
        _check(files, query.replace(". ", suffix + ". "), (), links=_LINK)
        _check(files, query.replace("?", suffix + "?"), (), links=_LINK)


def test_a_module_qualified_predicate_can_guard_an_indexed_batch() -> None:
    files = {
        _HELPER: _INPUT[_HELPER].replace("valid_sequence", "is_batch"),
        _CLIENT: _INPUT[_CLIENT]
        .replace("from .rules import valid_sequence", "from . import rules")
        .replace("def read(", "def _deserialize(")
        .replace("if bulk:", "index = self.index if self.track else None\n        if bulk:")
        .replace("valid_sequence(parcels)", "rules.is_batch(parcels)")
        .replace(
            "self.read(item, failures=failures) for item in parcels",
            "self._deserialize(item, failures=failures) for n, item in enumerate(parcels)",
        ),
    }
    question = _BATCH.replace("bulk reader", "batch import").replace("reader", "loader")
    _check(files, question, _PAIR, links=_LINK)
    report = "A bulk import accepts a tuple, yet fails on a generator of rows without processing a single row."
    check = _BEFORE_READ.partition(". ")[2].replace("reader", "loader")
    _check(files, f"{report} {check}", _PAIR, links=_LINK)
    for extra in ("enumerate = fake", "rules.is_batch = foreign", "from elsewhere import *"):
        _check({**files, _CLIENT: files[_CLIENT] + extra + "\n"}, question, (), links=_LINK)


def test_a_direct_import_can_check_a_name_before_binding_it() -> None:
    caller = (
        _SETTINGS[_CLIENT]
        .replace("from parcels import rules", "from .rules import require_callable")
        .replace("rules.require_callable", "require_callable")
        .replace("bind(self, record)", "_bind_to_record(self, label, parent)")
        .replace("getattr(record,", "getattr(parent,")
        .replace("def encode(", "    super()._bind_to_record(label, parent)\n\n    def _serialize(")
        .replace("self.encode_name", "self.serialize_method_name")
        .replace("self.encoder", "self._serialize_method")
    )
    question = _NAMED.replace("encoding", "serialization")
    _check({**_SETTINGS, _CLIENT: caller}, question, _PAIR, links=_LINK)
    _check(
        {**_SETTINGS, _CLIENT: caller},
        _SWAPPED.replace("encoding", "serialization"),
        _PAIR,
        links=_LINK,
    )
    for old, new in [
        ("getattr(parent,", "getattr(label,"),
        ("self._serialize_method(item)", "self.decoder(item)"),
        ("_bind_to_record", "_bind_to_account"),
        ("_serialize(self", "_deserialize(self"),
    ]:
        _check({**_SETTINGS, _CLIENT: caller.replace(old, new)}, question, (), links=_LINK)


@pytest.mark.parametrize(
    ("files", "query", "path", "old", "new"),
    [
        (_INPUT, _BATCH, _CLIENT, "if bulk:", "failures = disabled\n        if bulk:"),
        (_INPUT, _BATCH, _CLIENT, "if bulk:", "next(parcels)\n        if bulk:"),
        (_INPUT, _BEFORE_READ, _CLIENT, "if bulk:", "next(parcels)\n        if bulk:"),
        (_INPUT, _BATCH, _CLIENT, "self.messages", "self.records"),
        (_INPUT, _BATCH, _CLIENT, "if bulk:", "yield None\n        if bulk:"),
        (_INPUT, _BATCH, _CLIENT, "if bulk:", "bulk = False\n        if bulk:"),
        (_INPUT, _BATCH, _HELPER, "def valid", "Sequence = set\ndef valid"),
        (_SETTINGS, _NAMED, _HELPER, "raise TypeError(", "raise TypeError(callable := "),
        (_SETTINGS, _SWAPPED, _CLIENT, "self.encoder =", "self.other ="),
        (
            _SETTINGS,
            _NAMED,
            _HELPER,
            'raise TypeError("invalid operation")',
            "raise TypeError((yield value))",
        ),
        (
            _SETTINGS,
            _NAMED,
            _CLIENT,
            "return self.decoder(item)",
            "return self.decoder(item)\n\n    def __init__(self): self.encode = other",
        ),
        (
            _SETTINGS,
            _NAMED,
            _CLIENT,
            "return self.decoder(item)",
            "return self.decoder(item)\n\n    def __init__(self): self.bind = other",
        ),
        (
            _SETTINGS,
            _NAMED,
            _CLIENT,
            "return self.decoder(item)",
            "return self.decoder(item)\n\n    def __init__(self): setattr(self, key, value)",
        ),
        (
            _SETTINGS,
            _NAMED,
            _CLIENT,
            "class Output",
            "alias = rules\nalias.require_callable = fake\nclass Output",
        ),
    ],
)
def test_existing_assignments_and_prior_side_effects_can_invalidate_a_match(
    files: dict[str, str], query: str, path: str, old: str, new: str
) -> None:
    assert old in files[path]
    changed = {**files, path: files[path].replace(old, new)}
    _check(changed, query, (), links=_LINK)


@pytest.mark.parametrize(("files", "query"), [(_INPUT, _BATCH), (_SETTINGS, _NAMED)])
def test_both_link_endpoints_must_match_the_indexed_ranges(
    files: dict[str, str], query: str
) -> None:
    catalog = _catalog(files, _LINK)
    for path in files:
        stale = {**files, path: "\n" + files[path].removesuffix("\n")}
        local = catalog.with_sources(stale, expected_commit=_REV)
        assert local and not local.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize("query", [_BATCH, _BEFORE_READ])
def test_a_different_consumer_does_not_trigger_a_local_read(query: str) -> None:
    read = Mock(return_value=_INPUT)
    lazy = _catalog(_INPUT, links=_LINK).defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query.replace("reader", "writer"), expected_commit=_REV)
    read.assert_not_called()


def test_a_package_export_or_an_alternative_import_root_masks_the_module() -> None:
    for path, text in [
        ("src/parcels/__init__.py", "from . import fallback as rules\n"),
        ("src/parcels/rules/__init__.py", "require_callable = other\n"),
        ("parcels/entry.py", "alternate_root = True\n"),
    ]:
        _check({**_SETTINGS, path: text}, _NAMED, (), links=_LINK)


def test_a_constructor_may_clear_the_slot_but_cannot_replace_its_binding() -> None:
    init = "\n    def __init__(self):\n        self.encoder = "
    for value, expected in (("None", _PAIR), ("unverified", ())):
        files = {**_SETTINGS, _CLIENT: _SETTINGS[_CLIENT] + init + value + "\n"}
        _check(files, _NAMED, expected, links=_LINK)


def test_a_nested_helper_cannot_stand_in_for_the_caller() -> None:
    prefix, _, rest = _INPUT[_CLIENT].partition("        if bulk:")
    body = "        if bulk:" + rest
    nested = "        def unused():\n" + "\n".join("    " + line for line in body.splitlines())
    _check({**_INPUT, _CLIENT: prefix + nested + "\n"}, _BATCH, (), links=_LINK)


def test_unrelated_linked_callers_do_not_establish_a_second_match() -> None:
    other = _INPUT[_CLIENT].replace("Reader", "Reporter").replace("if bulk:", "if self.ready:")
    files = {**_INPUT, "src/parcels/preview.py": other}
    _check(files, _BATCH, _PAIR, links=(*_LINK, (2, 1, 0, 0)))
    other = other.replace("if self.ready:", "if bulk:")
    _check({**_INPUT, "src/parcels/preview.py": other}, _BATCH, (), links=(*_LINK, (2, 1, 0, 0)))


def test_an_unrelated_short_name_cannot_hide_a_matching_pair() -> None:
    rival = _INPUT[_CLIENT].replace("Reader", "Reporter")
    misc = "src/parcels/misc.py"
    extra = "src/parcels/preview.py"
    files = {**_INPUT, extra: rival, misc: "class Reporter: pass\n"}
    _check(files, _BATCH, (), links=(*_LINK, (2, 1, 0, 0)))
    _check({**_INPUT, misc: "class Reader: pass\n" + _INPUT[_HELPER]}, _BATCH, _PAIR, links=_LINK)


def test_a_callback_needs_its_operation_on_the_linked_class_before_reading() -> None:
    files = {
        **_SETTINGS,
        "src/parcels/preview.py": "class OutputColumn:\n    def render(self): pass\n",
    }
    reader = Mock(return_value=files)
    lazy = _catalog(files, links=_LINK).defer_sources(reader, expected_commit=_REV)
    assert lazy and not lazy.shortlist(
        _NAMED.replace("encoding", "rendering"), expected_commit=_REV
    )
    reader.assert_not_called()


def test_a_different_named_receiver_does_not_trigger_a_local_read() -> None:
    files = {**_SETTINGS, _CLIENT: _SETTINGS[_CLIENT].replace("def bind(", "def _bind_to_account(")}
    reader = Mock(return_value=files)
    lazy = _catalog(files, links=_LINK).defer_sources(reader, expected_commit=_REV)
    assert lazy and not lazy.shortlist(_NAMED, expected_commit=_REV)
    reader.assert_not_called()
    assert lazy.shortlist(_NAMED.replace("record", "account"), expected_commit=_REV)
    reader.assert_called_once()


@pytest.mark.parametrize(
    "signature, item, expected",
    [
        ("self, /, item", "item", _PAIR),
        ("self, item, /", "item", _PAIR),
        ("column, /, self", "column", ()),
        ("self, *, item", "item", _PAIR),
        ("*, self, item", "item", ()),
    ],
)
def test_the_stored_callback_must_be_invoked_on_the_instance(
    signature: str, item: str, expected: tuple[str, ...]
) -> None:
    src = (
        _SETTINGS[_CLIENT]
        .replace("def encode(self, item):", f"def encode({signature}):")
        .replace("return self.encoder(item)", f"return self.encoder({item})")
    )
    _check({**_SETTINGS, _CLIENT: src}, _NAMED, expected, links=_LINK)


@pytest.mark.parametrize(
    "body, expected",
    [
        ("self.encoder = None\n        self.bind(record)", _PAIR),
        ("self.bind(record)\n        self.encoder = None", ()),
        ("OutputColumn.bind(self, record)\n        self.encoder = None", ()),
        ("type(self).bind(self, record)\n        self.encoder = None", ()),
        ("bind = OutputColumn.bind\n        bind(self, record)\n        self.encoder = None", ()),
        ("alias = self\n        alias.bind(record)\n        self.encoder = None", ()),
        ('getattr(self, "bind")(record)\n        self.encoder = None', ()),
        ("self.label = record\n        self.encoder = None\n        self.bind(record)", _PAIR),
        ("bind = self.bind\n        bind(record)\n        self.encoder = None", ()),
        ("if record:\n            self.bind(record)\n        self.encoder = None", ()),
    ],
)
def test_only_an_initial_empty_slot_can_precede_binding(
    body: str, expected: tuple[str, ...]
) -> None:
    init = "\n    def __init__(self, record):\n        " + body + "\n"
    _check({**_SETTINGS, _CLIENT: _SETTINGS[_CLIENT] + init}, _NAMED, expected, links=_LINK)
