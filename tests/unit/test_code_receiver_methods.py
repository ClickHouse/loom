"""Only calls on the instance named in a behavior question can supply helper bodies."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from server.code.app.search.receiver_methods import select_receiver
from server.code.app.search.related_methods import place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.py_decorated_chunks import python_chunks
from server.code.domain.units import CodeUnit, unit_from_chunk

_QUESTION = (
    "With join_parts enabled on a Packet, I await packet.render_text(raw=False). "
    "What happens if I disable it?"
)
_SETTING = "I use SignedPacket and await send_packet. What happens when REFRESH_LABEL is off?"


def _method(name: str, start: int, body: str, *, owner: str = "Packet") -> CodeUnit:
    return CodeUnit(
        unit_id=f"{owner}-{name}",
        path="src/message.py",
        start_line=start,
        end_line=start + len(body.splitlines()) - 1,
        symbol=f"src.message::{owner}::{name}",
        kind="function",
        body=body,
    )


def _parts() -> list[CodeUnit]:
    first = _method(
        "render_text",
        12,
        "    async def render_text(self, raw=False):\n"
        '        """Return the parts."""\n'
        "        if self.join_parts:\n"
        "            await self.collect()\n"
        "        return self.parts\n",
    )
    first.body = "Return the parts.\n" + first.body
    return [
        first,
        _method("collect", 40, "    def collect(self): return 1", owner="Other"),
        _method("stream", 30, "    async def stream(self):\n        yield b'a'"),
        _method("discard", 20, "    def discard(self): self.parts.clear()"),
        _method(
            "collect",
            25,
            "    async def collect(self):\n"
            "        values = [part async for part in self.stream()]\n"
            "        self.parts = self.factory(values)",
        ),
    ]


def _signed() -> list[CodeUnit]:
    return [
        _method(
            "send_packet",
            30,
            "    async def send_packet(self, settings):\n"
            "        code = self.label_code(settings)\n"
            "        if self.should_refresh(settings):\n"
            "            return self.encode(code)",
            owner="SignedPacket",
        ),
        CodeUnit(
            unit_id="SignedPacket",
            path="src/message.py",
            start_line=20,
            end_line=35,
            symbol="src.message::SignedPacket",
            kind="class_skeleton",
            body='A packet.\nclass SignedPacket(Packet):\n    """A packet."""\n    async def send_packet(\n',
        ),
        _method("send_packet", 6, "    async def send_packet(self, settings): pass"),
        _method(
            "label_code", 8, '    def label_code(self, settings): return settings["LABEL_CODE"]'
        ),
        _method("encode", 22, "    def encode(self, code): return str(code)", owner="SignedPacket"),
        _method(
            "should_refresh",
            10,
            '    def should_refresh(self, settings): return settings["REFRESH_LABEL"]',
        ),
    ]


def test_the_called_method_and_its_iterator_follow_the_leader_in_call_order() -> None:
    rows = _parts()
    original = [u.model_copy(deep=True) for u in rows]
    assert select_receiver(rows, _QUESTION) == (0, 4, 2)
    assert select_receiver(rows, "What does Packet.render_text() do with join_parts?") == (0, 4, 2)
    assert rows == original


async def test_an_at_sign_in_prose_does_not_change_the_receiver() -> None:
    rows = _parts()
    rows[0].via = "both"
    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    query = "What does Packet.render_text() return if the text contains @?"
    assert select_receiver(rows, query) == (0, 4, 2)
    assert (await place_related(st, rows, query, []))[:3] == [rows[0], rows[4], rows[2]]


@pytest.mark.parametrize("extra", ["", "header", "method", "constructor"])
async def test_the_named_type_keeps_its_place_before_the_inherited_helper(extra: str) -> None:
    rows = _signed()
    rows[0].via = "both"
    st = _SearchState(
        CodeSearchResult(),
        {"named_definitions": 1},
        "m",
        None,
        False,
        "issue",
        "hybrid",
        True,
        True,
        fusion_signals=True,
    )
    st.definition_rows = [{"chunk_id": rows[1].unit_id, "symbol_ids": ["t"]}]
    duplicates = []
    if extra:
        dupe = {
            "header": rows[1],
            "method": rows[-1],
            "constructor": _method(
                "__init__", 1, "    def __init__(self): pass", owner="SignedPacket"
            ),
        }[extra]
        duplicates.append(dupe.model_copy(update={"unit_id": "hidden"}))
    result = await place_related(st, rows, _SETTING, duplicates)
    if extra:
        assert result is rows
        assert not st.body_group
    else:
        # The named type and the base class's method keep their original slots.
        assert result == [*rows[:3], rows[-1], *rows[3:-1]]
        assert st.body_group == (rows[0].unit_id, rows[-1].unit_id)


def test_the_setting_selects_the_inherited_check_among_other_calls() -> None:
    rows = _signed()
    assert select_receiver(rows, _SETTING) == (0, 5)
    assert select_receiver(rows, _SETTING.replace("REFRESH_LABEL", "MISSING_KEY")) == ()
    assert select_receiver(rows, _SETTING.replace("REFRESH_LABEL", "refresh")) == ()


@pytest.mark.parametrize(
    "query",
    [
        "What does Other.render_text() return?",
        "What does render_text() return?",
        "What does packet.render_text() return?",
        "What does Other.render_text() do to a Packet?",
        "What does src.vendor.Packet.render_text() return?",
        "What does self.Packet.render_text() return?",
        "What happens after Packet.render_text() and Packet.discard()?",
        "What does Packet.render_text() do before discard?",
        "What does Packet.render_text() return compared with `collect`?",
        "What happens if a Packet calls self.render_text()?",
        "What happens if I call Packet.render_text() then inspect_frame?",
        "How does the discard method use Packet.render_text()?",
        "Where does Packet.render_text() run and why?",
        "What tests cover Packet.render_text()?",
        "How is Packet.render_text() tested?",
        "What does the documentation say about Packet.render_text()?",
        "Who calls Packet.render_text() and why?",
        "I call Packet.render_text(). When is it called?",
        "I call Packet.render_text(). What functions invoke it?",
        "What happens when I run Packet.render_text()? Show its callers.",
    ],
)
def test_a_different_request_keeps_the_order(query: str) -> None:
    assert select_receiver(_parts(), query) == ()


@pytest.mark.parametrize(
    "statement",
    [
        "return other.collect()",
        "return self.worker.collect()",
        "return 'self.collect()'",
        "# self.collect()\n        return []",
        "def indirect(): return self.collect()",
        "return lambda: self.collect()",
        "self = other\n        return self.collect()",
        "self.collect = other\n        return self.collect()",
        "self.stream = other\n        return self.collect()",
        "self.__class__ = other\n        return self.collect()",
        "setattr(self, name, other)\n        return self.collect()",
        "return [self.collect() for self in others]",
        "return self.collect() or self.discard()",
        "self.discard()\n        return 1",
        "return self.collect(",
    ],
)
def test_an_uncertain_call_does_not_supply_a_helper(statement: str) -> None:
    rows = _parts()
    rows[0] = _method("render_text", 12, f"    def render_text(self):\n        {statement}")
    assert select_receiver(rows, "What does Packet.render_text() return?") == ()


@pytest.mark.parametrize(
    "header",
    [
        "class SignedPacket(Other):",
        "class SignedPacket(Another, Packet):",
        "class SignedPacket(other.Packet):",
        "class Other(Packet):",
        "class SignedPacket(Packet):\n    should_refresh = alternate",
        "class SignedPacket(Packet):\n    def should_refresh(self, settings):",
        "class SignedPacket:\n    # class SignedPacket(Packet):",
        "",
    ],
)
def test_inheritance_needs_an_unambiguous_class_header_and_no_override(header: str) -> None:
    rows = _signed()
    rows[1].body = header
    assert select_receiver(rows, _SETTING) == ()


@pytest.mark.parametrize(
    "expression",
    ["False  # REFRESH_LABEL", '"REFRESH_LABEL"', 'settings["REFRESH_LABEL_EARLY"]'],
)
def test_the_setting_must_be_read_in_the_helper(expression: str) -> None:
    rows = _signed()
    rows[-1] = _method(
        "should_refresh", 10, f"    def should_refresh(self, settings): return {expression}"
    )
    assert select_receiver(rows, _SETTING) == ()


@pytest.mark.parametrize(
    "change",
    [
        {"path": "src/other.py"},
        {"start_line": 1},
        {"elided": True},
        {"granularity": "preview"},
        {"body": "    def collect(other, /, self):\n        return 1\n"},
        {"body": "    @staticmethod\n    def collect(self):\n        return 1\n"},
        {
            "body": "    @staticmethod\n    def collect(self):\n        value = 1\n        return value\n"
        },
        {"body": "    def collect(self):\n        return 1\n        # " + "x" * 16384},
        {"body": "    def renamed(self):\n        return 1\n        # done"},
    ],
)
def test_a_mismatched_incomplete_or_oversized_helper_cannot_move(change: dict[str, object]) -> None:
    rows = _parts()
    rows[-1] = rows[-1].model_copy(update=change)
    assert select_receiver(rows, _QUESTION) == ()


def test_two_definitions_or_a_cycle_keep_the_order() -> None:
    rows = _parts()
    assert (
        select_receiver([*rows, _method("collect", 50, "    def collect(self): pass")], _QUESTION)
        == ()
    )
    other = rows[0].model_copy(
        update={"symbol": "src.other::Packet::render_text", "path": "src/other.py"}
    )
    assert select_receiver([*rows, other], _QUESTION) == ()
    rows[2] = _method("stream", 30, "    def stream(self): return self.render_text()")
    assert select_receiver(rows, _QUESTION) == ()


def test_an_instance_override_in_the_constructor_can_hide_a_method() -> None:
    rows = _parts()
    rows.append(_method("__init__", 6, "    def __init__(self): self.collect = other"))
    assert select_receiver(rows, _QUESTION) == ()


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "from .replacement import collect",
        "from .replacement import other as collect",
        "def __getattribute__(self, name): return replacement",
        "def __init__(self): self.collect = replacement",
        "def __new__(cls):\n        obj = super().__new__(cls)\n        obj.collect = replacement\n        return obj",
    ],
)
def test_an_indexed_outline_can_show_a_replacement_even_if_the_body_is_missing(extra: str) -> None:
    source = f"""class Packet:
    def render_text(self):
        return self.collect()

    def collect(self):
        return 'old'

    {extra}
