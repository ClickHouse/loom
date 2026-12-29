"""Where a function is registered and which calls may reach it through that: which function
a fact names, each way two facts of one key are linked, and what is never linked. The facts
are those the parser reads from the sources below; the store is a list of them."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import asdict
from typing import Any

import pytest

from server.code.app import registrations as served
from server.code.app.index import pr_overlay
from server.code.app.index.ingest_parse import parse_file
from server.code.app.index.sent_text import SentFile, SentTree
from server.code.app.registrations import FACTS_MAX, SeedRegistrations, seed_registrations
from server.code.domain.extract.registrations import Registration, registrations
from server.code.store.index.symbol_rank import _prefer_scip
from server.core import ch
from server.settings import settings

EVERY_PAIR = {(f, r) for f in ("c", "js", "py") for r in ("same_field", "same_event", "same_list")}

COMMAND = "struct command {\n  const char *name;\n  int (*proc)(client *c);\n};\n"
GET = "int getCommand(client *c) { return 0; }\n"


def _parsed(files: dict[str, str]) -> dict[str, tuple[list[Registration], list[Any]]]:
    out = {}
    for path, text in files.items():
        pf = parse_file(path, text.encode())
        assert pf is not None
        out[path] = (registrations(pf, path), pf.symbols)
    return out


class _Repo:
    """The reads of `CodeRepo` that the module makes, over the facts of `files`."""

    def __init__(self, files: dict[str, str]) -> None:
        parsed = _parsed(files)
        self.rows = [{**asdict(f), "path": p} for p, (facts, _) in parsed.items() for f in facts]
        # as the table: one row of a qualified name and parameters, of the file ingested last
        self.symbols = list(
            {
                s.id: {
                    "name": s.name,
                    "qualified_name": s.qualified_name,
                    "kind": s.kind,
                    "path": p,
                }
                for p, (_, symbols) in parsed.items()
                for s in symbols
            }.values()
        )
        self.reads: list[str] = []
        self.first: list[str] = []
        self.stop_when_cut: list[bool] = []

    async def registrations_of(
        self, org: str, ns: str, symbols: list[str], roles: Collection[str], first: list[str]
    ) -> list[dict[str, Any]]:
        self.reads.append("of")
        self.first = first
        self.stop_when_cut.append(ch._stops_when_cut_var.get())
        return [r for r in self.rows if r["symbol"] in symbols and r["role"] in roles]

    async def registrations_at(self, org: str, ns: str, keys: list[str]) -> list[dict[str, Any]]:
        self.reads.append("at")
        return [r for r in self.rows if r["key"] in keys]

    async def symbols_named(
        self, org: str, ns: str, names: list[str], *, qualified: list[str], per_name: int
    ) -> list[dict[str, Any]]:
        self.reads.append("names")
        found = ([s for s in self.symbols if s["name"] == n] for n in names)
        return [s for rows in found for s in rows[:per_name]]

    def seed(self, name: str) -> dict[str, Any]:
        """The first definition whose qualified name ends in `name`."""
        return next(s for s in self.symbols if f"::{s['qualified_name']}".endswith(f"::{name}"))


@pytest.fixture(autouse=True)
def _own_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(served, "repo_for_namespace", lambda org, ns: None)


async def _of(repo: _Repo, name: str, **options: Any) -> SeedRegistrations:
    return await _of_seeds(repo, [repo.seed(name)], **options)


async def _of_seeds(repo: _Repo, seeds: list[dict[str, Any]], **options: Any) -> SeedRegistrations:
    options = {"linked": EVERY_PAIR, **options}
    return await seed_registrations(repo, "o", "n", seeds, **options)  # type: ignore[arg-type]


def _texts(found: SeedRegistrations) -> list[str]:
    return [f.text for f in found.facts]


async def test_a_function_only_a_table_names_shows_its_table() -> None:
    table = 'struct redisCommand redisCommandTable[] = {\n  {"get", getCommand},\n};\n'
    struct = COMMAND.replace("command", "redisCommand")
    above = struct + GET
    at_210 = above + "\n" * (208 - above.count("\n")) + table
    found = await _of(_Repo({"server.c": at_210}), "getCommand", linked=())
    assert [f.text for f in found.facts] == [
        "registered in `redisCommandTable` (field `proc` of `struct redisCommand`) "
        "at `server.c:210`"
    ]
    fact = found.facts[0]
    assert (fact.role, fact.key, fact.container) == ("table", "redisCommand#1", "redisCommandTable")
    assert (fact.path, fact.line) == ("server.c", 210)
    assert found.sure and not found.more and not found.sites


BUS = 'import { EventEmitter } from "events";\nexport const bus = new EventEmitter();\n'
BILLING = """import { bus } from "./bus";
export function bill(order) { return order; }
bus.on("order.created", bill);
"""
CHECKOUT = """import { bus } from "./bus";
export function pay(order) { bus.emit("order.created", order); }
"""
FEED = """export class Feed {
  constructor() { this.readers = []; }
  subscribe(reader) { this.readers.push(reader); }
  publish(item) { for (const reader of this.readers) reader(item); }
}
"""
READER = """import { Feed } from "./feed";
export function read(item) { return item; }
const feed = new Feed();
feed.subscribe(read);
"""

LINKS = {
    # what the row of the seed is: (files, registered function, calling function, line of the
    # call, reason, key of the call)
    "table T.f": (
        {
            "a.c": f"{COMMAND}{GET}struct command one = {{ .proc = getCommand }};\n"
            "int call(struct command *cmd) { return cmd->proc(0); }\n"
        },
        ("getCommand", "call", 7, "same_field", "command.proc"),
    ),
    "table T#i": (
        {
            "a.h": COMMAND,
            "a.c": f'{GET}struct command all[] = {{ {{"get", getCommand}} }};\n',
            "b.c": "int call(struct command *cmd) { return cmd->proc(0); }\n",
        },
        ("getCommand", "call", 1, "same_field", "command.proc"),
    ),
    "table T.f, a call of an unknown type": (
        {
            "a.c": f"{COMMAND}{GET}struct command one = {{ .proc = getCommand }};\n",
            "b.c": "int call(client *c) { return c->cmd->proc(c); }\n",
        },
        ("getCommand", "call", 1, "same_field", "command.proc"),
    ),
    "table a[]": (
        {
            "a.c": f"{GET}static int (*const handlers[])(client *) = {{ getCommand }};\n"
            "int call(int i) { return handlers[i](0); }\n"
        },
        ("getCommand", "call", 3, "same_list", "handlers[]"),
    ),
    "on k": (
        {"src/bus.js": BUS, "src/billing.js": BILLING, "src/checkout.js": CHECKOUT},
        ("bill", "src.checkout::pay", 2, "same_event", "order.created"),
    ),
    "on signal": (
        {
            "app/signals.py": "from django.dispatch import Signal\npaid = Signal()\n",
            "app/mail.py": "from app.signals import paid\n\n\ndef send_mail(**kw):\n    pass\n\n\n"
            "paid.connect(send_mail)\n",
            "app/pay.py": "from app.signals import paid\n\n\ndef pay():\n    paid.send(None)\n",
        },
        ("send_mail", "app.pay::pay", 5, "same_event", "signal:paid"),
    ),
    "on m()": (
        {"src/feed.js": FEED, "src/reader.js": READER},
        ("read", "src.feed::Feed::publish", 4, "same_list", "Feed.readers"),
    ),
    "list_add Class.F": (
        {
            "feed.py": "def read(item):\n    pass\n\n\nclass Feed:\n    def __init__(self):\n"
            "        self.readers = []\n        self.readers.append(read)\n\n"
            "    def publish(self, item):\n        for reader in self.readers:\n"
            "            reader(item)\n"
        },
        ("read", "/feed.py::Feed::publish", 12, "same_list", "Feed.readers"),
    ),
}


@pytest.mark.parametrize("case", LINKS)
async def test_a_call_that_shares_the_key_is_a_site(case: str) -> None:
    files, (function, caller, line, reason, key) = LINKS[case]
    repo = _Repo(files)
    up = await _of(repo, function)
    assert up.facts and up.sure and not up.note
    assert [
        (s["caller"], s["line"], s["reason"], s["callee_text"], s["candidates"]) for s in up.sites
    ] == [(caller, line, reason, key, 1)]
    site = up.sites[0]
    assert (site["confidence"], site["disposition"]) == (0.5, "registration")
    assert len(repo.reads) <= 4

    if reason == "same_event":  # from the call to the handler too
        down = await _of(repo, caller, up=False)
        qualified = repo.seed(function)["qualified_name"]
        assert [(s["path"], s["line"], s["callee_text"], s["reason"]) for s in down.sites] == [
            (site["path"], line, qualified, reason)
        ]
        assert not down.facts, "a call is not a registration of its caller"


@pytest.mark.parametrize("case", [c for c, (_, end) in LINKS.items() if end[3] != "same_list"])
async def test_a_key_whose_read_stopped_links_nothing(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Not a list's: its calls are those of one receiver, and no answer serves them."""
    files, (function, _, _, reason, _) = LINKS[case]
    monkeypatch.setattr(served, "ROWS_PER_KEY", 1)
    found = await _of(_Repo(files), function)
    assert found.facts and not found.sites
    assert found.note == f"common {reason.removeprefix('same_')}, not linked"


