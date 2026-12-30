"""Keep the substitutions for a question's numbered placeholders together."""

from __future__ import annotations

from itertools import permutations

import pytest
from loom import file_passage_terms, file_reading
from loom.file_reading import reading_ranges

from tests.unit.test_sdk_file_linked_preview import (
    _FILES,
    _HEAD,
    _ORIGIN,
    _TARGET,
    _catalog,
    _choice,
    _row,
)
from tests.unit.test_sdk_file_passage_links import _catalog as _named_catalog
from tests.unit.test_sdk_file_preview_evidence import _opening
from tests.unit.test_sdk_file_reading import _selected

_QUERY = "A parcel amount turned negative. Where is the value checked? What do $2 and $5 expand to?"


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", (False, True))
async def test_preview_keeps_one_complete_substitution_and_a_previous_hit(reverse: bool) -> None:
    text = (
        "def submit(parcel):\n"
        '    """The receipt shows $2 and $5."""\n'
        "    value = parcel.amount  # $2 and $5\n"
        "    if value < 0:\n"
        '        record("$2")\n'
        '        return (notice.replace("$2", str(value))\n'
        '                      .replace("$5", str(limit)))\n'
        '    return receipt.replace("$2", name).replace("$5", code)\n'
    )
    files = _FILES | {_ORIGIN: text}
    openings = [_opening(text), _row(_TARGET)]
    choice = await _choice(_QUERY, results=openings[::-1] if reverse else openings)
    hints = choice.preview_evidence(
        _QUERY, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert [hit.path for hit in hints] == ([_TARGET, _ORIGIN] if reverse else [_ORIGIN, _TARGET])
    assert hints[1 if reverse else 0].lines == (3, 6, 7)


_SCRIPT = (
    "function render(parcel) {\n"
    "  const actual = parcel.amount;\n" + "  prepare();\n" * 19 + "  const report = notice\n"
    "    .replace(/\\$2/g, actual)\n"
    "    .replace(/\\$5/g, due);\n" + "  flush();\n" * 20 + "}\n"
)


@pytest.mark.parametrize(("first", "last"), [("$2", "$5"), ("$0", "$12")])
def test_a_window_ending_on_the_first_pattern_includes_the_other_pattern(
    first: str, last: str
) -> None:
    query = _QUERY.replace("$2", first).replace("$5", last)
    sources = {
        "notice.ts": _SCRIPT.replace("$2", first).replace("$5", last),
        "amount.ts": "function amount(item) { return item.value; }\n",
        "check.ts": "function checked(input) { return input.value; }\n",
    }
    for paths in [("notice.ts",), *permutations(sources)]:
        found = _selected({p: sources[p] for p in paths}, query)
        assert tuple(found) == paths
        assert {1, 2, 23, 24} <= found["notice.ts"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("notify.ts", 'function emit() { log("$2", "$50"); }'),
        ("notify.ts", 'function emit() { log("$2", "item$5"); }'),
        ("notify.ts", 'function emit() { log("$2", "$5code"); }'),
        ("notify.ts", 'function emit() { log("$2", "$$5"); }'),
        ("notify.ts", 'function emit() { log("$2", "$5.00"); }'),
        ("notify.ts", "function emit() { log($2, $5); }"),
        ("notify.ts", "function emit() { log(`$2 ${$5}`); }"),
        ("notify.ts", 'function emit() { log("$2"); /* $5 */ }'),
        ("notify.ts", 'function emit() { log("$2"); const other = () => log("$5"); }'),
        ("notify.ts", 'function emit() { log("$2"); }\nfunction notify() { log("$5"); }'),
        ("notify.ts", 'function emit() { log("$2");\n\n\nlog("$5"); }'),
        ("notify.ts", 'function emit() { log("$2 $5");'),
        ("notify.txt", 'function emit() { log("$2 $5"); }'),
        ("notify.py", 'def emit():\n    """Help\n    log("$2 $5")\n    """\n    pass'),
    ],
)
def test_incomplete_or_unverified_placeholders_keep_the_ordinary_read(path: str, body: str) -> None:
    assert not reading_ranges(_QUERY, {path: "\n" * 50 + body})


