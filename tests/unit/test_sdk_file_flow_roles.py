"""Follow a returned value between the two roles in a question."""

from __future__ import annotations

from textwrap import indent

import pytest

from tests.unit.test_sdk_file_handoffs import _check

_SRC = "src/parcels/convert.py"
_DEST = "src/parcels/publish.py"
_ORDER = (_SRC, _DEST)
_LINK = ((1, 1, 0, 0),)
_QUOTES = (
    "A manifest contains a quoted label in the shipping header. "
    "Where are the quotes removed and where does the parcel constructor pass that value "
    "as an argument to the encoder?"
)
_TEXT = {
    _SRC: """
def read_shipping_label(header):
    for item in header.split(";"):
        if item.startswith("label="):
            return item[6:].strip('"')
    return None
""",
    _DEST: """
from .convert import read_shipping_label

class Parcel:
    def __init__(self, header):
        self.content = encode_row(label=read_shipping_label(header))
""",
}
_TOTAL = (
    "A shipment contains several crates of parts. "
    "Where are the crates, boxes and items combined into an integer total, "
    "and where does the counter scale it to the configured capacity?"
)
_UNITS = {
    _SRC: """
def total_items(amount) -> int:
    return (amount.crates * (2 * 6) + amount.boxes) * 100 + amount.items
""",
    _DEST: """
from parcels import convert

class Invoice(Counter[Order]):
    def convert_price(self, amount):
        if amount is None:
            return None
        items: int = convert.total_items(amount)
        size: int = self.sizes[self.capacity]
        return items / size
""",
}
_REPLACE = (
    "A shipment callback returns a replacement with new stops. "
    "Where does a callback's return value replace the shipment, and "
    "where does the dispatcher iterate those stops to collect fares?"
)
_HOOK = {
    _SRC: """
def run_checks(key, callbacks, value):
    handlers = callbacks.get(key)
    if handlers:
        for handler in handlers:
            replacement = handler(value)
            if replacement is not None:
                value = replacement
    return value
""",
    _DEST: """
from .convert import run_checks

class Dispatcher:
    def send(self, callbacks, parcel):
        parcel = run_checks("shipment", callbacks, parcel)
        if parcel.stops:
            for stop in parcel.stops:
                read_fares(self.fares, stop)
""",
}


@pytest.mark.parametrize(
    ("question", "files"),
    [
        (_QUOTES, _TEXT),
        (_QUOTES.replace("quotes removed", "quotes stripped"), _TEXT),
        (_TOTAL, _UNITS),
        (
            _TOTAL,
            {
                **_UNITS,
                _DEST: _UNITS[_DEST]
                .replace("from parcels import convert", "from .convert import total_items")
                .replace("convert.total_items", "total_items"),
            },
        ),
        (_REPLACE, _HOOK),
    ],
)
def test_both_ends_of_a_value_flow_must_be_present(question: str, files: dict[str, str]) -> None:
    _check(files, question, _ORDER, links=_LINK)
    _check(files, question, (), links=())


@pytest.mark.parametrize(
    ("question", "files", "path", "before", "after"),
    [
        (_QUOTES, _TEXT, _SRC, ".strip(", ".lstrip("),
        (_QUOTES, _TEXT, _SRC, "item[6:]", "unrelated"),
        (_QUOTES, _TEXT, _DEST, "label=", "address="),
        (_QUOTES, _TEXT, _DEST, "encode_row", "decode_row"),
        (_QUOTES, _TEXT, _DEST, ".convert import", "other.convert import"),
        (_QUOTES, _TEXT, _DEST, "header):", "header, read_shipping_label):"),
        (
            _QUOTES,
            _TEXT,
            _DEST,
            "label=read_shipping_label(header)",
            "label=header, extra=read_shipping_label(header)",
        ),
        (_TOTAL, _UNITS, _SRC, "amount.items", "amount.weight"),
        (_TOTAL, _UNITS, _SRC, "amount.boxes", "order.boxes"),
        (_TOTAL, _UNITS, _SRC, "+ amount.boxes", "- amount.boxes"),
        (_TOTAL, _UNITS, _SRC, "* 100", "* 0"),
        (_TOTAL, _UNITS, _DEST, "parcels import", "outsiders import"),
        (_TOTAL, _UNITS, _DEST, "capacity", "rate"),
        (_TOTAL, _UNITS, _DEST, "items / size", "size / items"),
        (_TOTAL, _UNITS, _DEST, "items / size", "amount / size"),
        (_TOTAL, _UNITS, _DEST, "return items", "items = 1\n        return items"),
        (_TOTAL, _UNITS, _DEST, "class Invoice", "convert = other\nclass Invoice"),
        (_TOTAL, _UNITS, _DEST, "class Invoice", "convert.total_items = foreign\nclass Invoice"),
        (_REPLACE, _HOOK, _SRC, "handler(value)", "handler(key)"),
        (_REPLACE, _HOOK, _SRC, "value = replacement", "other = replacement"),
        (_REPLACE, _HOOK, _SRC, "is not None", "is None"),
        (_REPLACE, _HOOK, _SRC, "return value", "return callbacks"),
        (_REPLACE, _HOOK, _DEST, '"shipment"', '"order"'),
        (_REPLACE, _HOOK, _DEST, "parcel = run_checks", "record = run_checks"),
        (_REPLACE, _HOOK, _DEST, "for stop in parcel", "for stop in previous"),
        (_REPLACE, _HOOK, _DEST, "self.fares, stop", "self.fares, parcel"),
        (_REPLACE, _HOOK, _DEST, "if parcel.stops:", "parcel = other\n        if parcel.stops:"),
    ],
)
def test_the_value_must_reach_the_requested_operation(
    question: str, files: dict[str, str], path: str, before: str, after: str
) -> None:
    assert before in files[path]
    _check({**files, path: files[path].replace(before, after)}, question, (), links=_LINK)


