"""Where a function is registered and which calls may reach it through that: each way two
facts of one key are linked, in both directions, and what is never linked. The facts are
those the parser reads from the sources below; the store is a list of them."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import asdict
from typing import Any

import pytest

from server.code.app import registrations as served
from server.code.app.index.ingest_parse import parse_file
from server.code.app.registrations import SeedRegistrations, seed_registrations
from server.code.domain.extract.registrations import Registration, registrations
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
        self.symbols = [
            {"name": s.name, "qualified_name": s.qualified_name, "kind": s.kind, "path": p}
            for p, (_, symbols) in parsed.items()
            for s in symbols
        ]
        self.reads: list[str] = []

    async def registrations_of(
        self, org: str, ns: str, symbols: list[str], roles: Collection[str]
    ) -> list[dict[str, Any]]:
        self.reads.append("of")
        return [r for r in self.rows if r["symbol"] in symbols and r["role"] in roles]

    async def registrations_at(self, org: str, ns: str, keys: list[str]) -> list[dict[str, Any]]:
        self.reads.append("at")
        return [r for r in self.rows if r["key"] in keys]

    async def live_registrations_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        self.reads.append("paths")
        return {p: [r for r in self.rows if r["path"] == p] for p in paths}

    async def symbols_by_name(
        self, org: str, ns: str, name: str, *, limit: int
    ) -> list[dict[str, Any]]:
        self.reads.append("names")
        return [s for s in self.symbols if s["name"] == name][:limit]

    def seed(self, name: str) -> dict[str, Any]:
        """The first definition whose qualified name ends in `name`."""
        return next(s for s in self.symbols if f"::{s['qualified_name']}".endswith(f"::{name}"))


@pytest.fixture(autouse=True)
def _own_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(served, "repo_for_namespace", lambda org, ns: None)


async def _of(repo: _Repo, name: str, **options: Any) -> SeedRegistrations:
    options = {"asked": "", "linked": EVERY_PAIR, **options}
    return await seed_registrations(repo, "o", "n", [repo.seed(name)], **options)  # type: ignore[arg-type]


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
        ("read", "feed::Feed::publish", 12, "same_list", "Feed.readers"),
    ),
}


@pytest.mark.parametrize("case", LINKS)
async def test_a_call_that_shares_the_key_is_a_site_in_both_directions(case: str) -> None:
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

    down = await _of(repo, caller, up=False)
    qualified = repo.seed(function)["qualified_name"]
    assert [(s["path"], s["line"], s["callee_text"], s["reason"]) for s in down.sites] == [
        (site["path"], line, qualified, reason)
    ]
    assert not down.facts, "a call is not a registration of its caller"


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


async def test_a_member_name_of_two_structs_does_not_link_a_call_of_an_unknown_type() -> None:
    files, _ = LINKS["table T.f, a call of an unknown type"]
    files = {**files, "c.c": "struct other {\n  int (*proc)(int n);\n};\n"}
    assert not (await _of(_Repo(files), "getCommand")).sites
    assert not (await _of(_Repo(files), "call", up=False)).sites


async def test_a_macro_and_a_registration_of_a_test_link_nothing() -> None:
    macro = _Repo({"a.c": f"{GET}MODULE_COMMAND(getCommand);\n"})
    found = await _of(macro, "getCommand")
    assert [f.text for f in found.facts] == ["registered through `MODULE_COMMAND` at `a.c:2`"]
    assert not found.sites
    files, (function, *_) = LINKS["table T.f"]
    assert not (await _of(_Repo({"tests/a.c": files["a.c"]}), function)).sites


async def test_a_function_without_facts_costs_one_read() -> None:
    repo = _Repo({"a.c": GET})
    assert await _of(repo, "getCommand") == SeedRegistrations()
    assert repo.reads == ["of"]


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
        "a.h": f"{COMMAND}int init(client *c);\n",
        "x.c": "int init(client *c) { return 1; }\n",
        "y.c": "int init(client *c) { return 2; }\n",
        "t.c": "struct command one = { .proc = init };\n",
        "b.c": "int call(struct command *cmd) { return cmd->proc(0); }\n",
        "z.c": "int init(client *c) { return 3; }\nstruct command own = { .proc = init };\n",
    }
    repo = _Repo(files)
    seeds = [s for s in repo.symbols if s["name"] == "init" and s["path"] != "a.h"]
    found = await seed_registrations(repo, "o", "n", seeds[:1], asked="", linked=EVERY_PAIR)  # type: ignore[arg-type]
    assert [f.text for f in found.facts] == [
        "registered in `one` (field `proc` of `struct command`) at `t.c:1` "
        "(one of 3 functions named `init`)"
    ], "`z.c` registers its own function"
    assert not found.sure and not found.sites
    repo.reads.clear()
    again = await seed_registrations(repo, "o", "n", seeds, asked="init", linked=EVERY_PAIR)  # type: ignore[arg-type]
    assert "names" not in repo.reads, "a lookup by the name counted its functions"
    assert len(again.facts) == 2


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