_SUBSTITUTIONS = (
    "def render(text):\n"
    '    message = text.replace("$2", first)\n'
    '    return message.replace("$5", second)\n'
)


@pytest.mark.parametrize(
    "asked", ["2 and 5", "$2 and 5", "$2 and $2", "$2 and $5 and $7", "x$2 and $5"]
)
def test_one_partial_or_repeated_placeholder_cannot_select_a_range(asked: str) -> None:
    query = _QUERY.replace("$2 and $5", asked)
    assert not reading_ranges(query, {"notice.py": _SUBSTITUTIONS + "\n" * 50})


def test_two_files_cannot_supply_one_substitution_each() -> None:
    files = {
        "first.py": _SUBSTITUTIONS.replace("$5", "$6") + "\n" * 50,
        "second.py": _SUBSTITUTIONS.replace("$2", "$7") + "\n" * 50,
    }
    assert not reading_ranges(_QUERY, files)


@pytest.mark.parametrize(("count", "short"), [(1, 0), (2, 0), (2, 1)])
def test_a_tight_read_never_promotes_half_a_pair(
    monkeypatch: pytest.MonkeyPatch, count: int, short: int
) -> None:
    path = "notice.py"
    size = len(path) + 1 + 4
    size += sum(len(f"{n}\t{line}\n") for n, line in enumerate(_SUBSTITUTIONS.splitlines()[1:], 2))
    monkeypatch.setattr(file_reading, "_LINES", count)
    monkeypatch.setattr(file_reading, "_BYTES", size - short)
    selected = _selected({path: _SUBSTITUTIONS + "\n" * 50}, _QUERY)
    assert selected == ({path: {2, 3}} if count == 2 and not short else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_preview_promotes_both_lines_only_if_their_utf8_bytes_fit(extra: int) -> None:
    first = 'value = notice.replace("$2", str(charge))'
    last = 'return value.replace("$5", "文")'
    padding = "x" * (124 - len((first + last).encode()) + extra)
    text = _FILES[_ORIGIN].replace(
        "return tariff(charge)", first + "\n    " + last.replace("文", "文" + padding)
    )
    files = _FILES | {_ORIGIN: text}
    catalog = _catalog(text=files)

    async def preview(query: str) -> tuple[int, ...]:
        choice = await _choice(query, results=[_opening(text), _row(_TARGET)])
        hints = choice.preview_evidence(query, sources=catalog, texts=files, expected_commit=_HEAD)
        return hints[0].lines

    original = await preview(_QUERY.replace("$", ""))
    assert original == (1, 3, 5)
    assert await preview(_QUERY) == (original if extra else (5, 6))


@pytest.mark.parametrize("empty_lines", [0, 50])
@pytest.mark.parametrize("last", ["$5", "$15"])
def test_a_question_with_no_other_terms_needs_the_group_even_in_a_short_file(
    empty_lines: int, last: str
) -> None:
    padding = "\n" * empty_lines
    query = f"Where are $2 and {last} used?"
    files = {"test.py": _SUBSTITUTIONS.replace("$5", last) + padding}
    assert {2, 3} <= _selected(files, query)["test.py"]
    wrong = {"other.py": _SUBSTITUTIONS.replace("$5", "15") + padding}
    assert not reading_ranges(query, wrong)
    assert not reading_ranges(query, files | wrong)
    assert not reading_ranges("Where are 2 and 5 used?", files)


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["What do $2 and $5 expand to?", "How are $2 and $5 used?"])
async def test_verified_arguments_can_be_the_only_preview_hits(question: str) -> None:
    query = _QUERY.partition("?")[0] + "? " + question
    files = _FILES | {_ORIGIN: _SUBSTITUTIONS}
    choice = await _choice(query, results=[_opening(_SUBSTITUTIONS), _row(_TARGET)])
    hints = choice.preview_evidence(
        query, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert [hit.path for hit in hints] == [_ORIGIN, _TARGET]
    assert hints[0].names == ("render",)
    assert hints[0].lines == (2, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["$5", "$15"])
async def test_a_clause_with_only_placeholders_requires_a_verified_group(last: str) -> None:
    query = _QUERY.replace("What do $2 and $5 expand to?", f"How are $2 and {last} used?")
    choice = await _choice(query)
    assert not choice.preview_evidence(
        query, sources=_catalog(), texts=_FILES, expected_commit=_HEAD
    )


def test_a_deep_call_chain_does_not_walk_up_from_every_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_walk(node: object) -> None:
        raise AssertionError("walked back to the routine")

    monkeypatch.setattr(file_passage_terms, "_routine", reject_walk)
    source = (
        "function render(notice) {\n  return notice"
        + "\n  .replace('$2', x)" * 600
        + "\n  .replace('$5', y);\n}\n"
    )
    rows = _selected({"notice.ts": source}, "Where does render replace $2 and $5?")
    assert {602, 603} <= rows["notice.ts"]


def test_a_large_group_can_use_the_space_left_by_two_short_files_in_any_order() -> None:
    notice = _SUBSTITUTIONS.replace(
        "def render(text):", "def render(text):\n    value = parcel.amount"
    )
    sources = {
        "notice.py": notice.replace("first", '"' + "x" * 800 + '"').replace(
            "second", '"' + "y" * 800 + '"'
        ),
        "collect.py": "def collect(amount):\n    return amount\n",
        "check.py": "def check(value):\n    return value\n",
    }
    for paths in permutations(sources):
        found = _selected({p: sources[p] for p in paths}, _QUERY)
        assert tuple(found) == paths
        assert found == {"notice.py": {1, 2, 3, 4}, "collect.py": {1, 2}, "check.py": {1, 2}}


@pytest.mark.parametrize("first", [0, 1])
def test_an_overlapping_read_cannot_hide_a_missing_substitution(first: int) -> None:
    lines = ["function report() {"] + ["    flush();"] * 40 + ["}"]
    lines[first] = (lines[first] if not first else "") + ' log("$2");'
    lines[first + 1] = '    log("$5");'
    lines[24] = "    value = parcel.amount + negative.checked + turned.expand;"
    selected = _selected({"notify.ts": "\n".join(lines)}, _QUERY)
    assert {first + 1, first + 2, 25} <= selected["notify.ts"]


def test_extending_a_window_to_the_last_line_still_considers_the_shorter_tail() -> None:
    lines = (
        ["function report() {"] + ["    prepare();"] * 30 + ['    log("$2");', '    log("$5"); }']
    )
    selected = _selected({"notify.ts": "\n".join(lines)}, "Where are $2 and $5 used?")
    assert selected["notify.ts"] == {1, *range(19, 34)}


@pytest.mark.asyncio
@pytest.mark.parametrize(("one", "two"), [("$2", "$5"), ("$12", "$15")])
async def test_separate_questions_can_name_one_placeholder_each(one: str, two: str) -> None:
    query = f"A parcel amount turned negative. Where is {one} used? How is {two} used?"
    text = f'def render():\n    return calc("{one}", "{two}")\n'
    files = _FILES | {_ORIGIN: text}
    choice = await _choice(query, results=[_opening(text), _row(_TARGET)])
    hints = choice.preview_evidence(
        query, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert hints and hints[0].names == ("render",) and hints[0].lines == (2,)


@pytest.mark.asyncio
async def test_numbers_cannot_supply_placeholders_split_between_questions() -> None:
    query = "A parcel amount turned negative. Where is $12 used? How is $15 used?"
    text = "def render(parcel):\n    return calc(12, 15)\n"
    files = _FILES | {_ORIGIN: text}
    choice = await _choice(query, results=[_opening(text), _row(_TARGET)])
    assert not choice.preview_evidence(
        query, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ext", "prefix", "declared", "end", "expected"),
    [
        ("ts", "export const render = (text: string) =>", "render", 3, True),
        ("js", "let render = function (text)", "render", 3, True),
        ("ts", "const f = () =>", "f", 3, True),
        ("js", "const f = function ()", "f", 3, True),
        ("ts", "const render = function inner(text)", "inner", 3, False),
        ("js", "const format = text =>", "render", 3, False),
        ("ts", "const render = text =>", "render", 2, False),
    ],
)
async def test_a_top_level_binding_must_match_the_indexed_name(
    ext: str, prefix: str, declared: str, end: int, expected: bool
) -> None:
    path = "src/render." + ext
    text = prefix + ' {\n  return text.replace("$2", x).replace("$5", y);\n};\n'
    files = {path: text, "src/other." + ext: "function other() { return 0; }\n"}
    files_catalog = _named_catalog(files, (declared, "other"), end=end)
    catalog = files_catalog.with_sources(files, expected_commit=_HEAD)
    assert catalog
    choice = await _choice(
        _QUERY, results=[_opening(src) | {"path": p} for p, src in files.items()]
    )
    hints = choice.preview_evidence(_QUERY, sources=catalog, texts=files, expected_commit=_HEAD)
    if expected:
        assert hints and hints[0].names == (declared,) and hints[0].lines == (2,)
    else:
        assert not hints


@pytest.mark.parametrize(
    ("context", "other"), [(0, ""), (1500, ""), (1500, "def amount():\n    return 0\n")]
)
def test_larger_files_can_leave_room_for_the_only_matching_pair(context: int, other: str) -> None:
    notice = _SUBSTITUTIONS.replace("first", '"' + "x" * 800 + '"').replace(
        "second", '"' + "y" * 800 + '"'
    )
    pad = "NOTE = '" + "z" * 1800 + "'\n"
    call = '    describe("' + "w" * context + '")\n' if context else ""
    sources = {
        "notice.py": notice + other,
        "collect.py": pad + "def collect(amount):\n" + call + "    return amount\n",
        "check.py": pad + "def check(value):\n" + call + "    return value\n",
    }
    for paths in permutations(sources):
        found = _selected({p: sources[p] for p in paths}, _QUERY)
        assert tuple(found) == paths
        assert {2, 3} <= found["notice.py"]
        assert 2 in found["collect.py"] and 2 in found["check.py"]


@pytest.mark.parametrize("rows", [4, 5])
def test_two_complete_groups_can_share_a_tight_read(
    monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    def notice(width: int) -> str:
        return _SUBSTITUTIONS.replace("first", '"' + "x" * width + '"').replace(
            "second", '"' + "y" * width + '"'
        )

    sources = {
        "short.py": notice(800),
        "long.py": notice(1260),
        "check.py": "NOTE = '" + "z" * 3000 + "'\ndef check(value):\n    return value\n",
    }
    monkeypatch.setattr(file_reading, "_LINES", rows)
    for paths in permutations(sources):
        found = _selected({p: sources[p] for p in paths}, _QUERY)
        if rows == 4:
            assert not found
        else:
            assert tuple(found) == paths
            assert found == {"short.py": {2, 3}, "long.py": {2, 3}, "check.py": {2}}


def test_a_declaration_added_to_a_distant_hit_keeps_both_substitutions() -> None:
    lines = ['function report() { log("$2");', '    log("$5");']
    lines += ['    log("' + "x" * 196 + '");'] * 39 + ["}"]
    lines[24] = "    value = parcel.amount + negative.checked + turned.expand;"
    found = _selected({"report.ts": "\n".join(lines)}, _QUERY)
    assert {1, 2, 25} <= found["report.ts"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "name", "expected"),
    [
        ('const first=()=>0; [1].map(x => log("$2","$5"));', "first", False),
        ('function first() {} [1].map(x => log("$2","$5"));', "first", False),
        ('function first() {log("$2","$5")} [1].map(x => log("$2","$5"));', "first", True),
        ('[1].map(x => log("$2","$5")); function first() {log("$2","$5")}', "first", False),
        ('const first=()=>0; const next=()=>log("$2","$5");', "next", True),
        ('function first() { [1].map(x => log("$2","$5")); }', "first", True),
    ],
)
async def test_same_line_routines_must_enclose_the_substitutions(
    text: str, name: str, expected: bool
) -> None:
    query = "A parcel amount turned negative. Where is $2 used? How is $5 used?"
    files = {"src/notice.ts": text + "\n", "src/other.ts": "function other() { return 0; }\n"}
    catalog = _named_catalog(files, (name, "other"), end=1).with_sources(
        files, expected_commit=_HEAD
    )
    assert catalog
    choice = await _choice(query, results=[_opening(src) | {"path": p} for p, src in files.items()])
    hints = choice.preview_evidence(query, sources=catalog, texts=files, expected_commit=_HEAD)
    if expected:
        assert hints and hints[0].names == (name,) and hints[0].lines == (1,)
    else:
        assert not hints


@pytest.mark.parametrize("space", [210, 4800])
def test_a_distant_check_cannot_bring_back_half_a_group(
    monkeypatch: pytest.MonkeyPatch, space: int
) -> None:
    lines = [
        "function report() {",
        '    if (active) log("$2");',
        '    log("$5", "' + "x" * 200 + '");',
    ]
    lines += ['    flush("' + "x" * 280 + '");'] * 39
    lines += ["    if (cancelled) reject(parcel.amount, negative.balance, fraud.warning);", "}"]
    question = (
        "How does report() use $2 and $5 when active or cancelled and reject parcel amount, "
        "negative balance, fraud warning?"
    )
    monkeypatch.setattr(file_reading, "_BYTES", space)
    found = _selected({"report.ts": "\n".join(lines)}, question)
    assert {1, 43} <= found["report.ts"]
    assert found["report.ts"] & {2, 3} == ({2, 3} if space == 4800 else set())


@pytest.mark.parametrize("limit", [2, 3, 4])
def test_keep_as_many_complete_groups_as_fit_alongside_the_other_files(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    text = (
        'def note():\n    log("$2")\n    log("$5")\n'
        "def run():\n    return evaluate(parcel.amount, negative.value)\n"
    )
    sources = {"a.py": text, "b.py": text.replace("log", "emit")}
    monkeypatch.setattr(file_reading, "_LINES", limit)
    for paths in permutations(sources):
        selected = _selected({p: sources[p] for p in paths}, _QUERY)
        assert tuple(selected) == paths
        assert selected["a.py"] == ({2, 3} if limit >= 3 else {5})
        assert selected["b.py"] == ({2, 3} if limit == 4 else {5})


@pytest.mark.parametrize(("count", "width"), [(2, 1250), (3, 800)])
def test_a_matching_line_in_the_same_routine_can_stand_on_its_own(count: int, width: int) -> None:
    question = "Where is the parcel amount checked? How are $2 and $5 used?"
    text = (
        "def render(text):\n    value = parcel.amount\n"
        '    text = text.replace("$2", "' + "x" * width + '")\n'
        '    return text.replace("$5", "' + "y" * width + '")\n'
    )
    sources = {name + ".py": text for name in "abc"[:count]}
    for paths in permutations(sources):
        found = _selected({p: sources[p] for p in paths}, question)
        assert tuple(found) == paths
        assert sum({3, 4} <= lines for lines in found.values()) == count - 1
        assert all({3, 4} <= lines or lines == {2} for lines in found.values())


@pytest.mark.parametrize(
    "unrelated",
    [
        '    """The parcel amount."""',
        "    # parcel amount",
        "    prepare()  # parcel.amount",
        '    record("parcel amount")',
        "    prepare()",
        '    record("$2", parcel.amount)',
    ],
)
def test_a_partial_read_needs_an_independent_match(
    monkeypatch: pytest.MonkeyPatch, unrelated: str
) -> None:
    monkeypatch.setattr(file_reading, "_LINES", 1)
    text = _SUBSTITUTIONS.replace("def render(text):", "def render(text):\n" + unrelated)
    assert not reading_ranges(_QUERY, {"notice.py": text})


@pytest.mark.parametrize("match", ["", "  ship(parcel.amount);\n"])
def test_a_block_comment_cannot_supply_an_independent_match(
    monkeypatch: pytest.MonkeyPatch, match: str
) -> None:
    monkeypatch.setattr(file_reading, "_LINES", 1)
    text = (
        "function render() {\n  /*\n  parcel amount\n  */\n"
        + match
        + '  log("$2");\n  log("$5");\n}\n'
    )
    assert _selected({"notice.ts": text}, _QUERY) == ({"notice.ts": {5}} if match else {})


_LARGE_AMOUNT = (
    "def calculate(amount):\n"
    '    value = parcel.amount + negative.checked + turned.expand + "' + "b" * 1700 + '"\n'
    "    return amount\n"
)


@pytest.mark.parametrize(("padding", "count"), [(0, 2), (50, 2), (50, 3)])
def test_another_file_can_use_a_cheaper_identifier_beside_a_group(padding: int, count: int) -> None:
    notice = _SUBSTITUTIONS.replace("first", '"' + "x" * 1800 + '"').replace(
        "second", '"' + "y" * 1800 + '"'
    )
    sources = {"a.py": notice} | {
        p + ".py": _LARGE_AMOUNT + "\n" * padding for p in "bc"[: count - 1]
    }
    for paths in permutations(sources):
        selected = _selected({p: sources[p] for p in paths}, _QUERY)
        assert tuple(selected) == paths
        assert {2, 3} <= selected["a.py"]
        assert all(selected[p] == {3} for p in paths if p != "a.py")


@pytest.mark.parametrize("question", [_QUERY, _QUERY.replace("$", "")])
def test_an_isolated_identifier_requires_a_verified_group(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    monkeypatch.setattr(file_reading, "_BYTES", 120)
    assert not reading_ranges(question, {"amount.py": _LARGE_AMOUNT})


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"/^\$2$/", True),
        (r"/\s\$2/", True),
        (r"/\n\$2/", True),
        (r"/\W\$2/", True),
        (r"/\b\$2/", True),
        (r"/\t\$2/", True),
        (r"/\r\$2/", True),
        (r"/\f\$2/", True),
        (r"/\v\$2/", True),
        (r"/\0\$2/", True),
        (r"/\cA\$2/", True),
        (r"/\\s\$2/", False),
        (r"/\\\s\$2/", True),
        (r"/item\b\$2/", False),
        (r"/\w\$2/", False),
        (r"/\d\$2/", False),
        (r"/\S\$2/", False),
        (r"/\D\$2/", False),
        (r"/\07\$2/", False),
        (r"/[\$2]/", False),
        (r"/[^\$2]/", False),
        (r"/[\]\$2]/", False),
        (r"/\\[\$2]/", False),
        (r"/\[\$2\]/", True),
        (r"/[\s]\$2/", True),
        (r"/^item\$2/", False),
        (r"/\$2\.00/", False),
        (r"/\$2\,00/", False),
        (r"/\$\$2/", False),
        (r"/^$2/", False),
        (r"/^\\$2/", False),
        (r"/^\\\$2$/", True),
    ],
)
def test_regular_expression_arguments_need_literal_placeholder_boundaries(
    pattern: str, expected: bool
) -> None:
    source = (
        "function render(text) {\n"
        f"  return text.replace({pattern}, first).replace(/\\$5/g, second);\n"
        "}\n"
    )
    rows = _selected({"notice.ts": source}, "Where are $2 and $5 used?")
    assert (2 in rows.get("notice.ts", set())) is expected


@pytest.mark.parametrize(
    ("pattern", "expected"), [(r"/\$2/", False), (r"/^\$2$/", False), (r"/^\$7$/", True)]
)
def test_an_isolated_identifier_cannot_bring_back_an_anchored_placeholder(
    monkeypatch: pytest.MonkeyPatch, pattern: str, expected: bool
) -> None:
    monkeypatch.setattr(file_reading, "_BYTES", 275)
    script = (
        "function calculate(input) {\n"
        '  value = parcel.amount + negative.checked + "' + "x" * 300 + '";\n'
        f"  return input.replace({pattern}, amount);\n"
        "}\n"
    )
    sources = {"notice.py": _SUBSTITUTIONS, "calculate.ts": script}
    for paths in permutations(sources):
        rows = _selected({p: sources[p] for p in paths}, _QUERY)
        if expected:
            assert {2, 3} <= rows["notice.py"] and rows["calculate.ts"] == {3}
        else:
            assert not rows


@pytest.mark.parametrize(
    "first",
    ["", "// parcel amount", r"const x = text.replace(/^\$2$/, parcel.amount);"],
)
@pytest.mark.parametrize("independent", ["", "const safe = amount;\n"])
def test_a_companion_window_can_only_shrink_to_a_verified_identifier(
    first: str, independent: str
) -> None:
    question = "Where is the parcel amount checked? How are $2 and $5 used?"
    notice = (
        'def render(text):\n    text = text.replace("$2", "' + "a" * 2000 + '")\n'
        '    return text.replace("$5", "' + "a" * 2000 + '")\n'
    )
    files = {"a.py": notice, "b.ts": first + "\n" + independent + "// " + "z" * 1600 + "\n"}
    for paths in permutations(files):
        found = _selected({p: files[p] for p in paths}, question)
        if independent:
            assert tuple(found) == paths
            assert {2, 3} <= found["a.py"] and found["b.ts"] == {2}
        else:
            assert not found


def test_a_repeated_argument_need_not_consume_the_read_budget() -> None:
    text = (
        'def render():\n    call("$2", "$3")\n'
        '    log("$2", "' + "界" * 1800 + '")\n'
        '    call("$5")\n'
    )
    found = _selected({"notice.py": text}, "Where are $2, $3 and $5 used?")
    assert found == {"notice.py": {1, 2, 4}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("middle", "expected"),
    [('log("$2", "' + "界" * 60 + '")', (2, 4)), ('log("$2", "$3")', (3, 4))],
)
async def test_a_preview_uses_the_fewest_then_most_recent_substitution_lines(
    middle: str, expected: tuple[int, ...]
) -> None:
    question = (
        "A parcel amount turned negative. Where is the value checked? How are $2, $3 and $5 used?"
    )
    text = f'def render():\n    call("$2", "$3")\n    {middle}\n    call("$5")\n'
    files = _FILES | {_ORIGIN: text}
    choice = await _choice(question, results=[_opening(text), _row(_TARGET)])
    hints = choice.preview_evidence(
        question, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert hints and hints[0].lines == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ['"$5", "$2"', '"$2", "$5"'])
async def test_all_arguments_on_the_winning_line_can_supply_the_group(
    monkeypatch: pytest.MonkeyPatch, args: str
) -> None:
    line = f"    call({args})"
    text = 'def render():\n    log("$2", "' + "界" * 1750 + '")\n' + line + "\n"
    question = "Where are $2 and $5 used?"
    sources = {"notice.py": text}
    assert _selected(sources, question) == {"notice.py": {1, 3}}

    preview = text.replace("界" * 1750, "界" * 60)
    files = _FILES | {_ORIGIN: preview}
    choice = await _choice(_QUERY, results=[_opening(preview), _row(_TARGET)])
    hints = choice.preview_evidence(
        _QUERY, sources=_catalog(text=files), texts=files, expected_commit=_HEAD
    )
    assert hints and hints[0].lines == (3,)

    size = len("notice.py\n") + len(f"3\t{line}\n") + 4
    monkeypatch.setattr(file_reading, "_LINES", 1)
    monkeypatch.setattr(file_reading, "_BYTES", size)
    assert _selected(sources, question) == {"notice.py": {3}}
    monkeypatch.setattr(file_reading, "_BYTES", size - 1)
    assert not reading_ranges(question, sources)
