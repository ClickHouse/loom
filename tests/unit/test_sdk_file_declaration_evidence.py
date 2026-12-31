"""An explicit request for declaration evidence leaves the file choice open."""

from __future__ import annotations

import ast
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from loom import file_claims, file_declaration_evidence, file_linked_preview, file_passage_terms
from loom.file_sources import SourceCatalog

from tests.unit import test_sdk_file_branches as branches
from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_DRIVER = "lib/driver.py"
_BATCH = "lib/batch.py"
_LABEL = "lib/label.py"
_RUN = "def deliver():\n    with Parcel() as cargo:\n        cargo.send()\n"
_MODEL = "class Parcel:\n    def route_label(self):\n        return print_label(self.zone)\n"
_FORMAT = "def print_label(zone):\n    return zone.title()\n"
_FILES = {_DRIVER: _RUN, _BATCH: _MODEL, _LABEL: _FORMAT}
_LINKS = ((0, 0, 1, 0), (1, 1, 2, 0))
_USE = (
    "We use a Parcel on each trip but keep the driver running. "
    "What opens the parcel, and where does the driver release it after delivery?"
)
_MEMBER = (
    "Our Parcel shows a route label after an address change. "
    "What keeps that label visible, and how does the screen update it after a reroute?"
)
_KEY = (
    "Our @save_changes operation fails when a row has no address. "
    "Which option does the extension set, and where does the writer read that option?"
)
_DECLARATION = (
    "SAVE_CHANGES = 'action'\n"
    "def save_changes(item):\n"
    + "\n" * 6
    + "    action = SAVE_CHANGES\n"
    + "\n" * 6
    + "    return item.add(action)\n"
)
_READER = (
    "def flush(table):\n"
    "    if table[SAVE_CHANGES]:\n"
    "        return True\n" + "\n" * 12 + "    return table[SAVE_CHANGES]\n"
)


def _local(
    files: dict[str, str] = _FILES, links: tuple[tuple[int, int, int, int], ...] = _LINKS
) -> SourceCatalog:
    local = _catalog(files, links).with_sources(files, expected_commit=_REV)
    assert local is not None
    return local


def test_calls_name_the_indexed_caller_and_target_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    local = _local()
    monkeypatch.setattr(file_passage_terms, "ranked", Mock(side_effect=AssertionError))
    for query, kind, caller, target in (
        (_USE, "indexed_class_call", (_DRIVER, 1, 3), (_BATCH, 1, 3)),
        (_MEMBER, "indexed_member_call", (_BATCH, 2, 3), (_LABEL, 1, 2)),
    ):
        (fact,) = local.declaration_evidence(query, expected_commit=_REV)
        assert (fact.kind, fact.origin, fact.related) == (kind, caller, target)
        assert not local.declaration_evidence(query, expected_commit="b" * 40)
        assert not local.shortlist(query, expected_commit=_REV)
        assert not local.catalog.source_paths_for(query, expected_commit=_REV)


def test_key_spelling_reports_the_declaration_and_bounded_sections() -> None:
    local = _local({_BATCH: _DECLARATION, _DRIVER: _READER}, ())
    assert local.declaration_evidence(_KEY, expected_commit=_REV) == (
        ("matching_key_spelling", (_BATCH, 2, 16), (_DRIVER, 1, 8)),
        ("matching_key_spelling", (_BATCH, 2, 16), (_DRIVER, 9, 16)),
    )


@pytest.mark.parametrize("linked", [True, False])
def test_copy_analysis_shares_a_tree_with_later_checks_in_a_large_catalog(linked: bool) -> None:
    batch = (_DECLARATION + "\n" if linked else "") + branches._IMPL
    reader = _READER if linked else "def add(queue, item):\n    queue.append(item)\n"
    files = {_BATCH: batch, _DRIVER: reader}
    padding = ("#" + "-" * 1022 + "\n") * 131
    files.update({f"lib/docs{i}.py": padding for i in range(4)})
    catalog = _catalog(files, ())
    with patch.object(ast, "parse", wraps=ast.parse) as parse:
        local = catalog.with_sources(files, expected_commit=_REV)
    assert local
    assert sum(call.args[0] == batch for call in parse.call_args_list) == 1
    if linked:
        assert len(local.declaration_evidence(_KEY, expected_commit=_REV)) == 2


