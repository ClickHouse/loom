"""The registration facts of JavaScript, TypeScript and Python: who handles an event or a
signal, who sends it, what is put in a list of functions and where the list is called, the
tokens that say which emitter it is, and what states nothing. Pure: a parse, no store."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.registrations import MAX_KEY, Registration, registrations

FIXTURES = Path(__file__).parents[1] / "fixtures" / "registrations"
BUS, EVENTS, HOOKS = (f"module:src/bus#{name}" for name in ("bus", "events", "hooks"))
REFUNDS = "src.billing.refunds::Refunds"
APP_BUS, CALLBACKS = "module:app/bus#bus", "module:app/signals#CALLBACKS"
PAID, CLOSED = (f"module:app/signals#{name}" for name in ("order_paid", "order_closed"))

# (line, role, key, symbol, container, receiver), by line and key
ROWS = {
    "src/bus.ts": [
        (10, "list_add", "subscribe()", "", "Bus.handlers", "type:Bus"),
        (11, "list_add", "subscribe()", "", "Bus.#late", "type:Bus"),
        (15, "list_add", "addHandler()", "", "Bus.handlers", "type:Bus"),
        (19, "list_add", "Bus.handlers", "src.bus::Bus::log", "", "type:Bus"),
        (19, "list_add", "Bus.handlers", "src.bus::Bus::start", "", "type:Bus"),
        (20, "list_call", "Bus.handlers", "src.bus::Bus::start", "", "type:Bus"),
        (21, "list_call", "Bus.#late", "src.bus::Bus::start", "", "type:Bus"),
        (23, "list_call", "Bus.handlers", "src.bus::Bus::start", "", "type:Bus"),
        (36, "list_add", "onExit()", "", "[]hooks", HOOKS),
        (40, "list_call", "[]hooks", "src.bus::shutdown", "", HOOKS),
        (41, "emit", "closed", "src.bus::shutdown", "events", EVENTS),
        (45, "list_add", "[]hooks", "src.bus::flush", "", HOOKS),
        # no function holds this line: the file is the caller, as in the edges
        (46, "emit", "loaded", "src/bus.ts", "events", EVENTS),
    ],
    "src/billing/refunds.ts": [
        (10, "on", "closed", f"{REFUNDS}::close", "busEvents", EVENTS),
        (11, "on", "loaded", f"{REFUNDS}::load", "busEvents", EVENTS),
        (12, "on", "closed", "audit", "api.events", EVENTS),
        (13, "on", "saved", f"{REFUNDS}::close", "this.store", "type:Store"),
        (14, "on", "saved", f"{REFUNDS}::close", "this.raw", ""),  # a library's type
        (15, "on", "refunded", "record", "this", "type:Refunds"),  # a method of the base
        (16, "on", "subscribe()", f"{REFUNDS}::close", "bus", BUS),
        (17, "on", "observe()", "audit", "tracker", "module:@acme/tracker#tracker"),
        (21, "emit", "refunded", f"{REFUNDS}::close", "this", "type:Refunds"),
        (22, "emit", "saved", f"{REFUNDS}::close", "this.store", "type:Store"),
        (31, "on", "saved", "src.billing.refunds::notify", "store", "type:Store"),
        # a parameter hides the import of the same name
        (32, "on", "closed", "src.billing.refunds::notify", "events", ""),
        (33, "on", "click", "src.billing.refunds::notify", "$(el)", ""),
        (34, "on", "exit", "src.billing.refunds::notify", "process", ""),
        (35, "listen", "resize", "src.billing.refunds::notify", "window", ""),
    ],
    "app/signals.py": [
        (13, "list_add", "add_callback()", "", "Hooks.callbacks", "type:Hooks"),
        (14, "list_add", "add_callback()", "", "Hooks.callbacks", "type:Hooks"),
        (17, "list_add", "Hooks.callbacks", "app.signals::Hooks::report", "", "type:Hooks"),
        (21, "list_call", "Hooks.callbacks", "app.signals::Hooks::run", "", "type:Hooks"),
        (26, "emit", "signal:order_closed", "app.signals::Hooks::report", "order_closed", CLOSED),
        (30, "list_add", "register()", "", "[]CALLBACKS", CALLBACKS),
        (35, "list_call", "[]CALLBACKS", "app.signals::run_all", "", CALLBACKS),
        (38, "list_add", "[]CALLBACKS", "app.signals::run_all", "", CALLBACKS),
        (39, "emit", "signal:order_paid", "app/signals.py", "order_paid", PAID),
    ],
    "app/orders.py": [
        (10, "on", "paid", "send_receipt", "bus", APP_BUS),
        (11, "list_add", "[]CALLBACKS", "send_receipt", "", CALLBACKS),
        (14, "on", "paid", "app.orders::count", "bus", APP_BUS),
        (16, "emit", "counted", "app.orders::count", "bus", APP_BUS),
        (19, "on", "signal:order_paid", "app.orders::on_paid", "order_paid", PAID),
        (21, "emit", "signal:order_closed", "app.orders::on_paid", "signals.order_closed", CLOSED),
        (24, "on", "signal:order_closed", "app.orders::on_any", "signals.order_closed", CLOSED),
        # by its name in its own module, not the import's alias
        (24, "on", "signal:post_save", "app.orders::on_any", "saved",
         "module:django/db/models/signals#post_save"),
        (31, "on", "sent", "app.orders::Orders::sent", "self.mailer", "type:Mailer"),
        (32, "on", "add_callback()", "app.orders::Orders::sent", "hooks", "type:Hooks"),
        (33, "on", "signal:order_paid", "app.orders::Orders::sent", "order_paid", PAID),
        (34, "on", "signal:clicked", "app.orders::Orders::sent", "self.clicked", ""),
        (35, "on", "paid", "app.orders::Orders::sent", "events.bus", APP_BUS),
        (41, "on", "later", "app.orders::Orders::sent::later", "bus", APP_BUS),
        (47, "on", "signal:socket", "app.orders::on_paid", "socket", ""),
        (48, "emit", "paid", "app.orders::nothing", "bus", ""),
        (58, "on", "signal:order_paid", "app.orders::on_paid", "order_paid", PAID),
    ],
}  # fmt: skip


def _facts(source: str, path: str) -> list[Registration]:
    pf = parse_file(path, source.encode())
    assert pf is not None
    return registrations(pf, path)


def _handlers(source: str, path: str) -> dict[str, str]:
    return {f.key: f.symbol for f in _facts(source, path)}


def _receivers(source: str, path: str) -> list[str]:
    return [f.receiver for f in _facts(source, path)]


@pytest.mark.parametrize("path", ROWS)
def test_each_form_states_its_row_and_the_rest_states_none(path: str) -> None:
    found = _facts((FIXTURES / path).read_text(), path)
    rows = [(f.line, f.role, f.key, f.symbol, f.container, f.receiver) for f in found]
    assert sorted(rows, key=lambda r: (r[0], r[2])) == ROWS[path]


@pytest.mark.parametrize(
    ("path", "source", "module"),
    [
        # a package is named by its directory
        ("src/bus/index.ts", 'export const bus = make(); bus.emit("k");', "src/bus"),
        ("src/a.ts", 'import { bus } from "./bus"; bus.emit("k");', "src/bus"),
        ("src/x/a.js", 'const { bus } = require("../bus/index.js"); bus.emit("k");', "src/bus"),
        ("src/a.vue", '<script>\nimport { bus } from "./bus";\nbus.emit("k");\n</script>', "src/bus"),
        # a default export has no name there: its importer's stands for it
        ("src/a.mjs", 'import bus from "./bus"; bus.emit("k");', "src/bus"),
        ("src/a.cjs", 'const bus = require("./bus"); bus.emit("k");', "src/bus"),
        ("src/a.ts", 'export const bus = require("./bus"); bus.emit("k");', "src/bus"),
        # only an extension of a script goes
        ("src/a.ts", 'import { bus } from "./bus.service"; bus.emit("k");', "src/bus.service"),
        ("src/a.ts", 'import { bus } from "socket.io"; bus.emit("k");', "socket.io"),
        ("app/bus/__init__.py", 'bus = make()\nbus.emit("k")\n', "app/bus"),
        ("app/x/a.py", 'from ..bus import bus\nbus.emit("k")\n', "app/bus"),
        ("app/a.py", 'from .bus import (\n    bus,\n)\nbus.emit("k")\n', "app/bus"),
        ("app/a.py", 'def f():\n    from app.bus import bus\n    bus.emit("k")\n', "app/bus"),
        ("app/a.py", 'import app.bus\napp.bus.bus.emit("k")\n', "app/bus"),
        ("app/a.py", 'from . import bus as b\nb.bus.emit("k")\n', "app/bus"),
        ("a.py", 'from . import bus\nbus.bus.emit("k")\n', "bus"),
        # `index` is a package of the script languages alone
        ("app/index.py", 'bus = make()\nbus.emit("k")\n', "app/index"),
        ("app/a.py", 'from app.index import bus\nbus.emit("k")\n', "app/index"),
    ],
)  # fmt: skip
def test_an_import_and_the_modules_own_name_share_a_token(
    path: str, source: str, module: str
) -> None:
    assert _receivers(source, path) == [f"module:{module}#bus"]


def test_an_own_object_has_its_type_and_its_module_and_a_library_type_is_no_token() -> None:
    source = 'export const bus = new %s();\nbus.emit("k");\n'
    assert _receivers(source % "Bus", "src/bus.ts") == ["type:Bus module:src/bus#bus"]
    assert _receivers(source % "EventEmitter", "src/bus.ts") == ["module:src/bus#bus"]
    # a field of an imported object is not a name of its module
    assert _receivers('import { app } from "./app"; app.bus.emit("k");', "src/a.ts") == [""]
    # a token over the length of a key is left out, not cut
    assert _receivers(f'import {{ bus }} from "{"x" * MAX_KEY}"; bus.emit("k");', "a.ts") == [""]


@pytest.mark.parametrize(
    "receiver", ["api.events", "api?.events", "api ?. events", "api\n  .events"]
)
def test_a_receiver_written_with_an_optional_chain_or_spaces_has_its_dotted_name(
    receiver: str,
) -> None:
    source = f'import * as api from "./bus";\n{receiver}.emit("k");\n'
    assert _receivers(source, "src/a.ts") == [EVENTS]


@pytest.mark.parametrize("top", ['import { bus } from "./bus";\n', "const bus = new Bus();\n"])
def test_a_name_a_function_binds_is_not_the_modules(top: str) -> None:
    for hides in (
        "function f(bus) { %s }",
        "function f({ bus }) { %s }",
        "const f = (bus) => { %s };",
        "function f() { const bus = make(); %s }",
        "function f() { for (const bus of all()) { %s } }",
        "function f() { const [a, ...bus] = all(); %s }",
    ):
        for path in ("src/a.ts", "src/a.js"):
            assert _receivers(top + hides % 'bus.emit("k");', path) == [""], (hides, path)
    # and one that another function binds is
    [other] = _receivers(top + 'function f(bus) {} function g() { bus.emit("k"); }', "src/a.ts")
    assert other.endswith("#bus")


@pytest.mark.parametrize("top", ["from app.bus import bus", "bus = Bus()"])
def test_a_name_a_python_function_binds_is_not_the_modules(top: str) -> None:
    python = top + "\ndef f(%s):\n    %s\n    bus.emit('k')\n"
    for parameters, first in (("bus", "pass"), ("", "bus = make()")):
        assert _receivers(python % (parameters, first), "app/a.py") == [""]
    # and one it declares `global` is, whatever the functions around it bind
    [other] = _receivers(python % ("", "global bus; bus = make()"), "app/a.py")
    assert other.endswith("#bus")
    nested = "\ndef f(bus%s):\n    def g():\n        global bus\n        bus.emit('k')\n"
    for typed in ("", ": Users"):
        [other] = _receivers(top + nested % typed, "app/a.py")
        assert other.endswith("#bus") and "Users" not in other, typed


def test_a_name_imported_from_two_modules_is_neither_ones() -> None:
    source = """