@pytest.mark.parametrize(
    ("question", "files"),
    [
        (_QUOTES.replace("quoted label", "quoted city"), _TEXT),
        (_QUOTES.replace("parcel", "warehouse"), _TEXT),
        (_QUOTES.replace("encoder", "decoder"), _TEXT),
        (_TOTAL.replace("crates, boxes", "items, boxes"), _UNITS),
        (_TOTAL.replace("capacity", "weight"), _UNITS),
        (_TOTAL.replace("counter", "picker"), _UNITS),
        (_REPLACE.replace("those stops", "those routes"), _HOOK),
        (_REPLACE.replace("fares", "tips"), _HOOK),
        (_REPLACE.replace("dispatcher", "warehouse"), _HOOK),
    ],
)
def test_unsupported_operands_in_either_question_prevent_selection(
    question: str, files: dict[str, str]
) -> None:
    _check(files, question, (), links=_LINK)


@pytest.mark.parametrize(
    ("question", "files"), [(_QUOTES, _TEXT), (_TOTAL, _UNITS), (_REPLACE, _HOOK)]
)
def test_unverified_scope_and_ambiguous_calls_do_not_select_files(
    question: str, files: dict[str, str]
) -> None:
    for detail in (
        " in the other branch",
        " above billing",
        " under staging",
        " in a different file",
        " for version two",
    ):
        _check(files, question.replace(". Where", detail + ". Where"), (), links=_LINK)
    collision = dict(files)
    collision["src/parcels/rival.py"] = files[_DEST].replace("class ", "class Other")
    _check(collision, question, (), links=_LINK + ((2, 1, 0, 0),))


@pytest.mark.parametrize(
    ("question", "files", "path", "before", "after"),
    [
        (_QUOTES, _TEXT, _DEST, "self.content =", "if False:\n            self.content ="),
        (_QUOTES, _TEXT, _DEST, "self.content =", "if header is None:\n            self.content ="),
        (_QUOTES, _TEXT, _DEST, "self.content =", "return\n        self.content ="),
        (_QUOTES, _TEXT, _DEST, "self.content =", "self.content = False and"),
        (
            _QUOTES,
            _TEXT,
            _DEST,
            "self.content =",
            "encode_row = decode_row\n        self.content =",
        ),
        (_QUOTES, _TEXT, _DEST, "(header))", "(wrong=header))"),
        (_QUOTES, _TEXT, _DEST, "(header))", "(*parts))"),
        (_QUOTES, _TEXT, _DEST, "(header))", "(None))"),
        (_TOTAL, _UNITS, _DEST, "if amount is None:", "if True:"),
        (_TOTAL, _UNITS, _DEST, "        items:", "        return 1\n        items:"),
        (_TOTAL, _UNITS, _SRC, "def total_items(amount)", "def total_items(amount,*,currency)"),
        (
            _REPLACE,
            _HOOK,
            _SRC,
            "if handlers:",
            "if handlers:\n        return None\n    if handlers:",
        ),
        (_REPLACE, _HOOK, _SRC, "for handler in handlers", "for handler in others"),
        (_REPLACE, _HOOK, _SRC, "key, callbacks", "key, callbacks, unused"),
        (_REPLACE, _HOOK, _DEST, "parcel = run_checks", "return\n        parcel = run_checks"),
        (_REPLACE, _HOOK, _DEST, "read_fares", "delete_fares"),
        (_REPLACE, _HOOK, _DEST, "callbacks, parcel)\n", "callbacks, parcel, parcel)\n"),
    ],
)
def test_the_call_must_be_reachable_and_bind_the_parameters(
    question: str, files: dict[str, str], path: str, before: str, after: str
) -> None:
    assert before in files[path]
    _check({**files, path: files[path].replace(before, after)}, question, (), links=_LINK)


@pytest.mark.parametrize(
    "report",
    [
        "A manifest contains a quoted label-id in the shipping header.",
        "A manifest contains a quoted label ID in the shipping header.",
        "A manifest contains a quoted label code.",
        "A manifest contains a quoted label in legacy.",
        "A manifest contains a quoted label in the vendor package.",
        "A manifest contains a quoted label from another checkout.",
        "I want a quoted label in the shipping header.",
        "The quoted label in the shipping header is never passed.",
    ],
)
def test_a_constraint_in_the_report_cannot_be_ignored(report: str) -> None:
    _check(_TEXT, report + " Where" + _QUOTES.split(" Where")[1], (), links=_LINK)


@pytest.mark.parametrize(
    ("guard", "supports"),
    [
        ('not header.startswith("text/plain")', True),
        ('not header or not header.startswith("text/plain")', True),
        ('header.startswith("text/plain")', False),
        ('not header.startswith("text/csv")', False),
        ('not header and not header.startswith("text/plain")', False),
    ],
)
def test_the_media_type_must_reach_the_quote_removal(guard: str, supports: bool) -> None:
    helper = _TEXT[_SRC].replace(
        "    for item", f"    if {guard}:\n        return None\n    for item"
    )
    question = _QUOTES.replace("shipping header", "text/plain header")
    _check({**_TEXT, _SRC: helper}, question, _ORDER if supports else (), links=_LINK)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"shipment", callbacks, parcel', '"shipment", {}, parcel'),
        ('"shipment", callbacks, parcel', '"shipment", None, parcel'),
        ("parcel = run_checks", "callbacks = {}\n        parcel = run_checks"),
        ("parcel = run_checks", 'callbacks["shipment"] = []\n        parcel = run_checks'),
        ("parcel = run_checks", "callbacks.clear()\n        parcel = run_checks"),
        (
            "parcel = run_checks",
            "previous = callbacks\n        previous.clear()\n        parcel = run_checks",
        ),
        ("parcel = run_checks", "read_fares = delete_fares\n        parcel = run_checks"),
        (
            "parcel = run_checks",
            "aliases = ()\n        read_fares = aliases\n        parcel = run_checks",
        ),
    ],
)
def test_an_empty_registry_or_replaced_collector_cannot_prove_callback_use(
    before: str, after: str
) -> None:
    _check({**_HOOK, _DEST: _HOOK[_DEST].replace(before, after)}, _REPLACE, (), links=_LINK)


