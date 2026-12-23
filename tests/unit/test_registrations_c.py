"""The registration facts of a C or C++ file: which functions its tables, arrays and macros
hold and under which keys, which calls go through a struct's member or an array's element,
and what states nothing. Pure: a parse, no store."""

from __future__ import annotations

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
        ("command#3", "src/a.c::getCommand"),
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


def test_a_struct_declared_before_its_members_has_them_under_every_name() -> None:
    source = b"""typedef struct foo_s foo_t, *foo_p;
typedef foo_t bar_t;
struct foo_s { int (*run)(void); };
typedef struct { int (*go)(void); } unnamed_t;
typedef unnamed_t other_t;
"""
    assert _keys(_facts(source), "field") == [
        ("foo_s#0", "run"),
        ("foo_t#0", "run"),
        ("bar_t#0", "run"),
        ("*.run", "run"),
        ("unnamed_t#0", "go"),
        ("other_t#0", "go"),
        ("*.go", "go"),
    ], "no initialiser of a struct has the pointer type `foo_p`"


@pytest.mark.parametrize("names", ["A, B, *PA", "*PA, A, B"])
def test_a_struct_without_a_tag_is_one_type_under_all_its_typedefs(names: str) -> None:
    source = """typedef struct { int (*go)(void); } %s;
B table = { .go = f };
void call(PA p) { p->go(); }
"""
    found = _facts((source % names).encode())
    assert [(f.role, f.key) for f in found] == [
        ("field", "A#0"),
        ("field", "B#0"),
        ("field", "*.go"),
        ("table", "A.go"),
        ("field_call", "A.go"),
    ], "named by the first typedef that is no pointer"


def test_a_struct_without_a_tag_is_named_by_using_as_by_a_typedef() -> None:
    body = "struct { int (*proc)(int); }"
    rest = """
T table = { do_a };
T named = { .proc = do_b };
void call(T *x) { x->proc(1); }
"""
    using = _facts(f"using T = {body};{rest}".encode(), "src/a.cpp")
    assert [(f.role, f.key) for f in using] == [
        ("field", "T#0"),
        ("field", "*.proc"),
        ("table", "T#0"),
        ("table", "T.proc"),
        ("field_call", "T.proc"),
    ]
    assert using == _facts(f"typedef {body} T;{rest}".encode(), "src/a.cpp")


def test_a_type_the_file_says_is_a_record_holds_no_function() -> None:
    source = b"""struct eventCallback { struct eventCallback *next; eventCallbackFn *fn; };
typedef struct eventCallback eventCallback;
typedef struct { int level; } log_handler;
struct list { eventCallback *head; struct irq_handler *irq; log_handler log; };
static eventCallback first;
struct opt o[] = { { &first } };
"""
    assert [f.key for f in _facts(source)] == ["eventCallback#1", "*.fn"]
    source = b"""class EventHandler;
enum class ModeHandler { On };
struct Loop { EventHandler *events; ModeHandler mode; DoneCallback done; };
void go(Loop *loop) { loop->events(1); loop->mode(2); loop->done(3); }
"""
    found = _facts(source, "src/a.cpp")
    assert [(f.role, f.key) for f in found] == [
        ("field", "Loop#2"),
        ("field", "*.done"),
        ("field_call", "Loop.done"),
    ]


def test_a_typedef_the_grammar_gives_no_name_is_no_alias_and_no_function_type() -> None:
    # `uint8_t` is a primitive type of the grammar; it reads `rd_t` as a parameter's type
    source = b"""typedef __u8 uint8_t;
typedef unsigned char (rd_t)(void *p);
struct dev { void *data; int (*get)(void); };
void call(client *c) { c->cmd->proc(c); }
"""
    found = _facts(source)
    assert _keys(found, "field_call") == [("*.proc", "call")]
    assert _keys(found, "field") == [("dev#1", "get"), ("*.get", "get")]