def a():
    from app.%s import bus, done
    bus.on("k", done)
def b():
    from app.users import bus, done
    bus.emit("k")
"""
    assert _receivers(source % "orders", "app/a.py") == ["", ""]
    assert [f.symbol for f in _facts(source % "orders", "app/a.py")] == ["done", "app.a::b"]
    assert _receivers(source % "users", "app/a.py") == ["module:app/users#bus"] * 2
    # two names there: no one of them is the handler
    renamed = (
        "try:\n    from a import f as h\nexcept E:\n    from b import g as h\nbus.on('k', h)\n"
    )
    assert _facts(renamed, "app/a.py") == []


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("src/a.ts", 'function f(bus: Bus) { all.forEach((bus) => { bus.emit("k"); }); }'),
        ("src/a.ts", 'if (main) { const bus = new Bus(); }\nfunction f(bus) { bus.emit("k"); }'),
        ("app/a.py", 'def f(bus: Bus):\n    def g(bus):\n        bus.emit("k")\n'),
        ("app/a.py", 'try:\n    bus = Bus()\nfinally:\n    pass\ndef f(bus):\n    bus.emit("k")\n'),
    ],
)  # fmt: skip
def test_a_name_without_a_type_has_not_that_of_the_one_it_hides(path: str, source: str) -> None:
    assert _receivers(source, path) == [""]


def test_a_typed_name_of_a_function_or_a_namespace_has_its_type() -> None:
    for source in (
        # what it hides has no type
        'import { bus } from "./bus"; function f(bus: Bus) { bus.emit("k"); }',
        'const bus = make(); function f(bus: Bus) { bus.emit("k"); }',
        'namespace A { const bus = new Bus(); bus.emit("k"); }',
    ):
        assert _receivers(source, "src/a.ts") == ["type:Bus"], source


def test_what_a_python_function_only_reads_is_the_modules() -> None:
    module = "class Jobs:\n    def run(self): ...\norder_paid = Signal()\n"
    for parameters in ("bus, other: Jobs, *rest: Jobs", "bus, sig=order_paid, j: Jobs = Jobs"):
        source = f'{module}def f({parameters}):\n    bus.on("k", Jobs.run)\n    order_paid.send()\n'
        assert [(f.key, f.symbol) for f in _facts(source, "app/a.py")] == [
            ("k", "app.a::Jobs::run"),
            ("signal:order_paid", "app.a::f"),
        ]
    for body in (
        "    with order_paid:\n        order_paid.send()\n",
        "    try: ...\n    except E:\n        order_paid.send()\n        return order_paid\n",
    ):
        assert len(_facts(f"{module}def f():\n{body}", "app/a.py")) == 1, body
    # and what it gathers, takes apart or names in a clause is its own
    for binds in (
        "*order_paid",
        "**order_paid",
        "*order_paid: T",
        "order_paid=1",
        "order_paid: T = 1",
    ):
        assert _facts(f"{module}def f({binds}):\n    order_paid.send()\n", "app/a.py") == [], binds
    for binds in (
        "with a as order_paid: ...",
        "for i, (j, *order_paid) in a: ...",
        "[i, order_paid] = a",
        "if (order_paid := a): ...",
    ):
        source = f"{module}def f():\n    {binds}\n    order_paid.send()\n"
        assert _facts(source, "app/a.py") == [], binds


@pytest.mark.parametrize(
    "block",
    ["try:\n    {}\nexcept E:\n    x = 1", "if a:\n    pass\nelse:\n    {}", "with a:\n    {}"],
)
def test_a_name_of_a_python_block_is_the_modules(block: str) -> None:
    source = block.format("order_paid = Signal(); hooks = []")
    source += "\ndef f():\n    order_paid.send()\n    hooks.append(f)\n    for h in hooks: h()\n"
    assert [(f.role, f.receiver) for f in _facts(source, "app/a.py")] == [
        ("emit", "module:app/a#order_paid"),
        ("list_add", "module:app/a#hooks"),
        ("list_call", "module:app/a#hooks"),
    ]
    decorated = "@final\nclass Bus: ...\ndef f():\n    Bus.emit('k')\n"
    assert _receivers(decorated, "app/a.py") == ["module:app/a#Bus"]


def test_each_name_of_a_top_level_assignment_is_the_modules() -> None:
    for targets in ("order_paid, order_closed", "order_paid = order_closed"):
        source = f"{targets} = make()\norder_paid.send()\norder_closed.send()\n"
        assert _receivers(source, "app/signals.py") == [PAID, CLOSED], targets
    # a script's own names are no module's
    script = "if __name__ == '__main__':\n    order_paid = Signal()\n    order_paid.send()\n"
    assert _facts(script, "app/signals.py") == []
    for targets in ("{ bus, events }", "[bus, ...events]", "{ a: bus, b: { events = 1 } }"):
        source = f'export const {targets} = make(); bus.emit("k"); events.emit("k");'
        assert _receivers(source, "src/bus.ts") == [BUS, EVENTS], targets


def test_an_assigned_export_is_the_modules_by_the_name_its_importers_use() -> None:
    uses = "{0}.hooks = []; {0}.hooks.push(f); {0}.hooks.forEach((h) => h()); function f() {{}}"
    for exports in ("exports", "module.exports"):
        facts = _facts(uses.format(exports), "src/bus.js")
        assert [(f.role, f.key, f.receiver) for f in facts] == [
            ("list_add", "[]hooks", HOOKS),
            ("list_call", "[]hooks", HOOKS),
        ], exports
    assert _receivers('exports.bus = new Bus(); exports.bus.emit("k");', "src/bus.js") == [BUS]
    # the `this` of a class is another object than that of the top level
    field = 'this.bus = make(); class A { go() { this.bus.emit("k"); } }'
    assert _receivers(field, "src/bus.js") == [""]


def test_a_decorated_function_that_is_no_symbol_has_its_bare_name() -> None:
    loop = "for sig in (saved, deleted):\n    @receiver(sig)\n    def clear(sender): ...\n"
    assert _handlers(loop, "app/a.py") == {"signal:sig": "clear"}
    inside = "def wire():\n" + "".join(f"    {line}\n" for line in loop.splitlines())
    assert _handlers(inside, "app/a.py") == {"signal:sig": "clear"}


@pytest.mark.parametrize(
    ("path", "heritage", "states"),
    [
        ("src/a.ts", "implements OnInit", False),
        ("src/a.ts", "extends Base implements OnInit", True),
        ("src/a.ts", "extends Base<T>", True),
        ("src/a.js", "extends Base", True),
        ("src/a.js", "", False),
    ],
)
def test_a_handler_the_class_lacks_is_one_of_its_base(
    path: str, heritage: str, states: bool
) -> None:
    source = f'class A {heritage} {{ go() {{ el.on("k", this.onResize); }} }}'
    assert _handlers(source, path) == ({"k": "onResize"} if states else {})


@pytest.mark.parametrize(
    ("path", "members", "states"),
    [
        ("src/a.ts", "constructor(private x: Store) { super(); }", False),
        ("src/a.ts", "constructor(readonly x = make()) { super(); }", False),
        ("src/a.ts", "constructor(x: Store) { super(); }", True),
        ("src/a.ts", "x: Handler;", False),
        ("src/a.ts", "x: Handler; constructor() { super(); this.x = () => {}; }", True),
        ("src/a.ts", "x: Handler; constructor() { super(); this.x = make(); }", False),
        ("src/a.js", "x = 1;", False),
        ("src/a.js", "set(x) { this.x = x; }", False),
        ("src/a.js", "constructor() { this.x = this.x.bind(this); }", True),
        # the `this` of another object
        ("src/a.js", "set() { f(function () { this.x = 1; }); }", True),
        ("src/a.js", "set() { return class { x = 1; }; }", True),
    ],
)
def test_a_value_the_class_gives_a_name_is_no_function_of_its_base(
    path: str, members: str, states: bool
) -> None:
    source = f'class A extends B {{ {members} go() {{ el.on("k", this.x); }} }}'
    assert _handlers(source, path) == ({"k": "x"} if states else {})


def test_a_field_that_holds_a_function_is_a_handler() -> None:
    source = 'class A { h = () => {}; go() { el.on("k", this.h); } }'
    # a field of a `.js` class is no symbol
    assert _handlers(source, "src/a.js") == {"k": "h"}
    assert _handlers(source, "src/a.ts") == {"k": "src.a::A::h"}


def test_a_handler_the_python_class_lacks_is_one_of_its_base() -> None:
    source = "class A({}):\n    def go(self):\n        el.on('k', self.on_resize)\n"
    for bases, states in (
        ("Base", True),
        ("Base[T]", True),
        ("object", False),
        ("metaclass=M", False),
    ):
        found = _handlers(source.format(bases), "app/a.py")
        assert found == ({"k": "on_resize"} if states else {}), bases
    for given in ("def set(self):\n        self.on_resize = 1", "on_resize = None"):
        assert _handlers(f"{source.format('Base')}    {given}\n", "app/a.py") == {}, given


def test_a_class_named_by_its_export_or_its_variable_has_its_symbol() -> None:
    body = '{ h() {} go() { el.on("k", this.h); this.fs.push(this.h); } }'
    for head, name in (
        ("export default class extends B", "default"),
        ("export default class", "default"),
        ("const Foo = class", "Foo"),
        ("const Foo = class Bar", "Foo"),
    ):
        facts = _facts(f"{head} {body}", "src/a.ts")
        assert {f.symbol for f in facts} == {f"src.a::{name}::h"}, head
        # the list of a class that no other code can name has no key
        lists = [(f.key, f.receiver) for f in facts if f.role == "list_add"]
        assert lists == ([] if name == "default" else [("Foo.fs", "type:Foo")]), head
    # two classes in one line, and one without a name inside another
    beside = 'class A { go() { el.on("k", this.h); } } class C { h() {} }'
    inside = f"export default class {{\n  h() {{}}\n  c = class {body.replace('h() {}', '')};\n}}"
    for source in (beside, inside):
        assert _facts(source, "src/a.ts") == [], source


def test_the_this_of_a_function_in_a_method_is_not_the_class() -> None:
    source = """class Server extends Base {
  bus: Bus;
  go() { sock.on("close", %s); }
}"""
    inner = '{ this.emit("k"); this.bus.emit("k"); this.fs.push(this.h); this.fs.push(done); }'
    for function in (f"function () {inner}", f"function* () {inner}", f"{{ close() {inner} }}"):
        facts = _facts(source % function + "\nfunction done() {}", "src/a.ts")
        assert [(f.key, f.receiver) for f in facts] == [("k", ""), ("k", "")], function
    facts = _facts(source % f"() => {inner}" + "\nfunction done() {}", "src/a.ts")
    assert [(f.key, f.receiver) for f in facts] == [
        ("k", "type:Server"),
        ("k", "type:Bus"),
        ("Server.fs", "type:Server"),
        ("Server.fs", "type:Server"),
    ]


def test_an_argument_is_that_of_the_function_that_binds_its_name() -> None:
    source = "class A { subscribe(id) { xs.forEach((%s) => { %s this.ids.push(id); }); } }"
    for parameter, first in (("{ id }", ""), ("[id]", ""), ("x", "const id = x.id;")):
        for path in ("src/a.ts", "src/a.js"):
            assert _facts(source % (parameter, first), path) == [], (parameter, path)
    assert [f.key for f in _facts(source % ("x", ""), "src/a.ts")] == ["subscribe()"]
    # no caller hands over the object of the method
    python = "ITEMS = []\nclass A:\n    def subscribe(self, cls):\n        ITEMS.append(%s)\n"
    assert _facts(python % "self", "app/a.py") == []
    assert [f.key for f in _facts(python % "cls", "app/a.py")] == ["subscribe()"]


@pytest.mark.parametrize(
    ("path", "source", "symbols"),
    [
        ("app/a.py", "import json\nxs = []\nxs.append(json)\n", []),
        ("app/a.py", "import app.plug as plug\nregistry.register(plug)\n", []),
        ("app/a.py", "import asyncpg\nfrom app.env import dsn\nasyncpg.connect(dsn)\n", []),
        # one module when the other fails
        (
            "app/a.py",
            "try:\n    import psycopg2 as db\nexcept ImportError:\n    import psycopg as db\n"
            "from app.env import dsn\ndb.connect(dsn)\n",
            [],
        ),
        # a parameter of the same name is no module
        ("app/a.py", "import sig\nfrom app.b import g\ndef f(sig):\n    sig.connect(g)\n", ["g"]),
        ("app/a.py", "import mail\nmail.send()\n", []),
        ("app/a.py", "import app.plug as plug\nregistry.register(plug.run)\n", ["run"]),
        ("src/a.ts", 'import * as plug from "./plug"; registry.register(plug);', []),
        # `module.exports` can be a function
        ("src/a.js", 'const plug = require("./plug"); registry.register(plug);', ["plug"]),
    ],
)
def test_a_module_is_neither_a_function_nor_a_signal(
    path: str, source: str, symbols: list[str]
) -> None:
    assert [f.symbol for f in _facts(source, path)] == symbols


def test_a_handler_is_the_function_its_scope_defines() -> None:
    python = """
