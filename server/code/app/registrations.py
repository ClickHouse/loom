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
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from server.code.api.models_symbol import RegistrationWire
from server.code.app.spans import code_span
from server.code.domain.anchor import extension, language
from server.code.domain.extract.registrations import (
    CONDITIONAL_RECEIVER,
    OBSERVER_METHODS,
    Registration,
)
from server.code.domain.index.overlay_merge import bare, norm
from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.domain.index.test_gate import is_test_path
from server.code.store.index.registrations import ROWS_PER_KEY
from server.code.store.index.symbols import FUNCTION_KINDS
from server.core.ch import pool_has_room, stops_when_cut
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.code.store.index import CodeRepo

SAME_FIELD, SAME_EVENT, SAME_LIST, SAME_TARGET = REASONS = (
    "same_field",
    "same_event",
    "same_list",
    "same_event_target",
)
_EVENT_ROLES = {SAME_EVENT: ("emit", "on"), SAME_TARGET: ("dispatch", "listen")}
FAMILIES = {
    "cpp": "c",
    **dict.fromkeys(("javascript", "typescript", "vue", "svelte", "astro"), "js"),
    "python": "py",
}
SEED_KINDS = frozenset({*FUNCTION_KINDS, "constructor", "test"})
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
_NAMED = 21  # not a setting: the rows of one name that are read to count its functions

_REGISTERED = ("table", "on", "listen", "list_add")
_OBSERVER_KEYS = frozenset(f"{method}()" for method in OBSERVER_METHODS)

CALLED_INDIRECTLY = (
    "The function is registered, so it can be called indirectly: see `registrations`."
)
# of an answer without an edge, when a registration is surely of its function
REGISTERED_NOTE = f"No direct call is indexed. {CALLED_INDIRECTLY}"

type Row = Mapping[str, Any]
# path -> the facts of the text a request sent for it, in place of the index's rows
type Sent = Mapping[str, Sequence[Registration]]


@dataclass(frozen=True, slots=True)
class SeedRegistrations:
    facts: tuple[RegistrationWire, ...] = ()
    sure: bool = False  # one of `facts` can be of no other function of the name
    more: int = 0  # the registrations read past `FACTS_MAX`
    sites: tuple[dict[str, Any], ...] = ()  # in the shape of `candidates._site`
    note: str = ""


class _Door(NamedTuple):
    """The calls made through a key and the functions registered at it."""

    row: Row  # the seed's, on either side
    reason: str
    key: str
    calls: Sequence[Row]
    registered: Sequence[Row]
    common: bool = False  # too many rows share the key to link any
    conditional: Sequence[Row] = ()  # handlers the source registers only in a branch
    unresolved: Sequence[Row] = ()  # a listener or dispatch with no function symbol


class _Facts:
    """The rows of one namespace, those of a request's edited files in place of the index's."""

    def __init__(self, repo: CodeRepo, org: str, ns: str, sent: Sent) -> None:
        self._repo, self._scope, self._sent = repo, (org, ns), sent
        self._loaded: set[str] = set()
        self._at: defaultdict[tuple[str, str], list[Row]] = defaultdict(list)
        self._cut: set[tuple[str, str]] = set()  # those the read may have left rows out of

    async def of(
        self, names: Collection[str], roles: Collection[str], paths: Collection[str]
    ) -> list[Row]:
        """The rows of `roles` that name one of `names`; those of `paths` are read first."""
        rows = await self._repo.registrations_of(*self._scope, sorted(names), roles, sorted(paths))
        return self._now(rows, lambda f: f.symbol in names and f.role in roles)

    async def load(self, keys: Iterable[str]) -> None:
        """Read what `at` gives for `keys`."""
        if new := set(keys) - self._loaded:
            self._loaded |= new
            rows = await self._repo.registrations_at(*self._scope, sorted(new))
            read = Counter((r["key"], r["role"]) for r in rows)
            self._cut |= {at for at, n in read.items() if n >= ROWS_PER_KEY}
            for r in self._now(rows, lambda f: f.key in new):
                self._at[r["key"], r["role"]].append(r)

    def at(self, row: Row, role: str, key: str = "", receiver: str | None = None) -> list[Row]:
        """The rows of `role` at `key`, `row`'s own when not given, in the language family of
        `row`: two languages can use one key and name an emitter alike. Of one `receiver` when
        given."""
        rows, of = self._at.get((key or row["key"], role), []), family(row["path"])
        return [r for r in rows if family(r["path"]) == of and receiver in (None, r["receiver"])]

    def cut(self, row: Row, role: str, key: str = "") -> bool:
        """Whether the read may have left out rows that `at` would give. Such a key is common,
        also when few of the rows read are of the family or of files the request did not send."""
        return (key or row["key"], role) in self._cut

    def member(self, row: Row) -> str:
        """The `T.f` that the entry `row` of a table fills; '' when its position is of a
        struct the namespace does not have, or has more than once."""
        struct, positional, _ = row["key"].rpartition("#")
        if not positional:
            return str(row["key"])
        names = {f["symbol"] for f in self.at(row, "field")}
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
    if _in_struct(row):
        return SAME_FIELD
    if row["role"] in ("listen", "dispatch"):
        return SAME_TARGET
    if row["role"] == "emit" or (row["role"] == "on" and row["key"] not in _OBSERVER_KEYS):
        return SAME_EVENT
    return SAME_LIST


