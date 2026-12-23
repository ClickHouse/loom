"""Where a function is registered, and the calls that may reach it through a registration.

A function that only a table, an event or a list holds has no caller in the edges, so it
reads as unused. `loom.code_registrations` (`server/code/domain/extract/registrations.py`
lists its roles and keys) has what the source states: each registration, and each call made
through such a key. The registrations of a function are facts. That one such call reaches it
is a guess from two rows that share a key: a candidate site, never an edge, and served only
for the pairs of `LINKED`.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from server.code.api.models_symbol import RegistrationWire
from server.code.domain.anchor import language
from server.code.domain.extract.registrations import Registration
from server.code.domain.index.overlay_merge import bare, norm, one_target
from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.domain.index.test_gate import is_test_path
from server.core.ch import pool_has_room
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.code.store.index import CodeRepo

SAME_FIELD, SAME_EVENT, SAME_LIST = "same_field", "same_event", "same_list"
FAMILIES = {"cpp": "c", "javascript": "js", "typescript": "js", "python": "py"}
# (family, reason) of the candidate sites that are served: those a labelled sample found
# right often enough (`tests/fixtures/registrations/gate.json`). A function of another pair,
# such as one in a C table, has its registrations alone.
LINKED = frozenset({("js", SAME_EVENT), ("py", SAME_EVENT)})

SEEDS = 5  # not a setting: the seeds whose facts one answer reads
FACTS_MAX = 20  # not a setting: the registrations one answer lists
# not a setting: with more handlers or calls than this, a key does not say which function a
# call reaches
COMMON = 20
# not a setting: above the floor of the default answer, below every call the parser bound
LINK_CONFIDENCE = 0.5
BOUND_S = 0.25  # not a setting: what the reads may add to an answer that does without them
_NAMED = 21  # not a setting: the definitions of one name that are counted

_REGISTERED = ("table", "on", "list_add")
_CALLED = ("field_call", "emit", "list_call")
_FUNCTIONS = frozenset({"function", "method", "constructor", "fixture", "test"})
_COMMON_NOTE = {SAME_FIELD: "field", SAME_EVENT: "event", SAME_LIST: "list"}

type Row = Mapping[str, Any]
# path -> the facts of the text a request sent for it, in place of the index's rows
type Sent = Mapping[str, Sequence[Registration]]


@dataclass(frozen=True, slots=True)
class SeedRegistrations:
    facts: tuple[RegistrationWire, ...] = ()
    sure: bool = False  # one of `facts` can be of no other function of the name
    more: int = 0  # the registrations past `FACTS_MAX`
    sites: tuple[dict[str, Any], ...] = ()  # in the shape of `candidates._site`
    note: str = ""


class _Door(NamedTuple):
    """The calls made through a key and the functions registered at it."""

    row: Row  # the seed's, on either side
    reason: str
    key: str
    calls: Sequence[Row]
    registered: Sequence[Row]


class _Facts:
    """The rows of one namespace, those of a request's edited files in place of the index's."""

    def __init__(self, repo: CodeRepo, org: str, ns: str, sent: Sent) -> None:
        self._repo, self._scope, self._sent = repo, (org, ns), sent
        self._loaded: set[str] = set()
        self._at: defaultdict[tuple[str, str], list[Row]] = defaultdict(list)

    async def of(self, symbols: Collection[str], roles: Collection[str]) -> list[Row]:
        """The rows of `roles` that name one of `symbols`."""
        if not symbols:
            return []
        rows = await self._repo.registrations_of(*self._scope, sorted(symbols), sorted(roles))
        return self._now(rows, lambda f: f.symbol in symbols and f.role in roles)

    async def load(self, keys: Iterable[str]) -> None:
        """Read what `at` gives for `keys`."""
        if new := set(keys) - self._loaded:
            self._loaded |= new
            rows = await self._repo.registrations_at(*self._scope, sorted(new))
            for r in self._now(rows, lambda f: f.key in new):
                self._at[r["key"], r["role"]].append(r)

    def at(self, key: str, role: str, receiver: str | None = None) -> list[Row]:
        """The rows of `role` at `key`, of one `receiver` when given."""
        rows = self._at.get((key, role), [])
        return rows if receiver is None else [r for r in rows if r["receiver"] == receiver]

    async def adders(self, paths: Collection[str], lists: Collection[str]) -> list[Row]:
        """The methods written in `paths` that add their argument to one of `lists`."""
        if not lists:
            return []
        index = await self._repo.live_registrations_for_paths(*self._scope, sorted(paths))
        rows = self._now([r for rs in index.values() for r in rs], lambda f: f.role == "list_add")
        return [r for r in rows if r["role"] == "list_add" and r["container"] in lists]

    def member(self, row: Row) -> str:
        """The `T.f` that the entry `row` of a table fills; '' when its position is of a
        struct the namespace does not have, or has more than once."""
        struct, positional, _ = row["key"].rpartition("#")
        if not positional:
            return str(row["key"])
        names = {f["symbol"] for f in self.at(row["key"], "field")}
        return f"{struct}.{names.pop()}" if len(names) == 1 else ""

    def _now(self, rows: list[dict[str, Any]], asked: Callable[[Registration], bool]) -> list[Row]:
        kept: list[Row] = [r for r in rows if r["path"] not in self._sent]
        for path, facts in self._sent.items():
            kept += [{**asdict(f), "path": path} for f in facts if asked(f)]
        return kept


def _is_macro(row: Row) -> bool:
    return bool(row["role"] == "table" and row["key"].endswith("()"))


def _in_struct(row: Row) -> bool:
    return row["role"] == "table" and not row["key"].endswith(("()", "[]"))


def _reason(row: Row) -> str:
    """Why a row at the other side of `row`'s key can be its counterpart; '' for a macro,
    which does not say what it does with the function."""
    if _is_macro(row):
        return ""
    if _in_struct(row) or row["role"] == "field_call":
        return SAME_FIELD
    if row["role"] == "emit" or (row["role"] == "on" and not row["key"].endswith("()")):
        return SAME_EVENT
    return SAME_LIST


def _same_object(rows: Iterable[Row], row: Row) -> list[Row]:
    """Those of `rows` whose emitter or list has a token of `row`'s."""
    tokens = set(row["receiver"].split())
    return [r for r in rows if not tokens.isdisjoint(r["receiver"].split())]