def test_linked_returns_share_the_setup_parse_budget() -> None:
    padding = ("#" + "-" * 1022 + "\n") * 129
    files = {_BATCH: _DECLARATION + padding, _DRIVER: _READER + padding}
    local = _local(files, ())
    assert local.declaration_evidence(_KEY, expected_commit=_REV) == (
        ("matching_key_spelling", (_BATCH, 2, 16), (_DRIVER, 1, 8)),
        ("matching_key_spelling", (_BATCH, 2, 16), (_DRIVER, 9, 16)),
    )


@pytest.mark.parametrize("padding", range(8))
@pytest.mark.parametrize("read_first", [True, False])
def test_a_key_section_stays_inside_the_reader(padding: int, read_first: bool) -> None:
    read = "    item = table[SAVE_CHANGES]\n"
    body = "    pass\n" * 5
    files = {
        _BATCH: _DECLARATION,
        _DRIVER: (
            "def previous():\n    return None\n"
            + "\n" * padding
            + "def flush(table):\n"
            + (read + body if read_first else body + read)
            + "    return item\ndef following():\n    return None\n"
        ),
    }
    local = _local(files, ())
    start = padding + 3
    assert local.declaration_evidence(_KEY, expected_commit=_REV) == (
        ("matching_key_spelling", (_BATCH, 2, 16), (_DRIVER, start, start + 7)),
    )
    assert not local.shortlist(_KEY, expected_commit=_REV)


@pytest.mark.parametrize(
    "previous",
    [
        "def before(obj):\n    return obj.SAVE_CHANGES\n",
        "\n" * 6 + "def before(obj):\n    return (obj\n        .SAVE_CHANGES)\n",
        "def before(obj):\n    obj.SAVE_CHANGES *= 2\n",
        "def before(obj):\n    del obj.SAVE_CHANGES\n",
        "from obj.SAVE_CHANGES import other\n",
    ],
)
@pytest.mark.parametrize("item", ["log(SAVE_CHANGES)", "table[SAVE_CHANGES]"])
def test_a_neighboring_member_cannot_lend_its_link_to_a_bare_name(previous: str, item: str) -> None:
    reader = (
        previous
        + f"def flush(table):\n    item = {item}\n"
        + "    pass\n" * 5
        + "    return item\n"
    )
    local = _local({_BATCH: _DECLARATION, _DRIVER: reader}, ())
    assert not local.declaration_evidence(_KEY, expected_commit=_REV)


@pytest.mark.parametrize("same_line", [True, False])
def test_a_normalized_identifier_does_not_borrow_another_occurrences_spelling(
    same_line: bool,
) -> None:
    # The Roman numeral and the three letters have the same UTF-8 byte count.
    literal = "obj.SAVE_III"
    normalized = "log(SAVE_\N{ROMAN NUMERAL THREE})"
    previous = "" if same_line else f"def before(obj):\n    return {literal}\n"
    value = f"{literal} or {normalized}" if same_line else normalized
    reader = (
        previous + f"def flush(obj):\n    item = {value}\n" + "    pass\n" * 5 + "    return item\n"
    )
    writer = _DECLARATION.replace("CHANGES", "III").replace("changes", "iii")
    local = _local({_BATCH: writer, _DRIVER: reader}, ())
    assert not local.declaration_evidence(_KEY.replace("changes", "iii"), expected_commit=_REV)