def _same_object(rows: Iterable[Row], row: Row) -> list[Row]:
    """Those of `rows` whose emitter or list has a token of `row`'s."""
    tokens = set(row["receiver"].split())
    return [r for r in rows if not _conditional(r) and not tokens.isdisjoint(r["receiver"].split())]


def _any(member: str) -> str:
    """The key of a call through the member of `T.f` where the type is not known."""
    return f"*.{member.rpartition('.')[2]}"


def _conditional(row: Row) -> bool:
    return row["role"] in ("on", "listen", "list_add") and str(row["receiver"]).startswith(
        CONDITIONAL_RECEIVER
    )


def _event_receiver(row: Row) -> str:
    """A named bus has its own identity even when another bus shares its type.
    A path may contain spaces. Only a leading type can precede a module token.
    """
    receiver = str(row["receiver"]).removeprefix(CONDITIONAL_RECEIVER)
    if receiver.startswith("type:"):
        _, _, module = receiver.partition(" ")
        if module.startswith("module:"):
            return module
    # Many unrelated elements have the same type. Require a named module object.
    if row["role"] in ("listen", "dispatch") and not receiver.startswith("module:"):
        return ""
    return receiver


def _event(row: Row, facts: _Facts) -> _Door:
    """The two sides of an event, `common` when one has too many rows of any emitter."""
    reason = _reason(row)
    dispatch, listen = _EVENT_ROLES[reason]
    calls, handlers = facts.at(row, dispatch), facts.at(row, listen)
    many = max(len(calls), len(handlers)) > COMMON
    if many or facts.cut(row, dispatch) or facts.cut(row, listen):
        return _Door(row, reason, row["key"], (), (), common=True)
    receiver = _event_receiver(row)
    calls = [r for r in calls if _event_receiver(r) == receiver]
    handlers = [r for r in handlers if _reason(r) == reason and _event_receiver(r) == receiver]
    return _Door(
        row,
        reason,
        row["key"],
        [r for r in calls if r["symbol"]],
        [r for r in handlers if r["symbol"] and not _conditional(r)],
        conditional=[r for r in handlers if _conditional(r)],
        unresolved=[r for r in (*calls, *handlers) if not r["symbol"]],
    )


async def _calls_of(rows: list[Row], facts: _Facts) -> list[_Door]:
    """The calls made through the keys the functions of `rows` are registered at."""
    await facts.load(r["key"] for r in rows)
    further: set[str] = set()
    for r in rows:
        if _in_struct(r):
            further |= {m, _any(m)} if (m := facts.member(r)) else set()
        elif r["role"] == "on" and _reason(r) == SAME_LIST:
            further |= {a["container"] for a in _same_object(facts.at(r, "list_add"), r)}
    await facts.load(further)
    return [door for r in rows for door in _doors_to(r, facts)]


