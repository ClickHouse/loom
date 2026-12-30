"""A public wrapper and an imported helper can share a name across packages."""

from __future__ import annotations

from typing import Any

import pytest
from loom.file_selection import LinkedPair

from tests.unit.test_sdk_file_handoffs import _REV, _catalog
from tests.unit.test_sdk_file_result_preview import _choice, _row

pytestmark = pytest.mark.asyncio
_WRAPPER = "src/cargo/api.py"
_HELPER = "src/cargo/packing.py"
_EXTRA = "src/cargo/labels.py"
_PUBLIC = "src/parcels/__init__.py"
_FILES = {
    _WRAPPER: """from .packing import pack_order as _pack

def prepare(parcel):
    return parcel.owner

def pack_order(items, *, tags=True):
    '''Build the shipment.'''
    return _pack(items, tags=tags, keep_record_order=True)
""",
    _HELPER: """def pack_order(items, *, tags=True, keep_record_order=False):
    ordered = items if keep_record_order else sorted(items)
    for item in ordered:
        if isinstance(item, dict):
            emit(item.values(), tags)
    return ordered
""",
    _EXTRA: """def attach(shipment):
    return shipment.label
""",
    _PUBLIC: "from cargo.api import pack_order\n",
    "src/cargo/__init__.py": "from .packing import pack_order\n",
}
_QUERY = (
    "My shipment contains a frozendict. "
    "What does parcels.pack_order pass to its helper about record order? "
    "How does the helper process a frozendict?"
)
_LINK = (0, 1, 1, 0)
_PAIR = LinkedPair(_WRAPPER, _HELPER, "indexed_call")


async def _inspect(
    query: str = _QUERY,
    files: dict[str, str] = _FILES,
    *,
    links: tuple[tuple[int, int, int, int], ...] = (_LINK,),
    paths: tuple[str, ...] = (_HELPER, _EXTRA, _WRAPPER),
    texts: dict[str, str] | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> LinkedPair | None:
    catalog = _catalog(files, links)
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(query, rows or [_row(p, files[p]) for p in paths])
    assert not choice.shortlist
    pair, _ = choice.inspect_preview(
        query, sources=local, texts=files if texts is None else texts, expected_commit=_REV
    )
    return pair


@pytest.mark.parametrize("paths", [(_HELPER, _EXTRA, _WRAPPER), (_WRAPPER, _HELPER)])
async def test_only_the_helper_opens_on_the_named_function(paths: tuple[str, ...]) -> None:
    assert await _inspect(paths=paths) == _PAIR


async def test_relative_export_and_forwarded_keywords() -> None:
    files = _FILES | {
        "src/cargo/__init__.py": "from .api import pack_order\n",
        _WRAPPER: _FILES[_WRAPPER].replace("_pack(items,", "_pack(items=items,"),
    }
    query = (
        "My shipment includes a manifest. "
        "How does cargo.pack_order specify the record order for the wrapped function? "
        "Where does the callee check for a manifest?"
    )
    files[_HELPER] = files[_HELPER].replace("dict", "Manifest")
    assert await _inspect(query, files) == _PAIR


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("parcels.", "cargo."),
        ("parcels.", "shipment."),
        ("parcels.", ""),
        ("parcels.", "mobile.parcels."),
        ("pass to its helper", "pass to another stage"),
        ("record order", "record size"),
        ("How does the helper", "How does the exporter"),
        ("process a frozendict", "process a string"),
        ("process a frozendict", "process a frozendict in tests"),
        ("process a frozendict", "process a frozendict without packing"),
        ("process a frozendict", "process a frozendict in only one file"),
        ("My shipment", "Exclude the packing module. My shipment"),
    ],
)
async def test_scope_owner_and_operand_must_agree(old: str, new: str) -> None:
    assert await _inspect(_QUERY.replace(old, new)) is None


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_PUBLIC, "cargo.api", "cargo.packing"),
        (_PUBLIC, "import pack_order", "import pack_order\nglobals()['pack_order'] = other"),
        (_PUBLIC, "cargo.api", "elsewhere.api"),
        (_PUBLIC, "import pack_order", "import pack_order as pack"),
        (_PUBLIC, "import pack_order", "import pack_order\npack_order = prepare"),
        (_PUBLIC, "import pack_order", "import pack_order\nfrom other import *"),
        (_WRAPPER, "from .packing", "from .labels"),
        (_WRAPPER, "as _pack", "as another"),
        (_WRAPPER, "as _pack", "as _pack\ndef change():\n    global _pack\n    _pack = prepare"),
        (_WRAPPER, "as _pack", "as _pack\n_pack = prepare"),
        (_WRAPPER, "tags=True", "tags=True, _pack=None"),
        (_WRAPPER, "def pack_order", "@register\ndef pack_order"),
        (_WRAPPER, "return _pack", "return items\n    return _pack"),
        (_WRAPPER, "return _pack", "_pack"),
        (_WRAPPER, "keep_record_order=True", "keep_record_order=tags"),
        (_WRAPPER, "keep_record_order=True", "keep_record_order=True, unknown=1"),
        (_WRAPPER, "items, tags=tags", "missing, tags=tags"),
        (_WRAPPER, "items, tags=tags", "items, tags=False, keep_record_order=False"),
        (_HELPER, "if keep_record_order", "if tags"),
        (_HELPER, "def pack_order", "dict = int\ndef pack_order"),
        (_HELPER, "def pack_order", "isinstance = other\ndef pack_order"),
        (_HELPER, "if isinstance(item, dict)", "if isinstance(item, list)"),
        (_HELPER, "ordered =", "return items\n    ordered ="),
        (_HELPER, "ordered =", "keep_record_order = False\n    ordered ="),
        (_HELPER, "def pack_order", "@register\ndef pack_order"),
        (_HELPER, "return ordered", "return ordered\n\npack_order = other"),
    ],
)
async def test_verify_exports_imports_and_both_bodies(path: str, old: str, new: str) -> None:
    assert await _inspect(files=_FILES | {path: _FILES[path].replace(old, new)}) is None