def _any(member: str) -> str:
    """The key of a call through the member of `T.f` where the type is not known."""
    return f"*.{member.rpartition('.')[2]}"


def _event(row: Row, facts: _Facts) -> _Door:
    """The two sides of an event: whole, for `_links` to leave out, when one is too common."""
    calls, handlers = facts.at(row["key"], "emit"), facts.at(row["key"], "on")
    if max(len(calls), len(handlers)) <= COMMON:
        calls, handlers = _same_object(calls, row), _same_object(handlers, row)
    return _Door(row, SAME_EVENT, row["key"], calls, handlers)


async def _calls_of(rows: list[Row], facts: _Facts) -> list[_Door]:
    """The calls made through the keys the functions of `rows` are registered at."""
    await facts.load(r["key"] for r in rows)
    further: set[str] = set()
    for r in rows:
        if _in_struct(r):
            further |= {m, _any(m)} if (m := facts.member(r)) else set()
        elif r["role"] == "on":
            further |= {a["container"] for a in _same_object(facts.at(r["key"], "list_add"), r)}
    await facts.load(further)
    return [door for r in rows for door in _doors_to(r, facts)]


def _doors_to(row: Row, facts: _Facts) -> Iterator[_Door]:
    key, reason = row["key"], _reason(row)
    if reason == SAME_EVENT:
        yield _event(row, facts)
    elif reason == SAME_FIELD:
        if member := facts.member(row):
            calls, any_struct = facts.at(member, "field_call"), _any(member)
            if len({f["container"] for f in facts.at(any_struct, "field")}) == 1:
                calls = [*calls, *facts.at(any_struct, "field_call")]
            entries = [e for k in {key, member} for e in facts.at(k, "table")]
            yield _Door(row, reason, member, calls, entries)
    elif row["role"] == "on":
        handlers = _same_object(facts.at(key, "on"), row)
        for a in _same_object(facts.at(key, "list_add"), row):
            calls = facts.at(a["container"], "list_call", a["receiver"])
            yield _Door(row, reason, a["container"], calls, handlers)
    else:
        same = row["receiver"]
        calls, entries = facts.at(key, "list_call", same), facts.at(key, row["role"], same)
        yield _Door(row, reason, key, calls, entries)