def done(e): ...
def a(bus):
    def done(e): ...
    bus.on("nested", done)
    def deeper():
        bus.on("outward", done)
def b(bus, opts):
    done = opts.done
    bus.on("hidden", done)
def c(bus):
    def done(e): ...
    bus.on("same name", done)
    def deeper(done):
        bus.on("parameter", done)
class Jobs:
    def done(self): ...
    def go(self):
        bus.on("top", done)
        bus.on("method", self.done)
@pytest.fixture
def paid(bus):
    def record(e): ...
    bus.on("fixture", record)
"""
    assert _handlers(python, "app/a.py") == {
        "nested": "app.a::a::done",
        "outward": "app.a::a::done",
        "same name": "app.a::c::done",
        "top": "app.a::done",
        "method": "app.a::Jobs::done",
        "fixture": "app.a::paid::record",
    }
    script = """
function onKey() {}
export function Top() { el.on("top", onKey); }
export function Panel({ onKey }) { el.on("taken apart", onKey); }
export function List() { function onKey() {} el.on("no symbol", onKey); }
describe("suite", () => {
  function onKey() {}
  const arrow = () => {};
  class Page { static open() {} }
  el.on("suite", onKey);
  it("works", () => { el.on("arrow", arrow); el.on("class", Page.open); });
});
export namespace Keys {
  function onKey() {}
  el.on("namespace", onKey);
}
"""
    assert _handlers(script, "src/a.ts") == {
        "top": "src.a::onKey",
        "suite": "src.a::suite::onKey",
        "arrow": "src.a::suite::arrow",
        "class": "src.a::suite::Page::open",
        "namespace": "src.a::Keys::onKey",
    }


def test_a_key_over_the_length_and_a_broken_file_state_nothing() -> None:
    call = 'import {{ bus }} from "./bus";\nbus.emit("{}");\n'
    assert len(_facts(call.format("k" * MAX_KEY), "src/a.ts")) == 1
    assert _facts(call.format("k" * (MAX_KEY + 1)), "src/a.ts") == []
    # a class without a name, an empty key, a call without arguments, a cut-off call
    for source in (
        "export default class { add(f) { this.all.push(f); } }",
        'bus.emit("");',
        "bus.on(); bus.emit(); all.push(); all.forEach();",
        "bus.on(",
        "bus.on < bus.emit;",
        # what a parameter takes apart, or gathers, is not the argument
        "class A { add([f], ...g) { this.all.push(f, g); this.all.forEach(([f]) => f()); } }",
    ):
        for path in ("src/a.ts", "src/a.js"):
            assert _facts(source, path) == [], (source, path)
    signals = "@receiver([\n    post_save,\n    #post_delete\n])\ndef f(): ...\n"
    assert list(_handlers(signals, "app/a.py")) == ["signal:post_save"]


def test_a_long_line_or_chain_of_calls_is_not_read_again_at_each_step() -> None:
    # each takes minutes when it is, and the line of imports many gigabytes
    imports = "# " + "import()" * 60_000 + "\ndef f(): ...\nxs = []\nxs.append(f)\n"
    assert [f.role for f in _facts(imports, "app/a.py")] == ["list_add"]
    assert _facts(f"rows.push(`{' ' * 200_000}`);", "src/a.ts") == []
    chain = "function f() {}\n$(el)" + '.on("k", f)' * 2_000
    assert len(_facts(chain, "src/a.ts")) == 2_000


def test_an_object_that_handles_its_own_events_is_no_function() -> None:
    source = 'class A extends B { go() { el.addEventListener("k", this); bus.on("j", this.x); } }'
    assert [(f.key, f.symbol) for f in _facts(source, "src/a.ts")] == [("j", "x")]


@pytest.mark.parametrize(
    ("path", "source", "keys"),
    [
        # a decorator of nothing, a method of no object
        ("app/a.py", 'bus.emit("sound")\n@bus.on("k")\n', ["sound"]),
        ("src/a.ts", 'bus.emit("sound");\nimport.emit("k");\n', ["sound"]),
        # the parser gives up, and the node of the loop's text is the whole file
        ("app/a.py", 'w(e,e,h-t["`,\n".\n """"""if""in"""for a in s:', []),
    ],
)
def test_a_syntax_error_does_not_end_the_extraction(
    path: str, source: str, keys: list[str]
) -> None:
    # one that raises marks the whole file unread
    assert [f.key for f in _facts(source, path)] == keys


