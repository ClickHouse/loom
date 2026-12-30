"""An imported initializer and its caller can explain different parts of a report."""

from __future__ import annotations

from typing import Any

import pytest
from loom.file_selection import LinkedPair

from tests.unit.test_sdk_file_handoffs import _REV, _catalog
from tests.unit.test_sdk_file_result_preview import _choice, _row

pytestmark = pytest.mark.asyncio
_ORIGIN = "lib/postage.py"
_TARGET = "lib/rates.py"
_OTHER = "lib/stock.py"
_FILES = {
    _ORIGIN: """from .rates import Estimate

def print_receipt(parcel):
    estimate = Estimate(parcel.region)
    receipt = parcel.receipt()
    receipt.surcharge = estimate.total()
    return receipt
""",
    _TARGET: """class Estimate:
    def __init__(self, region):
        try:
            self.rate = read_table(region)
        except (MissingZone, LookupError):
            self.rate = None

    def total(self):
        return self.rate or 0
""",
    _OTHER: """def reserve(product):
    return product.quantity
""",
}
_QUERY = (
    "I shipped a parcel with an unknown region. "
    "How does the receipt get its surcharge? "
    "How does the estimator handle a MissingZone while reading the table?"
)


async def _compare(
    query: str = _QUERY,
    files: dict[str, str] = _FILES,
    *,
    paths: tuple[str, ...] = (_ORIGIN, _OTHER, _TARGET),
    texts: dict[str, str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    linked: bool = True,
) -> LinkedPair | None:
    catalog = _catalog(files, ((0, 0, 1, 0),) if linked else ())
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(query, rows or [_row(p, files[p]) for p in paths])
    pair, _ = choice.inspect_preview(
        query, sources=local, texts=files if texts is None else texts, expected_commit=_REV
    )
    assert not choice.shortlist
    return pair


@pytest.mark.parametrize("paths", [(_ORIGIN, _OTHER, _TARGET), (_TARGET, _ORIGIN)])
async def test_distinct_actions_and_a_visible_constructor(paths: tuple[str, ...]) -> None:
    assert await _compare(paths=paths) == LinkedPair(_ORIGIN, _TARGET, "indexed_call")


@pytest.mark.parametrize("write", ["amount", "amount + 5", "2 * amount"])
async def test_result_can_reach_a_guarded_field_write(write: str) -> None:
    source = _FILES[_ORIGIN].replace(
        "receipt.surcharge = estimate.total()",
        "amount = estimate.total()\n    if amount:\n        receipt.surcharge = " + write,
    )
    target = _FILES[_TARGET].replace("(MissingZone, LookupError)", "MissingZone")
    files = _FILES | {_ORIGIN: source, _TARGET: target}
    assert await _compare(files=files) == LinkedPair(_ORIGIN, _TARGET, "indexed_call")


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("MissingZone", "MissingRate"),
        _QUERY.replace("MissingZone", "missingZone"),
        _QUERY.replace("MissingZone", "errors.MissingZone"),
        _QUERY.replace("surcharge", "discount"),
        _QUERY.replace("region.", "region. Search only one file."),
        _QUERY.replace("How does the estimator", "In tests, how does the estimator"),
        _QUERY.replace("a MissingZone", "a MissingZone or LookupError"),
        "Only in the postage file, " + _QUERY,
        "Exclude rates. " + _QUERY,
        _QUERY[:-1] + " and which rate is returned?",
    ],
)
async def test_another_intent_or_name_keeps_the_choice_open(query: str) -> None:
    assert await _compare(query) is None


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_ORIGIN, ".rates", ".other"),
        (_ORIGIN, "import Estimate", "import Estimate as Local"),
        (_ORIGIN, "def print_receipt", "Estimate = str\n\ndef print_receipt"),
        (_ORIGIN, "print_receipt(parcel)", "print_receipt(parcel, Estimate)"),
        (_ORIGIN, "estimate = Estimate", "estimate = get_estimate"),
        (_ORIGIN, "estimate = Estimate", "return None\n    estimate = Estimate"),
        (_ORIGIN, "estimate = Estimate", "def nested():\n        estimate = Estimate"),
        (_ORIGIN, "receipt =", "estimate = fake()\n    receipt ="),
        (_ORIGIN, "estimate.total()", "estimate.other()"),
        (_ORIGIN, "estimate.total()", "fixed()"),
        (_ORIGIN, "estimate.total()", "other.total()"),
        (
            _ORIGIN,
            "receipt.surcharge = estimate.total()",
            "receipt.surcharge = 1\n    estimate.total()",
        ),
        (
            _ORIGIN,
            "receipt.surcharge = estimate.total()",
            "amount = estimate.total()\n    amount = 1\n    receipt.surcharge = amount",
        ),
        (_TARGET, "class Estimate:", "class Estimate(Base):"),
        (_TARGET, "class Estimate:", "class Estimate:\n    def __new__(cls, *args): return None"),
        (_TARGET, "(MissingZone, LookupError)", "LookupError"),
        (
            _TARGET,
            "(MissingZone, LookupError)",
            "LookupError:  # MissingZone\n            pass\n        except ValueError",
        ),
        (_TARGET, "try:", "MissingZone = LookupError\n        try:"),
        (_TARGET, "def total", "def different"),
    ],
)
async def test_the_graph_alone_cannot_confirm_a_connection(path: str, old: str, new: str) -> None:
    assert old in _FILES[path]
    assert await _compare(files=_FILES | {path: _FILES[path].replace(old, new)}) is None