@pytest.mark.parametrize(
    "predicate",
    [
        "doesn't contain",
        "doesn’t contain",
        "cannot contain",
        "does not contain",
        "is missing",
        "excludes",
        "rejects",
        "drops",
    ],
)
def test_a_negative_observation_does_not_supply_the_value(predicate: str) -> None:
    _check(_TEXT, _QUOTES.replace("contains", predicate), (), links=_LINK)


@pytest.mark.parametrize(
    "init",
    [
        "from . import backup as convert",
        "from elsewhere import *",
        "convert = backup",
        "def __getattr__(name): return backup",
    ],
)
def test_explicit_package_replacements_prevent_module_assumption(init: str) -> None:
    _check(
        {**_UNITS, "src/parcels/__init__.py": init, "src/parcels/backup.py": "total_items = sum"},
        _TOTAL,
        (),
        links=_LINK,
    )


@pytest.mark.parametrize(
    ("question", "files", "declaration", "same"),
    [
        (_QUOTES, _TEXT, "encode_row = decode_row", False),
        (_REPLACE, _HOOK, "read_fares = delete_fares", False),
        (_REPLACE, _HOOK, "from .billing import delete_fares as read_fares", False),
        (_QUOTES, _TEXT, "from .shipping import encode_row", True),
        (_REPLACE, _HOOK, "from .billing import read_fares", True),
        (_REPLACE, _HOOK, "from .billing import read_fares\nread_fares = skip", False),
    ],
)
def test_a_role_name_must_not_be_redirected_in_the_module(
    question: str, files: dict[str, str], declaration: str, same: bool
) -> None:
    source = declaration + "\n" + files[_DEST]
    _check({**files, _DEST: source}, question, _ORDER if same else (), links=_LINK)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"label="', '"depot="'),
        ('"label="', 'b"label="'),
        ("item[6:].strip(", "item[6:].strip(b"),
        ('split(";"', 'split(b";"'),
        ('"label="', "prefix"),
        ("item.startswith", "other.startswith"),
        ("item.startswith", "not item.startswith"),
        ("item[6:]", "item[5:]"),
        ("item[6:]", "item[6:7]"),
        ("item[6:]", "item"),
        ('"label="', r'"\udcff"'),
    ],
)
def test_a_split_field_needs_its_own_prefix_and_value_slice(before: str, after: str) -> None:
    helper = _TEXT[_SRC].replace(before, after)
    _check({**_TEXT, _SRC: helper}, _QUOTES, (), links=_LINK)


def test_unsupported_literals_do_not_interrupt_catalog_building() -> None:
    source = _HOOK[_DEST].replace('"shipment"', r'"\udcff"')
    _check({**_HOOK, _DEST: source}, _REPLACE, (), links=_LINK)
    helper = _TEXT[_SRC].replace(
        "    for item",
        '    if not header.startswith("\\udcff"):\n        return None\n    for item',
    )
    question = _QUOTES.replace("shipping header", "text/plain header")
    _check({**_TEXT, _SRC: helper}, question, (), links=_LINK)


def test_an_owner_word_keeps_its_full_spelling() -> None:
    _check(_UNITS, _TOTAL.replace("counter", "invoice"), _ORDER, links=_LINK)
    _check(_UNITS, _TOTAL.replace("counter", "invoic"), (), links=_LINK)
    sources = {**_UNITS, _DEST: _UNITS[_DEST].replace("Invoice", "Invoices")}
    _check(sources, _TOTAL.replace("counter", "invoice"), (), links=_LINK)