def test_a_call_with_type_arguments_is_a_call() -> None:
    [fact] = _facts('function f() {}\nbus.on<Paid>("k", f as Handler);\n', "src/a.ts")
    assert (fact.role, fact.key, fact.symbol) == ("on", "k", "src.a::f")


@pytest.mark.parametrize(
    ("path", "statement"),
    [
        ("src/pay.py", "if enabled: bus.on('k', bill)"),
        ("src/pay.py", "if enabled: pass\nelse: bus.on('k', bill)"),
        ("src/pay.py", "enabled and bus.on('k', bill)"),
        ("src/pay.py", "bus.on('k', bill) if enabled else None"),
        ("src/pay.py", "if enabled: bus.connect(bill)"),
        ("src/pay.py", "if enabled:\n    @receiver(bus)\n    def refund(): pass"),
        ("src/pay.js", "if (enabled) bus.on('k', bill);"),
        ("src/pay.js", "enabled || bus.on('k', bill);"),
        ("src/pay.ts", "enabled ? bus.on('k', bill) : null;"),
        ("src/pay.ts", "bus?.on('k', bill);"),
        ("src/pay.ts", "for (const item of items) bus.on('k', bill);"),
    ],
)
def test_a_conditional_handler_keeps_the_emitter_as_evidence(path: str, statement: str) -> None:
    top = (
        "from .bus import bus\ndef bill(): pass\n"
        if path.endswith(".py")
        else "import {bus} from './bus';\nfunction bill() {}\n"
    )
    [fact] = _facts(top + statement, path)
    assert fact.role == "on" and fact.receiver == f"conditional:{BUS}"