def _doors_to(row: Row, facts: _Facts) -> Iterator[_Door]:
    key, reason = row["key"], _reason(row)
    if reason in _EVENT_ROLES:
        yield _event(row, facts)
    elif reason == SAME_FIELD:
        if member := facts.member(row):
            called, any_struct = [member], _any(member)
            if len({f["container"] for f in facts.at(row, "field", any_struct)}) == 1:
                called.append(any_struct)
            calls = [c for k in called for c in facts.at(row, "field_call", k)]
            entries = [e for k in {key, member} for e in facts.at(row, "table", k)]
            common = any(facts.cut(row, "field_call", k) for k in called)
            yield _Door(row, reason, member, calls, entries, common)
    elif row["role"] == "on":
        handlers = _same_object(facts.at(row, "on"), row)
        for a in _same_object(facts.at(row, "list_add"), row):
            calls = facts.at(row, "list_call", a["container"], a["receiver"])
            yield _Door(row, reason, a["container"], calls, handlers)
    else:
        same = row["receiver"]
        calls = facts.at(row, "list_call", receiver=same)
        entries = facts.at(row, row["role"], receiver=same)
        yield _Door(row, reason, key, calls, entries)


def _location_note(reason: str, places: Collection[tuple[str, int]]) -> str:
    path, line = min(places)
    note = f"{reason} at `{path}:{line}`"
    if more := len(places) - 1:
        note += f" and {more} more site{'s' if more > 1 else ''}"
    return note


async def _linked_sites(
    rows: list[Row], facts: _Facts, *, up: bool
) -> tuple[list[dict[str, Any]], str]:
    """Skip the key lookup when the seed has no receiver to match. Report one
    such location, even if many events in the same function have no receiver.
    """
    known = []
    unresolved = []
    dynamic = []
    for row in rows:
        if not row["key"]:
            dynamic.append((str(row["path"]), int(row["line"])))
        elif _reason(row) in _EVENT_ROLES and not _event_receiver(row):
            unresolved.append((str(row["path"]), int(row["line"])))
        else:
            known.append(row)
    if up:
        doors = await _calls_of(known, facts)
    else:
        await facts.load(r["key"] for r in known)
        doors = [_event(r, facts) for r in known]
    sites, common = _links(doors, up=up)
    notes = [f"common {r.removeprefix('same_')}, not linked" for r in sorted(common)]
    if dynamic:
        notes.append(_location_note("unresolved event name", dynamic))
    if unresolved:
        notes.append(_location_note("unresolved event receiver", unresolved))
    unknown = {
        (str(r["path"]), int(r["line"]))
        for d in doors
        for r in d.unresolved
        if r["role"] == ("dispatch" if up else "listen")
    }
    if unknown:
        notes.append(
            _location_note("unresolved dispatch scope" if up else "unresolved listener", unknown)
        )
    if not up:
        guarded = {(str(r["path"]), int(r["line"])) for d in doors for r in d.conditional}
        if guarded:
            notes.append(_location_note("conditional registration", guarded))
    return sites, "; ".join(notes)


def _links(doors: list[_Door], *, up: bool) -> tuple[list[dict[str, Any]], set[str]]:
    """The candidate sites of `doors`, `up` for the callers of a registered function, and the
    reasons of those whose key is too common to link."""
    sites: dict[tuple[str, int, str], dict[str, Any]] = {}
    common: set[str] = set()
    for d in doors:
        listed = d.calls if up else [e for e in d.registered if e["symbol"]]
        if d.common or len(listed) > COMMON:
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


def family(path: str) -> str:
    """The language family of a file whose registrations are read, else ''. A name without an
    extension does not say the language: of such files only the Python scripts (`#!`) are
    read, and the functions of a shell script named so count as Python's too."""
    return FAMILIES.get(language(path) or ("" if extension(path) else "python"), "")


class _Seed(NamedTuple):
    name: str  # qualified, as the parser writes it when its row is known
    path: str

    @property
    def stated(self) -> str:
        """What a row of its own file calls it. The name of a C or C++ function does not say
        which file defines it, so there the path stands before it."""
        return f"{self.path}::{self.name}" if family(self.path) == "c" else self.name

    def may_be(self, other: _Seed) -> bool:
        """Whether `other`, a function the parser has, can be this one in the parser's
        spelling."""
        if self.path != other.path:
            return False
        if family(self.path) == "c":
            # the parser leaves out a namespace that a macro opens
            parts = iter(self.name.split("::"))
            return all(part in parts for part in other.name.split("::"))
        # before the `::` is the file's module, which is `pkg.__init__` or `pkg`
        return self.name.partition("::")[2] == other.name.partition("::")[2]