"""
    parsed = parse_python("src/message.py", source.encode())
    units = {
        c.scope.rpartition("::")[2]: unit_from_chunk(asdict(c))
        for c in python_chunks(parsed, max_chars=4096)
        if c.kind in {"class_skeleton", "function"}
    }
    rows = [units["render_text"], units["Packet"], units["collect"]]
    question = "What does Packet.render_text() return?"
    assert select_receiver(rows, question) == (() if extra else (0, 2))
    if "__new__" in units:
        assert select_receiver([rows[0], units["__new__"], rows[2]], question) == ()


@pytest.mark.parametrize("inherited", [False, True])
def test_a_rebinding_in_the_declaring_class_hides_the_old_method(inherited: bool) -> None:
    rows = _signed() if inherited else _parts()
    name = "should_refresh" if inherited else "collect"
    rows.append(
        CodeUnit(
            path=rows[0].path,
            start_line=2,
            end_line=18 if inherited else 38,
            symbol="src.message::Packet",
            kind="class_skeleton",
            body=f"class Packet:\n    def {name}(self):\n    # …\n    {name} = replacement",
        )
    )
    assert select_receiver(rows, _SETTING if inherited else _QUESTION) == ()


@pytest.mark.parametrize(
    "earlier, later", [("__collect", "_Packet__collect"), ("_Packet__collect", "__collect")]
)
def test_two_spellings_can_bind_the_same_private_method(earlier: str, later: str) -> None:
    source = f"""class Packet:
    def render_text(self):
        return self.{earlier}()

    def {earlier}(self):
        return 'old'

    def {later}(self):
        return 'active'