async def _reached_from(rows: list[Row], facts: _Facts) -> list[_Door]:
    """The functions registered at the keys the calls of `rows` are made through."""
    members = {r["key"].rpartition(".")[2] for r in rows if r["role"] == "field_call"}
    lists = [r for r in rows if r["role"] == "list_call" and not r["key"].endswith("[]")]
    fields, adders = await asyncio.gather(
        facts.of(members, ("field",)),
        facts.adders({r["path"] for r in lists}, {r["key"] for r in lists}),
    )
    tables = {r["key"]: _tables(r["key"], fields) for r in rows if r["role"] == "field_call"}
    await facts.load([
        *(k for keys in tables.values() for k in keys),
        *(r["key"] for r in rows if r["role"] != "field_call"),
        *(a["key"] for a in adders),
    ])  # fmt: skip
    doors = []
    for r in rows:
        key, reason = r["key"], _reason(r)
        if reason == SAME_EVENT:
            doors.append(_event(r, facts))
        elif reason == SAME_FIELD:
            if keys := tables[key]:
                entries = [e for k in keys for e in facts.at(k, "table")]
                doors.append(_Door(r, reason, keys[0], [r], entries))
        else:
            role = "table" if key.endswith("[]") else "list_add"
            entries = facts.at(key, role, r["receiver"])
            for a in adders:
                if (a["container"], a["receiver"]) == (key, r["receiver"]):
                    entries = [*entries, *_same_object(facts.at(a["key"], "on"), a)]
            doors.append(_Door(r, reason, key, [r], entries))
    return doors


def _tables(key: str, fields: list[Row]) -> list[str]:
    """The keys of the table entries a call through `key` can reach, `T.f` first; none when
    the type is not known and `fields` has the member in several structs."""
    struct, _, name = key.rpartition(".")
    named = [f for f in fields if f["symbol"] == name]
    if struct == "*":
        structs = {f["container"] for f in named}
        if len(structs) != 1:
            return []
        (struct,) = structs
    at = {f["key"] for f in named if f["key"].startswith(f"{struct}#")}
    return [f"{struct}.{name}", *sorted(at)]


def _links(doors: list[_Door], *, up: bool) -> tuple[list[dict[str, Any]], set[str]]:
    """The candidate sites of `doors`, `up` for the callers of a registered function, and the
    reasons of those whose key is too common to link."""
    sites: dict[tuple[str, int, str], dict[str, Any]] = {}
    common: set[str] = set()
    for d in doors:
        listed = d.calls if up else [e for e in d.registered if e["symbol"]]
        if len(listed) > COMMON or (
            d.reason == SAME_EVENT and max(len(d.calls), len(d.registered)) > COMMON
        ):
            common.add(d.reason)
            continue
        for other in listed:
            if is_test_path(other["path"]) and is_test_path(d.row["path"]):
                continue  # what a test registers is gone before the next one
            call = other if up else d.row
            callee = d.key if up else str(other["symbol"])
            place = (str(call["path"]), int(call["line"]), callee)
            site = {
                "path": place[0],
                "line": place[1],
                "caller": str(call["symbol"]),
                "callee_text": callee,
                "reason": d.reason,
                "confidence": LINK_CONFIDENCE,
                "disposition": "registration",
                "candidates": len({e["symbol"] for e in d.registered}),
            }
            sites.setdefault(place, site)
    return list(sites.values()), common


# ---- the seeds' own rows -------------------------------------------------------


def _family(path: str) -> str:
    """The language family of a file whose registrations are read, else ''."""
    return FAMILIES.get(language(path), "")


class _Seed(NamedTuple):
    name: str  # qualified, as the parser writes it
    path: str


def _names(row: Row, seed: _Seed) -> bool:
    """Whether `row`, of the file of `seed`, names it. A script names its own functions in
    full, so a bare name there is another file's."""
    if row["path"] != seed.path:
        return False
    if _family(seed.path) == "c":
        return one_target(row["symbol"], seed.name)
    return bool(row["symbol"] == seed.name)


async def _registered(
    facts: _Facts, seeds: list[_Seed], namesakes: Callable[[str], Awaitable[set[_Seed]]]
) -> tuple[list[Row], list[tuple[Row, int]]]:
    """(the rows that register one of `seeds`; those that register one of several functions
    of its name, each with their number). A name that the file of a row does not define is
    written without its scope there."""
    own: list[Row] = []
    unsure: list[tuple[Row, int]] = []
    bares = {bare(s.name) for s in seeds}
    defined: dict[str, set[_Seed]] = {}
    for row in await facts.of({*bares, *(s.name for s in seeds)}, _REGISTERED):
        if any(_names(row, s) for s in seeds):
            own.append(row)
        elif (name := row["symbol"]) in bares:
            if name not in defined:
                defined[name] = await namesakes(name)
            others = defined[name]
            here = {s for s in others if s.path == row["path"]}
            if here and _family(row["path"]) == "c":
                continue  # the file's own function of that name
            n = len(others - here)
            if n > 1:
                unsure.append((row, n))
            else:
                own.append(row)
    return own, unsure


