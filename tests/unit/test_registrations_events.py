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
        (35, "on", "resize", "src.billing.refunds::notify", "window", ""),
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
    for parameters, first in (("bus", "pass"), ("", "bus = make()"), ("", "global bus")):
        assert _receivers(python % (parameters, first), "app/a.py") == [""]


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


def test_a_long_literal_or_chain_of_calls_is_not_read_again_at_each_step() -> None:
    # either one takes minutes when it is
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
