"""The registration facts of a C or C++ file: which functions its tables, arrays and macros
hold and under which keys, which calls go through a struct's member or an array's element,
and what states nothing. Pure: a parse, no store."""

from __future__ import annotations

import logging

import pytest

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract import registrations as facts
from server.code.domain.extract.registrations import Registration, registrations

TABLE = b"""typedef int cmdProc(client *c);
struct command {
    const char *name;
    int arity, flags;
    cmdProc *proc;
    int (*getkeys)(struct command *cmd);
};
static int getCommand(client *c) { return 0; }
struct command commands[] = {
    {"get", 2, 0, getCommand, NULL},
    {.name = "set", .proc = setCommand, .getkeys = &setGetKeys},
};
int call(client *c, struct command *cmd) {
    cmd->proc(c);
    return (*c->cmd->getkeys)(cmd);
}
"""


def _facts(source: bytes, path: str = "src/a.c") -> list[Registration]:
    pf = parse_file(path, source)
    assert pf is not None
    return registrations(pf, path)


def _keys(found: list[Registration], role: str) -> list[tuple[str, str]]:
    return [(f.key, f.symbol) for f in found if f.role == role]


def test_a_table_of_structs_meets_the_calls_through_its_members() -> None:
    found = _facts(TABLE)
    # a member's position counts each declarator, `arity` and `flags` both
    assert _keys(found, "field") == [
        ("command#3", "proc"),
        ("*.proc", "proc"),
        ("command#4", "getkeys"),
        ("*.getkeys", "getkeys"),
    ]
    assert _keys(found, "table") == [
        ("command#3", "getCommand"),
        ("command.proc", "setCommand"),
        ("command.getkeys", "setGetKeys"),
    ], "NULL is no function, a string and a number are none"
    assert {f.container for f in found if f.role == "table"} == {"commands"}
    # the type of `c->cmd` is not known, so that call names the member alone
    assert _keys(found, "field_call") == [("command.proc", "call"), ("*.getkeys", "call")]
    lines = {(f.role, f.key): f.line for f in found}
    assert lines["table", "command#3"] == 10 and lines["field_call", "command.proc"] == 14


def test_a_typedef_of_a_struct_keys_its_members_under_both_names() -> None:
    found = _facts(b"typedef struct dictType { int (*hash)(void *k); } dict_t;\n")
    assert _keys(found, "field") == [
        ("dictType#0", "hash"),
        ("dict_t#0", "hash"),
        ("*.hash", "hash"),
    ]


def test_an_array_of_handlers_meets_the_call_through_its_element() -> None:
    source = b"""typedef void (*handler)(int);
%shandler handlers[] = { on_a, &on_b, [OP_C] = on_c, NULL };
void run(int op) {
    handlers[op](1);
}
"""
    found = _facts(source % b"")
    assert _keys(found, "table") == [
        ("handlers[]", "on_a"),
        ("handlers[]", "on_b"),
        ("handlers[]", "on_c"),
    ]
    assert _keys(found, "list_call") == [("handlers[]", "run")]
    assert {f.receiver for f in found} == {""}
    # a static array is the file's own: another file's of the same name is another table
    private = _facts(source % b"static ")
    assert {f.receiver for f in private if f.key == "handlers[]"} == {"src/a.c"}


def test_a_macro_that_names_a_function_is_a_table() -> None:
    found = _facts(b'MODULE_INIT(my_init)\nstruct cmd t[] = { MAKE_CMD("x", x_command) };\n')
    assert _keys(found, "table") == [("MAKE_CMD()", "x_command"), ("MODULE_INIT()", "my_init")]


def test_the_element_after_a_designator_or_a_macro_has_no_position() -> None:
    found = _facts(
        b"struct ops o = { .open = my_open, my_read };\nstruct ops p = { NAME(a), b };\n"
    )
    assert _keys(found, "table") == [("ops.open", "my_open"), ("NAME()", "a")]


def test_a_member_inside_a_conditional_has_no_position_nor_one_after_it() -> None:
    source = b"""struct ops {
    int (*a)(void);
#ifdef WITH_B
    int (*b)(void);
#endif
    int (*c)(void);
};
"""
    assert _keys(_facts(source), "field") == [
        ("ops#0", "a"),
        ("*.a", "a"),
        ("*.b", "b"),
        ("*.c", "c"),
    ]


def test_constants_and_the_locals_of_a_function_state_nothing() -> None:
    source = b"""enum color { red, green };
static int limits[] = { 1 };
int nums[] = { red, green };
struct pair q[] = { { red, limits }, { GREEN_MAX, 4 } };
void f(int a) {
    struct pair p = { a, f };
}
"""
    assert _keys(_facts(source), "table") == [("pair#1", "f")], "`a` may be a parameter"


def test_a_method_call_of_a_cpp_file_states_nothing() -> None:
    source = b"""struct Ops { void (*run)(int); };
void go(Ops * ops, Pool & pool) {
    pool.schedule(1);
    ops->run(2);
    (*pool.hook)(3);
}
"""
    found = _facts(source, "src/a.cpp")
    assert _keys(found, "field_call") == [("Ops.run", "go"), ("Pool.hook", "go")]


def test_facts_of_one_line_are_numbered_and_a_file_with_none_has_none() -> None:
    found = _facts(b"cmp_t cmps[] = { cmp_a, cmp_b };\nint x;\n")
    assert [(f.symbol, f.ordinal) for f in found] == [("cmp_a", 0), ("cmp_b", 1)]
    assert _facts(b"int add(int a, int b) { return a + b; }\n") == []
    pf = parse_file("src/a.py", b"HANDLERS = {'a': f}\n")
    assert pf is not None and registrations(pf, "src/a.py") == []


def test_the_caps_bound_a_file_and_a_failure_states_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    whole = _facts(TABLE)
    monkeypatch.setattr(facts, "MAX_FACTS_PER_FILE", 2)
    assert _facts(TABLE) == whole[:2]
    monkeypatch.setattr(facts, "MAX_KEY", len("*.proc"))
    assert [f.key for f in _facts(TABLE)] == ["*.proc"], "a longer key is dropped, not cut"
    monkeypatch.setattr(facts, "MAX_SOURCE_BYTES", len(TABLE) - 1)
    assert _facts(TABLE) == []
    monkeypatch.undo()

    def broken(*_: object) -> list[Registration]:
        raise ValueError("a node without a name")

    monkeypatch.setattr("server.code.domain.extract.registrations_c.table_facts", broken)
    with caplog.at_level(logging.DEBUG, logger="loom.code_index.registrations"):
        assert _facts(TABLE) == []
    assert "registration facts of src/a.c failed" in caplog.text
