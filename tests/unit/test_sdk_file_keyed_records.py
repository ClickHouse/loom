"""Connect a parser to the caller that keys its returned records."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_FILES = ("shop/parser.py", "shop/inventory.py")
_CALL = ((1, 1, 0, 0),)
_QUERY = (
    "I'm tracing stock from a CSV product row. "
    "Where are the individual SKUs and attributes split out, "
    "and where does the inventory choose a lookup key for a product without a description?"
)
_SOURCE = {
    _FILES[0]: """\
import re

def parse_row_products(data):
    products = []
    padding = ' '
    data = data.strip(padding)
    if not data:
        return products
    for item in re.split(',', data):
        try:
            sku, attrs = item.split(';', 1)
        except ValueError:
            sku, attrs = item, ''
        product = {'sku': sku.strip('<>')}
        for attr in attrs.split(';'):
            try:
                name, data = attr.split('=')
            except ValueError:
                break
            product[name.strip(padding)] = data.strip(padding)
        products.append(product)
    return products
""",
    _FILES[1]: '''\
from .parser import parse_row_products

class Inventory:
    """Imports stock from CSV files."""

    @property
    def products(self):
        row = self.rows.get('product')
        index = {}
        if row:
            items = parse_row_products(row)
            for product in items:
                key = product.get('desc') or product.get('sku')
                index[key] = product
        return index
''',
}


def test_follow_the_returned_record_and_its_fallback_field():
    _check(_SOURCE, _QUERY, _FILES, links=_CALL)
    sources = {p: t.replace("get('desc')", "get('id')") for p, t in _SOURCE.items()}
    _check(sources, _QUERY.replace("a description", "an id"), _FILES, links=_CALL)
    _check(sources, _QUERY.replace("a description", "an identity"), (), links=_CALL)


def test_regular_plurals_and_unabbreviated_names():
    changes = [
        ("product", "ticket"),
        ("sku", "code"),
        ("attrs", "fields"),
        ("desc", "label"),
        ("Inventory", "Counter"),
        ("re.split(',', data)", "data.split(',')"),
        ("row = self.rows", "raw = self.rows"),
        ("if row:", "if raw:"),
        ("tickets(row)", "tickets(raw)"),
    ]
    sources = dict(_SOURCE)
    for old, new in changes:
        sources = {p: t.replace(old, new) for p, t in sources.items()}
    question = (
        "A ticket row contains several entries. Where are the codes and fields split "
        "and where does the counter select a key for a ticket without a label?"
    )
    _check(sources, question, _FILES, links=_CALL)


@pytest.mark.parametrize(
    "old,new",
    [
        ("SKUs", "IDs"),
        ("SKUs", "SKUIds"),
        ("attributes", "amounts"),
        ("CSV", "XML"),
        ("product row", "product sheet"),
        ("product row", "non-product row"),
        ("product row", "product row outside shop"),
        ("inventory", "warehouse"),
        ("a product without", "a shipment without"),
        ("description", "discount"),
        ("a CSV", "a CSV without taxes in a"),
        ("a CSV", "a CSV excluding archived items in a"),
        ("stock", "stock in three files"),
        ("key", "key or value"),
        ("description?", "description and where are orders filed?"),
        ("description?", "description, except in tests?"),
    ],
)
def test_other_scopes_fields_and_requests_cannot_be_ignored(old, new):
    _check(_SOURCE, _QUERY.replace(old, new), (), links=_CALL)


@pytest.mark.parametrize(
    "old,new",
    [
        ("re.split(',', data)", "re.split(',', other)"),
        ("import re", "import other as re"),
        ("import re", "import re\nre.split = substitute"),
        ("import re", "import re\nValueError = Other"),
        ("item.split(';', 1)", "other.split(';', 1)"),
        ("item.split(';', 1)", "item.split(';', True)"),
        ("item.split(';', 1)", "item.split('=')"),
        ("sku, attrs = item,", "sku, attrs = other,"),
        ("sku.strip", "item.strip"),
        ("'sku':", "'other':"),
        ("attrs.split", "other.split"),
        ("attr.split", "other.split"),
        ("attr.split('=')", "attr.split(';')"),
        ("attr.split('=')", "attr.split(':=;')"),
        ("attr.split('=')", "attr.split(',')"),
        ("re.split(',', data)", "data.split(';')"),
        ("get('desc')", r"get('\udfff')"),
        ("'sku'", r"'\ud800'"),
        ("product[name", "other[name"),
        ("= data.strip(padding)\n        products", "= item.strip(padding)\n        products"),
        ("products.append(product)", "products.append(other)"),
        ("    return products\n", "    return other\n"),
        ("products.append(product)", "continue\n        products.append(product)"),
        ("from .parser", "from .other"),
        ("@property", "@cached"),
        ("@property", "property = other\n    @property"),
        ("def products(self)", "def products(self, *, other)"),
        ("class Inventory:", "@replace\nclass Inventory:"),
        ("def parse_row_products", "@replace\ndef parse_row_products"),
        ("return index", "return index\ndef swap():\n    global property\n    property = other"),
        ("return index", "return index\nInventory.products = other"),
        ("row = self.rows.get('product')", "row = self.rows.get('other')"),
        ("parse_row_products(row)", "parse_row_products(another)"),
        ("product in items", "product in other"),
        ("get('desc')", "get('other')"),
        (" or product", " or other"),
        ("or product.get('sku')", "or product.get('price')"),
        (" or ", " and "),
        ("index[key] = product", "index[other] = product"),
        ("index[key] = product", "index[key] = other"),
        ("return index", "return {}"),
        ("return index", "return index\nparse_row_products = other"),
    ],
)
def test_the_report_cannot_substitute_for_the_split_or_key_selection(old, new):
    changed = {p: t.replace(old, new) for p, t in _SOURCE.items()}
    assert changed != _SOURCE
    _check({p: t + "# " + _QUERY + "\n" for p, t in changed.items()}, _QUERY, (), links=_CALL)


@pytest.mark.parametrize("links", [(), ((0, 0, 1, 1),), ((1, 0, 0, 0),)])
def test_no_checkout_read_without_a_matching_call(links):
    catalog = _catalog(_SOURCE, links)
    read = Mock(return_value=_SOURCE)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred and not deferred.shortlist(_QUERY, expected_commit=_REV)
    read.assert_not_called()
    _check(_SOURCE, _QUERY, (), links=links)


def test_two_matching_callers_leave_the_file_pair_open():
    competing = _SOURCE | {"shop/store.py": _SOURCE[_FILES[1]]}
    _check(competing, _QUERY, (), links=_CALL + ((2, 1, 0, 0),))


@pytest.mark.parametrize(
    "path,text",
    [
        ("shop/parser/__init__.py", "pass\n"),
        ("shop/alternate.py", "def parse_row_products(data): return []\n"),
        (_FILES[0], "def swap():\n    global parse_row_products\n    parse_row_products = other\n"),
        (_FILES[1], "def swap():\n    global Inventory\n    Inventory = Other\n"),
    ],
)
def test_shadowed_imports_and_global_rebinding_rule_out_the_call(path, text):
    _check(_SOURCE | {path: _SOURCE.get(path, "") + text}, _QUERY, (), links=_CALL)


@pytest.mark.parametrize("delimiter", ["-", "#", " ", "&"])
def test_a_literal_separator_is_gone_after_splitting_every_record(delimiter):
    sources = {
        p: t.replace("re.split(',', data)", f"re.split('{delimiter}', data)").replace(
            "item.split(';', 1)", f"item.split('{delimiter}', 1)"
        )
        for p, t in _SOURCE.items()
    }
    _check(sources, _QUERY, (), links=_CALL)


@pytest.mark.parametrize("separator", ["'=', 1", "';'"])
def test_the_first_split_may_leave_one_valid_attribute(separator):
    sources = {
        p: t.replace("item.split(';', 1)", f"item.split({separator})") for p, t in _SOURCE.items()
    }
    _check(sources, _QUERY, _FILES, links=_CALL)


def test_the_property_must_read_the_imported_helper_by_its_bound_name():
    sources = {
        p: t.replace("parse_row_products", "__parse_row_products").replace(
            "class Inventory:", "_Inventory__parse_row_products = list\nclass Inventory:"
        )
        for p, t in _SOURCE.items()
    }
    _check(sources, _QUERY, (), links=_CALL)


def test_a_property_local_key_cannot_overwrite_the_record_after_name_mangling():
    sources = dict(_SOURCE)
    sources[_FILES[1]] = (
        sources[_FILES[1]]
        .replace("for product in", "for __product in")
        .replace("product.get", "__product.get")
        .replace("key = ", "_Inventory__product = ")
        .replace("index[key] = product", "index[_Inventory__product] = __product")
    )
    _check(sources, _QUERY, (), links=_CALL)


def test_the_class_must_bind_the_property():
    sources = dict(_SOURCE)
    sources[_FILES[1]] = sources[_FILES[1]].replace("@property", "global products\n    @property")
    _check(sources, _QUERY, (), links=_CALL)


def test_a_private_global_in_the_class_can_replace_the_import():
    sources = {
        path: text.replace("parse_row_products", "_Inventory__parse_row_products").replace(
            "@property",
            "global __parse_row_products\n    __parse_row_products = list\n    @property",
        )
        for path, text in _SOURCE.items()
    }
    _check(sources, _QUERY, (), links=_CALL)


@pytest.mark.parametrize("step", ["Inventory.products = None", "del Inventory.products"])
def test_a_sibling_class_can_replace_a_property_at_import(step):
    sources = dict(_SOURCE)
    sources[_FILES[1]] += f"\nclass Override:\n    {step}\n"
    _check(sources, _QUERY, (), links=_CALL)


def test_a_property_on_an_unrelated_class_does_not_replace_the_target():
    sources = dict(_SOURCE)
    sources[_FILES[1]] += "\nclass Other:\n    pass\nclass Override:\n    Other.products = None\n"
    _check(sources, _QUERY, _FILES, links=_CALL)


@pytest.mark.parametrize("path", _FILES)
@pytest.mark.parametrize("step", ["re.split = None", "del re.split"])
def test_replacing_the_parser_dependency_in_either_module_invalidates_the_flow(path, step):
    sources = dict(_SOURCE)
    sources[path] += (
        f"\nimport re\nclass Override:\n    {step}\n"
        if path == _FILES[1]
        else f"\nclass Override:\n    {step}\n"
    )
    _check(sources, _QUERY, (), links=_CALL)


def test_a_module_attribute_does_not_replace_a_property_on_a_different_class():
    sources = dict(_SOURCE)
    sources[_FILES[1]] += "\nclass Other:\n    pass\nOther.products = None\n"
    _check(sources, _QUERY, _FILES, links=_CALL)