@pytest.mark.parametrize(
    ("path", "source"),
    [
        (
            "src/pay.py",
            """from .bus import bus
def bill(): pass
if bus.on('a', bill): pass
bus.on('b', bill) and setup()
if enabled:
    def start():
        bus.on('c', bill)
""",
        ),
        (
            "src/pay.js",
            """import {bus} from './bus';
function bill() {}
if (bus.on('a', bill)) setup();
bus.on('b', bill) && setup();
if (enabled) {
    const start = () => bus.on('c', bill);
}
""",
        ),
    ],
)
def test_an_evaluated_condition_and_a_nested_function_are_unguarded(path: str, source: str) -> None:
    assert _receivers(source, path) == [BUS, BUS, BUS]


def test_only_an_optional_access_before_registration_can_skip_the_call() -> None:
    source = """import * as api from './bus';
function bill() {}
api?.bus.on('paid', bill);
(api.bus)?.on('paid', bill);
(api.bus as Bus)?.on('paid', bill);
(api.bus as Bus).on('paid', bill)?.enable();
"""
    assert _receivers(source, "src/pay.ts") == [f"conditional:{BUS}"] * 3 + [BUS]


@pytest.mark.parametrize("path", ["src/pay.js", "src/pay.ts"])
def test_only_short_circuit_assignments_can_skip_a_handler(path: str) -> None:
    source = """import {bus} from './bus';
function bill() {}
ready &&= bus.on('k', bill);
ready ||= bus.on('k', bill);
ready ??= bus.on('k', bill);
total += bus.on('k', bill);
"""
    assert _receivers(source, path) == [f"conditional:{BUS}"] * 3 + [BUS]