@pytest.mark.parametrize(
    "statement",
    [
        "self.callbacks = {}",
        "self.callbacks.clear()",
        'self.callbacks["shipment"] = []',
        'self.callbacks["shipment"].clear()',
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_a_registry_attribute_must_not_have_been_replaced(statement: str, before: bool) -> None:
    steps = ["registry = self.callbacks"]
    steps.insert(0 if before else 1, statement)
    source = (
        _HOOK[_DEST]
        .replace("self, callbacks, parcel", "self, parcel")
        .replace('"shipment", callbacks', '"shipment", registry')
        .replace("parcel = run_checks", "\n        ".join([*steps, "parcel = run_checks"]))
    )
    _check({**_HOOK, _DEST: source}, _REPLACE, (), links=_LINK)


@pytest.mark.parametrize(
    ("files", "question", "before"),
    [(_HOOK, _REPLACE, "parcel = run_checks"), (_TEXT, _QUOTES, "self.content =")],
)
@pytest.mark.parametrize(
    "guard",
    [
        "if True:\n            return",
        "if False:\n            pass\n        else:\n            raise ValueError",
        "if self.ready:\n            return\n        else:\n            raise ValueError",
        "if self.ready:\n            pass\n        elif True:\n            return\n        return",
    ],
)
def test_an_earlier_exit_cannot_supply_a_result(
    files: dict[str, str], question: str, before: str, guard: str
) -> None:
    dest = files[_DEST].replace(before, guard + "\n        " + before)
    _check({**files, _DEST: dest}, question, (), links=_LINK)


@pytest.mark.parametrize(
    "statement",
    [
        'header = "depot=west"',
        'header = ""',
        "if header is not None:\n            return",
        "if self.ready:\n            return\n        elif self.done:\n            return\n        else:\n            return",
    ],
)
def test_the_input_can_reach_the_encoder(statement: str) -> None:
    dest = _TEXT[_DEST].replace("self.content =", statement + "\n        self.content =")
    _check({**_TEXT, _DEST: dest}, _QUOTES, (), links=_LINK)


@pytest.mark.parametrize("expression", ["'='", "'label='", "'el='", "'\"'", "'=\"'"])
def test_the_delimiter_cannot_consume_the_prefix_or_quote(expression: str) -> None:
    helper = _TEXT[_SRC].replace('split(";")', f"split({expression})")
    _check({**_TEXT, _SRC: helper}, _QUOTES, (), links=_LINK)


@pytest.mark.parametrize(
    "report",
    [
        "A manifest has neither a quoted label nor a quoted city.",
        "A manifest lacks a quoted label.",
        "A manifest omits a quoted label.",
        "A manifest contains a quoted label and a quoted city.",
    ],
)
def test_a_missing_or_ambiguous_input_cannot_supply_one_field(report: str) -> None:
    _check(_TEXT, report + " Where" + _QUOTES.split(" Where")[1], (), links=_LINK)


@pytest.mark.parametrize(
    "setup",
    [
        "owner = self\n        owner.callbacks.clear()",
        "owner = self or other\n        owner.callbacks.clear()",
        "owner = typing.cast(Dispatcher, self)\n        owner.callbacks.clear()",
        "owner = cast(Dispatcher, self)\n        owner.callbacks.clear()",
        "owner = self if ready else other\n        owner.callbacks.clear()",
        "owner, = (self,)\n        owner.callbacks.clear()",
        "owner = self\n        owner.callbacks = {}",
        "owner = self\n        other = owner\n        other.callbacks.clear()",
    ],
)
def test_registry_aliases_before_the_call_can_replace_the_handlers(setup: str) -> None:
    dest = "import typing\nfrom typing import cast\n" + _HOOK[_DEST].replace(
        "self, callbacks, parcel", "self, parcel, other=None, ready=True"
    ).replace(
        "parcel = run_checks",
        "callbacks = self.callbacks\n        " + setup + "\n        parcel = run_checks",
    )
    _check({**_HOOK, _DEST: dest}, _REPLACE, (), links=_LINK)


def test_a_registry_captured_from_the_request_still_matches() -> None:
    dest = (
        _HOOK[_DEST]
        .replace("self, callbacks, parcel", "self, order, parcel")
        .replace("parcel = run_checks", "callbacks = order.callbacks\n        parcel = run_checks")
    )
    _check({**_HOOK, _DEST: dest}, _REPLACE, _ORDER, links=_LINK)


def test_a_guarded_encoding_of_an_input_field_reaches_the_helper() -> None:
    dest = (
        _TEXT[_DEST]
        .replace("self, header", "self, payload")
        .replace("self.content =", 'header = self.fields.get("label")\n        self.content =')
        .replace(
            "read_shipping_label(header)",
            "read_shipping_label(header.encode() if header else None)",
        )
    )
    src = (
        _TEXT[_SRC]
        .replace('split(";"', 'split(b";"')
        .replace('startswith("label="', 'startswith(b"label="')
        .replace(".strip(", ".strip(b")
    )
    _check({_SRC: src, _DEST: dest}, _QUOTES, _ORDER, links=_LINK)
    billing = dest.replace('fields.get("label")', 'headers.get("billing")')
    _check({_SRC: src, _DEST: billing}, _QUOTES, (), links=_LINK)
    for mutation in [
        "self.headers = {}",
        "self.headers.clear()",
        "headers = self.headers; headers.clear()",
        'headers = self.headers; headers["billing"] = None',
        'self.headers.pop("billing", None)',
        'del self.headers["billing"]',
        'self.headers["billing"] = None',
        'self.headers["billing"] = ""',
        "self.headers.update(billing=None)",
        "self.headers = payload; payload.clear()",
        'self.headers = payload; payload["billing"] = None',
        "self.headers = dict(billing=None)",
        "payload = {}; self.headers = dict(payload)",
        "payload.clear(); self.headers = dict(payload)",
        "self.headers = dict(payload); owner = self; owner.headers.clear()",
        "self.headers = dict(payload); alias, = (self.headers,); alias.clear()",
        "self.headers = dict(payload); headers = self.headers or {}; headers.pop('billing', None)",
        "(self.headers or {}).pop('billing', None)",
        "headers = self.headers if self.headers else {}; headers.clear()",
        "self.headers = dict(payload); more = {'mapping': self.headers}; more['mapping'].clear()",
        "owner = self or alternate; owner.headers.clear()",
        "discard(self.headers)",
        "setattr(self, 'headers', {})",
        "super().__setattr__('headers', {})",
        "super().__getattribute__('headers').clear()",
        "super(Parcel, self).__delattr__('headers')",
        "setattr(self, name, {})",
        "object.__setattr__(self, 'headers', {})",
        "self.__setattr__('headers', {})",
        "self.__dict__['headers'] = {}",
        "vars(self)['headers'] = {}",
        "self.__dict__.update(headers={})",
        "self.__dict__ = {}",
        "delattr(self, 'headers')",
        "self.__delattr__('headers')",
        'self.headers |= {"billing": None}',
    ]:
        changed = billing.replace(
            "header = self.headers", mutation + "\n        header = self.headers"
        )
        _check({_SRC: src, _DEST: changed}, _QUOTES.replace("shipping", "billing"), (), links=_LINK)
    for before in [
        'self.headers.pop("other", None)',
        "self.other.clear()",
        "self.tags = [self.id]",
        "self.version = self.headers['version']",
        "setattr(self, 'other', {})",
        "super().__setattr__('other', {})",
        "super(Parcel, self).__setattr__('other', {})",
        "object.__setattr__(self, 'other', {})",
        "self.__setattr__('other', {})",
        "self.__dict__['other'] = {}",
        "vars(self)['other'] = {}",
        "other = self.other or {}; other.clear()",
        "self.headers = Headers(payload)",
        "headers = self.other; headers.clear()",
        'self.headers["other"] = None',
    ]:
        changed = billing.replace(
            "header = self.headers", before + "\n        header = self.headers"
        )
        _check(
            {_SRC: src, _DEST: changed}, _QUOTES.replace("shipping", "billing"), _ORDER, links=_LINK
        )
    _check({_SRC: src, _DEST: billing}, _QUOTES.replace("shipping", "billing"), _ORDER, links=_LINK)
    _check(
        {_SRC: src, _DEST: dest.replace("if header else", "if payload else")},
        _QUOTES,
        (),
        links=_LINK,
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "alias = convert\nalias.total_items = foreign",
        "from parcels import convert as alias\nalias.total_items = foreign",
    ],
)
def test_writes_through_an_alias_can_replace_the_helper(prefix: str) -> None:
    dest = _UNITS[_DEST].replace("class Invoice", prefix + "\nclass Invoice")
    _check({**_UNITS, _DEST: dest}, _TOTAL, (), links=_LINK)


def test_a_replaced_value_must_be_available_before_the_callback() -> None:
    dest = _HOOK[_DEST].replace("self, callbacks, parcel", "self, callbacks")
    _check({**_HOOK, _DEST: dest}, _REPLACE, (), links=_LINK)
    valid = dest.replace("parcel = run_checks", "parcel = self.next()\n        parcel = run_checks")
    _check({**_HOOK, _DEST: valid}, _REPLACE, _ORDER, links=_LINK)
    empty = dest.replace("parcel = run_checks", "parcel = None\n        parcel = run_checks")
    _check({**_HOOK, _DEST: empty}, _REPLACE, (), links=_LINK)


def test_the_lookup_must_run_on_the_path_that_encodes_it() -> None:
    before = (
        _TEXT[_DEST]
        .replace("self, header", "self, payload")
        .replace(
            "read_shipping_label(header)",
            "read_shipping_label(header.encode() if header else None)",
        )
    )
    dest = before.replace(
        "self.content =",
        'if payload is not None:\n            header = self.fields.get("label")\n        if payload is None:\n            self.content =',
    )
    src = (
        _TEXT[_SRC]
        .replace('split(";"', 'split(b";"')
        .replace('startswith("label="', 'startswith(b"label="')
        .replace(".strip(", ".strip(b")
    )
    _check({_SRC: src, _DEST: dest}, _QUOTES, (), links=_LINK)
    plain = before.replace(
        "self.content =", 'header = self.fields.get("label")\n        self.content ='
    )
    _check({**_TEXT, _DEST: plain}, _QUOTES, (), links=_LINK)


def test_changes_after_iteration_cannot_remove_the_earlier_use() -> None:
    dest = _HOOK[_DEST] + "        parcel = self.next()\n"
    _check({**_HOOK, _DEST: dest}, _REPLACE, _ORDER, links=_LINK)


@pytest.mark.parametrize("name", ["size", "items", "unknown", "self"])
def test_a_scaled_input_must_be_supplied_by_the_caller(name: str) -> None:
    dest = (
        _UNITS[_DEST]
        .replace("        if amount is None:\n            return None\n", "")
        .replace("total_items(amount)", f"total_items({name})")
    )
    _check({**_UNITS, _DEST: dest}, _TOTAL, (), links=_LINK)


@pytest.mark.parametrize(
    "extra,same",
    [
        ("**kwargs", True),
        ('**{"flag": callbacks.clear()}', False),
        ('**{"key": "other"}', False),
        ("**unknown", False),
    ],
)
def test_forwarded_keywords_only_come_from_the_parameter(extra: str, same: bool) -> None:
    helper = _HOOK[_SRC].replace("callbacks, value):", "callbacks, value, **kwargs):")
    dest = (
        _HOOK[_DEST]
        .replace("callbacks, parcel):", "callbacks, parcel, **kwargs):")
        .replace("callbacks, parcel)\n", f"callbacks, parcel, {extra})\n")
    )
    _check({_SRC: helper, _DEST: dest}, _REPLACE, _ORDER if same else (), links=_LINK)


@pytest.mark.parametrize(
    "condition",
    [
        "if parcel is not None:\n            return",
        "if callbacks is not None:\n            return",
        "if callbacks:\n            raise ValueError",
        "if parcel is None:\n            pass\n        else:\n            return",
    ],
)
def test_an_early_exit_can_exclude_the_incoming_value(condition: str) -> None:
    source = _HOOK[_DEST].replace(
        "parcel = run_checks", condition + "\n        parcel = run_checks"
    )
    _check({**_HOOK, _DEST: source}, _REPLACE, (), links=_LINK)


def test_the_object_being_constructed_is_not_a_supplied_input() -> None:
    dest = _TEXT[_DEST].replace("read_shipping_label(header)", "read_shipping_label(self)")
    _check({**_TEXT, _DEST: dest}, _QUOTES, (), links=_LINK)


def test_an_alias_can_replace_the_constructor() -> None:
    dest = _TEXT[_DEST] + "Alias = Parcel\nAlias.__init__ = object.__init__\n"
    _check({**_TEXT, _DEST: dest}, _QUOTES, (), links=_LINK)


@pytest.mark.parametrize("rebound", [False, True])
def test_assigning_a_field_does_not_rebind_the_same_named_input(rebound: bool) -> None:
    target = "header = 'other'\n        self.header =" if rebound else "self.header ="
    dest = _TEXT[_DEST].replace("self.content =", target)
    _check({**_TEXT, _DEST: dest}, _QUOTES, () if rebound else _ORDER, links=_LINK)


@pytest.mark.parametrize("guarded", [True, False])
def test_stripping_an_entire_header_cannot_extract_a_quoted_field(guarded: bool) -> None:
    guard = '    if not header.startswith("text/plain"):\n        return None\n'
    helper = (
        "def read_shipping_label(header):\n"
        + (guard if guarded else "")
        + """    return header.strip('"')
"""
    )
    question = _QUOTES.replace("shipping header", "text/plain header") if guarded else _QUOTES
    _check({**_TEXT, _SRC: helper}, question, (), links=_LINK)


def test_an_already_isolated_value_can_be_unquoted_directly() -> None:
    helper = """def read_shipping_label(label):
    return label.strip('"')
"""
    dest = _TEXT[_DEST].replace("header", "label")
    _check(
        {_SRC: helper, _DEST: dest},
        _QUOTES.replace(" in the shipping header", ""),
        _ORDER,
        links=_LINK,
    )


@pytest.mark.parametrize("arg", ["billing_header", "shipping_header"])
def test_qualified_header_uses_the_argument_actually_forwarded(arg: str) -> None:
    dest = (
        _TEXT[_DEST]
        .replace("self, header", "self, billing_header, shipping_header")
        .replace("read_shipping_label(header)", f"read_shipping_label({arg})")
    )
    for qualifier in ("billing", "shipping"):
        query = _QUOTES.replace("shipping header", f"{qualifier} header")
        expected = _ORDER if arg == f"{qualifier}_header" else ()
        _check({**_TEXT, _DEST: dest}, query, expected, links=_LINK)
    _check(_TEXT, _QUOTES.replace("shipping header", "billing header"), (), links=_LINK)


def test_an_unrelated_argument_does_not_supply_the_isolated_value() -> None:
    helper = """def read_shipping_label(label):
    return label.strip('"')
"""
    dest = (
        _TEXT[_DEST]
        .replace("self, header", "self, label, address")
        .replace("read_shipping_label(header)", "read_shipping_label(address)")
    )
    _check(
        {_SRC: helper, _DEST: dest}, _QUOTES.replace(" in the shipping header", ""), (), links=_LINK
    )


@pytest.mark.parametrize("names", [("shipping", "billing"), ("shipping_header", "billing_header")])
@pytest.mark.parametrize("prefix", ["A manifest", "A text/plain manifest"])
def test_a_media_type_does_not_replace_a_separate_input_name(
    names: tuple[str, str], prefix: str
) -> None:
    src = _TEXT[_SRC].replace(
        "    for item",
        '    if not header.startswith("text/plain"):\n        return None\n    for item',
    )
    dest = (
        _TEXT[_DEST]
        .replace("self, header", f"self, {names[0]}, {names[1]}")
        .replace("read_shipping_label(header)", f"read_shipping_label({names[1]})")
    )
    query = _QUOTES.replace("A manifest", prefix)
    _check({_SRC: src, _DEST: dest}, query, (), links=_LINK)
    _check({_SRC: src, _DEST: dest}, query.replace("shipping", "billing"), _ORDER, links=_LINK)


def test_an_integer_weight_can_precede_the_input() -> None:
    source = _UNITS[_SRC].replace("amount.crates * (2 * 6)", "(2 * 6) * amount.crates")
    _check({**_UNITS, _SRC: source}, _TOTAL, _ORDER, links=_LINK)
    _check({**_UNITS, _SRC: source.replace("2 * 6", "0 * 6")}, _TOTAL, (), links=_LINK)


@pytest.mark.parametrize("owner", ["self", "order"])
@pytest.mark.parametrize(
    "update",
    [
        "setattr({owner}, '{field}', {{}})",
        "getattr({owner}, '{field}').clear()",
        "getattr(cast(Dispatcher, {owner}), '{field}').clear()",
        "setattr(cast(Dispatcher, {owner}), '{field}', {{}})",
        "{owner}.__getattribute__('{field}').clear()",
        "object.__setattr__({owner}, '{field}', {{}})",
        "{owner}.__setattr__('{field}', {{}})",
        "vars({owner})['{field}'] = {{}}",
        "{owner}.__dict__['{field}'] = {{}}",
    ],
)
def test_a_registry_must_come_from_the_original_field(owner: str, update: str) -> None:
    for name, want in [("callbacks", ()), ("other", _ORDER)]:
        write = update.format(owner=owner, field=name)
        dest = "from typing import cast\n" + _HOOK[_DEST].replace(
            "self, callbacks, parcel", "self, order, parcel"
        ).replace(
            "parcel = run_checks",
            f"{write}\n        callbacks = {owner}.callbacks\n        parcel = run_checks",
        )
        _check({**_HOOK, _DEST: dest}, _REPLACE, want, links=_LINK)


@pytest.mark.parametrize("parent", ["super()", "super(Dispatcher, self)"])
def test_an_inherited_setter_can_replace_the_registry(parent: str) -> None:
    for name, want in [("callbacks", ()), ("other", _ORDER)]:
        dest = (
            _HOOK[_DEST]
            .replace("self, callbacks, parcel", "self, parcel")
            .replace(
                "parcel = run_checks",
                f"{parent}.__setattr__('{name}', {{}})\n        callbacks = self.callbacks\n        parcel = run_checks",
            )
        )
        _check({**_HOOK, _DEST: dest}, _REPLACE, want, links=_LINK)


@pytest.mark.parametrize(
    "expr", ["typing.cast(Dispatcher, self)", "cast(Dispatcher, self)", "(self or fallback)"]
)
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(
    "access_pattern",
    [
        "{expr}.{field}.clear()",
        "getattr({expr}, '{field}').clear()",
        "vars({expr})['{field}'] = {{}}",
        "setattr({expr}, '{field}', {{}})",
    ],
)
def test_inline_owners_can_expose_the_captured_registry(
    expr: str, before: bool, access_pattern: str
) -> None:
    for field, want in [("callbacks", ()), ("other", _ORDER)]:
        access = access_pattern.format(expr=expr, field=field)
        steps = ["callbacks = self.callbacks", "parcel = run_checks"]
        steps.insert(0 if before else 1, access)
        dest = "import typing\nfrom typing import cast\n" + _HOOK[_DEST].replace(
            "self, callbacks, parcel", "self, parcel, fallback=None"
        ).replace("parcel = run_checks", "\n        ".join(steps))
        _check({**_HOOK, _DEST: dest}, _REPLACE, want, links=_LINK)


_PARAMETER = (
    "Our shipment must reuse the label supplied in Parcel-Info. "
    "Where is the label parameter extracted from the field bytes, "
    "and where does parcel initialization feed the result directly into a keyword argument "
    "for body encoding?"
)
_PARAMETERS = {
    _SRC: """
def read_label(raw):
    if not raw or not raw.startswith(b"cargo"):
        return None
    for item in raw.split(b";"):
        if item.startswith(b"label="):
            return item[6:].strip(b'"')
    return None
""",
    _DEST: """
from .convert import read_label

class Parcel:
    def __init__(self, fields, content):
        self.fields = dict(fields)
        info = self.fields.get("parcel-info")
        self.result = encode_parcel(
            content=content, label=read_label(info.encode() if info else None)
        )
""",
}


@pytest.mark.parametrize(
    "query",
    [
        _PARAMETER,
        _PARAMETER.replace(
            "initialization feed the result directly into a keyword argument",
            "constructor pass that value as a named argument",
        ),
        _PARAMETER.replace("body encoding", "parcel encoder").replace(
            "label parameter extracted", "label field parsed"
        ),
    ],
)
def test_an_input_lookup_supplies_a_named_argument(query: str) -> None:
    _check(_PARAMETERS, query, _ORDER, links=_LINK)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_SRC, 'b"label="', 'b"other="'),
        (_SRC, "item[6:]", "item[5:]"),
        (_SRC, 'b";"', '";"'),
        (_DEST, "parcel-info", "other-info"),
        (_DEST, "parcel-info", "parcel-info-id"),
        (_DEST, "self.fields.get", "self.notes.get"),
        (_DEST, ".encode()", ""),
        (_DEST, "info.encode()", "content.encode()"),
        (_DEST, "if info else", "if content else"),
        (_DEST, "content=content", "data=content"),
        (_DEST, "content=content", "body=None, content=content"),
        (_DEST, "content=content", "content=content, body=None"),
        (_DEST, "content=content", "content=None"),
        (_DEST, "info = self.fields", "content = None\n        info = self.fields"),
        (_DEST, "label=read_label", "tag=read_label"),
        (_DEST, "encode_parcel", "encode_note"),
        (_DEST, "encode_parcel", "decode_parcel"),
        (_DEST, "self.result =", "info = 'override'\n        self.result ="),
        (_DEST, "self.result =", "return\n        self.result ="),
        (_DEST, "info = self.fields", "self.fields.clear()\n        info = self.fields"),
    ],
)
def test_lookups_need_the_named_source_bytes_and_destination(path: str, old: str, new: str) -> None:
    assert old in _PARAMETERS[path]
    files = {**_PARAMETERS, path: _PARAMETERS[path].replace(old, new)}
    _check(files, _PARAMETER, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("reuse", "never reuse"),
        ("shipment", "shipment in legacy"),
        ("shipment", "shipment via staging"),
        ("shipment", "shipment on work"),
        ("shipment", "shipment from legacy"),
        ("the label supplied", "the delimiter supplied"),
        ("the label supplied", "the address supplied"),
        ("the label supplied", "the new label supplied"),
        ("Parcel-Info", "Parcel-ID"),
        ("field bytes", "order bytes"),
        ("field bytes", "field bytes from another branch"),
        ("keyword", "positional"),
        ("label parameter", "part parameter"),
        ("body encoding", "body decoding"),
        ("parcel initialization", "order initialization"),
        ("body encoding", "receipt encoding"),
        ("body encoding", "body encoding and storage"),
    ],
)
def test_a_second_operation_or_qualifier_cannot_be_dropped(old: str, new: str) -> None:
    _check(_PARAMETERS, _PARAMETER.replace(old, new), (), links=_LINK)