def test_a_shifted_section_cannot_include_a_second_load_in_a_closure() -> None:
    reader = (
        "\n" * 5
        + "def flush(table):\n    item = table[SAVE_CHANGES]\n"
        + "\n" * 4
        + "    other = lambda: log(SAVE_CHANGES)\n    return item\n"
    )
    local = _local({_BATCH: _DECLARATION, _DRIVER: reader}, ())
    assert not local.declaration_evidence(_KEY, expected_commit=_REV)


def test_a_shifted_section_cannot_overlap_another_read() -> None:
    reader = "def flush(table):\n    item = table[SAVE_CHANGES]\n" + "\n" * 6
    files = {_BATCH: _DECLARATION, _DRIVER: reader + "    return table[SAVE_CHANGES]\n"}
    assert not _local(files, ()).declaration_evidence(_KEY, expected_commit=_REV)


@pytest.mark.parametrize(
    "reader",
    [
        "def other(table):\n    return table[SAVE_CHANGES]\n",
        "result = table[SAVE_CHANGES]\n",
        "# previous reader uses SAVE_CHANGES\n",
        "def outer(table):\n    def nested():\n        return table[SAVE_CHANGES]\n",
        "def outer(table):\n    return lambda: table[SAVE_CHANGES]\n",
        "def outer(table, key=SAVE_CHANGES):\n    return table[key]\n",
    ],
)
def test_two_reads_in_a_key_section_leave_the_reader_unknown(reader: str) -> None:
    files = {
        _BATCH: _DECLARATION,
        _DRIVER: reader
        + "def flush(table):\n    item = table[SAVE_CHANGES]\n"
        + "\n" * 5
        + "    return item\n",
    }
    assert not _local(files, ()).declaration_evidence(_KEY, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        "Only inspect the first file. " + _MEMBER,
        "Our second driver is hidden. " + _MEMBER,
        _MEMBER + "\n",
        _MEMBER + " Please include the tests.",
        _MEMBER.replace("Parcel", "Parcel.unknown"),
        _MEMBER.replace("Parcel", "Parcel::unknown"),
        _MEMBER.replace("route label", "reroute labels"),
        _MEMBER.replace("screen update", "screen call"),
        _MEMBER.replace("Parcel", "OtherParcel"),
        _MEMBER.replace("Parcel", "Parcel and UnknownOwner"),
        _MEMBER.replace("after a reroute", "without the label module"),
        _USE.replace("the parcel", "the box"),
        _USE.replace("where does the driver", "where does InvoiceManager"),
    ],
)
def test_unrelated_names_and_restrictions_leave_no_evidence(query: str) -> None:
    assert not _local().declaration_evidence(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "files, links, query",
    [
        (_FILES, (), _MEMBER),
        (_FILES, ((2, 0, 1, 1),), _MEMBER),
        (_FILES, ((0, 0, 1, 0),), _MEMBER),
        (_FILES, _LINKS + ((1, 1, 0, 0),), _MEMBER),
        (_FILES, _LINKS + ((2, 0, 1, 0),), _USE),
        (_FILES | {_BATCH: _MODEL + _MODEL}, _LINKS, _MEMBER),
        (_FILES | {_LABEL: _FORMAT + _FORMAT}, _LINKS, _MEMBER),
        (_FILES | {_BATCH: _MODEL.replace("route_label", "route_label2")}, _LINKS, _MEMBER),
        (
            _FILES | {_DRIVER: _RUN.replace("with ", "# with ").replace("        ", "    ")},
            _LINKS,
            _USE,
        ),
        (
            _FILES | {_BATCH: _MODEL.replace("print_label(self.zone)", "'print_label(self.zone)'")},
            _LINKS,
            _MEMBER,
        ),
    ],
)
def test_missing_calls_and_competing_declarations(
    files: dict[str, str], links: tuple[tuple[int, int, int, int], ...], query: str
) -> None:
    assert not _local(files, links).declaration_evidence(query, expected_commit=_REV)