@pytest.mark.parametrize("path", ["src/pay.js", "src/pay.ts"])
def test_a_loop_can_skip_its_increment_after_evaluating_its_condition(path: str) -> None:
    source = """import {bus} from './bus';
function bill() {}
for (bus.on('a', bill); bus.on('b', bill); bus.on('c', bill)) { break; }
"""
    assert _receivers(source, path) == [BUS, BUS, f"conditional:{BUS}"]


class _Checkout:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def bill(self) -> None:
        pass

    def on(self, key: str, callback: object) -> None:
        self.calls.append(key)

    def start(self, enabled: bool) -> None:
        self.on("opened", self.bill)
        if not enabled:
            return
        self.on("paid", self.bill)


def test_the_handler_skipped_at_runtime_has_a_conditional_receiver() -> None:
    import inspect

    disabled, enabled = _Checkout(), _Checkout()
    disabled.start(False)
    enabled.start(True)
    facts = [f for f in _facts(inspect.getsource(_Checkout), "pay.py") if f.role == "on"]
    assert disabled.calls == ["opened"]
    assert enabled.calls == ["opened", "paid"]
    assert [f.key for f in facts] == enabled.calls
    assert [f.key for f in facts if f.receiver == "type:_Checkout"] == disabled.calls
    assert facts[-1].receiver == "conditional:type:_Checkout"