async def test_a_pair_that_is_not_released_gives_facts_alone() -> None:
    files, (function, caller, *_) = LINKS["table T.f"]
    repo = _Repo(files)
    found = await _of(repo, function, linked={("js", "same_event")})
    assert found.facts and not found.sites
    repo.reads.clear()
    assert await _of(repo, caller, up=False, linked=()) == SeedRegistrations()
    assert not repo.reads, "what a call may reach is asked only for a pair that is released"


async def test_an_event_with_many_handlers_is_not_linked_and_says_so() -> None:
    handlers = {
        f"src/h{i}.js": f'import {{ bus }} from "./bus";\nfunction h{i}(e) {{}}\n'
        f'bus.on("click", h{i});\n'
        for i in range(21)
    }
    emit = 'import { bus } from "./bus";\nexport function press() { bus.emit("click", 1); }\n'
    found = await _of(_Repo({"src/bus.js": BUS, "src/press.js": emit, **handlers}), "h0")
    assert [f.text for f in found.facts] == ["handles `'click'` on `bus` at `src/h0.js:3`"]
    assert not found.sites and found.note == "common event, not linked"


async def test_an_event_of_another_emitter_is_not_linked() -> None:
    other = 'import { door } from "./door";\nfunction open() { door.emit("order.created", 1); }\n'
    repo = _Repo({"src/bus.js": BUS, "src/billing.js": BILLING, "src/open.js": other})
    found = await _of(repo, "bill")
    assert found.facts and not found.sites


