"""Which functions, methods and constants that a memory's linked code calls or reads changed
since the memory was written: the `deps_changed` of its links.

One hop, over the calls and reads the index resolved between product code. A pass takes what
the commits since the last one changed and marks the links at the callers of that; a link that
is not computed is computed whole, from the commit it is anchored at. An edit of comments,
whitespace or a docstring's text changes nothing (`Definition.doc_blind_hash`), a revert takes
its mark away, and a callee deleted or renamed is not marked: its caller had to change too. Nor
is a C, C++ or Go function moved to another file: its name does not say which file it is in, so
no caller changes, and nothing pairs the two places."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from operator import itemgetter
from typing import Any, NamedTuple

from server.code.app import memory_links as code
from server.code.app.anchor_reads import Cursor, RepoReads
from server.code.app.anchor_since import Asked, Found, Text, change_commits, file_names
from server.code.app.index.gitrepo import GitError
from server.code.domain.anchor import local_name, pathless
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.successor import TYPE_KINDS
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.state_keys import scope_key
from server.memory.app.code_link_pass import PassResult
from server.memory.domain import code_change
from server.memory.store import code_links as store
from server.memory.store.code_links import ChangedCallee, LinkRow

# not settings: the callees a link names, the changed ones a pass looks for the callers of,
# and the links it computes whole
MARKS = 5
CALLEES = 200
BACKFILL = 100
# the state key of the head every link of a namespace has its changed callees computed at
CHECKED = "memory_deps_checked"

type Place = tuple[str, str]  # a definition's path and qualified name


class Print(NamedTuple):
    """What a file defines under one name, its overloads together."""

    name: str  # the qualified name
    text: str  # '' where the file does not parse
    ids: frozenset[str]  # a symbol id for each signature


@dataclass(frozen=True, slots=True)
class Change:
    """A definition with another print or place at the head than at `base`. The print is ''
    at an end where its file does not parse: nothing tells its text there."""

    base: str
    was: Place
    now: Place
    before: str
    after: str
    ids: frozenset[str]

    @property
    def edited(self) -> bool:
        """False when only its place is another."""
        return self.before != self.after


@dataclass(frozen=True, slots=True)
class Called:
    """What callers call or read, by symbol id."""

    # a caller's path -> its qualified name -> the ids
    by: Mapping[str, Mapping[str, set[str]]]
    at: Mapping[str, set[Place]]  # an id -> the definitions that have it


async def follow_dependencies(
    org: str, cns: str, head: str, files: RepoReads, result: PassResult
) -> None:
    """Bring the changed callees of the repository's links to `head`, under the lease its
    recheck holds and once that has moved the links there. A pass that may read no more
    resumes in the next one; a head whose links are all computed costs one read."""
    try:
        await _Dependencies(org, cns, files, result).follow(head)
    except Exception as e:  # noqa: BLE001 — the policies still run; the next pass resumes
        result.failed(f"callees {org}/{cns}: {e}", e, f"{cns}:callees")


class _Dependencies:
    def __init__(self, org: str, cns: str, files: RepoReads, result: PassResult) -> None:
        self.org, self.cns, self.files, self.result = org, cns, files, result
        self.path = ""  # the uncomputed links are done up to it
        # (commit, path) -> `_prints`
        self._read: dict[tuple[str, str], dict[str, Print] | None] = {}

    async def follow(self, head: str) -> None:
        """The cursor of a cut pass holds the head it was at, `next` while its range is not
        followed to the end, and the path its uncomputed links are done up to."""
        base = await code.checked_head(self.org, self.cns, mark=CHECKED)
        if base == head:
            return
        name = scope_key("deps/", self.org, self.cns)
        cursor = Cursor[dict[str, Any]](name, {}, namespace=code.MEMORY_CURSOR_NS)
        cut = await cursor.read()
        to, start, self.path = cut.get("head", head), cut.get("next"), cut.get("path", "")
        if to != head and not await self.files.has(to):
            to, start = head, None  # gone with a rewrite: followed from the mark again
        elif cut and start is None:
            base = to
        for end in dict.fromkeys((to, head)):  # each head in turn, as `follow_to` does
            if base and base != end:
                left = await self._follow_range(base, end, start if end == to else None)
                if left:
                    await cursor.write({"head": end, "next": left, "path": self.path})
                    return
            if end != head:
                await code.set_checked_head(self.org, self.cns, end, mark=CHECKED)
            base = end
        more = await self._backfill(head, self.path)
        if more is not None:
            await cursor.write({"head": head, "path": more})
            return
        await code.set_checked_head(self.org, self.cns, head, mark=CHECKED)
        if cut:
            await cursor.clear()

    # ---- what a range changed ------------------------------------------------------

    async def _follow_range(self, base: str, end: str, start: Sequence[str] | None) -> Place | None:
        """Mark the computed links at the callers of what `base..end` changed, from the
        definition `start` on; the one to go on from when the pass may read no more."""
        changed, scope = await self.files.range(base, end), await self.files.scope(end)
        if changed is None and await self.files.is_ancestor(base, end):
            raise GitError(f"{base[:12]}..{end[:12]} unread")  # the next pass reads it again
        if changed is None or scope is None:
            why = f"{base[:12]}..{end[:12]} cannot be read, as after a history rewrite"
            self.result.skip(f"callees {self.org}/{self.cns}", why)
            await self._uncompute()
            return None
        first = tuple(start or ("", ""))
        ends = sorted(
            (now, old)
            for old, now in changed.paths.items()
            if now and now >= first[0] and not is_test_path(now) and scope.takes(now)
        )
        changes, left = await self._changed(base, end, ends, first)
        called = await self._callers(changes)
        links = [
            a
            for a in await store.for_paths(self.org, [self.cns], sorted(called.by))
            # one that is not computed is computed whole, whatever this range changed
            if a["deps_checked_commit"]
            and a["qualified_name"]
            and a["state"] in code_change.LOCATED
        ]
        return await self._mark(links, called, changes, end) or left

    async def _uncompute(self) -> None:
        """Have every link computed whole again: no range says what a rewrite changed or
        put back."""
        links = await store.in_code_namespace(self.org, self.cns)
        computed = [a for a in links if a["deps_checked_commit"]]
        await store.write_deps([(a, a["deps_changed"], a["deps_more"]) for a in computed], "")
        self.path = ""

    async def _changed(
        self, base: str, end: str, ends: Sequence[tuple[str, str]], first: tuple[str, ...]
    ) -> tuple[dict[Place, Change], Place | None]:
        """The definitions both ends of the files `ends` (path at `end`, path at `base`)
        hold with another print or place, by where they are at `end`, and every one of a
        file that parses at one end only: at most `CALLEES` in (path, name) order from
        `first`, and where to go on. As `_then` and `_backfill` do, it leaves half of what
        the pass may still read to what follows it, and reads one file whatever is left, so
        that every pass gets on."""
        spare = self.files.versions_left // 2
        found: list[Change] = []
        left: Place | None = None
        for i, (now, old) in enumerate(ends):
            if i and (len(found) >= CALLEES or self.files.versions_left <= spare):
                left = now, ""
                break
            before, after = await self._prints(base, old), await self._prints(end, now)
            before = _untold(after) if before is None else before
            after = _untold(before) if after is None else after
            for local in before.keys() & after.keys():
                change = _change(base, old, before[local], now, after[local])
                if change.now >= first and (change.edited or change.was != change.now):
                    found.append(change)
        found.sort(key=lambda c: c.now)
        if len(found) > CALLEES:
            left = found[CALLEES].now
        return {c.now: c for c in found[:CALLEES]}, left

    async def _callers(self, changes: Mapping[Place, Change]) -> Called:
        """The product code that calls or reads what changed, utilities left out."""
        stored = await code.symbol_ids_at(self.org, self.cns, sorted(changes))
        at, busy = await self._by_id(
            {place: c.ids.union(stored.get(place, ())) for place, c in changes.items()}
        )
        self.result.deps_hubs += sum(changes[place].edited for place in busy)
        edges, full = await code.one_hop(self.org, self.cns, sorted(at), direction="callers")
        self.result.deps_cut += full
        return Called(_by_caller(edges), at)

    async def _mark(
        self, links: Sequence[LinkRow], called: Called, changes: Mapping[Place, Change], end: str
    ) -> Place | None:
        """Mark on each link the callees whose print is not the one at its anchor, and
        answer the callee to go on from. One marked already keeps its commit and time, in
        another file too, unless somebody said since then that the memory is still true. A
        link is left uncomputed when nothing tells a callee's text at its anchor or at `end`,
        and when one it does not name may be among those it only counts."""
        moved = {c.was: place for place, c in changes.items() if c.was != place}
        callees = []
        for a in links:
            places = [p for p in _callees(a, called) if changes[p].edited]
            if places or any((m["path"], m["name"]) in moved for m in a["deps_changed"]):
                callees.append((a, places))
        heads = await self._heads([a for a, _ in callees])
        callees = [(a, places) for a, places in callees if a["memory_id"] in heads]
        then, left = await self._then(callees, end)
        differ = sorted(
            {p for (*_, p), text in then.items() if text and changes[p].after not in ("", text)}
        )
        found = await self._found([changes[place] for place in differ], end)
        commits = {place: at.commit or end for place, at in zip(differ, found, strict=True)}
        now = naive_utc_now()
        rows: list[tuple[LinkRow, list[ChangedCallee], int]] = []
        untold: list[tuple[LinkRow, list[ChangedCallee], int]] = []
        for a, places in callees:
            read = ((p, then.get((a["path"], a["anchored_commit"], p))) for p in places)
            texts = {p: text for p, text in read if text is not None}
            here = [_placed(m, moved) for m in a["deps_changed"]]
            (seen,) = code_change.standing(
                [{**a, "deps_changed": here}], *code_change.clear_times(heads[a["memory_id"]])
            )
            marks = _by_place(here)
            # as when a cut pass reads its range again, or a callee past the five changes again
            counted = seen["deps_more"] > 0 and not texts.keys() <= marks.keys()
            if counted or any(not text or not changes[p].after for p, text in texts.items()):
                untold.append((a, here, a["deps_more"]))
                continue
            answered = [m for m in here if m not in seen["deps_changed"]]
            for place, text in texts.items():
                held = marks.get(place)
                if text == changes[place].after:
                    # no revert of a mark older than the anchor: the text there is the changed one
                    if held and not await self._older(held, a):
                        del marks[place]
                        self.result.deps_cleared += 1
                elif held is None or held in answered:  # answered: it changed since
                    self.result.deps_marked += 1
                    marks[place] = ChangedCallee(
                        path=place[0], name=place[1], commit=commits[place], at=now
                    )
            if marks != _by_place(a["deps_changed"]):
                kept = [m for m in marks.values() if m in answered]
                standing = [m for m in marks.values() if m not in kept]
                newest, more = _newest(standing, more=seen["deps_more"])
                # an answered mark shows again once the answer is revoked
                rows.append((a, [*newest, *kept][:MARKS], more))
        await store.write_deps(rows, end)
        await store.write_deps(untold, "")
        return left

    async def _then(
        self, callees: Sequence[tuple[LinkRow, list[Place]]], end: str
    ) -> tuple[dict[tuple[str, str, Place], str], Place | None]:
        """(a link's path, the commit it is anchored at, callee) -> the callee's print there,
        '' where that cannot be told, for the callees the link has and that were there; and
        the callee to go on from."""
        anchors: dict[Place, set[tuple[str, str]]] = defaultdict(set)
        for a, places in callees:
            for place in places:
                anchors[place].add((a["path"], a["anchored_commit"]))
        then: dict[tuple[str, str, Place], str] = {}
        spare = self.files.versions_left // 2
        for i, place in enumerate(sorted(anchors)):
            if i and self.files.versions_left <= spare:
                return then, place
            for path, commit in sorted(anchors[place]):
                if await self._meant(path, place, end) != place:
                    continue
                _, there = await self._there(commit, end, place)
                if there is None:
                    then[path, commit, place] = ""
                elif was := there.get(_local(place)):
                    then[path, commit, place] = was.text
        return then, None

    # ---- links not computed --------------------------------------------------------

    async def _backfill(self, head: str, after: str) -> str | None:
        """Compute the callees of up to `BACKFILL` links that are not computed, in path order
        after `after`; the path to go on after while there may be more: a path cut half way
        is read again, without the links done. A link stays as it is when nothing tells what
        a callee was at its anchor, or is at `head`."""
        links = await store.deps_unchecked(self.org, self.cns, after=after, limit=BACKFILL)
        left = links[-1]["path"] if len(links) >= BACKFILL else None
        heads = await self._heads(links)
        known = [
            a
            for a in links
            if a["memory_id"] in heads
            and a["anchored_commit"]
            and await self.files.has(a["anchored_commit"])
        ]
        called = await self._called(known)
        spare = self.files.versions_left // 2
        read: list[tuple[LinkRow, dict[Place, ChangedCallee], list[Change]]] = []
        for a in known:
            if read and self.files.versions_left <= spare:
                left = max((k["path"] for k in known if k["path"] < a["path"]), default=after)
                break
            changes = await self._changes_of(a, _callees(a, called), head)
            if changes is not None:
                held = await self._held(a, heads[a["memory_id"]], {c.now for c in changes}, head)
                read.append((a, held, [c for c in changes if c.now not in held]))
        found = iter(await self._found([c for *_, changes in read for c in changes], head))
        now = naive_utc_now()
        rows: list[tuple[LinkRow, list[ChangedCallee], int]] = []
        for a, held, changes in read:
            said = code_change.last_said(*code_change.clear_times(heads[a["memory_id"]]))
            marks = [
                ChangedCallee(path=c.now[0], name=c.now[1], commit=commit, at=now)
                for c in changes
                if (commit := await self._told(next(found), said, head))
            ]
            self.result.deps_marked += len(marks)
            rows.append((a, *_newest([*held.values(), *marks])))
        await store.write_deps(rows, head)
        return left

    async def _called(self, links: Sequence[LinkRow]) -> Called:
        """What the code of `links` calls or reads, utilities left out."""
        linked = sorted({(a["path"], a["qualified_name"]) for a in links})
        ids = await code.symbol_ids_at(self.org, self.cns, linked, members=True)
        callers = sorted({symbol_id for some in ids.values() for symbol_id in some})
        edges, full = await code.one_hop(self.org, self.cns, callers, direction="callees")
        self.result.deps_cut += full
        callees = sorted({str(e["to_qualified_name"]) for e in edges})
        defs = sorted(
            (d.path, d.qualified_name)
            for d in await code.candidates(self.org, self.cns, qualified_names=callees)
            if d.kind not in TYPE_KINDS and not is_test_path(d.path)
        )
        # by id: unrelated functions of two C files may have one name
        stored = await code.symbol_ids_at(self.org, self.cns, defs)
        at, _ = await self._by_id({place: stored.get(place, ()) for place in defs})
        return Called(_by_caller(edges), at)

    async def _changes_of(
        self, a: LinkRow, places: Sequence[Place], head: str
    ) -> list[Change] | None:
        """Those of `places` whose print at `head` is not the one at the link's anchor; None
        when one of the two cannot be told."""
        base, changes = a["anchored_commit"], []
        for place in sorted({await self._meant(a["path"], place, head) for place in places}):
            if _holds(a, place):
                continue
            path, local = place[0], _local(place)
            here = await self._prints(head, path)
            if here is not None and local not in here:
                continue
            old, there = await self._there(base, head, place)
            if here is None or there is None:
                return None
            if (was := there.get(local)) and was.text != here[local].text:
                changes.append(_change(base, old, was, path, here[local]))
        return changes

    async def _held(
        self, a: LinkRow, memory: Mapping[str, Any], changed: Set[Place], head: str
    ) -> dict[Place, ChangedCallee]:
        """The marks of `a` that no one answered and that stay as they are when it is
        computed whole: those of the callees `changed` since its anchor, by a commit still
        in the history, and those older than the anchor (`_older`)."""
        (seen,) = code_change.standing([a], *code_change.clear_times(memory))
        return {
            place: m
            for place, m in _by_place(seen["deps_changed"]).items()
            if (
                await self.files.is_ancestor(m["commit"], head)
                if place in changed
                else await self._older(m, a)
            )
        }

    async def _told(self, at: Found, said: datetime | None, head: str) -> str:
        """The commit a mark names: the first that changed the callee, or the last when only
        that one is newer than when somebody `said` the memory is still true. '' when
        neither is: it was said of the callee as it is."""
        for commit in filter(None, (at.commit or head, at.latest)):
            ref = await self.files.ranked_commit(commit, head) if said else None
            if said is None or ref is None:
                return commit
            if to_naive_utc(datetime.fromtimestamp(ref.time, UTC)) > said:
                return commit
        return ""

    # ---- reads both make -----------------------------------------------------------

    async def _by_id(
        self, ids: Mapping[Place, Collection[str]]
    ) -> tuple[dict[str, set[Place]], set[Place]]:
        """A symbol id -> the definitions of `ids` that have it, utilities left out, and the
        utilities."""
        busy = await code.utilities(self.org, self.cns, ids)
        at: dict[str, set[Place]] = defaultdict(set)
        for place in ids.keys() - busy:
            for symbol_id in ids[place]:
                at[symbol_id].add(place)
        return at, busy

    async def _older(self, mark: ChangedCallee, a: LinkRow) -> bool:
        """Whether `mark` was made before the link `a` was anchored where it is, as when its
        memory's text was revised after a rename: the callee's text at the anchor is then the
        changed one, and says nothing of the mark."""
        return await self.files.is_ancestor(mark["commit"], a["anchored_commit"])

    async def _heads(self, links: Sequence[LinkRow]) -> dict[str, dict[str, Any]]:
        ids = sorted({a["memory_id"] for a in links})
        return {str(h["mid"]): h for h in await store.memory_heads(self.org, ids)}

    async def _prints(
        self, commit: str, path: str, *, walked: bool = False
    ) -> dict[str, Print] | None:
        """Name inside its module -> what `path` defines under it at `commit`, types left
        out: a type's text holds its methods'. None when the file does not parse. Each
        version read is one the pass may not read again; `walked` says that the walk that
        asks has counted it."""
        key = commit, path
        if key not in self._read:
            if not walked:
                self.files.versions_left -= 1
            try:
                file = await self.files.at(commit, path)
            except code.ParseFailed:
                self.result.deps_unparsed += 1
                self._read[key] = None
            else:
                found: dict[str, Print] = {}
                for d in file.defs if file else ():
                    if d.kind not in TYPE_KINDS:
                        local = local_name(d.qualified_name, path)
                        ids = found[local].ids if local in found else frozenset[str]()
                        found[local] = Print(
                            d.qualified_name, d.doc_blind_hash, ids | {d.symbol_id}
                        )
                self._read[key] = found
        return self._read[key]

    async def _there(
        self, commit: str, end: str, place: Place
    ) -> tuple[str, dict[str, Print] | None]:
        """Where the file that defines `place` at `end` was at `commit`, followed through a
        rename when it does not define it there, and its `_prints` there, empty when it was
        not there. None when that cannot be told: the file does not parse, the mirror does
        not hold `commit`, or git does not say what the file was named."""
        path = place[0]
        if not commit or not await self.files.has(commit):
            return path, None
        here = await self._prints(commit, path)
        if here is not None and _local(place) not in here:
            renamed = await self.files.renamed_from(commit, end, [path])
            if renamed is None:
                return path, None
            path = renamed.get(path, "")
            here = await self._prints(commit, path) if path else {}
        return path, here

    async def _meant(self, path: str, place: Place, end: str) -> Place:
        """The definition that code in `path` calls where the index says `place`. Two C or
        C++ files may each define a static function of one name and signature: they share an
        id, whose row names one of the files, and each file calls its own."""
        if path == place[0] or not pathless(path):
            return place
        own = (await self._prints(end, path) or {}).get(_local(place))
        named = (await self._prints(end, place[0]) or {}).get(_local(place))
        return (path, own.name) if own and named and own.ids & named.ids else place

    async def _found(self, changes: Sequence[Change], end: str) -> list[Found]:
        """The commit that made each of `changes` (`change_commits`)."""
        ends = [(c.base, c.was[0], c.now[0]) for c in changes]
        names = await file_names(self.files, ends, end)
        asked = [self._asked(c, paths) for c, paths in zip(changes, names, strict=True)]
        return await change_commits(self.files, asked, end)

    def _asked(self, c: Change, paths: tuple[str, ...]) -> Asked:
        local = _local(c.now)

        async def read(commit: str) -> set[Text] | None:
            texts: set[Text] = set()
            for path in paths:
                here = await self._prints(commit, path, walked=True)
                if here is None:
                    return None
                if local in here:
                    texts.add((local, here[local].text))
            return texts

        known = frozenset({(local, c.before)})
        return Asked(paths, c.base, known, (local, c.after), was_lost=False, read=read)


def _local(place: Place) -> str:
    return local_name(place[1], place[0])


def _untold(prints: Mapping[str, Print] | None) -> dict[str, Print]:
    """The same definitions at an end where their file does not parse."""
    return {local: p._replace(text="") for local, p in (prints or {}).items()}


def _change(base: str, old: str, was: Print, path: str, now: Print) -> Change:
    return Change(base, (old, was.name), (path, now.name), was.text, now.text, was.ids | now.ids)


def _placed(m: ChangedCallee, moved: Mapping[Place, Place]) -> ChangedCallee:
    """The mark `m` where its callee is now."""
    at = m["path"], m["name"]
    path, name = moved.get(at, at)
    return ChangedCallee(path=path, name=name, commit=m["commit"], at=m["at"])


def _by_place(marks: Iterable[ChangedCallee]) -> dict[Place, ChangedCallee]:
    return {(m["path"], m["name"]): m for m in marks}


def _by_caller(edges: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, set[str]]]:
    by: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for e in edges:
        by[str(e["path"])][str(e["from_qualified_name"])].add(str(e["to_symbol_id"]))
    return by


def _inside(name: str, scope: str) -> bool:
    return name == scope or name.startswith((f"{scope}::", f"{scope}."))


def _holds(a: LinkRow, place: Place) -> bool:
    """Whether `place` is the link's definition or declared inside it."""
    return place[0] == a["path"] and _inside(place[1], a["qualified_name"])


def _callees(a: LinkRow, called: Called) -> list[Place]:
    """What the link's code calls or reads, a class through its methods in the link's file;
    not what is declared inside it, whose change is the link's own. Of the definitions that
    share an id, the one in the caller's file is the one it calls."""
    ids = {
        symbol_id
        for caller, some in called.by.get(a["path"], {}).items()
        if _inside(caller, a["qualified_name"])
        for symbol_id in some
    }
    places: set[Place] = set()
    for symbol_id in ids:
        at = called.at.get(symbol_id, set())
        places |= {p for p in at if p[0] == a["path"]} or at
    return sorted(p for p in places if not _holds(a, p))


def _newest(marks: Iterable[ChangedCallee], *, more: int = 0) -> tuple[list[ChangedCallee], int]:
    """The `MARKS` newest of `marks`, and how many there are past them and `more`."""
    named = sorted(marks, key=itemgetter("path", "name"))
    named.sort(key=itemgetter("at"), reverse=True)
    return named[:MARKS], more + max(0, len(named) - MARKS)