"""
    parsed = parse_python("src/message.py", source.encode())
    units = {
        c.scope.rpartition("::")[2]: unit_from_chunk(asdict(c))
        for c in python_chunks(parsed, max_chars=4096)
        if c.kind in {"class_skeleton", "function"}
    }
    rows = [units["render_text"], units["Packet"], units[later], units[earlier]]
    assert select_receiver(rows, "What does Packet.render_text() return?") == ()


@pytest.mark.parametrize("change", ["duplicate", "other class", "overload"])
def test_a_single_ranked_method_must_agree_with_its_declaring_outline(change: str) -> None:
    rows = _signed()
    stub = "    async def should_refresh(self, settings): ...\n"
    if change == "overload":
        stub = "    @overload\n" + stub
    rows.append(
        CodeUnit(
            path=rows[0].path,
            start_line=11 if change == "other class" else 2,
            end_line=18,
            symbol="src.message::Packet",
            kind="class_skeleton",
            body="class Packet:\n"
            + ("" if change == "other class" else stub)
            + "    def should_refresh(self, settings):\n    # …\n",
        )
    )
    assert select_receiver(rows, _SETTING) == ((0, 5) if change == "overload" else ())


@pytest.mark.parametrize(
    "header",
    [
        "class Packet(Base):",
        "class Packet(Base,):",
        "class Packet(Base):  # standard packet",
        "class Packet(\n    Base,\n):",
        "class Packet(Base, Extra):",
    ],
)
def test_a_base_constructor_can_replace_a_subclass_method(header: str) -> None:
    rows = _parts()
    rows.append(
        CodeUnit(
            path=rows[0].path,
            start_line=8,
            end_line=38,
            symbol="src.message::Packet",
            kind="class_skeleton",
            body=f"{header}\n    def render_text(self):\n    def collect(self):\n    def stream(self):",
        )
    )
    if header == "class Packet(Base):":
        assert select_receiver(rows, _QUESTION) == (0, 4, 2)
    rows.append(
        _method("__init__", 4, "    def __init__(self): self.collect = other", owner="Base")
    )
    assert select_receiver(rows, _QUESTION) == ()


def test_a_private_method_in_the_base_has_a_different_mangled_name() -> None:
    rows = _signed()
    for row in (rows[0], rows[-1]):
        row.symbol = row.symbol.replace("should_refresh", "__should_refresh")
        row.body = row.body.replace("should_refresh", "__should_refresh")
    assert select_receiver(rows, _SETTING) == ()


@pytest.mark.parametrize(
    "statement",
    [
        "from replacement import Packet",
        "from replacement import Other as Packet",
        "Packet = Replacement",
        "Packet.should_refresh = replacement",
        "setattr(Packet, 'should_refresh', replacement)",
    ],
)
def test_the_visible_base_must_still_supply_the_setting_check(statement: str) -> None:
    rows = _signed()
    rows.append(
        CodeUnit(path=rows[0].path, kind="other", start_line=18, end_line=18, body=statement)
    )
    assert select_receiver(rows, _SETTING) == ()


def test_a_discarded_call_can_still_replace_the_next_method() -> None:
    rows = _parts()
    rows[0] = _method(
        "render_text",
        12,
        "    def render_text(self):\n        self.reset()\n        return self.collect()",
    )
    rows.append(_method("reset", 35, "    def reset(self): self.collect = replacement"))
    assert select_receiver(rows, "What does Packet.render_text() return?") == ()


@pytest.mark.parametrize("constructor", [False, True])
def test_a_discarded_call_needs_all_its_source_to_rule_out_a_replacement(
    constructor: bool,
) -> None:
    reset = "        self.reset()\n"
    source = (
        "class Packet:\n"
        + ("    def __init__(self):\n" + reset if constructor else "")
        + "    def render_text(self):\n"
        + ("" if constructor else reset)
        + "        return self.collect()\n"
        + "    def collect(self): return 1\n"
        + "    def reset(self):\n"
        + "        self.counter = 0\n" * 200
        + "        self.collect = replacement\n"
    )
    parsed = parse_python("src/message.py", source.encode())
    rows = [unit_from_chunk(asdict(c)) for c in python_chunks(parsed, max_chars=4096)]
    pieces = [u for u in rows if u.symbol.endswith("::reset")]
    assert len(pieces) == 2 and "replacement" in pieces[-1].body
    ranked = [u for u in rows if u is not pieces[-1]]
    ranked.sort(key=lambda u: not u.symbol.endswith("::render_text"))
    question = "What does Packet.render_text() return?"
    assert select_receiver(ranked, question)
    assert select_receiver(ranked, question, pieces[1:]) == ()


@pytest.mark.parametrize("inherited", [False, True])
def test_the_header_is_not_a_replacement_but_an_inherited_write_is(inherited: bool) -> None:
    preface = (
        "class Base:\n    def reset(self): self.collect = self.current\n\n" if inherited else ""
    )
    source = (
        preface
        + f"""class Packet{"(Base)" if inherited else ""}:
    def render_text(self):
        {"self.reset()" if inherited else "pass"}
        return self.collect()

    def collect(self):
        return "old"

    def current(self):
        return "current"