def test_a_call_from_another_member_cannot_confirm_a_link() -> None:
    model = _MODEL.replace("print_label(self.zone)", "self.zone") + (
        "    def format(self):\n        return print_label(self.zone)\n"
    )
    local = _local(_FILES | {_BATCH: model}, _LINKS + ((1, 2, 2, 0),))
    assert not local.declaration_evidence(_MEMBER, expected_commit=_REV)


def test_a_strict_check_retains_its_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    local = _local()
    monkeypatch.setattr(file_claims, "recognized", Mock(return_value=True))
    assert not local.declaration_evidence(_MEMBER, expected_commit=_REV)


@pytest.mark.parametrize(
    "replacement",
    [
        _FORMAT.replace("print_label", "print_price"),
        'def print_price(msg):\n    return "print_label"\n',
        "def print_price(x):\n    return x # print_label\n",
        "def print_label(x): return x\n# shortened range\n",
        "class print_label:\n    value = 1".ljust(len(_FORMAT) - 1) + "\n",
        "class Page:\n    def print_label(): pass".ljust(len(_FORMAT) - 1) + "\n",
    ],
)
def test_a_same_size_source_missing_its_target_cannot_confirm_a_call(replacement: str) -> None:
    source = _FILES | {_LABEL: replacement}
    local = _catalog(_FILES, _LINKS).with_sources(source, expected_commit=_REV)
    assert local
    assert not local.declaration_evidence(_MEMBER, expected_commit=_REV)


def test_a_class_pattern_is_not_a_constructor_call() -> None:
    old = "def deliver(cargo):\n    with Parcel() as item:\n        return item.send()\n"
    new = "def deliver(cargo):\n    match cargo:\n        case Parcel(): return 1     \n"
    assert len(old) == len(new)
    files = _FILES | {_DRIVER: old}
    catalog = _catalog(files, _LINKS)
    original = catalog.with_sources(files, expected_commit=_REV)
    assert original and original.declaration_evidence(_USE, expected_commit=_REV)
    local = catalog.with_sources(files | {_DRIVER: new}, expected_commit=_REV)
    assert local and not local.declaration_evidence(_USE, expected_commit=_REV)


@pytest.mark.parametrize(
    "line", ["return lambda: print_label(self.zone)", "def inner(): return print_label(self.zone)"]
)
def test_a_nested_call_does_not_belong_to_the_method(line: str) -> None:
    files = _FILES | {_BATCH: _MODEL.replace("return print_label(self.zone)", line)}
    local = _local(files)
    assert not local.declaration_evidence(_MEMBER, expected_commit=_REV)


def test_async_and_decorated_declarations_start_at_the_definition() -> None:
    source = _FILES | {
        _BATCH: _MODEL.replace("    def", "    @property\n    def"),
        _LABEL: "@trace\nasync " + _FORMAT,
    }
    # The fixture lists synchronous functions. Keep identical offsets and line numbers.
    indexed = source | {_LABEL: source[_LABEL].replace("async def", "def      ")}
    local = _catalog(indexed, _LINKS).with_sources(source, expected_commit=_REV)
    assert local
    assert local.declaration_evidence(_MEMBER, expected_commit=_REV) == (
        ("indexed_member_call", (_BATCH, 3, 4), (_LABEL, 2, 3)),
    )


def test_setup_reuses_trees_and_skips_excessive_or_unlinked_inputs() -> None:
    files = _FILES | {"lib/other.py": "class Other: pass\n"}
    local = _local(files)
    trees = {p: ast.parse(text) for p, text in _FILES.items()}
    sites = file_declaration_evidence.sites
    modules = tuple(replace(m, size_bytes=128 * 1024) for m in local.catalog._modules)
    with patch.object(ast, "parse", side_effect=AssertionError):
        assert sites(local.catalog, files, trees, local._passage_links)
        assert not sites(local.catalog, files, {}, {})
        assert not sites(replace(local.catalog, _modules=modules), files, {}, local._passage_links)
        assert local.declaration_evidence(_MEMBER, expected_commit=_REV)