def _where(row: Row, facts: _Facts) -> str:
    """How the row registers the function, as a sentence of an answer says it."""
    key, container = row["key"], row["container"]
    if row["role"] == "list_add":
        return f"added to `{key.removeprefix('[]')}`"
    if row["role"] == "on":
        if key.endswith("()"):
            return f"handed to `{container}.{key}`"
        if key.startswith("signal:"):
            return f"connected to `{container}`"
        return f"handles `'{key}'` on `{container}`"
    if _is_macro(row):
        return f"registered through `{key.removesuffix('()')}`"
    if key.endswith("[]"):
        return f"registered in `{container}`"
    if member := facts.member(row):
        struct, _, name = member.rpartition(".")
        return f"registered in `{container}` (field `{name}` of `struct {struct}`)"
    struct, _, position = key.rpartition("#")
    return f"registered in `{container}` (position {position} of `struct {struct}`)"


def _wire(row: Row, facts: _Facts, namesakes: int) -> RegistrationWire:
    text = f"{_where(row, facts)} at `{row['path']}:{row['line']}`"
    if namesakes:
        n = "more than 20" if namesakes > 20 else namesakes
        text += f" (one of {n} functions named `{bare(row['symbol'])}`)"
    return RegistrationWire(
        text=text,
        role=row["role"],
        key=row["key"],
        container=row["container"],
        path=row["path"],
        line=int(row["line"]),
    )


async def seed_registrations(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: Sequence[Row],
    *,
    asked: str,
    up: bool = True,
    sent: Sent = MappingProxyType({}),
    linked: Collection[tuple[str, str]] = LINKED,
) -> SeedRegistrations:
    """Where the functions among the first `SEEDS` of `seeds` are registered, and the
    candidate sites of the `linked` pairs: the calls that may reach them (`up`), or what
    their own calls may reach, which gives no registrations. `asked` is the name the
    request looked `seeds` up by, '' for an id. Without a registration it costs one
    statement; a failed or slow read leaves the block out of the answer."""
    from server.code.app.symbol.resolve import definition_key

    def functions(rows: Iterable[Row]) -> list[_Seed]:
        kinds = [r for r in rows if str(r.get("kind") or "function") in _FUNCTIONS]
        return [_Seed(norm(definition_key(dict(r))), str(r["path"])) for r in kinds]

    known = functions(seeds)
    wanted = [s for s in known[:SEEDS] if _family(s.path)]
    linked = {(f, reason) for f, reason in linked if f in {_family(s.path) for s in wanted}}
    if not wanted or not (up or linked) or not settings.code_registration_facts:
        return SeedRegistrations()

    async def namesakes(name: str) -> set[_Seed]:
        if asked == name:
            return set(known)
        return set(functions(await repo.symbols_by_name(org, ns, name, limit=_NAMED)))

    try:
        if externally_indexed(repo_for_namespace(org, ns)):
            return SeedRegistrations()  # its shipments bring no facts
        if not pool_has_room(1):
            raise RuntimeError("no free ClickHouse pool slot")
        async with asyncio.timeout(BOUND_S):
            facts = _Facts(repo, org, ns, sent)
            unsure: list[tuple[Row, int]] = []
            if up:
                own, unsure = await _registered(facts, wanted, namesakes)
            else:
                rows = await facts.of({s.name for s in wanted}, _CALLED)
                own = [r for r in rows if any(_names(r, s) for s in wanted)]
            listed = [*((r, 0) for r in own), *unsure] if up else []
            await facts.load(r["key"] for r, _ in listed if "#" in r["key"] and _in_struct(r))
            links = [r for r in own if (_family(r["path"]), _reason(r)) in linked]
            doors = await (_calls_of if up else _reached_from)(links, facts) if links else []
    except Exception as e:  # noqa: BLE001 — a side read never fails the answer
        degradations.partial("code_index", "registrations_unread", e)
        return SeedRegistrations()
    listed.sort(key=lambda t: (t[0]["path"], t[0]["line"]))
    texts = {w.text: w for w in (_wire(r, facts, n) for r, n in listed)}
    sites, common = _links(doors, up=up)
    return SeedRegistrations(
        facts=tuple(texts.values())[:FACTS_MAX],
        sure=up and bool(own),
        more=max(0, len(texts) - FACTS_MAX),
        sites=tuple(sites),
        note="; ".join(f"common {_COMMON_NOTE[reason]}, not linked" for reason in sorted(common)),
    )
