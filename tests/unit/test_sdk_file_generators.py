"""Select the generator that leaves a stream unchanged under a missing-value guard."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_SOURCE = "lib/input.py"
_HELPER = "lib/filters.py"
_LINK = ((0, 1, 1, 0),)
_FILES = {
    _SOURCE: """from .filters import stream_pack_frames

class Archive:
    def read(self, pack_frames=False):
        def blocks():
            yield from self.reader

        records = blocks()
        if pack_frames:
            records = stream_pack_frames(records, self)
        return records
""",
    _HELPER: """def stream_pack_frames(items, archive):
    if archive.format is None:
        yield from items
        return

    packer = make_filter(archive.format)
    for record in items:
        packed = packer.pack(record)
        if packed:
            yield packed
    yield packer.pack(b"")
""",
    "lib/errors.py": "class MissingFormat(Exception): pass\n",
}
_QUERY = (
    "I enabled frame packing on a streamed archive but still got bytes when the format was unknown. "
    "Where does the packer decide to pass the original records through?"
)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "Where does the packer pass records through when the format is unset?",
        "When the format is missing, where does the packer yield the original records?",
    ],
)
def test_only_the_generator_makes_the_decision(query: str) -> None:
    _check(_FILES, query, (_HELPER,), links=_LINK)


def test_the_transform_and_missing_field_come_from_the_code() -> None:
    files = {
        k: text.replace("packer", "encoder").replace("pack", "encode").replace("format", "schema")
        for k, text in _FILES.items()
    }
    question = (
        "We requested frame encoding for the archive when the schema was absent. "
        "Where does the encoder forward the records unchanged?"
    )
    _check(files, question, (_HELPER,), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if archive.format is None", "if archive.format is not None"),
        ("if archive.format is None", "if archive.group is None"),
        ("if archive.format is None", "if other.format is None"),
        ("if archive.format is None", "items = other\n    if archive.format is None"),
        ("yield from items", "yield from replacement"),
        ("yield from items", "yield from sorted(items)"),
        ("yield from items", "yield items"),
        ("yield from items", "yield from items\n        yield trailer"),
        ("yield from items", "def nested():\n            yield from items"),
        ("        return", "        pass"),
        ("make_filter(archive.format)", "make_filter(archive.group)"),
        ("make_filter(archive.format)", "make_filter(other.format)"),
        ("record in items", "record in others"),
        ("packer.pack(record)", "packer.unpack(record)"),
        ("packer.pack(record)", "packer.pack(other)"),
        ("packer.pack(record)", "other.pack(record)"),
        ("yield packed", "yield record"),
        ('yield packer.pack(b"")', 'yield packer.pack("")'),
        ('yield packer.pack(b"")', 'yield other.pack(b"")'),
        ('yield packer.pack(b"")', 'def nested(): yield packer.pack(b"")'),
        ("def stream_pack", "@decorate\ndef stream_pack"),
    ],
)
def test_the_same_input_must_reach_the_guard_and_transform(old: str, new: str) -> None:
    assert old in _FILES[_HELPER]
    _check({**_FILES, _HELPER: _FILES[_HELPER].replace(old, new)}, _QUERY, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("from .filters", "from .archive"),
        ("from .filters", "from ..filters"),
        ("class Archive", "from .local import *\nclass Archive"),
        ("class Archive", "stream_pack_frames = other\nclass Archive"),
        ("class Archive", "@decorate\nclass Archive"),
        ("def read", "@decorate\n    def read"),
        ("records = blocks()", "records = None"),
        ("if pack_frames:", "if not pack_frames:"),
        ("if pack_frames:", "if enabled:"),
        ("if pack_frames:", "pack_frames = True\n        if pack_frames:"),
        ("if pack_frames:", "stream_pack_frames = other\n        if pack_frames:"),
        ("if pack_frames:", "yield from records\n        if pack_frames:"),
        ("if pack_frames:", "return records\n        if pack_frames:"),
        ("if pack_frames:", "self.format = 'text'\n        if pack_frames:"),
        ("(records, self)", "(other, self)"),
        ("(records, self)", "(records, other)"),
        ("return records", "return blocks()"),
        ("return records", "return records\n\nArchive.read = other"),
    ],
)
def test_a_call_link_alone_cannot_confirm_the_flag_or_argument(old: str, new: str) -> None:
    assert old in _FILES[_SOURCE]
    _check({**_FILES, _SOURCE: _FILES[_SOURCE].replace(old, new)}, _QUERY, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("enabled", "disabled"),
        ("packing", "filtering"),
        ("frame", "image"),
        ("streamed archive", "live video"),
        ("streamed archive", "streamed video"),
        ("got bytes", "got strings"),
        ("format", "mode"),
        ("unknown", "known"),
        ("the packer", "the reader"),
        ("original records", "original blocks"),
        ("pass", "drop"),
        ("pass", "not pass"),
        ("through?", "through in tests?"),
        ("through?", "through and where is the input selected?"),
        ("through?", "through and record an error?"),
        ("through?", "through? Show the caller too."),
        ("I enabled", "Locate the caller. I enabled"),
    ],
)
def test_an_extra_request_or_conflicting_report_stays_open(old: str, new: str) -> None:
    assert old in _QUERY
    _check(_FILES, _QUERY.replace(old, new), (), links=_LINK)


@pytest.mark.parametrize("links", [(), ((1, 0, 0, 1),)])
def test_a_missing_or_reversed_call_does_not_read_the_checkout(
    links: tuple[tuple[int, int, int, int], ...],
) -> None:
    catalog = _catalog(_FILES, links)
    read = Mock(return_value=_FILES)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert deferred
    assert not deferred.shortlist(_QUERY, expected_commit=_REV)
    read.assert_not_called()


def test_competing_generators_leave_the_choice_open() -> None:
    second = {
        "lib/saved.py": _FILES[_SOURCE]
        .replace("Archive", "Backup")
        .replace(".filters", ".extra")
        .replace("stream_pack_frames", "stream_pack_saved_frames"),
        "lib/extra.py": _FILES[_HELPER]
        .replace("stream_pack_frames", "stream_pack_saved_frames")
        .replace("yield from", "yield  from"),
    }
    _check(_FILES | second, _QUERY, (), links=(*_LINK, (3, 1, 4, 0)))


@pytest.mark.parametrize("path", [_SOURCE, _HELPER])
def test_catalog_line_ranges_must_agree_with_the_checkout(path: str) -> None:
    catalog = _catalog(_FILES, _LINK)
    files = {**_FILES, path: "\n" + _FILES[path].removesuffix("\n")}
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_REV)


def test_direct_yield_and_a_constructor_chosen_by_the_setting() -> None:
    helper = _FILES[_HELPER].replace("make_filter(archive.format)", "get_packer(archive.format)()")
    helper = helper.replace(
        "packed = packer.pack(record)\n        if packed:\n            yield packed",
        "yield packer.pack(record)",
    )
    _check({**_FILES, _HELPER: helper}, _QUERY, (_HELPER,), links=_LINK)


@pytest.mark.parametrize("body", ["return chunks", "yield from chunks"])
def test_an_ordinary_request_without_a_link_still_uses_local_search(body: str) -> None:
    files = {
        "lib/packing.py": f"def packer(chunks, format):\n    if format is None:\n        {body}\n    return pack(chunks)\n",
        "lib/errors.py": "def issue(): return 0\n",
    }
    query = "Where does the packer return chunks unchanged when the format is None?"
    _check(files, query, ("lib/packing.py",), links=())


def test_a_shared_stream_word_does_not_override_the_reported_subject() -> None:
    another = {
        "lib/video.py": _FILES[_SOURCE]
        .replace("Archive", "Video")
        .replace(".filters", ".encoder")
        .replace("stream_pack_frames", "pack_video_frames"),
        "lib/encoder.py": _FILES[_HELPER]
        .replace("stream_pack_frames", "pack_video_frames")
        .replace("archive.format", "archive.codec"),
    }
    _check(_FILES | another, _QUERY.replace("archive", "Video"), (), links=(*_LINK, (3, 1, 4, 0)))


def test_a_streamed_download_needs_a_read_on_a_response() -> None:
    query = _QUERY.replace("archive", "download")
    response = _FILES[_SOURCE].replace("Archive", "Response")
    _check({**_FILES, _SOURCE: response}, query, (), links=_LINK)
    for name, expected in (("read", (_HELPER,)), ("send", ())):
        src = response.replace("self.reader", f"self.reader.{name}()")
        _check({**_FILES, _SOURCE: src}, query, expected, links=_LINK)


@pytest.mark.parametrize("body", ["return chunks", "yield from chunks"])
def test_an_unlinked_subject_is_independent_of_other_calls(body: str) -> None:
    files = {
        "lib/packing.py": f"def packer(chunks, format, pack_frames=True):\n    if format is None:\n        {body}\n    return pack(chunks) if pack_frames else chunks\n",
        "lib/other.py": "from .helpers import pack_receipts\nclass Other:\n    def submit(self): return pack_receipts()\n",
        "lib/helpers.py": "def pack_receipts(): return []\n",
    }
    for report in ("", "We enabled frame packing. "):
        query = report + "Where does the packer return chunks unchanged when the format is None?"
        _check(files, query, ("lib/packing.py",), links=())
        _check(files, query, ("lib/packing.py",), links=((1, 1, 2, 0),))


@pytest.mark.parametrize(
    "noise",
    [
        "debug = self.stats.read()",
        "def unused():\n            yield from self.cache.read()",
        "def unused():\n            return self.cache.read()",
    ],
)
def test_the_stream_read_must_feed_the_forwarded_argument(noise: str) -> None:
    source = (
        _FILES[_SOURCE]
        .replace("Archive", "Response")
        .replace("self.reader", "self.reader.send()")
        .replace("records = blocks()", noise + "\n        records = blocks()")
    )
    _check({**_FILES, _SOURCE: source}, _QUERY.replace("archive", "download"), (), links=_LINK)


@pytest.mark.parametrize(
    "condition,selected",
    [
        ("pack_frames", True),
        ("not pack_frames", False),
        ("False", False),
        ("enabled and pack_frames", False),
    ],
)
@pytest.mark.parametrize("nested", [True, False])
def test_a_download_must_be_possible_with_the_flag_enabled(
    condition: str, selected: bool, nested: bool
) -> None:
    src = (
        _FILES[_SOURCE].replace("Archive", "Response").replace("self.reader", "self.reader.read()")
    )
    if nested:
        src = src.replace(
            "yield from self.reader.read()",
            f"if {condition}:\n                yield from self.reader.read()\n            else:\n                yield from self.cache",
        )
    else:
        src = src.replace(
            "records = blocks()", f"records = blocks() if {condition} else self.cache"
        )
    _check(
        {**_FILES, _SOURCE: src},
        _QUERY.replace("archive", "download"),
        (_HELPER,) if selected else (),
        links=_LINK,
    )


@pytest.mark.parametrize(
    "before,selected",
    [
        ("if pack_frames: raise ValueError", False),
        ("if not pack_frames: raise ValueError", True),
        ("if self.format is None: raise ValueError", False),
        ("if self.format is not None: raise ValueError", True),
        ("if True: raise ValueError", False),
        ("if self.disabled: raise ValueError\n        elif pack_frames: raise ValueError", False),
        ("if self.disabled: raise ValueError\n        else: raise ValueError", False),
        ("if self.disabled: raise ValueError\n        elif self.other: raise ValueError", True),
    ],
)
def test_an_input_check_must_allow_the_forwarding_case(before: str, selected: bool) -> None:
    code = _FILES[_SOURCE].replace("records = blocks()", before + "\n        records = blocks()")
    _check({**_FILES, _SOURCE: code}, _QUERY, (_HELPER,) if selected else (), links=_LINK)


@pytest.mark.parametrize(
    "value,selected",
    [
        ("None if pack_frames else blocks()", False),
        ("blocks() if pack_frames else None", True),
        ("self.format", False),
        ("self.format if self.format is None else blocks()", False),
        ("blocks() if self.format is None else None", True),
        ("cache if not pack_frames else None", False),
        ("pack_frames", False),
        ("None if True else blocks()", False),
    ],
)
@pytest.mark.parametrize("alias", [False, True])
def test_a_plain_question_follows_the_same_enabled_choice(
    value: str, selected: bool, alias: bool
) -> None:
    code = ("feed = " + value + "\n        records = feed") if alias else "records = " + value
    src = _FILES[_SOURCE].replace("records = blocks()", code)
    for q in (_QUERY, "Where does the packer pass records through when the format is unset?"):
        _check({**_FILES, _SOURCE: src}, q, (_HELPER,) if selected else (), links=_LINK)


@pytest.mark.parametrize(
    "expr, guard, allow",
    [
        ("pack_frames", "active", False),
        ("pack_frames", "not active", True),
        ("not pack_frames", "active", True),
        ("self.format", "active is None", False),
        ("self.format", "active is not None", True),
        ("self.format is None", "active", False),
        ("pack_frames", "active and self.required", False),
        ("True", "active", False),
        ("active", "active", False),
    ],
)
def test_validation_follows_the_same_assignment_as_the_record_input(
    expr: str, guard: str, allow: bool
) -> None:
    body = f"enabled = {expr}\n        active = enabled\n        if {guard}: raise ValueError\n        records = blocks()"
    src = _FILES[_SOURCE].replace("records = blocks()", body)
    _check({**_FILES, _SOURCE: src}, _QUERY, (_HELPER,) if allow else (), links=_LINK)


@pytest.mark.parametrize("condition,possible", [("active", True), ("not active", False)])
@pytest.mark.parametrize("nested", [False, True])
def test_download_must_follow_a_captured_choice(
    condition: str, possible: bool, nested: bool
) -> None:
    src = (
        _FILES[_SOURCE]
        .replace("Archive", "Response")
        .replace("def blocks():", "active = pack_frames\n        def blocks():")
        .replace("self.reader", "self.reader.read()")
    )
    if nested:
        src = src.replace(
            "yield from self.reader.read()",
            f"if {condition}:\n                yield from self.reader.read()",
        )
    else:
        src = src.replace(
            "records = blocks()", f"records = blocks() if {condition} else self.cache"
        )
    _check(
        {**_FILES, _SOURCE: src},
        _QUERY.replace("archive", "download"),
        (_HELPER,) if possible else (),
        links=_LINK,
    )
    if nested:
        src = src.replace("def blocks():", "def blocks():\n            active = False")
        _check({**_FILES, _SOURCE: src}, _QUERY.replace("archive", "download"), (), links=_LINK)


@pytest.mark.parametrize(
    "expression,possible",
    [
        ("pack_frames", True),
        ("not pack_frames", False),
        ("self.format is not None", False),
        ("False", False),
        ("self.format is None", True),
    ],
)
def test_a_generator_reads_its_condition_on_iteration(expression: str, possible: bool) -> None:
    src = (
        _FILES[_SOURCE]
        .replace("Archive", "Response")
        .replace(
            "yield from self.reader",
            "if active:\n                yield from self.reader.read()\n            else:\n                yield from self.cache",
        )
        .replace("records = blocks()", f"records = blocks()\n        active = {expression}")
    )
    q = _QUERY.replace("archive", "download")
    _check({**_FILES, _SOURCE: src}, q, (_HELPER,) if possible else (), links=_LINK)
    # The outer method evaluates its own condition immediately.
    early = src.replace("records = blocks()", "records = blocks() if active else self.cache")
    _check({**_FILES, _SOURCE: early}, q, (), links=_LINK)


@pytest.mark.parametrize("guard, possible", [("active", False), ("not active", True)])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("later", [False, True])
def test_a_checked_condition_has_one_value_at_the_call(
    guard: str, possible: bool, nested: bool, later: bool
) -> None:
    check = f"if {guard}: raise ValueError"
    query = _QUERY
    src = _FILES[_SOURCE]
    data = "records = blocks() if active else None"
    if nested:
        src = src.replace("Archive", "Response").replace(
            "yield from self.reader",
            "if active:\n                yield from self.reader.read()\n            else:\n                yield from self.cache",
        )
        query = _QUERY.replace("archive", "download")
        data = "records = blocks()"
    steps = [data, check] if later else [check, data]
    text = "\n        ".join(["active = self.ready is not None", *steps])
    src = src.replace("records = blocks()", text)
    _check({**_FILES, _SOURCE: src}, query, (_HELPER,) if possible else (), links=_LINK)


@pytest.mark.parametrize(
    "validation,selected",
    [
        ("disabled", False),
        ("not disabled", True),
        ("not not disabled", False),
        ("not active", False),
        ("active", True),
        ("not restored", False),
        ("restored", True),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_a_guard_and_its_negated_alias_restrict_the_same_input(
    validation: str, selected: bool, stream: bool
) -> None:
    query = _QUERY
    init = (
        "active = self.ready is not None\n        disabled = not active\n"
        f"        restored = not disabled\n        if {validation}: raise ValueError\n        "
    )
    src = _FILES[_SOURCE]
    data = "records = blocks() if not active else None"
    if stream:
        query = query.replace("archive", "download")
        data = "records = blocks()"
        src = src.replace("Archive", "Response").replace(
            "yield from self.reader",
            "if not active:\n                yield from self.reader.read()\n            else:\n                yield from self.cache",
        )
    src = src.replace("records = blocks()", init + data)
    _check({**_FILES, _SOURCE: src}, query, (_HELPER,) if selected else (), links=_LINK)


@pytest.mark.parametrize(
    "condition,selected",
    [
        ("active", True),
        ("not active", False),
        ("disabled", False),
        ("not disabled", True),
    ],
)
@pytest.mark.parametrize("where", ["caller", "closure", "producer", "shared"])
def test_each_input_carries_its_own_conditions(condition: str, selected: bool, where: str) -> None:
    src = _FILES[_SOURCE]
    question = _QUERY
    setup = ["active = self.ready is not None", "disabled = not active"]
    if where == "caller":
        setup.extend(
            ["feed = blocks() if active else None", f"records = feed if {condition} else None"]
        )
    else:
        question = question.replace("archive", "download")
        read = f"if {condition}:\n                yield from self.reader.read()\n            else:\n                yield from self.cache"
        if where == "closure":
            setup.append("records = blocks() if active else self.cache")
        elif where == "producer":
            setup.append("records = blocks()")
            read = "if active:\n                " + read.replace("\n", "\n    ")
        else:
            # The same producer can be reached through either arm.
            setup.extend(["feed = blocks()", "records = feed if active else feed"])
            selected = True
        src = src.replace("Archive", "Response").replace("yield from self.reader", read)
    src = src.replace("records = blocks()", "\n        ".join(setup))
    _check({**_FILES, _SOURCE: src}, question, (_HELPER,) if selected else (), links=_LINK)


def test_a_branching_input_has_a_fixed_work_limit() -> None:
    lines = ["feed0 = None"] + [
        f"feed{i + 1} = feed{i} if self.ready else feed{i}" for i in range(50)
    ]
    lines.append("records = feed50")
    src = _FILES[_SOURCE].replace("records = blocks()", "\n        ".join(lines))
    _check({**_FILES, _SOURCE: src}, _QUERY, (), links=_LINK)


@pytest.mark.parametrize(
    "body",
    [
        "if ready is None: raise ValueError\n        records = blocks() if ready is None else None",
        "if ready is not None: raise ValueError\n        records = blocks() if ready else None",
        "if ready: raise ValueError\n        records = blocks() if ready is True else None",
        "feed = blocks()\n        records = feed if not feed else None",
        "feed = blocks()\n        if feed: raise ValueError\n        records = feed",
        "feed = blocks()\n        alias = feed\n        records = feed if not alias else None",
        "records = blocks() if not blocks() else None",
    ],
)
def test_an_unresolved_identity_or_call_cannot_supply_the_stream(body: str) -> None:
    src = (
        _FILES[_SOURCE]
        .replace("pack_frames=False", "pack_frames=False, ready=None")
        .replace("records = blocks()", body)
    )
    _check({**_FILES, _SOURCE: src}, _QUERY, (), links=_LINK)


def test_a_closure_cannot_assume_a_distinct_identity_for_the_same_parameter() -> None:
    src = (
        _FILES[_SOURCE]
        .replace("Archive", "Response")
        .replace("pack_frames=False", "pack_frames=False, ready=None")
        .replace(
            "yield from self.reader",
            "if ready is not None:\n                yield from self.reader.read()",
        )
        .replace("records = blocks()", "records = blocks() if ready is None else self.cache")
    )
    _check({**_FILES, _SOURCE: src}, _QUERY.replace("archive", "download"), (), links=_LINK)


def test_an_independent_type_check_can_precede_the_input() -> None:
    src = (
        _FILES[_SOURCE]
        .replace("Archive", "Response")
        .replace("pack_frames=False", "pack_frames=False, size=None")
        .replace(
            "yield from self.reader",
            "if hasattr(self.reader, 'read'):\n                yield from self.reader.read(size)",
        )
        .replace(
            "records = blocks()",
            "if size is not None and not isinstance(size, int): raise TypeError\n        records = blocks()",
        )
    )
    _check({**_FILES, _SOURCE: src}, _QUERY.replace("archive", "download"), (_HELPER,), links=_LINK)


@pytest.mark.parametrize("variable", ["ready", "alias"])
@pytest.mark.parametrize("nested", [False, True])
def test_a_saved_attribute_is_a_local_for_identity_checks(variable: str, nested: bool) -> None:
    query = _QUERY
    src = _FILES[_SOURCE]
    body = "ready = self.ready\n        alias = ready\n        "
    if nested:
        query = query.replace("archive", "download")
        src = src.replace("Archive", "Response").replace(
            "yield from self.reader",
            "if ready is not None:\n                yield from self.reader.read()",
        )
        body += f"records = blocks() if {variable} is None else self.cache"
    else:
        body += f"if ready is None: raise ValueError\n        records = blocks() if {variable} is None else None"
    src = src.replace("records = blocks()", body)
    _check({**_FILES, _SOURCE: src}, query, (), links=_LINK)


@pytest.mark.parametrize("place", ["class", "method", "helper"])
@pytest.mark.parametrize(
    "source, expected",
    [
        ("self.reader", ()),
        ("self.reader.send()", ()),
        ("self.reader.read()", (_HELPER,)),
    ],
)
def test_naming_a_download_does_not_supply_the_read(
    place: str, source: str, expected: tuple[str, ...]
) -> None:
    files = {**_FILES, _SOURCE: _FILES[_SOURCE].replace("self.reader", source)}
    old, new = {
        "class": ("Archive", "Download"),
        "method": ("def read(", "def download("),
        "helper": ("stream_pack_frames", "stream_download_pack_frames"),
    }[place]
    files = {p: v.replace(old, new) for p, v in files.items()}
    _check(files, _QUERY.replace("archive", "download"), expected, links=_LINK)


@pytest.mark.parametrize("input_test", ["ready", "active", "not disabled"])
@pytest.mark.parametrize("nested", [True, False])
def test_a_validation_parameter_cannot_also_control_the_stream(
    input_test: str, nested: bool
) -> None:
    src = _FILES[_SOURCE].replace("pack_frames=False", "pack_frames=False, ready=None")
    check = (
        "if ready is not None and ready: raise ValueError\n        "
        "active = ready\n        disabled = not active\n        "
    )
    query = _QUERY
    if nested:
        src = src.replace("Archive", "Response").replace(
            "yield from self.reader",
            f"if {input_test}:\n                yield from self.reader.read()",
        )
        body = check + "records = blocks()"
        query = query.replace("archive", "download")
    else:
        body = check + f"records = blocks() if {input_test} else None"
    src = src.replace("records = blocks()", body)
    _check({**_FILES, _SOURCE: src}, query, (), links=_LINK)


@pytest.mark.parametrize("join", ["if", "elif"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("condition", ["not ready", "not active", "disabled"])
def test_two_guards_cannot_require_opposite_values_of_one_parameter(
    join: str, reverse: bool, condition: str
) -> None:
    tests = ["ready is not None and ready", condition]
    if reverse:
        tests.reverse()
    body = (
        "active = ready\n        disabled = not active\n        "
        f"if {tests[0]}: raise ValueError\n        {join} {tests[1]}: raise ValueError\n        "
        "records = blocks()"
    )
    src = (
        _FILES[_SOURCE]
        .replace("pack_frames=False", "pack_frames=False, ready=None")
        .replace("records = blocks()", body)
    )
    _check({**_FILES, _SOURCE: src}, _QUERY, (), links=_LINK)


def test_distinct_optional_inputs_can_use_the_same_predicate() -> None:
    body = (
        "if width is not None and not valid(width): raise ValueError\n        "
        "elif height is not None and not valid(height): raise ValueError\n        "
        "records = blocks()"
    )
    src = (
        _FILES[_SOURCE]
        .replace("pack_frames=False", "pack_frames=False, width=None, height=None")
        .replace("records = blocks()", body)
    )
    _check({**_FILES, _SOURCE: src}, _QUERY, (_HELPER,), links=_LINK)