@pytest.mark.parametrize("path", ["src/pay.js", "src/pay.ts"])
def test_an_exit_guards_later_siblings_in_the_same_function(path: str) -> None:
    source = """import {bus} from './bus';
function bill() {}
function start() {
    const check = () => { if (ready) return; throw Error(); };
    if (paused) log("return");
    try { if (paused) throw Error(); } catch (e) { log(e); }
    bus.on('opened', bill);
    if (disabled) { if (silent) return; }
    bus.on('paid', bill);
}
function register() { if (!enabled) throw Error(); bus.on('k', bill); }
function finish() { return bus.on('done', bill); }
"""
    guarded = f"conditional:{BUS}"
    assert _receivers(source, path) == [BUS, guarded, guarded, BUS]


def test_an_exit_in_a_try_does_not_skip_finally_or_an_unrelated_registration() -> None:
    source = """from .bus import bus
def bill(): pass
def start():
    try:
        if disabled: return
    finally:
        bus.on("opened", bill)
    bus.connect(bill)
def install():
    try:
        if disabled: raise ValueError()
    except:
        bus.on("error", bill)
    bus.on("loaded", bill)
    if disabled: raise RuntimeError()
    @bus.on("paid")
    def notify(): pass
"""
    guarded = f"conditional:{BUS}"
    assert _receivers(source, "src/pay.py") == [BUS, guarded, guarded, BUS, guarded]


