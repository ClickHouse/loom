"""Select Python method bodies for operations on the same instance."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_related_methods import _order, _state

_Example = Callable[[], list[CodeUnit]]


def _type(name: str, start: int, *methods: tuple[str, str], base: str = "") -> list[CodeUnit]:
    parent = f"({base})" if base else ""
    scope = f"src.queue::{name}"
    headers = [f"class {name}{parent}:"]
    rows = []
    line = start + 1
    for method, source in methods:
        header = f"    def {method}{source}"
        headers.append(header.splitlines()[0])
        end = line + len(header.splitlines()) - 1
        rows.append(
            CodeUnit(
                unit_id=f"{name}.{method}",
                path="src/queue.py",
                kind="function",
                symbol=f"{scope}::{method}",
                body=header + "\n",
                start_line=line,
                end_line=end,
                via="both",
            )
        )
        line = end + 1
    cls = CodeUnit(
        unit_id=name,
        path="src/queue.py",
        kind="class_skeleton",
        symbol=scope,
        body="\n".join(headers) + "\n",
        start_line=start,
        end_line=line - 1,
        via="both",
    )
    return [cls, *rows]


def _other(n: int = 6) -> list[CodeUnit]:
    return [
        CodeUnit(
            unit_id=f"other{i}",
            path=f"util{i}.py",
            kind="function",
            symbol=f"util{i}::format_row",
            start_line=1,
            end_line=1,
            body="def format_row(): pass\n",
            via="vector",
        )
        for i in range(n)
    ]


def _slice() -> list[CodeUnit]:
    cls, take, part, step = _type(
        "Tape",
        5,
        ("__getitem__", "(self, key):\n        return self._read(key)"),
        ("_read", "(self, key):\n        return list(self.data)[key]"),
        ("__next__", "(self):\n        return next(self.data)"),
    )
    return [cls, *_other(), part, take, step]


def _write() -> list[CodeUnit]:
    cls, put, free = _type(
        "Ring",
        24,
        ("__setitem__", "(self, k, v, put=Table.__setitem__):\n        put(self, k, v)"),
        ("evict", "(self):\n        self.rows.pop(0)"),
        base="Table",
    )
    parent, assign = _type(
        "Table",
        8,
        ("__setitem__", "(self, k, v):\n        self.evict()\n        self.rows[k] = v"),
    )
    return [cls, *_other(), free, put, parent, assign]


def _pair() -> list[CodeUnit]:
    cls, read, write = _type(
        "Reader",
        5,
        ("tell", "(self):\n        return self.position"),
        ("seek", "(self, offset):\n        self.position = offset"),
    )
    return [read, cls, *_other(), write]


_SLICE = "I set t = Tape(data), read t[3::-1], then call next(t). Which value comes back?"
_WRITE = "I use Ring(size=2). I overwrite one key. What happens during that assignment?"
_PAIR = "My Reader instance r calls r.tell() and r.seek(4). What does r.tell() return now?"


@pytest.mark.parametrize("decay", [0.0, 0.5])
@pytest.mark.parametrize(
    ("form", "question", "expected"),
    [
        (_slice, _SLICE, ("Tape.__getitem__", "Tape._read", "Tape.__next__")),
        (
            _slice,
            _SLICE.replace("Tape(", "src.Tape("),
            ("Tape.__getitem__", "Tape._read", "Tape.__next__"),
        ),
        (_write, _WRITE, ("Ring.__setitem__", "Table.__setitem__", "Ring.evict")),
        (
            _write,
            "I fill Ring(3) with 'k' set to 'v' and 'j' set to 'w'. I overwrite 'k' with 'z'. "
            "What happens during that assignment?",
            ("Ring.__setitem__", "Table.__setitem__", "Ring.evict"),
        ),
        (_pair, _PAIR, ("Reader.tell", "Reader.seek")),
    ],
)
async def test_related_operations_survive_file_decay(
    form: _Example,
    question: str,
    expected: tuple[str, ...],
    decay: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    original = form()
    same = [u.model_copy() for u in original]
    ids: list[str] = []
    for k in (1, 3, 5, 8):
        st = _state()
        rows = await _order(st, original, question, k=k)
        assert st.body_group == expected
        assert rows[0].unit_id == original[0].unit_id
        assert {u.unit_id for u in rows} == {u.unit_id for u in original}
        assert ids == [] or ids == [u.unit_id for u in rows]
        ids = [u.unit_id for u in rows]
        assert [u.unit_id for u in st.result.pool] == ids
    assert original == same


@pytest.mark.parametrize(
    ("form", "question"),
    [
        (_pair, _PAIR.replace("r.seek", "other.seek")),
        (
            _pair,
            "I have a Reader instance r. I set r.seek = stream.seek. After r.tell(), what does r.seek(4) return?",
        ),
        (
            _pair,
            "I have a Reader instance r. I call r.tell(), then for r in [other] I call r.seek(4). What does r.tell() return now?",
        ),
        (
            _pair,
            "I have a Reader instance r. Reader.seek = alt.seek. After r.tell(), what does r.seek(4) return?",
        ),
        (
            _pair,
            "I have a Reader instance r. Reader.seek = alt_seek. After r.tell(), what does r.seek(4) return?",
        ),
        (_pair, _PAIR.replace("Reader instance r", "Reader instance x")),
        (
            _pair,
            "Given a Reader instance x and a stream r, I run r.tell() and r.seek(4). "
            "What does r.tell() return?",
        ),
        (_pair, "With x = Reader(), I call r.tell() and r.seek(4). What does r.tell() return?"),
        (_pair, _PAIR.replace("r calls", "r calls other.tell() and")),
        (_pair, _PAIR.replace("r.seek", "holder.r.seek")),
        (_pair, _PAIR.replace("Reader", "Panel")),
        (_pair, _PAIR + " Where is seek defined?"),
        (_slice, _SLICE.replace("t[", "u[")),
        (_slice, _SLICE.replace("next(t)", "next(u)")),
        (_slice, _SLICE.replace("3::-1", "4")),
        (_slice, _SLICE.replace("Tape", "other.Tape")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data).data")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data).open()")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data)[0]")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data) or other")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data) and other")),
        (_slice, _SLICE.replace("then call next", "then for t in rows call next")),
        (_slice, _SLICE.replace("then call next", "then set t: Iterator = other and call next")),
        (_slice, _SLICE.replace("then call next", "then set x, t = others and call next")),
        (_slice, _SLICE.replace("Tape(data)", "Tape(data) if ready else stream")),
        (_slice, _SLICE.replace("3::-1", "-:-")),
        (_slice, _SLICE.replace("read t[3::-1]", "set t[3::-1] = 3")),
        (_slice, _SLICE.replace("read t[3::-1]", "del (t[3::-1])")),
        (_slice, _SLICE.replace("read t[3::-1]", "read t[3::-1] += [2]")),
        (_slice, _SLICE.replace("read t[", "set t = other, then read t[")),
        (_slice, _SLICE.replace("then call", "then run `t = iter(other)`, then call")),
        (_write, _WRITE.replace("one key", "`d[2]` with `7`")),
        (_pair, _PAIR.replace("calls r.tell()", "runs `Reader.seek = alt` and calls r.tell()")),
        (_write, _WRITE.replace("Ring", "FastRing")),
        (_write, _WRITE.replace("one key", "one key, 'color', in the separate dict d")),
        (_write, _WRITE.replace("one key", "one key, then change a different object")),
        (_write, _WRITE.replace("one key", "one key.attr on the other object")),
        (_write, _WRITE.replace("Ring(size=2)", "Ring(2) with 'k' and a separate dict 'd'")),
        (_write, "I use Ring(size=2). What does this return?"),
        (
            _write,
            "I use Ring(size=2). I overwrite a variable. What happens during that assignment?",
        ),
        (_write, "After r = Ring(3), I assign other[3] = 9. What does this do?"),
        (
            _write,
            "I use r = Ring(size=2). I overwrite one key in d with d[3] = 9. "
            "What happens during that assignment?",
        ),
        (
            _write,
            "I use r = Ring(3). I overwrite one key in d. What happens during that assignment?",
        ),
        (_write, _WRITE + " Show the tests."),
    ],
)
async def test_leave_unrelated_hits_alone(form: _Example, question: str) -> None:
    st = _state()
    await _order(st, form(), question)
    assert not st.body_group


@pytest.mark.parametrize("prefix", ["In d, I", "I take d and", "With d, I", "I"])
async def test_the_assignment_must_belong_to_the_named_mapping(prefix: str) -> None:
    st = _state()
    question = f"I use Ring(size=2) and a dict d. {prefix} overwrite one key. What happens?"
    await _order(st, _write(), question)
    assert not st.body_group


@pytest.mark.parametrize("parent", ["Base", "Base, Mixin", "Base[int]", "other.Base", ""])
async def test_construction_can_replace_an_instance_method(parent: str) -> None:
    rows = _pair()
    if parent:
        for u in (rows[0], rows[1], rows[-1]):
            u.start_line += 10
            u.end_line += 10
        rows[1].body = rows[1].body.replace("Reader:", f"Reader({parent}):")
        if parent != "Base":
            cls, init = _type(
                "Reader",
                rows[1].end_line,
                ("__init__", "(self, stream):\n        super().__init__(stream)"),
            )
            rows[1].body += cls.body.partition("\n")[2]
            rows[1].end_line = init.end_line
            rows.append(init)
        rows.extend(
            _type("Base", 1, ("__init__", "(self, stream):\n        self.seek = stream.seek"))
        )
    else:
        cls, read, write, init, bind = _type(
            "Reader",
            5,
            ("tell", "(self):\n        return self.position"),
            ("seek", "(self, offset):\n        self.position = offset"),
            ("__init__", "(self, stream):\n        self._bind(stream)"),
            ("_bind", "(self, stream):\n        self.seek = stream.seek"),
        )
        rows = [read, cls, *_other(), write, init, bind]
    st = _state()
    await _order(st, rows, _PAIR)
    assert not st.body_group


@pytest.mark.parametrize("parent", ["()", "(object)", "(collections.abc.Sequence)"])
async def test_an_ordinary_base_can_keep_two_direct_methods_together(parent: str) -> None:
    rows = _pair()
    rows[1].body = rows[1].body.replace("Reader:", f"Reader{parent}:")
    st = _state()
    await _order(st, rows, _PAIR)
    assert st.body_group == ("Reader.tell", "Reader.seek")


async def test_a_slice_deletion_keeps_the_deleter_on_the_first_page() -> None:
    rows = _slice()
    delete = rows[-2].model_copy(
        update={
            "unit_id": "Tape.__delitem__",
            "symbol": "src.queue::Tape::__delitem__",
            "body": "    def __delitem__(self, key):\n        del self.data[key]\n",
            "start_line": 12,
            "end_line": 13,
        }
    )
    rows[0].body += "    def __delitem__(self, key):\n"
    rows[0].end_line = delete.end_line
    rows.insert(4, delete)
    st = _state()
    page = await _order(st, rows, _SLICE.replace("read t", "del t"))
    assert not st.body_group
    assert delete in page[:5]


@pytest.mark.parametrize("form,question", [(_pair, _PAIR), (_slice, _SLICE), (_write, _WRITE)])
async def test_another_owner_can_rank_through_methods_alone(form: _Example, question: str) -> None:
    rows = form()
    owner = next(u.symbol for u in rows if u.kind == "class_skeleton")
    peers = [
        u.model_copy(
            update={
                "path": "src/alt.py",
                "symbol": u.symbol.replace("src.queue::", "src.alt::"),
                "unit_id": "alt-" + u.unit_id,
            }
        )
        for u in rows
        if u.symbol.startswith(owner + "::")
    ]
    assert peers
    rows[1:1] = peers
    st = _state()
    await _order(st, rows, question)
    assert not st.body_group


@pytest.mark.parametrize("form,question", [(_pair, _PAIR), (_slice, _SLICE), (_write, _WRITE)])
async def test_check_a_second_production_owner_beyond_the_page(
    form: _Example, question: str
) -> None:
    rows = form()
    cls = next(u for u in rows if u.kind == "class_skeleton")
    name = cls.symbol.split("::")[-1]
    rows.append(
        cls.model_copy(
            update={"path": "src/worker.py", "symbol": f"src.worker::{name}", "unit_id": "conflict"}
        )
    )
    st = _state()
    await _order(st, rows, question)
    assert not st.body_group


@pytest.mark.parametrize(
    "case", ["hidden", "elided", "different", "captured", "replaced", "cycle", "late", "unbound"]
)
async def test_the_base_writer_must_be_unambiguous(case: str) -> None:
    rows = _write()
    callback, child, base, setter = rows[-4:]
    if case == "hidden":
        rows.append(child.model_copy(update={"unit_id": "second"}))
    elif case == "elided":
        setter.elided = True
    elif case == "different":
        child.body = child.body.replace("Table.", "Other.")
    elif case == "captured":
        child.body = child.body.replace("put(self, k, v)", "put = other; put(self, k, v)")
    elif case == "replaced":
        setter.body = setter.body.replace("self.evict()", "self.evict = other; self.evict()")
    elif case == "cycle":
        setter.body = setter.body.replace("self.evict()", "self.__setitem__(k, v)")
    elif case == "late":
        for u in (base, setter):
            u.start_line += 50
            u.end_line += 50
    else:
        callback.body = callback.body.replace("evict(self)", "evict(other)")
    st = _state()
    await _order(st, rows, _WRITE)
    assert not st.body_group


async def test_the_pair_keeps_resolved_hits_on_the_first_page() -> None:
    rows = _pair()
    st = _state()
    st.definition_rows = [{"chunk_id": rows[2].unit_id, "symbol_ids": ["other"]}]
    st.work["named_definitions"] = 1
    ordered = await _order(st, rows, _PAIR)
    assert st.body_group == ("Reader.tell", "Reader.seek")
    assert ordered[2].unit_id == rows[2].unit_id


@pytest.mark.parametrize(
    "body",
    [
        "        if isinstance(key, int): return self._read(key)\n        return []",
        "        if not isinstance(key, slice): return self._read(key)\n        return []",
        "        return self._read(0)",
        "        def later(): return self._read(key)\n        return []",
    ],
)
async def test_an_unrelated_method_is_not_the_slice_implementation(body: str) -> None:
    rows = _slice()
    take = rows[-2]
    take.body = take.body.replace("        return self._read(key)", body)
    take.end_line += body.count("\n")
    rows[0].end_line += body.count("\n")
    st = _state()
    await _order(st, rows, _SLICE)
    assert not st.body_group


@pytest.mark.parametrize("prefix", ["    @classmethod\n", "    @method\n# example\n"])
async def test_an_omitted_decorator_can_change_the_receiver(prefix: str) -> None:
    rows = _pair()
    rows[-1].body = prefix + rows[-1].body
    st = _state()
    await _order(st, rows, _PAIR)
    assert not st.body_group


async def test_the_operation_keeps_its_bodies_ahead_of_an_outline_when_room_is_tight() -> None:
    rows = _slice()
    rows[0].body += "    # " + ("frame " * 350) + "\n"
    st = _state()
    page = (await _order(st, rows, _SLICE))[:5]
    group = tuple(i for i, u in enumerate(page) if u.unit_id in st.body_group)
    assert group == (1, 2, 3)
    cards, _ = budget_units(page, 0, bodies="none")
    cap = sum(estimate_unit_tokens(u if i in group else cards[i]) for i, u in enumerate(page))
    served, used = budget_units(page, cap, body_group=group)
    assert used <= cap
    assert served[0].elided
    assert all(served[i].body == page[i].body for i in group)