def test_a_keyword_handoff_requires_the_indexed_call() -> None:
    _check(_PARAMETERS, _PARAMETER, (), links=())


def _guarded_call(
    guard: str,
    *,
    setup: str = "",
    before: str = "self.fields = dict(fields)",
    inside: str = "",
    after: str = "",
    target: str = "self.result",
) -> str:
    prefix, body = _PARAMETERS[_DEST].split("        self.fields = dict(fields)\n")
    prefix = prefix.replace("fields, content", "fields, content, stream")
    body = body.replace("self.result =", f"{target} =")
    return (
        prefix
        + indent(f"{before}\n{setup}\nif {guard} is None:\n", "        ")
        + indent(f"{inside}\n", "            ")
        + indent(body, "    ")
        + indent(after, "        ")
    )


@pytest.mark.parametrize("name", ["content", "stream"])
@pytest.mark.parametrize("encoder", ["encode_parcel", "encode_body"])
def test_a_lookup_needs_the_body_to_be_available_in_the_calling_branch(
    name: str, encoder: str
) -> None:
    code = _guarded_call(name).replace("encode_parcel", encoder)
    _check(
        {**_PARAMETERS, _DEST: code}, _PARAMETER, _ORDER if name == "stream" else (), links=_LINK
    )


@pytest.mark.parametrize("source", ["fields", "notes"])
def test_a_lookup_needs_the_encoding_of_the_selected_input(source: str) -> None:
    code = (
        _PARAMETERS[_DEST]
        .replace("dict(fields)", "Fields(fields)")
        .replace("info.encode()", f"info.encode(self.{source}.encoding)")
    )
    _check(
        {**_PARAMETERS, _DEST: code}, _PARAMETER, _ORDER if source == "fields" else (), links=_LINK
    )