@pytest.mark.parametrize(
    "source",
    [
        "import { Event } from './other';",
        "class Event {}",
        "function Event(kind) { this.type = 'other'; }",
        "const Event = CustomEvent;",
    ],
)
def test_shadowed_event_constructor_keeps_only_the_unresolved_dispatch(source: str) -> None:
    source += "\nfunction pay() { bus.dispatchEvent(new Event('paid')); }\n"
    [fact] = _facts(source, "src/pay.ts")
    assert (fact.role, fact.key, fact.symbol, fact.line) == ("dispatch", "", "src.pay::pay", 2)


def test_nested_listener_and_literal_event_target_channel_are_independent_facts() -> None:
    source = """import { bus } from './bus';
function start() {
    if (!enabled) return;
    const change = () => {};
    bus.addEventListener(kind, change);
}
function pay() { bus.dispatchEvent(new CustomEvent<string>(`paid`, {detail: "x"})); }
"""
    first, second = _facts(source, "src/pay.ts")
    assert first == Registration("listen", "", 5, "", "bus", "conditional:" + BUS)
    assert second == Registration("dispatch", "paid", 7, "src.pay::pay", "bus", BUS)


@pytest.mark.parametrize("path", ["src/pay.js", "src/pay.ts"])
@pytest.mark.parametrize(
    ("expression", "scope"),
    [
        ("class Event { pay() { %s } }", "Other::pay"),
        ("function Event() { %s }", "Other"),
        ("function* Event() { %s }", "Other"),
    ],
)
def test_constructor_binding_of_an_expression_stays_inside_it(
    path: str, expression: str, scope: str
) -> None:
    call = "bus.dispatchEvent(new Event('paid'));"
    source = f"import {{bus}} from './bus';\nconst Other = {expression % call};\nfunction next() {{ {call} }}"
    inside, outside = _facts(source, path)
    assert (inside.key, inside.symbol, inside.line) == ("", f"src.pay::{scope}", 2)
    assert (outside.key, outside.symbol, outside.line) == ("paid", "src.pay::next", 3)


@pytest.mark.parametrize(
    ("statement", "key"),
    [
        ("import { Event as Other } from './lib';", "paid"),
        ("import { bus } from './Event';", "paid"),
        ("import { Other as Event } from './lib';", ""),
    ],
)
def test_only_local_import_bindings_shadow_the_event_constructor(statement: str, key: str) -> None:
    source = statement + "\nfunction pay() { bus.dispatchEvent(new Event('paid')); }"
    [fact] = _facts(source, "src/pay.ts")
    assert fact.key == key


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        ("class Checkout {\n  @Start()\n  pay() { %s }\n}", "Checkout::pay"),
        ("class Checkout {\n  @Start()\n  pay = () => { %s };\n}", "Checkout::pay"),
        ("export\nfunction pay() { %s }", "pay"),
        ("export const\npay = () => { %s };", "pay"),
    ],
)
def test_dispatch_uses_the_owner_including_export_and_decorator_spans(
    owner: str, name: str
) -> None:
    source = owner % "bus.dispatchEvent(new Event('paid'));"
    [fact] = _facts(source, "src/pay.ts")
    assert (fact.key, fact.symbol) == ("paid", f"src.pay::{name}")


@pytest.mark.parametrize("path", ["src/pay.js", "src/pay.ts"])
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_event_target_dispatch_does_not_guess_between_methods_on_one_line(
    path: str, separator: str
) -> None:
    source = (
        "import { bus } from './bus';\n"
        "class A { pay() { bus.dispatchEvent(new Event('paid')); } }"
        + separator
        + "class B { pay() {} }"
    )
    [site] = _facts(source, path)
    owner = "src.pay::A::pay" if separator == "\n" else ""
    assert site == Registration("dispatch", "paid", 2, owner, "bus", BUS)