@pytest.mark.parametrize(
    ("path", "source"),
    [
        (
            "app/buses.py",
            """from app.channels import Bus
orders = Bus()
returns = Bus()
def bill(): pass
def refund(): pass
orders.on("paid", bill)
returns.on("paid", refund)
def pay(): orders.emit("paid")
def cancel(): returns.emit("paid")
""",
        ),
        (
            "src/buses.ts",
            """import { Bus } from "./channels";
const orders = new Bus();
const returns = new Bus();
function bill() {}
function refund() {}
orders.on("paid", bill);
returns.on("paid", refund);
function pay() { orders.emit("paid"); }
function cancel() { returns.emit("paid"); }
""",
        ),
    ],
)
async def test_named_emitters_of_one_type_keep_their_own_handlers(path: str, source: str) -> None:
    repo = _Repo({path: source})
    assert all(r["receiver"].startswith("type:Bus module:") for r in repo.rows)
    for handler, caller in (("bill", "pay"), ("refund", "cancel")):
        up = await _of(repo, handler, linked=served.LINKED)
        assert up.sure and not up.note
        assert [(s["caller"], s["candidates"]) for s in up.sites] == [
            (repo.seed(caller)["qualified_name"], 1)
        ]
        down = await _of(repo, caller, up=False, linked=served.LINKED)
        assert [(s["callee_text"], s["candidates"]) for s in down.sites] == [
            (repo.seed(handler)["qualified_name"], 1)
        ]


async def test_two_type_only_receivers_keep_a_candidate() -> None:
    source = """function bill() {}
function start(bus: Bus) { bus.on("paid", bill); }
class Bus { pay() { this.emit("paid"); } }
"""
    repo = _Repo({"src/pay.ts": source})
    found = await _of(repo, "bill", linked=served.LINKED)
    assert [r["receiver"] for r in repo.rows] == ["type:Bus", "type:Bus"]
    assert [(s["caller"], s["disposition"]) for s in found.sites] == [
        ("src.pay::Bus::pay", "registration")
    ]


async def test_the_whole_import_path_identifies_an_emitter() -> None:
    repo = _Repo(
        {
            "src/billing.ts": BILLING.replace("./bus", "./order events/bus"),
            "src/checkout.ts": CHECKOUT.replace("./bus", "./return events/bus"),
        }
    )
    assert not (await _of(repo, "bill")).sites
    assert not (await _of(repo, "pay", up=False)).sites


async def test_a_changed_import_alias_moves_an_event_between_named_buses() -> None:
    buses = """export const orders = new Bus();
export const returns = new Bus();
function bill() {}
function refund() {}
orders.on("paid", bill);
returns.on("paid", refund);
"""
    emitter = """import { orders as bus } from "./buses";
export function pay() { bus.emit("paid"); }
export function other(bus: Bus) { bus.emit("paid"); }
"""
    path = "src/pay.ts"
    repo = _Repo({"src/buses.ts": buses, path: emitter})
    assert [s["caller"] for s in (await _of(repo, "bill")).sites] == ["src.pay::pay"]
    assert not (await _of(repo, "refund")).sites
    moved, _ = _parsed({path: emitter.replace("orders as", "returns as")})[path]
    assert not (await _of(repo, "bill", sent={path: moved})).sites
    found = await _of(repo, "refund", sent={path: moved})
    assert [s["caller"] for s in found.sites] == ["src.pay::pay"]
    assert not (await _of(repo, "bill", sent={path: ()})).sites


async def test_a_shadowed_bus_reports_the_dispatch_site_without_reading_the_key() -> None:
    source = """from app.bus import bus
def pay(bus):
    bus.emit("paid")
    bus.emit("posted")
"""
    repo = _Repo({"app/pay.py": source})
    down = await _of(repo, "pay", up=False)
    assert not down.sites and not down.facts
    assert down.note == "unresolved event receiver at `app/pay.py:3` and 1 more site"
    assert repo.reads == ["of"]


@pytest.mark.parametrize("up", [True, False])
async def test_a_literal_event_can_end_in_parentheses(up: bool) -> None:
    source = """import { bus } from "./bus";
function bill() {}
bus.on("paid()", bill);
function pay() { bus.emit("paid()"); }
"""
    repo = _Repo({"src/pay.ts": source})
    found = await _of(repo, "bill" if up else "pay", up=up, linked=served.LINKED)
    assert [(s["caller"], s["callee_text"], s["reason"]) for s in found.sites] == [
        ("src.pay::pay", "paid()" if up else "src.pay::bill", "same_event")
    ]
    if up:
        assert _texts(found) == ["handles `'paid()'` on `bus` at `src/pay.ts:3`"]


@pytest.mark.parametrize("registration", ["bus.subscribe(bill)", 'bus.on("subscribe()", bill)'])
async def test_an_observer_key_is_too_ambiguous_to_link(registration: str) -> None:
    source = f"""import {{ bus }} from "./bus";
function bill() {{}}
{registration};
function pay() {{ bus.emit("subscribe()"); }}
"""
    repo = _Repo({"src/pay.ts": source})
    up = await _of(repo, "bill", linked=served.LINKED)
    down = await _of(repo, "pay", up=False, linked=served.LINKED)
    assert up.facts and not up.sites and not down.sites


PY_PAY = "from app.bus import bus\n\n\ndef pay():\n    bus.emit('order.created', 1)\n"


async def test_an_event_is_not_linked_across_languages() -> None:
    """`app/bus.js` and `app/bus.py` give their `bus` one token."""
    repo = _Repo({"app/bus.js": BUS, "app/billing.js": BILLING, "app/pay.py": PY_PAY})
    on, emit = (next(r for r in repo.rows if r["role"] == role) for role in ("on", "emit"))
    assert (on["key"], on["receiver"]) == (emit["key"], emit["receiver"])
    up = await _of(repo, "bill")
    assert up.facts and not up.sites and not up.note
    assert await _of(repo, "pay", up=False) == SeedRegistrations()