"""
    )
    parsed = parse_python("src/message.py", source.encode())
    rows = [unit_from_chunk(asdict(c)) for c in python_chunks(parsed, max_chars=4096)]
    rows.sort(key=lambda u: not u.symbol.endswith("::render_text"))
    index = next(i for i, u in enumerate(rows) if u.symbol.endswith("::collect"))
    assert any(u.kind == "other" and "class Packet" in u.body for u in rows)
    query = "What does Packet.render_text() return?"
    if inherited:
        assert select_receiver([u for u in rows if u.kind != "other"], query) == ()
    assert select_receiver(rows, query) == (() if inherited else (0, index))


@pytest.mark.parametrize("override", ["", "should_refresh = another"])
def test_the_subclass_can_mention_an_inherited_method_without_replacing_it(override: str) -> None:
    source = f'''class Packet:
    def should_refresh(self, settings): return settings["REFRESH_LABEL"]

class SignedPacket(Packet):
    """Use should_refresh to check the label."""
    {override}
    async def send_packet(self, settings): return self.should_refresh(settings)
'''
    parsed = parse_python("src/message.py", source.encode())
    rows = [unit_from_chunk(asdict(c)) for c in python_chunks(parsed, max_chars=4096)]
    rows.sort(key=lambda u: not u.symbol.endswith("::send_packet"))
    index = next(i for i, u in enumerate(rows) if u.symbol.endswith("::should_refresh"))
    assert select_receiver(rows, _SETTING) == (() if override else (0, index))


@pytest.mark.parametrize(
    "doc, method, first, second",
    [
        ("", "body", "return self.body()", "return 7"),
        (
            'r"""The collect method returns a number."""',
            "collect",
            "return self.collect()",
            "return 7",
        ),
        ('u"""Use collect."""', "collect", "return self.collect()", "\n        return 7"),
        ("", "body", "\n        return self.body()", "\n        return 7"),
    ],
)
def test_a_reference_in_a_header_doc_or_elision_marker_is_not_a_binding(
    doc: str, method: str, first: str, second: str
) -> None:
    source = f"""class Packet:
    {doc}
    def other(self, {method}): return {method}
    def render_text(self): {first}
    def {method}(self): {second}
"""
    parsed = parse_python("src/message.py", source.encode())
    units = {
        c.scope.rpartition("::")[2]: unit_from_chunk(asdict(c))
        for c in python_chunks(parsed, max_chars=4096)
        if c.kind in {"class_skeleton", "function"}
    }
    rows = [units["render_text"], units["Packet"], units[method]]
    assert select_receiver(rows, "What does Packet.render_text() return?") == (0, 2)


def test_a_second_class_with_the_same_name_makes_the_owner_uncertain() -> None:
    rows = _parts()
    rows.append(
        CodeUnit(
            path="src/alternate.py",
            kind="class_skeleton",
            symbol="src.alternate::Packet",
            body="class Packet:\n    pass",
        )
    )
    assert select_receiver(rows, _QUESTION) == ()


def test_only_three_helpers_can_follow_a_single_return_chain() -> None:
    rows = [
        _method(name, 2 * i, f"    def {name}(self): return self.step_{i}()")
        for i, name in enumerate(("begin", "step_1", "step_2", "step_3", "step_4"), 1)
    ]
    assert select_receiver(rows, "What does Packet.begin() return?") == (0, 1, 2, 3)