async def _registered(
    facts: _Facts,
    seeds: list[_Seed],
    namesakes: Callable[[set[str]], Awaitable[Mapping[str, set[_Seed]]]],
) -> tuple[list[tuple[Row, _Seed]], list[tuple[Row, str]]]:
    """(the rows that register one of `seeds`, each with it; those that register one of
    several functions of its name, each with how many). A row names a function of its file
    as `_Seed.stated`. A bare name can be any function of its language family that has it,
    one of the same file too, which a class there can inherit. Only the functions of the
    repository are counted: a name that a file takes from a library is given to the
    repository's function of that name when there is exactly one."""
    own: list[tuple[Row, _Seed]] = []
    named: list[tuple[Row, tuple[str, str]]] = []
    stated = {(s.path, s.stated): s for s in seeds}
    by_name: defaultdict[tuple[str, str], set[_Seed]] = defaultdict(set)
    for s in seeds:
        by_name[bare(s.name), family(s.path)].add(s)
    names = {name for _, name in stated} | {name for name, _ in by_name}
    for row in await facts.of(names, _REGISTERED, {s.path for s in seeds}):
        if seed := stated.get((row["path"], row["symbol"])):
            own.append((row, seed))
        elif (at := (row["symbol"], family(row["path"]))) in by_name:
            named.append((row, at))
    known = await namesakes({name for _, (name, _) in named}) if named else {}
    unsure: list[tuple[Row, str]] = []
    for row, (name, of) in named:
        if name not in known:
            unsure.append((row, "several"))
            continue
        meant = {f for f in known[name] if family(f.path) == of}
        # `known` has the parser's functions: a seed can be one that only the compiler tier has
        meant |= {s for s in by_name[name, of] if not any(s.may_be(f) for f in meant)}
        if len(meant) == 1:
            own.append((row, meant.pop()))
        else:
            unsure.append((row, str(len(meant))))
    return own, unsure


def _where(row: Row, facts: _Facts) -> str:
    """How the row registers the function, as a sentence of an answer says it."""
    key, container = row["key"], row["container"]
    if row["role"] == "list_add":
        return f"added to `{key.removeprefix('[]')}`"
    if row["role"] == "listen":
        event = f"`'{key}'`" if key else "an unresolved event name"
        return f"listens for {event} on `{container}`"
    if row["role"] == "on":
        if key in _OBSERVER_KEYS:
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