@pytest.mark.parametrize("names", ["Ledger or Parcel", "Parcel or Ledger", "Invoice or Parcel"])
def test_a_competing_class_can_open_the_report(names: str) -> None:
    files = _FILES | {
        "lib/ledger.py": _MODEL.replace("Parcel", "Ledger").replace("print_label", "copy_label"),
        "lib/copy.py": _FORMAT.replace("print_label", "copy_label"),
    }
    local = _local(files, _LINKS + ((3, 1, 4, 0),))
    question = _MEMBER.replace("Our Parcel", names)
    assert not local.declaration_evidence(question, expected_commit=_REV)


def test_a_single_class_can_open_the_report() -> None:
    local = _local()
    facts = local.declaration_evidence(_MEMBER, expected_commit=_REV)
    assert (
        facts
        and local.declaration_evidence(_MEMBER.removeprefix("Our "), expected_commit=_REV) == facts
    )


@pytest.mark.parametrize("other", ["Ledger", "Invoice"])
def test_the_other_named_class_need_not_exist_in_the_index(other: str) -> None:
    ledger = {"lib/ledger.py": "class Ledger:\n    def post(self): return 4\n"}
    local = _local(_FILES | ledger)
    for query in (
        _MEMBER.replace("the screen", f"the {other} class"),
        _MEMBER.replace("that label", f"the {other} class"),
        _MEMBER[:-1] + f" in {other}?",
        _USE.replace("the driver release it", f"the {other} class release it"),
    ):
        assert not local.declaration_evidence(query, expected_commit=_REV)
    keys = _local({_BATCH: _DECLARATION, _DRIVER: _READER} | ledger, ())
    assert not keys.declaration_evidence(
        _KEY.replace("the writer", f"the {other} class"), expected_commit=_REV
    )


@pytest.mark.parametrize(
    "text",
    [
        "other_key",
        "save_changes",
        "'SAVE_CHANGES'",
        "save_changes  # SAVE_CHANGES",
        "save_changes" + " " * 2050 + " or 'SAVE_CHANGES'",
        "SAVE_CHANGES or SAVE_CHANGES",
        "lambda: SAVE_CHANGES",
    ],
)
def test_a_key_must_appear_once_in_code_inside_the_declaration(text: str) -> None:
    changed = _DECLARATION.replace("action = SAVE_CHANGES", "action = " + text)
    assert not _local({_BATCH: changed, _DRIVER: _READER}, ()).declaration_evidence(
        _KEY, expected_commit=_REV
    )


def test_a_second_reader_or_a_different_key_is_not_unique_evidence() -> None:
    for files in (
        {_BATCH: _DECLARATION, _DRIVER: _READER, _LABEL: _READER},
        {_BATCH: _DECLARATION, _DRIVER: _READER, _LABEL: "def emit(): return log(SAVE_CHANGES)\n"},
        {
            _BATCH: _DECLARATION,
            _DRIVER: _READER.replace("table[SAVE_CHANGES]", "table[SAVE_CHANGES] or SAVE_CHANGES"),
        },
        {
            _BATCH: _DECLARATION,
            _DRIVER: _READER.split("        return True")[0] + "        return True\n",
        },
        {_BATCH: _DECLARATION, _DRIVER: _READER.replace("SAVE_CHANGES", "OTHER_KEY")},
    ):
        assert not _local(files, ()).declaration_evidence(_KEY, expected_commit=_REV)


@pytest.mark.parametrize("name", ["save_changes", "@save_changes and @other", "@save_changes.xyz"])
def test_only_one_explicit_decorator_can_name_a_key(name: str) -> None:
    local = _local({_BATCH: _DECLARATION, _DRIVER: _READER}, ())
    assert not local.declaration_evidence(_KEY.replace("@save_changes", name), expected_commit=_REV)