@pytest.mark.parametrize(
    ("path", "original", "write"),
    [
        (_ORIGIN, "receipt =", "estimate.total = parcel.flat_fee\n    receipt ="),
        (_ORIGIN, "receipt =", "setattr(estimate, 'total', parcel.flat_fee)\n    receipt ="),
        (_ORIGIN, "receipt =", "estimate.__dict__['total'] = parcel.flat_fee\n    receipt ="),
        (_ORIGIN, "def print_receipt", "Estimate.total = flat_fee\n\ndef print_receipt"),
        (_TARGET, "try:", "self.total = lambda: 42\n        try:"),
        (_TARGET, "try:", "setattr(self, name, callback)\n        try:"),
        (_TARGET, "return self.rate or 0", "return self.rate or 0\n\nEstimate.total = flat_fee"),
        (
            _TARGET,
            "def total",
            "def __getattribute__(self, name): return lambda: 0\n\n    def total",
        ),
    ],
)
async def test_replaced_instance_methods_are_not_verified(
    path: str, original: str, write: str
) -> None:
    files = _FILES | {path: _FILES[path].replace(original, write)}
    assert await _compare(files=files) is None


async def test_both_files_and_the_indexed_edge_are_required() -> None:
    assert await _compare(linked=False) is None
    assert await _compare(paths=(_ORIGIN, _OTHER)) is None
    assert await _compare(paths=(_OTHER, _TARGET)) is None


async def test_the_two_parsed_files_share_the_source_budget() -> None:
    padding = "#" + " " * (130 * 1024) + "\n"
    files = {path: text + padding if path != _OTHER else text for path, text in _FILES.items()}
    assert await _compare(files=files) is None


async def test_a_lone_carriage_return_changes_python_line_numbers() -> None:
    files = _FILES | {_ORIGIN: _FILES[_ORIGIN] + "# trailer\r# end\n"}
    assert await _compare(files=files) is None


async def test_a_unique_class_name_cannot_confirm_a_mismatched_handler() -> None:
    target = _FILES[_TARGET].replace("MissingZone, ", "")
    files = _FILES | {_TARGET: target}
    local = _catalog(files).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, [_row(p, body) for p, body in files.items()])
    assert choice.linked_pair(_QUERY, sources=local, expected_commit=_REV) is None
    assert (
        choice.inspect_preview(_QUERY, sources=local, texts=files, expected_commit=_REV)[0] is None
    )


async def test_two_possible_callers_leave_the_preview_open() -> None:
    files = _FILES | {_OTHER: _FILES[_ORIGIN].replace("print_receipt", "send_receipt")}
    local = _catalog(files, ((0, 0, 1, 0), (2, 0, 1, 0))).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, [_row(p, body) for p, body in files.items()])
    assert (
        choice.inspect_preview(_QUERY, sources=local, texts=files, expected_commit=_REV)[0] is None
    )


async def test_the_caller_cannot_reuse_a_preview_for_changed_text_or_revision() -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, [_row(p, body) for p, body in _FILES.items()])
    for query, revision in ((_QUERY + " Again?", _REV), (_QUERY, "b" * 40)):
        assert choice.inspect_preview(
            query, sources=local, texts=_FILES, expected_commit=revision
        ) == (None, ())


@pytest.mark.parametrize("path", tuple(_FILES))
async def test_check_every_visible_opening_and_digest(path: str) -> None:
    rows = [_row(p, text) for p, text in _FILES.items()]
    row = next(r for r in rows if r["path"] == path)
    row["body"] = row["body"].replace("def ", "del ")
    assert await _compare(rows=rows) is None
    assert await _compare(texts=_FILES | {path: _FILES[path] + "# local edit\n"}) is None
    assert await _compare(texts={p: t for p, t in _FILES.items() if p != path}) is None


@pytest.mark.parametrize("field", ["symbol", "end_line", "kind"])
@pytest.mark.parametrize("path", [_ORIGIN, _TARGET])
async def test_the_visible_routine_must_be_the_indexed_one(path: str, field: str) -> None:
    rows = [_row(p, text) for p, text in _FILES.items()]
    row = next(r for r in rows if r["path"] == path)
    row[field] = {"symbol": "lib.stock::reserve", "end_line": row["end_line"] + 1, "kind": "class"}[
        field
    ]
    assert await _compare(rows=rows) is None