def _wire(row: Row, facts: _Facts, *, function: str = "", namesakes: str = "") -> RegistrationWire:
    """`function`: the one it registers, in an answer about several; `namesakes`: how many
    functions it can be."""
    text = f"{_where(row, facts)} at `{row['path']}:{row['line']}`"
    if _conditional(row):
        text = f"conditionally {text}"
    if function:
        text = f"`{function}` {text}"
    if namesakes:
        text += f" (one of {namesakes} functions named `{row['symbol']}`)"
    return RegistrationWire(
        text=text,
        role="on" if row["role"] == "listen" else row["role"],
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
    up: bool = True,
    sent: Sent = MappingProxyType({}),
    unread: Collection[str] = (),
    defined: Iterable[Any] = (),
    linked: Collection[tuple[str, str]] = LINKED,
) -> SeedRegistrations:
    """Where the first `SEEDS` functions of `seeds` are registered, and the candidate sites
    of the `linked` pairs: the calls that may reach them, or with `up` off what handles the
    events they send, which gives no registrations. `defined` are the symbols of the files in
    `sent`. `unread` are the files an overlay replaces (a text the request sent, or a pull
    request's head) whose facts could not be read from that text: their index rows answer,
    and the answer notes it (`overlay_registrations_unread`). Without a registration it
    costs one statement; a failed or slow read leaves the block out of the answer."""
    from server.code.app.symbol.resolve import definition_key

    def functions(rows: Iterable[Row]) -> list[_Seed]:
        kinds = [r for r in rows if str(r.get("kind") or "function") in SEED_KINDS]
        named = [
            {**r, "qualified_name": r.get("parser_name") or r["qualified_name"]} for r in kinds
        ]
        return [_Seed(norm(definition_key(r)), str(r["path"])) for r in named]

    # the overloads of a function are one here
    wanted = list(dict.fromkeys(s for s in functions(seeds) if family(s.path)))[:SEEDS]
    paths = {s.path for s in wanted}
    families = {family(p) for p in paths}
    linked = {(f, reason) for f, reason in linked if f in families}
    if not wanted or not (up or linked) or not settings.code_registration_facts:
        return SeedRegistrations()

    async def namesakes(names: set[str]) -> dict[str, set[_Seed]]:
        """The functions of each bare name, but for a name of which the read stopped before
        it had them all."""
        read: dict[str, list[Row]] = {name: [] for name in names}
        for r in await repo.symbols_named(org, ns, sorted(names), qualified=[], per_name=_NAMED):
            read[r["name"]].append(r)
        edited = [
            {"name": s.name, "qualified_name": s.qualified_name, "kind": s.kind, "path": s.path}
            for s in defined
            if s.name in names and s.path in sent
        ]
        return {
            name: {
                *(f for f in functions(rows) if f.path not in sent),
                *functions(r for r in edited if r["name"] == name),
            }
            for name, rows in read.items()
            if len(rows) < _NAMED
        }

    try:
        if externally_indexed(repo_for_namespace(org, ns)):
            return SeedRegistrations()  # its shipments bring no facts
        if not pool_has_room(1):
            raise RuntimeError("no free ClickHouse pool slot")
        with stops_when_cut():
            async with asyncio.timeout(BOUND_S):
                facts = _Facts(repo, org, ns, sent)
                certain: list[tuple[Row, _Seed]] = []
                unsure: list[tuple[Row, str]] = []
                if up:
                    certain, unsure = await _registered(facts, wanted, namesakes)
                    own = [r for r, _ in certain if not _conditional(r)]
                else:
                    calls = await facts.of({s.name for s in wanted}, ("emit", "dispatch"), paths)
                    own = [r for r in calls if (r["symbol"], r["path"]) in wanted]
                listed = [r for r, _ in (*certain, *unsure)]
                await facts.load(r["key"] for r in listed if "#" in r["key"] and _in_struct(r))
                links = [
                    r for r in own if not r["key"] or (family(r["path"]), _reason(r)) in linked
                ]
                sites, note = await _linked_sites(links, facts, up=up)
    except Exception as e:  # noqa: BLE001 — a side read never fails the answer
        degradations.partial("code_index", "registrations_unread", e)
        return SeedRegistrations()
    if unread:
        # The rows of these files describe the indexed text, not the overlay's: a
        # registration the overlay adds is missing, and one it removes is still listed.
        degradations.partial("code_index", "overlay_registrations_unread")

    def place(found: tuple[Row, Any]) -> tuple[bool, str, int]:
        """What the seeds' own files say comes first."""
        row = found[0]
        return row["path"] not in paths, row["path"], row["line"]

    several = len(wanted) > 1
    wires = [
        *(
            _wire(r, facts, function=s.stated if several else "")
            for r, s in sorted(certain, key=place)
        ),
        *(_wire(r, facts, namesakes=n) for r, n in sorted(unsure, key=place)),
    ]
    texts = {w.text: w for w in wires}
    return SeedRegistrations(
        facts=tuple(texts.values())[:FACTS_MAX],
        sure=up and bool(own),
        more=max(0, len(texts) - FACTS_MAX),
        sites=tuple(sites),
        note=note,
    )


async def spanned_registrations(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: Sequence[Row],
    *,
    span: str,
    up: bool = True,
    overlay: Any = None,
    linked: Collection[tuple[str, str]] = (),
) -> SeedRegistrations:
    """`seed_registrations` under its own `span`, the files an `overlay` (`PrOverlay`)
    replaces read from its text. Without `linked`, the registrations alone."""
    with code_span(span, seeds=len(seeds)):
        return await seed_registrations(
            repo,
            org,
            ns,
            seeds,
            up=up,
            sent=overlay.registrations if overlay is not None else {},
            unread=overlay.registrations_unread if overlay is not None else (),
            defined=overlay.symbols if overlay is not None else (),
            linked=linked,
        )