@pytest.mark.parametrize("value", ["body=None", "content=None", "body=None,content=content"])
def test_a_lookup_cannot_rely_on_a_function_name_over_an_absent_body(value: str) -> None:
    code = (
        _PARAMETERS[_DEST].replace("encode_parcel", "encode_body").replace("content=content", value)
    )
    _check({**_PARAMETERS, _DEST: code}, _PARAMETER, (), links=_LINK)


def test_a_delimiter_can_name_a_boundary_parameter() -> None:
    src = {
        k: v.replace("label", "boundary").replace("item[6:]", "item[9:]")
        for k, v in _PARAMETERS.items()
    }
    query = _PARAMETER.replace("label supplied", "delimiter supplied").replace(
        "label parameter", "boundary parameter"
    )
    _check(src, query, _ORDER, links=_LINK)


@pytest.mark.parametrize("guard", ["alias", "stream"])
@pytest.mark.parametrize("encoder", ["encode_body", "encode_parcel"])
def test_a_lookup_cannot_assume_a_local_guard_is_independent(guard: str, encoder: str) -> None:
    code = _guarded_call(guard, setup=f"{guard} = content").replace("encode_parcel", encoder)
    _check({**_PARAMETERS, _DEST: code}, _PARAMETER, (), links=_LINK)