async def test_the_calls_of_another_language_do_not_make_an_event_common(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    others = {f"app/pay{i}.py": PY_PAY for i in range(served.COMMON + 1)}
    files = {"app/bus.js": BUS, "app/billing.js": BILLING, "app/checkout.js": CHECKOUT}
    repo = _Repo({**files, **others})
    found = await _of(repo, "bill")
    assert [s["path"] for s in found.sites] == ["app/checkout.js"] and not found.note
    # a read that stopped can have left out calls of the handler's own language
    monkeypatch.setattr(served, "ROWS_PER_KEY", len(others) + 1)
    for deleted in (["app/pay0.py"], others):
        found = await _of(repo, "bill", sent=dict.fromkeys(deleted, ()))
        assert not found.sites and found.note == "common event, not linked"


async def test_a_member_name_of_two_structs_does_not_link_a_call_of_an_unknown_type() -> None:
    files, _ = LINKS["table T.f, a call of an unknown type"]
    files = {**files, "c.c": "struct other {\n  int (*proc)(int n);\n};\n"}
    assert not (await _of(_Repo(files), "getCommand")).sites


async def test_a_macro_and_a_registration_of_a_test_link_nothing() -> None:
    macro = _Repo({"a.c": f"{GET}MODULE_COMMAND(getCommand);\n"})
    found = await _of(macro, "getCommand")
    assert [f.text for f in found.facts] == ["registered through `MODULE_COMMAND` at `a.c:2`"]
    assert not found.sites
    files, (function, *_) = LINKS["table T.f"]
    assert not (await _of(_Repo({"tests/a.c": files["a.c"]}), function)).sites


async def test_a_function_without_facts_costs_one_read_that_stops_when_cut() -> None:
    repo = _Repo({"a.c": GET})
    assert await _of(repo, "getCommand") == SeedRegistrations()
    assert repo.reads == ["of"] and repo.stop_when_cut == [True]


async def test_no_read_for_a_class_with_the_setting_off_or_for_a_shipped_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo({"src/feed.js": FEED, "a.c": GET})
    assert await _of(repo, "Feed") == SeedRegistrations()
    with monkeypatch.context() as m:
        m.setattr(served, "externally_indexed", lambda cfg: True)
        assert await _of(repo, "getCommand") == SeedRegistrations()
    monkeypatch.setattr(settings, "code_registration_facts", False)
    assert await _of(repo, "getCommand") == SeedRegistrations()
    assert not repo.reads


async def test_a_failed_read_leaves_the_block_out(monkeypatch: pytest.MonkeyPatch) -> None:
    files, (function, *_) = LINKS["table T.f"]
    repo = _Repo(files)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        served.degradations, "partial", lambda plane, code, e: noted.append((plane, code))
    )

    async def unread(*a: Any, **k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("no table")

    monkeypatch.setattr(repo, "registrations_at", unread)
    assert await _of(repo, function) == SeedRegistrations()
    assert noted == [("code_index", "registrations_unread")]


async def test_an_edited_table_hides_its_old_rows() -> None:
    old = f"{COMMAND}{GET}struct command one = {{ .proc = getCommand }};\n"
    repo = _Repo({"a.c": old, "b.c": "int call(client *c) { return c->cmd->proc(c); }\n"})
    moved = _parsed({"a.c": f"{COMMAND}{GET}\n\nstruct command two = {{ .proc = getCommand }};\n"})
    found = await _of(repo, "getCommand", sent={"a.c": moved["a.c"][0]})
    assert [(f.container, f.line) for f in found.facts] == [("two", 8)]
    assert len(found.sites) == 1, "the call of the file that was not sent still counts"
    assert await _of(repo, "getCommand", sent={"a.c": ()}) == SeedRegistrations(), "deleted"


async def test_a_name_of_several_functions_says_so_and_links_nothing() -> None:
    files = {
        "a.h": COMMAND,
        "x.c": "int init(client *c) { return 1; }\n",
        "y.c": "int init(client *c, int n) { return 2; }\n",
        "t.c": "struct command one = { .proc = init };\n",
        "b.c": "int call(struct command *cmd) { return cmd->proc(0); }\n",
        "z.c": "int init(void) { return 3; }\nstruct command own = { .proc = init };\n",
    }
    repo = _Repo(files)
    seeds = [s for s in repo.symbols if s["name"] == "init"]
    found = await _of_seeds(repo, seeds[:1])
    assert _texts(found) == [
        "registered in `one` (field `proc` of `struct command`) at `t.c:1` "
        "(one of 3 functions named `init`)"
    ], "`z.c` registers its own function"
    assert not found.sure and not found.sites
    again = await _of_seeds(repo, seeds)
    assert [f.path for f in again.facts] == ["z.c", "t.c"], "what is certain comes first"

    repo.symbols += [{**seeds[0], "path": f"more/{i}.c"} for i in range(20)]
    # a lookup by name can give fewer definitions than there are
    found = await _of_seeds(repo, seeds[:2])
    assert _texts(found)[0].endswith("(one of several functions named `init`)")


@pytest.mark.parametrize("line", [2, 9], ids=["one row of both tiers", "a row for each tier"])
async def test_a_function_that_the_compiler_names_differently_is_one_function(line: int) -> None:
    package = 'from app.bus import bus\ndef helper(e):\n    pass\nbus.on("own", helper)\n'
    repo = _Repo(
        {
            "pkg/__init__.py": package,
            "app/on.py": "from app.bus import bus\nfrom pkg import helper\nbus.on('x', helper)\n",
            "app/pay.py": "from app.bus import bus\ndef pay():\n    bus.emit('x', 1)\n",
        }
    )
    row = repo.seed("helper")
    parser = {**row, "tier": "treesitter", "symbol_id": "p", "start_line": 2, "end_line": 3}
    compiler = {**row, "tier": "scip", "symbol_id": "c", "start_line": line, "end_line": line}
    compiler["qualified_name"] = "pkg::helper"
    other = "handles `'x'` on `bus` at `app/on.py:3`"
    alone = await _of_seeds(repo, [dict(compiler)])
    assert _texts(alone) == [other], "a lookup by the compiler's id"
    assert alone.sure and [s["path"] for s in alone.sites] == ["app/pay.py"]

    found = await _of_seeds(repo, _prefer_scip([compiler, parser]))
    assert found.sure and [s["path"] for s in found.sites] == ["app/pay.py"]
    own = "handles `'own'` on `bus` at `pkg/__init__.py:4`"
    name = "" if line == 2 else "`pkg.__init__::helper` "
    assert _texts(found) == [f"{name}{own}", f"{name}{other}"]


@pytest.mark.parametrize(
    ("path", "source", "own", "compiled", "same"),
    [
        (
            "a.cpp",
            "namespace B { int init(client *c) { return 1; } }\n",
            "B::init",
            "A::init",
            False,
        ),
        ("a.cpp", "int init(client *c) { return 1; }\n", "init", "fmt::init", True),
        (
            "a.cpp",
            "namespace fmt { int init(client *c) { return 1; } }\n",
            "fmt::init",
            "fmt::v1::init",
            True,
        ),
        (
            "a.cpp",
            "namespace B { struct Box { static int init(client *c) { return 1; } }; }\n",
            "B::Box::init",
            "A::X::Box::init",
            False,
        ),
        ("src/a.js", "export class Box { init(e) {} }\n", "Box::init", "src.a::init", False),
    ],
)
async def test_a_function_only_the_compiler_has_is_not_another_one_of_its_file(
    path: str, source: str, own: str, compiled: str, same: bool
) -> None:
    files = {
        path: source,
        "a.h": COMMAND,
        "t.cpp": f"struct command one = {{ .proc = {own} }};\n",
        "src/bus.js": BUS,
        "src/on.js": 'import { bus } from "./bus";\nimport { init } from "./a";\nbus.on("x", init);\n',
    }
    repo = _Repo(files)
    found = await _of_seeds(repo, [{**repo.seed(own), "qualified_name": compiled}])
    [text] = _texts(found)
    assert text.endswith("(one of 2 functions named `init`)") is not same
    assert found.sure is same


async def test_an_answer_about_several_functions_says_which_is_registered() -> None:
    a = "namespace A { int parse(int n) { return n; } int parse(char c) { return c; } }\n"
    b = "namespace B { int parse(int n) { return n; } }\nstruct command ops = { .proc = B::parse };\n"
    repo = _Repo({"a.h": COMMAND, "a.cpp": a, "b.cpp": b})
    text = "registered in `ops` (field `proc` of `struct command`) at `b.cpp:2`"
    assert _texts(await _of(repo, "B::parse")) == [text]
    one, _, other = seeds = [s for s in repo.symbols if s["name"] == "parse"]
    assert _texts(await _of_seeds(repo, seeds)) == [f"`b.cpp::B::parse` {text}"]
    overloads = [one] * served.SEEDS
    assert _texts(await _of_seeds(repo, [*overloads, other])) == [f"`b.cpp::B::parse` {text}"]


async def test_a_static_function_is_not_registered_where_another_file_registers_its_own() -> None:
    own = f"static {GET}static struct command table_%s = {{ .proc = getCommand }};\n"
    repo = _Repo({"a.h": COMMAND, "x.c": own % "x", "y.c": own % "y"})
    seed = repo.seed("getCommand")
    assert seed["path"] == "y.c", "the index has one row for both"
    found = await _of(repo, "getCommand", linked=())
    assert _texts(found) == [
        "registered in `table_y` (field `proc` of `struct command`) at `y.c:2`"
    ]
    assert repo.first == ["y.c"], "the read starts with the function's own file"


async def test_a_name_belongs_to_the_functions_of_its_language() -> None:
    table = "struct x { void (*destroy)(void *p); };\nstruct x ops = { .destroy = free };\n"
    python = "def free(p):\n    pass\n"
    repo = _Repo({"foo.c": table, "pool.py": python})
    assert await _of(repo, "free") == SeedRegistrations()

    files = {
        "src/bus.js": BUS,
        "src/notify.js": "export function notify(e) {}\n",
        "src/on.js": 'import { bus } from "./bus";\nimport { notify } from "./notify";\n'
        'bus.on("paid", notify);\n',
        "src/pay.js": 'import { bus } from "./bus";\nexport function pay() { bus.emit("paid"); }\n',
        "app/mail.py": "def notify(e):\n    pass\n",
    }
    repo = _Repo(files)
    found = await _of(repo, "src.notify::notify")
    assert _texts(found) == ["handles `'paid'` on `bus` at `src/on.js:3`"]
    assert [s["path"] for s in found.sites] == ["src/pay.js"]
    assert await _of(repo, "app.mail::notify") == SeedRegistrations()


IMPORTED = """import { bus } from "./bus";
import { handle } from "./handlers";
export class Router { handle(e) {} }
bus.on("order.created", handle);
"""
INHERITED = """import { bus } from "./bus";
class Base { handle(e) {} }
class Orders extends Base { start() { bus.on("order.created", this.handle); } }
"""
DERIVED = """struct Base { int run(int n) { return n; } };
struct Derived : Base {};
struct command one = { .proc = &Derived::run };
"""


@pytest.mark.parametrize(
    ("path", "source", "own", "other"),
    [
        ("src/a.js", IMPORTED, "Router::handle", "src.handlers::handle"),
        ("src/a.js", INHERITED, "Base::handle", "src.handlers::handle"),
        ("src/a.cpp", DERIVED, "Base::run", "other::run"),
    ],
)
async def test_a_name_of_the_file_and_of_another_is_certain_for_neither(
    path: str, source: str, own: str, other: str
) -> None:
    """The row of an imported function and that of an inherited one are the same."""
    here = {"src/bus.js": BUS, "src/checkout.js": CHECKOUT, "a.h": COMMAND, path: source}
    elsewhere = {
        "src/handlers.js": "export function handle(e) {}\n",
        "src/run.cpp": "namespace other { int run(int n) { return n; } }\n",
    }
    repo, name = _Repo({**here, **elsewhere}), own.partition("::")[2]
    for function in (own, other):
        found = await _of(repo, function)
        [text] = _texts(found)
        assert text.endswith(f"(one of 2 functions named `{name}`)"), function
        assert not found.sure and not found.sites
    found = await _of(_Repo(here), own)
    assert found.sure and not _texts(found)[0].endswith(")"), "no other file has the name"


async def test_a_script_without_an_extension_registers_and_is_registered() -> None:
    script = "#!/usr/bin/env python3\nfrom app.bus import bus\nfrom app.jobs import work\n"
    script += "def stop(e):\n    pass\nbus.on('stop', stop)\nbus.on('work', work)\n"
    repo = _Repo({"bin/worker": script, "app/jobs.py": "def work(e):\n    pass\n"})
    assert _texts(await _of(repo, "stop")) == ["handles `'stop'` on `bus` at `bin/worker:6`"]
    assert _texts(await _of(repo, "work")) == ["handles `'work'` on `bus` at `bin/worker:7`"]


async def test_a_handler_of_a_component_script_is_registered() -> None:
    component = "<script>\nfunction refresh() {}\nbus.on('saved', refresh);\n</script>\n"
    found = await _of(_Repo({"src/List.vue": component}), "refresh")
    assert _texts(found) == ["handles `'saved'` on `bus` at `src/List.vue:3`"]


async def test_what_is_certain_and_of_the_functions_own_file_is_listed_first() -> None:
    own = 'import { bus } from "./bus";\nfunction h(e) {}\nbus.on("mine", h);\n'
    other = 'import { bus } from "./bus";\nimport { h } from "./z";\nbus.on("k%d", h);\n'
    repo = _Repo({**{f"src/a{i}.js": other % i for i in range(FACTS_MAX)}, "src/z.js": own})
    found = await _of(repo, "h")
    assert found.facts[0].path == "src/z.js"
    assert len(found.facts) == FACTS_MAX and found.more == 1


async def test_the_functions_of_the_sent_text_are_counted() -> None:
    files = {
        "src/on.js": 'import { h } from "./h";\nbus.on("k", h);\n',
        "src/h.js": "export function h() {}\n",
        "src/other.js": "export function g() {}\n",
    }
    repo = _Repo(files)
    assert (await _of(repo, "h")).sure
    facts, symbols = _parsed({"src/other.js": "export function h() {}\n"})["src/other.js"]
    found = await _of(repo, "h", sent={"src/other.js": facts}, defined=symbols)
    assert _texts(found) == [
        "handles `'k'` on `bus` at `src/on.js:2` (one of 2 functions named `h`)"
    ]


async def test_a_member_of_a_template_is_one_function_indexed_or_sent() -> None:
    source = """template <class T> int Box<T>::init(client *c) { return 1; }
template <class T> struct command Box<T>::own = { .proc = &Box<T>::init };
"""
    table = "struct command one = { .proc = &Box<int>::init };\n"
    repo = _Repo({"a.h": COMMAND, "a.hpp": source, "t.cpp": table})
    facts, symbols = _parsed({"a.hpp": source})["a.hpp"]
    for sent in ({}, {"sent": {"a.hpp": facts}, "defined": symbols}):
        found = await _of(repo, "Box<T>::init", **sent)
        assert [(f.path, f.line) for f in found.facts] == [("a.hpp", 2), ("t.cpp", 1)]
        assert found.sure and "functions named" not in "".join(_texts(found))


def test_a_sent_file_whose_registrations_cannot_be_read_keeps_its_index_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(pf: Any, path: str) -> list[Registration]:
        raise RecursionError

    monkeypatch.setattr(pr_overlay, "registrations", fails)
    assert pr_overlay._registrations(None, "a.c", 1) is None
    assert pr_overlay._registrations(None, "a.c", 1 << 30) == (), "the ingest stores none either"
    files = {p: SentFile(p, "cpp", (), (), (), r) for p, r in (("a.c", None), ("b.c", ()))}
    tree = SentTree("", files, frozenset({"gone.c"}), {}, frozenset())
    assert tree.registrations() == {"b.c": (), "gone.c": ()}
    assert tree.registrations_unread() == ["a.c"]
    overlay = pr_overlay.PrOverlay(0, replaced=frozenset({"a.c", "b.c"}), registrations={"b.c": ()})
    assert overlay.registrations_unread == {"a.c"}


async def test_an_answer_that_keeps_a_sent_file_s_index_rows_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the registrations of a file the request sent are read from the index,
    since its text's could not be read, and the answer names nothing in `degraded`: the
    rows describe the indexed text, not the one sent."""
    files, (function, *_) = LINKS["table T.f"]
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        served.degradations, "partial", lambda plane, code, *_: noted.append((plane, code))
    )
    assert (await _of(_Repo(files), function)).facts and noted == []
    found = await _of(_Repo(files), function, unread=["a.c"])
    assert found.facts, "the index's rows answer"
    assert noted == [("code_index", "overlay_registrations_unread")]
    # with the facts off nothing is looked up, so no index row is served in the text's place
    monkeypatch.setattr(settings, "code_registration_facts", False)
    assert await _of(_Repo(files), function, unread=["a.c"]) == SeedRegistrations()
    assert noted == [("code_index", "overlay_registrations_unread")]


@pytest.mark.parametrize(
    ("files", "function", "text"),
    [
        (LINKS["table a[]"][0], "getCommand", "registered in `handlers` at `a.c:2`"),
        (
            {"a.c": f'{GET}struct command all[] = {{ {{"get", getCommand}} }};\n'},
            "getCommand",
            "registered in `all` (position 1 of `struct command`) at `a.c:2`",
        ),
        (
            {"billing.ts": "\n" * 31 + 'function bill() {}\nbus.on("order.created", bill);\n'},
            "bill",
            "handles `'order.created'` on `bus` at `billing.ts:33`",
        ),
        (LINKS["on signal"][0], "send_mail", "connected to `paid` at `app/mail.py:8`"),
        (LINKS["on m()"][0], "read", "handed to `feed.subscribe()` at `src/reader.js:4`"),
        (LINKS["list_add Class.F"][0], "read", "added to `Feed.readers` at `feed.py:8`"),
    ],
)
async def test_the_copy_names_what_holds_the_function(
    files: dict[str, str], function: str, text: str
) -> None:
    found = await _of(_Repo(files), function, linked=())
    assert [f.text for f in found.facts] == [text]


@pytest.mark.parametrize(
    ("path", "source", "guard", "line"),
    [
        (
            "src/pay.py",
            """from .bus import bus
def bill(): pass
class Worker:
    def start(self):
        %sbus.on('paid', bill)
def pay(): bus.emit('paid')
""",
            "if enabled: ",
            5,
        ),
        (
            "src/pay.ts",
            """import {bus} from './bus';
function bill() {}
class Worker {
    start() { %sbus.on('paid', bill); }
}
function pay() { bus.emit('paid'); }
""",
            "enabled && ",
            4,
        ),
    ],
)
async def test_conditional_registration_keeps_its_place_without_a_link(
    path: str, source: str, guard: str, line: int
) -> None:
    repo = _Repo({path: source % ""})
    assert [s["caller"] for s in (await _of(repo, "bill")).sites] == ["src.pay::pay"]
    assert [s["callee_text"] for s in (await _of(repo, "pay", up=False)).sites] == ["src.pay::bill"]

    edited, _ = _parsed({path: source % guard})[path]
    sent = {path: edited}
    up = await _of(repo, "bill", sent=sent, linked=served.LINKED)
    assert not up.sure and not up.sites
    assert _texts(up) == [f"conditionally handles `'paid'` on `bus` at `{path}:{line}`"]
    down = await _of(repo, "pay", sent=sent, up=False, linked=served.LINKED)
    assert not down.sites
    assert down.note == f"conditional registration at `{path}:{line}`"
    assert not (await _of(repo, "pay", sent={path: ()}, up=False)).note


async def test_only_unguarded_handlers_count_and_only_the_matching_bus_has_a_note() -> None:
    repo = _Repo(
        {
            "src/pay.ts": """import { orders, refunds } from './bus';
function bill() {}
function notify() {}
orders.on("paid", bill);
if (enabled) orders.on("paid", notify);
if (enabled) refunds.on("paid", notify);
function pay() { orders.emit("paid"); }
"""
        }
    )
    up = await _of(repo, "bill", linked=served.LINKED)
    assert up.sure and not up.note
    assert [(s["caller"], s["candidates"]) for s in up.sites] == [("src.pay::pay", 1)]
    down = await _of(repo, "pay", up=False, linked=served.LINKED)
    assert [(s["callee_text"], s["candidates"]) for s in down.sites] == [("src.pay::bill", 1)]
    assert down.note == "conditional registration at `src/pay.ts:5`"


@pytest.mark.parametrize(
    ("path", "start", "guard", "line"),
    [
        (
            "src/billing.js",
            "function start() { %sbus.on('order.created', bill); }",
            "if (!ready) return; ",
            3,
        ),
        (
            "src/billing.ts",
            "function start() { %sbus.on('order.created', bill); }",
            "if (paused) throw Error(); ",
            3,
        ),
        (
            "src/billing.py",
            "def start():\n    %sbus.on('order.created', bill)",
            "if not ready: return\n    ",
            5,
        ),
    ],
)
async def test_an_exit_masks_the_indexed_handler_in_both_directions(
    path: str, start: str, guard: str, line: int
) -> None:
    if path.endswith(".py"):
        prefix = "from .bus import bus\ndef bill(): pass\n"
        calls = {"src/pay.py": "from .bus import bus\ndef pay(): bus.emit('order.created')\n"}
    else:
        prefix = BILLING[: BILLING.index("bus.on")]
        calls = {"src/pay.js": CHECKOUT}
    repo = _Repo({path: prefix + start % "", **calls})
    guarded, _ = _parsed({path: prefix + start % guard})[path]
    for sent, linked in (({}, True), ({path: guarded}, False), ({}, True)):
        up = await _of(repo, "bill", sent=sent, linked=served.LINKED)
        down = await _of(repo, "pay", sent=sent, up=False, linked=served.LINKED)
        assert bool(up.sites) == up.sure == bool(down.sites) == linked
        if not linked:
            assert _texts(up) == [
                f"conditionally handles `'order.created'` on `bus` at `{path}:{line}`"
            ]
            assert down.note == f"conditional registration at `{path}:{line}`"


async def test_a_guarded_list_add_keeps_the_site_but_proves_no_callback() -> None:
    files, _ = LINKS["list_add Class.F"]
    path = "feed.py"
    repo = _Repo(
        {path: files[path].replace("self.readers.append", "if ready: self.readers.append")}
    )
    found = await _of(repo, "read")
    assert not found.sure and not found.sites
    assert _texts(found) == ["conditionally added to `Feed.readers` at `feed.py:8`"]

    feed = FEED.replace("this.readers.push", "if (!ready) return; this.readers.push")
    observer = await _of(_Repo({"src/feed.js": feed, "src/reader.js": READER}), "read")
    assert observer.sure and not observer.sites


TARGET_LINKS = served.LINKED | {("js", "same_event_target")}
LISTENER = """import { bus } from "./bus";
export function bill() {}
bus.addEventListener("paid", bill);
"""
DISPATCH = """import { bus } from "./bus";
export function pay() { bus.dispatchEvent(new CustomEvent("paid", { detail: 3 })); }
"""


async def test_event_target_is_separate_from_emit_and_requires_its_own_gate() -> None:
    repo = _Repo(
        {
            "src/listener.js": LISTENER,
            "src/payment.ts": DISPATCH,
            "src/mixed.js": """import { bus } from "./bus";
export function audit() {}
bus.on("paid", audit);
export function log() { bus.emit("paid"); }
""",
        }
    )
    found = await _of(repo, "bill", linked=served.LINKED)
    assert found.sure and not found.sites
    assert [(f.role, f.key, f.line) for f in found.facts] == [("on", "paid", 3)]
    assert not (await _of(repo, "pay", linked=served.LINKED, up=False)).sites
    assert [s["callee_text"] for s in (await _of(repo, "log", up=False)).sites] == [
        "src.mixed::audit"
    ]
    assert [s["caller"] for s in (await _of(repo, "audit")).sites] == ["src.mixed::log"]
    up = await _of(repo, "bill", linked=TARGET_LINKS)
    down = await _of(repo, "pay", up=False, linked=TARGET_LINKS)
    assert [(s["caller"], s["reason"], s["candidates"]) for s in up.sites] == [
        ("src.payment::pay", "same_event_target", 1)
    ]
    assert [(s["callee_text"], s["confidence"]) for s in down.sites] == [
        ("src.listener::bill", 0.5)
    ]


@pytest.mark.parametrize(
    ("change", "note"),
    [
        (DISPATCH.replace("CustomEvent", "Event"), ""),
        (DISPATCH.replace("./bus", "./other"), ""),
        (DISPATCH.replace("paid", "cancelled"), ""),
        (DISPATCH.replace('"paid"', "kind"), "unresolved event name"),
        (DISPATCH.replace("CustomEvent", "OtherEvent"), "unresolved event name"),
        (DISPATCH.replace("pay()", "pay(CustomEvent)"), "unresolved event name"),
        (DISPATCH.replace("pay()", "pay(bus: HTMLElement)"), "unresolved event receiver"),
    ],
)
async def test_event_target_uses_the_overlay_dispatch_and_only_its_module(
    change: str, note: str
) -> None:
    path = "src/payment.ts"
    repo = _Repo({"src/listener.js": LISTENER, path: DISPATCH})
    sent = {path: _parsed({path: change})[path][0]}
    up = await _of(repo, "bill", sent=sent, linked=TARGET_LINKS)
    down = await _of(repo, "pay", up=False, sent=sent, linked=TARGET_LINKS)
    matches = "new Event(" in change
    assert bool(up.sites) == bool(down.sites) == matches
    assert down.note == (f"{note} at `{path}:2`" if note else "")
    assert not (await _of(repo, "bill", sent={path: ()}, linked=TARGET_LINKS)).sites


async def test_event_target_preserves_guarded_and_computed_registration_locations() -> None:
    path = "src/listener.js"
    repo = _Repo({path: LISTENER, "src/payment.ts": DISPATCH})
    for change in (
        LISTENER.replace("bus.add", "if (enabled) bus.add"),
        LISTENER.replace('"paid"', "kind"),
    ):
        sent = {path: _parsed({path: change})[path][0]}
        up = await _of(repo, "bill", sent=sent, linked=TARGET_LINKS)
        down = await _of(repo, "pay", up=False, sent=sent, linked=TARGET_LINKS)
        assert not up.sites and not down.sites
        assert up.facts[0].line == 3
        if "enabled" in change:
            assert not up.sure and down.note == f"conditional registration at `{path}:3`"
        else:
            assert "unresolved event name" in up.facts[0].text and not down.note


async def test_event_target_cannot_promote_a_local_closure_to_a_namesake() -> None:
    repo = _Repo(
        {
            "src/listener.js": """import { bus } from "./bus";
function bill() {}
function setup() {
    const bill = () => {};
    bus.addEventListener("paid", bill);
}
""",
            "src/payment.ts": DISPATCH,
        }
    )
    assert not (await _of(repo, "bill", linked=TARGET_LINKS)).facts
    down = await _of(repo, "pay", up=False, linked=TARGET_LINKS)
    assert not down.sites and down.note == "unresolved listener at `src/listener.js:5`"


async def test_event_target_dispatch_belongs_to_the_lexical_caller() -> None:
    repo = _Repo(
        {
            "src/listener.js": LISTENER,
            "src/payment.ts": DISPATCH.rstrip() + " function other() {}\n"
            "function later() { queueMicrotask(() => bus.dispatchEvent(new Event('paid'))); }\n",
        }
    )
    up = await _of(repo, "bill", linked=TARGET_LINKS)
    assert [s["caller"] for s in up.sites] == ["src.payment::pay"]
    assert up.note == "unresolved dispatch scope at `src/payment.ts:3`"
    for name in ("other", "later"):
        assert not (await _of(repo, name, linked=TARGET_LINKS, up=False)).sites


async def test_common_event_target_channels_and_unresolved_names_do_not_link() -> None:
    repeated = LISTENER + 'bus.addEventListener("paid", bill);\n' * served.COMMON
    repo = _Repo({"src/listener.js": repeated, "src/payment.ts": DISPATCH})
    for seed, up in (("bill", True), ("pay", False)):
        found = await _of(repo, seed, up=up, linked=TARGET_LINKS)
        assert not found.sites and "common" in found.note

    repo = _Repo({"src/payment.ts": DISPATCH.replace('"paid"', "eventName")})
    down = await _of(repo, "pay", up=False, linked=served.LINKED)
    assert not down.sites and down.note == "unresolved event name at `src/payment.ts:2`"
    assert repo.reads == ["of"]