def test_evidence_requires_the_complete_unfiltered_index() -> None:
    local = _local()
    for incomplete in (
        replace(local, _passage_docs=()),
        replace(local, _passage_docs=local._passage_docs[:-1]),
        replace(local, _passage_links={}),
        replace(local, catalog=replace(local.catalog, path_prefix="lib/")),
    ):
        assert not incomplete.declaration_evidence(_MEMBER, expected_commit=_REV)


_MORE = _MODEL + (
    "    def is_express_order(self):\n"
    "        return self.priority\n"
    "    def seal(self):\n"
    "        self.open = False\n"
    "    def weigh(self):\n"
    "        return self.weight\n"
)
_HANDLER = (
    "We use a Parcel on each trip but keep the driver running. "
    "What opens the parcel, and where is it weighed and sealed?"
)
_ATTRIBUTE = (
    "Our Parcel shows a route label after an address change. "
    "What qualifies as an express order, and how do we format the label?"
)


@pytest.mark.parametrize(
    ("query", "origin", "target"), [(_HANDLER, _DRIVER, _BATCH), (_ATTRIBUTE, _BATCH, _LABEL)]
)
def test_preview_can_connect_two_actions_to_methods_on_one_verified_class(
    query: str, origin: str, target: str
) -> None:
    local = _local({**_FILES, _BATCH: _MORE})
    facts = local.declaration_evidence(query, expected_commit=_REV)
    assert len(facts) == 1 and facts[0].kind.startswith("indexed_")
    assert not local.shortlist(query, expected_commit=_REV)
    assert file_linked_preview.Assessment(query, local, {_BATCH: ""}).pair == (
        origin,
        target,
        "indexed_call",
    )
    # An explicit filename stays with the more specific preview check.
    named = _LABEL if target == _LABEL else _DRIVER
    assert not file_linked_preview.Assessment(query, local, {named: ""}).pair
    other = next(p for p in _FILES if p not in (origin, target))
    assert not file_linked_preview.Assessment(query, local, {other: ""}).pair


@pytest.mark.parametrize(
    "query",
    [
        _USE,
        _MEMBER,
        _HANDLER.replace("weighed and sealed", "printed"),
        _HANDLER.replace("weighed and sealed", "sealed"),
        _ATTRIBUTE.replace("express order", "registered customer"),
        _ATTRIBUTE.replace("format the label", "select the courier"),
        _ATTRIBUTE.replace("express order", "label"),
        _ATTRIBUTE.replace("express order", "express parcel"),
    ],
)
def test_a_named_class_or_a_shared_action_alone_cannot_choose_two_files(query: str) -> None:
    local = _local({**_FILES, _BATCH: _MORE})
    assert local.declaration_evidence(query, expected_commit=_REV)
    assert not file_linked_preview.Assessment(query, local, {_BATCH: ""}).pair


def test_method_evidence_must_belong_to_the_named_class() -> None:
    sources = {**_FILES, _BATCH: _MODEL + "class Freight:\n" + _MORE[len(_MODEL) :]}
    local = _local(sources)
    assert local.declaration_evidence(_ATTRIBUTE, expected_commit=_REV)
    assert not file_linked_preview.Assessment(_ATTRIBUTE, local, {_BATCH: ""}).pair


def test_a_key_match_cannot_become_a_call() -> None:
    files = {"lib/hooks.py": _DECLARATION, "lib/app.py": _READER}
    local = _local(files, ())
    assert local.declaration_evidence(_KEY, expected_commit=_REV)
    assert not file_linked_preview.Assessment(_KEY, local, {"lib/hooks.py": ""}).pair


@pytest.mark.parametrize("query", [_ATTRIBUTE, _HANDLER])
def test_a_named_preview_still_defers_to_a_strict_check(
    query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _local({**_FILES, _BATCH: _MORE})
    monkeypatch.setattr(file_claims, "recognized", lambda *_: True)
    assert not file_linked_preview.Assessment(query, local, {_BATCH: ""}).pair