def test_a_lookup_can_replace_the_missing_parameter_with_the_result() -> None:
    code = _guarded_call("stream", target="stream", after="self.result = stream")
    _check({**_PARAMETERS, _DEST: code}, _PARAMETER, _ORDER, links=_LINK)


@pytest.mark.parametrize(
    ("setup", "guard", "valid"),
    [
        ("", "headers", False),
        ("self.stream = stream", "stream", True),
        ("self.buffer = stream", "stream", True),
        ("stream = content", "stream", False),
    ],
)
def test_a_lookup_needs_the_collection_input_on_the_active_branch(
    setup: str, guard: str, valid: bool
) -> None:
    code = (
        _guarded_call(guard, setup=setup)
        .replace("fields, content", "headers, content")
        .replace("dict(fields)", "Fields(headers)")
    )
    _check({**_PARAMETERS, _DEST: code}, _PARAMETER, _ORDER if valid else (), links=_LINK)


@pytest.mark.parametrize("branch", ["before", "inside", "opposite", "later", "absent"])
def test_a_lookup_needs_an_initializer_that_runs_on_its_path(branch: str) -> None:
    init = "self.fields = dict(fields)"
    before = {"before": init, "opposite": f"if stream is not None:\n    {init}"}
    code = _guarded_call(
        "stream",
        before=before.get(branch, ""),
        inside=init if branch == "inside" else "",
        after=init if branch == "later" else "",
    ).replace("class Parcel:", "class Parcel:\n    fields = {}")
    wanted = _ORDER if branch in ("inside", "before") else ()
    _check({**_PARAMETERS, _DEST: code}, _PARAMETER, wanted, links=_LINK)