def test_two_tables_of_one_declaration_state_each_fact_once() -> None:
    found = _facts(b"struct ops b = { f }, a = { g };\n")
    assert [(f.key, f.symbol, f.container) for f in found] == [
        ("ops#0", "f", "b"),
        ("ops#0", "g", "a"),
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


@pytest.mark.parametrize("path", ["src/a.c", "src/a.cpp"])
def test_an_array_inside_a_struct_meets_the_call_through_its_element(path: str) -> None:
    source = b"""typedef int (*handler_t)(int);
struct svc { const char *name; handler_t handlers[4]; int (*grid[2][2])(int); };
static struct svc named = { .handlers = { on_a, [2] = &on_b }, .grid = { { g_a }, { g_b } } };
struct svc placed = { "x", { on_c, WRAP(on_d) } };
void run(struct svc *svc, int op) {
    svc->handlers[op](1);
    (*svc->handlers[op])(2);
    (svc->handlers)[op](3);
    svc->grid[0][op](4);
}
"""
    found = _facts(source, path)
    assert _keys(found, "field") == [
        ("svc#1", "handlers"),
        ("*.handlers", "handlers"),
        ("svc#2", "grid"),
        ("*.grid", "grid"),
    ]
    assert _keys(found, "table") == [
        ("svc.handlers", "on_a"),
        ("svc.handlers", "on_b"),
        ("svc.grid", "g_a"),
        ("svc.grid", "g_b"),
        ("svc#1", "on_c"),
        ("WRAP()", "on_d"),
    ]
    assert _keys(found, "field_call") == [("svc.handlers", "run")] * 3 + [("svc.grid", "run")]
    assert {f.receiver for f in found} == {""}, "another file can reach a member of the type"


@pytest.mark.parametrize("path", ["src/a.c", "src/a.cpp"])
def test_an_array_inside_a_struct_of_another_file_is_read_from_its_list(path: str) -> None:
    source = b"""struct svc s = { .handlers = { on_a }, .ops = { .read = do_read } };
void run(svc *svc, int op) { svc->handlers[op](1); }
"""
    assert [(f.role, f.key, f.symbol) for f in _facts(source, path)] == [
        ("table", "svc.handlers", "on_a"),
        ("field_call", "svc.handlers", "run"),
    ], "the type of `ops` is not in the file"


def test_a_list_for_a_member_that_is_no_array_of_functions_states_nothing() -> None:
    source = b"""struct dev {
    struct ops ops;
    ops_t typed;
    int range[2];
    struct { int (*q)(void); };
};
struct dev placed = { { do_open }, { do_close }, { low, high }, { do_q } };
struct dev named = { .ops = { do_open }, .typed = { do_close }, .range = { low, high } };
dev_t entries[] = { [0].open = do_open, [1].handlers[2] = on_a };
"""
    assert _keys(_facts(source), "table") == []


def test_an_array_of_a_header_is_named_by_the_files_that_include_it() -> None:
    source = b"""static handler_t hs[] = { on_a };
namespace { handler_t own[] = { on_b }; }
inline void run(int i) {
    static handler_t local[] = { run };
    hs[i](1); local[i](1);
}
"""
    for path in ("src/a.h", "src/a.hpp"):
        assert {f.key: f.receiver for f in _facts(source, path)} == {
            "hs[]": "",
            "own[]": "",
            "local[]": path,
        }


def test_an_array_that_cpp_keeps_to_its_file_is_the_files_own() -> None:
    source = b"""namespace { handler_t unnamed[] = { f }; }
namespace n { const handler_t constant[] = { f }; }
constexpr handler_t constexpr_[] = { f };
void (*const pointers[])(int) = { f };
namespace n { handler_t open[] = { f }; }
extern "C" { const handler_t braced[] = { f }; }
extern const handler_t declared[] = { f };
extern const handler_t earlier[];
const handler_t earlier[] = { f };
extern "C" const handler_t linked[] = { f };
inline constexpr handler_t inline_[] = { f };
const char *(*returns[])(int) = { f };
const handler_t T::member[] = { f };
void run(int i) { unnamed[i](1); constant[i](1); open[i](1); }
"""
    found = _facts(source, "src/a.cpp")
    own = {"unnamed[]", "constant[]", "constexpr_[]", "pointers[]", "braced[]"}
    others = {"open[]", "declared[]", "earlier[]", "linked[]"}
    others |= {"inline_[]", "returns[]", "T::member[]"}
    assert {f.key for f in found if f.receiver == "src/a.cpp"} == own
    assert {f.key for f in found if not f.receiver} == others
    assert [f.key for f in found if f.role == "list_call"] == ["unnamed[]", "constant[]", "open[]"]
    # C has no such rule: a `const` array is open to other files
    assert {f.receiver for f in _facts(b"const handler_t hs[] = { f };\n")} == {""}


def test_an_array_filled_by_assignment_is_the_files_own_too() -> None:
    source = b"""static handler_t own[8];
static void (*written[2])(int);
extern handler_t shared[];
void run(int op) {
    handler_t local[4];
    own[op](1); written[op](2); shared[op](3); local[op](4);
}
"""
    calls = {f.key: f.receiver for f in _facts(source) if f.role == "list_call"}
    own = dict.fromkeys(("own[]", "written[]", "local[]"), "src/a.c")
    assert calls == {**own, "shared[]": ""}


def test_an_array_reached_by_a_parameter_or_a_local_is_no_other_files() -> None:
    source = b"""handler_t hs[] = { on_a };
static handler_t *own;
void prototype(handler_t *hs);
void parameter(handler_t *hs, int i) { hs[i](1); }
void local(int i) { handler_t *hs = pick(); hs[i](1); }
void global(int i) { hs[i](1); }
void declared(int i) { extern handler_t hs[]; hs[i](1); }
void pointer(int i) { own[i](1); }
"""
    found = _facts(source)
    assert {f.symbol: f.receiver for f in found if f.role == "list_call"} == {
        "parameter": "src/a.c",
        "local": "src/a.c",
        "global": "",
        "declared": "",
        "pointer": "src/a.c",
    }
    # a parameter of the same name leaves the array open to other files
    assert [(f.key, f.receiver) for f in found if f.role == "table"] == [("hs[]", "")]


def test_a_function_of_the_file_is_named_under_its_path() -> None:
    source = b"""namespace x { int init(int n) { return n; } int only(int n) { return n; } }
namespace y { int init(int n) { return n; } }
struct ops o = { .a = x::init, .b = init, .c = only, .d = z::only, .e = elsewhere };
template <class T> int Box<T>::run(int n) { return n; }
template <class T> struct ops Box<T>::own = { .f = &Box<T>::run };
"""
    assert _keys(_facts(source, "src/a.cpp"), "table") == [
        ("ops.a", "src/a.cpp::x::init"),
        ("ops.b", "init"),
        ("ops.c", "src/a.cpp::x::only"),
        ("ops.d", "only"),
        ("ops.e", "elsewhere"),
        ("ops.f", "src/a.cpp::Box::run"),
    ], "a name of two functions of the file, or of none, stays bare"


def test_a_macro_that_names_a_function_is_a_table() -> None:
    found = _facts(b'MODULE_INIT(my_init)\nstruct cmd t[] = { MAKE_CMD("x", x_command) };\n')
    assert _keys(found, "table") == [("MAKE_CMD()", "x_command"), ("MODULE_INIT()", "my_init")]


def test_the_element_after_a_designator_or_a_macro_has_no_position() -> None:
    found = _facts(
        b"struct ops o = { .open = my_open, my_read };\nstruct ops p = { NAME(a), b };\n"
    )
    assert _keys(found, "table") == [("ops.open", "my_open"), ("NAME()", "a")]


def test_the_element_after_a_preprocessor_line_has_no_position() -> None:
    source = b"""struct command t[] = {
    { "get", first,
#ifdef WITH_A
      get_a,
#else
      get_b,
#endif
      on_free, .proc = named },
    { "set", /* always */ second },
};
"""
    assert _keys(_facts(source), "table") == [
        ("command#1", "first"),
        ("command.proc", "named"),
        ("command#1", "second"),
    ]


def test_a_table_of_an_unnamed_struct_has_no_key() -> None:
    source = b"static struct { int (*fn)(void); } t[] = { { do_a }, { .fn = do_b } };\n"
    assert _facts(source) == []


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


@pytest.mark.parametrize(
    "header",
    ["OPS_HEADER;", "OPS_HEADER(x);", '\n#include "ops.def"\n', "OPS_HEADER int (*c)(void);"],
)
def test_a_member_after_what_can_hold_members_has_no_position(header: str) -> None:
    source = f"struct ops {{ int (*a)(void); {header} int (*b)(void); }};\n"
    assert _keys(_facts(source.encode()), "field") == [("ops#0", "a"), ("*.a", "a"), ("*.b", "b")]


def test_a_member_of_a_struct_with_a_base_has_no_position() -> None:
    source = b"struct Ops : Base { void (*run)(int); };\nOps t = { {}, do_run };\n"
    found = _facts(source, "src/a.cpp")
    assert [f.key for f in found] == ["*.run", "Ops#1"], "the base is the initialiser's first"


def test_a_method_with_its_name_in_parentheses_takes_no_position() -> None:
    source = b"struct Ops { int (size)(void); int (*run)(int); };\n"
    assert _keys(_facts(source, "src/a.cpp"), "field") == [("Ops#0", "run"), ("*.run", "run")]


def test_constants_and_the_locals_of_a_function_state_nothing() -> None:
    source = b"""enum color { red, green };
static int limits[] = { 1 };
int nums[] = { red, green };
struct pair q[] = { { red, limits }, { GREEN_MAX, 4 } };
void f(int a) {
    struct pair p = { a, f };
}
"""
    found = _keys(_facts(source), "table")
    assert found == [("pair#1", "src/a.c::f")], "`a` may be a parameter"


def test_a_variable_of_the_file_is_no_function() -> None:
    source = b"""typedef int cmdProc(void);
typedef int (rule)(void);
static int timeout = 30, verbose;
static void (*hook)(int) = on_hook;
cmdProc declared;
int prototype(void);
char *text(void);
int (wrapped)(void);
char *((twice))(void);
rule typed;
struct opt o[] = { { &timeout }, { &verbose }, { &hook }, { declared }, { prototype }, { text } };
struct opt w[] = { { wrapped }, { twice }, { typed } };
void f(void) {
    static int calls;
    int other;
    static struct opt p[] = { { &calls }, { other } };
}
"""
    assert _keys(_facts(source), "table") == [
        ("opt#0", "declared"),
        ("opt#0", "prototype"),
        ("opt#0", "text"),
        ("opt#0", "wrapped"),
        ("opt#0", "twice"),
        ("opt#0", "typed"),
        ("opt#0", "other"),
    ], "a table that outlives the call cannot name the local `other`, so it is a function"


def test_a_variable_that_points_to_a_function_is_no_function() -> None:
    source = b"""typedef void (*hook_t)(int);
typedef void cmdProc(int);
typedef cmdProc *cmd_ptr;
static hook_t hook;
cmd_ptr command;
cmdProc *starred;
void (*raw)(int);
other_fn elsewhere;
struct opt o[] = { { &hook }, { command }, { starred }, { raw }, { elsewhere } };
"""
    # another file defines `other_fn`, which by its name is a type of function
    assert _keys(_facts(source), "table") == [("opt#0", "elsewhere")]
    source = b"""using hook_t = void (*)(int);
using proc_t = void(int);
using ptr_t = proc_t *;
hook_t hook;
ptr_t pointer;
void (&bound)(int) = on_bound;
proc_t declared;
Opt o[] = { { hook }, { pointer }, { bound }, { declared } };
"""
    assert _keys(_facts(source, "src/a.cpp"), "table") == [("Opt#0", "declared")]


def test_a_method_call_of_a_cpp_file_states_nothing() -> None:
    source = b"""struct Ops { void (*run)(int); };
void go(Ops * ops, Pool & pool) {
    pool.schedule(1);
    ops->run(2);
    (*pool.hook)(3);
}
"""
    for path in ("src/a.cpp", "src/a.C"):
        assert _keys(_facts(source, path), "field_call") == [("Ops.run", "go"), ("Pool.hook", "go")]


def test_facts_of_one_line_are_numbered_and_a_file_with_none_has_none() -> None:
    found = _facts(b"cmp_t cmps[] = { cmp_a, cmp_b };\nint x;\n")
    assert [(f.symbol, f.ordinal) for f in found] == [("cmp_a", 0), ("cmp_b", 1)]
    assert _facts(b"int add(int a, int b) { return a + b; }\n") == []
    pf = parse_file("src/a.py", b"HANDLERS = {'a': f}\n")
    assert pf is not None and registrations(pf, "src/a.py") == []


def test_the_caps_bound_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = _facts(TABLE)
    monkeypatch.setattr(facts, "MAX_FACTS_PER_FILE", 2)
    assert _facts(TABLE) == whole[:2]
    monkeypatch.setattr(facts, "MAX_KEY", len("*.proc"))
    assert [f.key for f in _facts(TABLE)] == ["*.proc"], "a longer key is dropped, not cut"