@pytest.mark.parametrize(
    "path",
    [
        "parcels/__init__.py",
        "parcels.py",
        "src/parcels.py",
        "src/cargo/api/__init__.py",
        "src/cargo/packing/__init__.py",
        "cargo/api.py",
    ],
)
async def test_competing_roots_and_modules_leave_the_preview_open(path: str) -> None:
    assert await _inspect(files=_FILES | {path: "from cargo.api import pack_order\n"}) is None


async def test_the_helper_and_indexed_call_must_be_unique_and_visible() -> None:
    assert await _inspect(links=()) is None
    assert await _inspect(links=((0, 0, 1, 0),)) is None
    assert await _inspect(links=(_LINK, (1, 0, 0, 1))) is None
    assert await _inspect(paths=(_HELPER, _EXTRA)) is None
    assert await _inspect(paths=(_WRAPPER, _EXTRA)) is None
    assert await _inspect(files=_FILES | {"src/cargo/order.py": _FILES[_HELPER]}) is None


@pytest.mark.parametrize("path", [_PUBLIC, _WRAPPER, _HELPER, _EXTRA])
async def test_stale_and_missing_sources_cannot_choose_a_pair(path: str) -> None:
    assert await _inspect(texts=_FILES | {path: _FILES[path] + "# edited\n"}) is None
    assert await _inspect(texts={p: text for p, text in _FILES.items() if p != path}) is None


@pytest.mark.parametrize("path", [_WRAPPER, _HELPER, _EXTRA])
async def test_every_opening_must_match_the_local_text(path: str) -> None:
    rows = [_row(p, _FILES[p]) for p in (_HELPER, _WRAPPER, _EXTRA)]
    row = next(r for r in rows if r["path"] == path)
    row["body"] = row["body"].replace("def ", "del ")
    assert await _inspect(rows=rows) is None


@pytest.mark.parametrize("path", [_WRAPPER, _HELPER])
async def test_opening_must_belong_to_the_indexed_function(path: str) -> None:
    rows = [_row(p, _FILES[p]) for p in (_HELPER, _WRAPPER)]
    row = next(r for r in rows if r["path"] == path)
    row["symbol"] = "src.cargo.labels::attach"
    assert await _inspect(rows=rows) is None


async def test_both_ends_can_open_on_the_named_declaration() -> None:
    files = _FILES | {
        _WRAPPER: """from cargo.packing import sort as arrange

def sort(items):
    return arrange(items, ignore_route_code=False)
""",
        _HELPER: """def sort(items, ignore_route_code=True):
    if not ignore_route_code:
        return sorted(items, key=priority)
    return list(items)
""",
        _PUBLIC: "from cargo.api import sort\n",
        "src/cargo/__init__.py": "from .packing import sort\n",
    }
    query = (
        "My shipment contains unsorted items. "
        "Which route code option does parcels.sort send to the callee? "
        "What does the wrapped function do with my items?"
    )
    assert await _inspect(query, files, links=((0, 0, 1, 0),)) == _PAIR


async def test_a_slice_of_an_unrelated_declaration_can_open_the_wrapper_path() -> None:
    rows = [_row(p, _FILES[p]) for p in (_HELPER, _WRAPPER)]
    rows[1].update(start_line=4, body="4\t    return parcel.owner\n")
    assert await _inspect(rows=rows) == _PAIR


async def test_mixed_test_results_cannot_confirm_a_pair() -> None:
    rows = [_row(p, _FILES[p]) for p in (_HELPER, _WRAPPER)]
    rows.append(_row("tests/test_packing.py", "def test_order():\n    assert shipped()\n"))
    assert await _inspect(rows=rows) is None


async def test_the_package_export_counts_towards_the_parse_budget() -> None:
    padding = "#" + " " * (130 * 1024) + "\n"
    files = {p: text + padding if p in (_PUBLIC, _WRAPPER) else text for p, text in _FILES.items()}
    assert await _inspect(files=files) is None


async def test_a_pair_requires_the_original_query_and_commit() -> None:
    local = _catalog(_FILES, (_LINK,)).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, [_row(p, _FILES[p]) for p in (_HELPER, _WRAPPER)])
    assert choice.linked_pair(_QUERY, sources=local, expected_commit=_REV) is None
    assert choice.candidate_lines(_QUERY, sources=local, texts=_FILES, expected_commit=_REV) == ()
    for query, commit in ((_QUERY + " More?", _REV), (_QUERY, "c" * 40)):
        assert choice.inspect_preview(
            query, sources=local, texts=_FILES, expected_commit=commit
        ) == (None, ())


async def test_an_option_cannot_match_the_placeholder_for_a_qualified_name() -> None:
    files = {p: text.replace("keep_record_order", "wrapper_pass") for p, text in _FILES.items()}
    assert await _inspect(files=files) is None


async def test_a_rebound_type_cannot_confirm_even_an_exact_name() -> None:
    files = _FILES | {_HELPER: "dict = int\n" + _FILES[_HELPER]}
    assert await _inspect(_QUERY.replace("frozendict", "dict"), files) is None