@pytest.mark.parametrize("name", ["content", "payload"])
@pytest.mark.parametrize("case", ["unchanged", "empty", "guarded", "overwritten"])
@pytest.mark.parametrize("kind", ["keyword", "positional", "expanded", "other"])
def test_a_lookup_needs_the_argument_named_by_the_operation(
    name: str, case: str, kind: str
) -> None:
    code = _guarded_call(
        "content" if case == "guarded" else "stream",
        setup="content = None" if case == "overwritten" else "",
    ).replace("encode_parcel", "encode_content")
    value = "None" if case == "empty" else "content"
    argument = {
        "keyword": f"content={value}",
        "positional": value,
        "expanded": f"*({value},)",
        "other": f"data={value}",
    }
    code = code.replace("content=content", argument[kind])
    query = _PARAMETER.replace("body encoding", f"{name} encoding")
    files = {**_PARAMETERS, _DEST: code.replace("content", name)}
    _check(files, query, _ORDER if case == "unchanged" and kind == "keyword" else (), links=_LINK)


@pytest.mark.parametrize("path", [_SRC, _DEST])
def test_an_unrelated_field_does_not_change_a_direct_scaling_import(path: str) -> None:
    files = dict(_UNITS)
    files[_DEST] = (
        files[_DEST]
        .replace("from parcels import convert", "from .convert import total_items")
        .replace("convert.total_items", "total_items")
    )
    files[path] += """
class Totals:
    def __init__(self, total_items):
        self.total_items = total_items
"""
    _check(files, _TOTAL, _ORDER, links=_LINK)
