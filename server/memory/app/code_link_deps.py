"""Which functions, methods and constants that a memory's linked code calls or reads changed
since the memory was written: the `deps_changed` of its links.

One hop, over the calls and reads the index resolved between product code. A pass takes what
the commits since the last one changed and marks the links at the callers of that; a link no
pass has computed is computed whole, from the commit it is anchored at. An edit of comments,
whitespace or a docstring's text changes nothing (`Definition.doc_blind_hash`), a revert takes
its mark away, and a callee deleted or renamed is not marked: its caller had to change too."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from operator import itemgetter
from typing import Any

from server.code.app import memory_links as code
from server.code.app.anchor_reads import Cursor, RepoReads
from server.code.app.anchor_since import Asked, Found, Text, change_commits, file_names
from server.code.domain.anchor import local_name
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
# a caller's path -> its qualified name -> what it calls or reads
type Calls = Mapping[str, Mapping[str, set[Place]]]


@dataclass(frozen=True, slots=True)
class Change:
    """A definition with one print at `base` and another at the head."""

    base: str
    was: Place
    now: Place
    before: str
    after: str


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
        # (commit, path) -> `_prints`
        self._read: dict[Place, dict[str, tuple[str, str]] | None] = {}

    async def follow(self, head: str) -> None:
        """The cursor of a cut pass holds the head it was at, `next` while its range is not
        followed to the end, and the path its uncomputed links are done up to."""
        base = await code.checked_head(self.org, self.cns, mark=CHECKED)
        if base == head:
            return
        name = scope_key("deps/", self.org, self.cns)
        cursor = Cursor[dict[str, Any]](name, {}, namespace=code.MEMORY_CURSOR_NS)
        cut = await cursor.read()
        to, start, path = cut.get("head", head), cut.get("next"), cut.get("path", "")
        if to != head and not await self.files.has(to):
            to, start = head, None  # gone with a rewrite: followed from the mark again
        elif cut and start is None:
            base = to
        for end in dict.fromkeys((to, head)):  # each head in turn, as `follow_to` does
            if base and base != end:
                left = await self._follow_range(base, end, start if end == to else None)
                if left:
                    await cursor.write({"head": end, "next": left, "path": path})
                    return
            if end != head:
                await code.set_checked_head(self.org, self.cns, end, mark=CHECKED)
            base = end
        more = await self._backfill(head, path)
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
        if changed is None or scope is None:
            why = f"{base[:12]}..{end[:12]} cannot be read, as after a history rewrite"
            self.result.skip(f"callees {self.org}/{self.cns}", why)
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
            for a in await store.for_paths(self.org, [self.cns], sorted(called))
            # one never computed is computed whole, whatever this range changed
            if a["deps_checked_commit"]
            and a["qualified_name"]
            and a["state"] in code_change.LOCATED
        ]
        return await self._mark(links, called, changes, end) or left

    async def _changed(
        self, base: str, end: str, ends: Sequence[Place], first: tuple[str, ...]
    ) -> tuple[dict[Place, Change], Place | None]:
        """The definitions both ends of the files `ends` (path at `end`, path at `base`)
        hold with another print, by where they are at `end`: at most `CALLEES` in (path,
        name) order from `first`, and where to go on. As `_then` and `_backfill` do, it
        leaves half of what the pass may still read to what follows it, and reads one file
        whatever is left, so that every pass gets on."""
        spare = self.files.versions_left // 2
        found: list[Change] = []
        left: Place | None = None
        for i, (now, old) in enumerate(ends):
            if i and (len(found) >= CALLEES or self.files.versions_left <= spare):
                left = now, ""
                break
            before, after = await self._prints(base, old) or {}, await self._prints(end, now) or {}
            for local in before.keys() & after.keys():
                (was, old_print), (name, new_print) = before[local], after[local]
                if old_print != new_print and (now, name) >= first:
                    found.append(Change(base, (old, was), (now, name), old_print, new_print))
        found.sort(key=lambda c: c.now)
        if len(found) > CALLEES:
            left = found[CALLEES].now
        return {c.now: c for c in found[:CALLEES]}, left

    async def _callers(self, changes: Mapping[Place, Change]) -> Calls:
        """The product code that calls or reads what changed, utilities left out."""
        paths, names = {path for path, _ in changes}, {name for _, name in changes}
        ids = await code.symbol_ids_at(self.org, self.cns, sorted(paths), sorted(names))
        of: dict[str, set[Place]] = defaultdict(set)
        for place in changes:
            for symbol_id in ids.get(place, ()):
                of[symbol_id].add(place)
        hubs = await code.utilities(self.org, self.cns, sorted(of))
        busy = {place for symbol_id in hubs for place in of[symbol_id]}
        self.result.deps_hubs += len(busy)
        wanted = sorted(symbol_id for symbol_id, places in of.items() if places - busy)
        edges, full = await code.one_hop(self.org, self.cns, wanted, direction="callers")
        self.result.deps_cut += full
        return _calls(edges, lambda e: of[str(e["to_symbol_id"])] - busy)

    async def _mark(
        self, links: Sequence[LinkRow], called: Calls, changes: Mapping[Place, Change], end: str
    ) -> Place | None:
        """Mark on each link the callees whose print is not the one at its anchor, and
        answer the callee to go on from. One marked already keeps its commit and time,
        unless somebody said since then that the memory is still true."""
        heads = await self._heads(links)
        callees = [
            (a, places)
            for a in links
            if a["memory_id"] in heads and (places := _callees(a, called))
        ]
        then, left = await self._then(callees, end)
        differ = sorted({p for (_, p), text in then.items() if text != changes[p].after})
        found = await self._found([changes[place] for place in differ], end)
        commits = {place: at.commit or end for place, at in zip(differ, found, strict=True)}
        now = naive_utc_now()
        rows: list[tuple[LinkRow, list[ChangedCallee], int]] = []
        for a, places in callees:
            (seen,) = code_change.standing([a], *code_change.clear_times(heads[a["memory_id"]]))
            answered = [m for m in a["deps_changed"] if m not in seen["deps_changed"]]
            stored: dict[Place, ChangedCallee] = {
                (m["path"], m["name"]): m for m in a["deps_changed"]
            }
            marks = dict(stored)
            for place in places:
                if (text := then.get((a["anchored_commit"], place))) is None:
                    continue
                held = marks.pop(changes[place].was, None) or marks.pop(place, None)
                if text == changes[place].after:
                    self.result.deps_cleared += held is not None
                    continue
                if held in answered:
                    held = None  # it changed since: a new mark
                self.result.deps_marked += held is None
                commit, at = (held["commit"], held["at"]) if held else (commits[place], now)
                marks[place] = ChangedCallee(path=place[0], name=place[1], commit=commit, at=at)
            if marks != stored:
                kept = [m for m in marks.values() if m in answered]
                standing = [m for m in marks.values() if m not in kept]
                newest, more = _newest(standing, more=seen["deps_more"])
                # an answered mark shows again once the answer is revoked
                rows.append((a, [*newest, *kept][:MARKS], more))
        await store.write_deps(rows, end)
        return left

    async def _then(
        self, callees: Sequence[tuple[LinkRow, list[Place]]], end: str
    ) -> tuple[dict[tuple[str, Place], str], Place | None]:
        """(commit a link is anchored at, callee) -> the callee's print there, where it can
        be told, and the callee to go on from."""
        anchors: dict[Place, set[str]] = defaultdict(set)
        for a, places in callees:
            for place in places:
                anchors[place].add(a["anchored_commit"])
        then: dict[tuple[str, Place], str] = {}
        spare = self.files.versions_left // 2
        for i, place in enumerate(sorted(anchors)):
            if i and self.files.versions_left <= spare:
                return then, place
            for commit in sorted(anchors[place]):
                if was := await self._before(commit, end, place):
                    then[commit, place] = was[1]
        return then, None

    # ---- links never computed ------------------------------------------------------

    async def _backfill(self, head: str, after: str) -> str | None:
        """Compute the callees of up to `BACKFILL` links no pass has computed, in path order
        after `after`; the path to go on after while there may be more: a path cut half way
        is read again, without the links done. A link whose anchor the mirror does not hold
        stays as it is: nothing says what it was written against."""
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
        read: list[tuple[LinkRow, list[Change]]] = []
        for a in known:
            if read and self.files.versions_left <= spare:
                left = max((r["path"] for r, _ in read if r["path"] < a["path"]), default=after)
                break
            read.append((a, await self._changes_of(a, _callees(a, called), head)))
        found = iter(await self._found([c for _, changes in read for c in changes], head))
        now = naive_utc_now()
        rows: list[tuple[LinkRow, list[ChangedCallee], int]] = []
        for a, changes in read:
            said = code_change.last_said(*code_change.clear_times(heads[a["memory_id"]]))
            marks = [
                ChangedCallee(path=c.now[0], name=c.now[1], commit=commit, at=now)
                for c in changes
                if (commit := await self._told(next(found), said, head))
            ]
            self.result.deps_marked += len(marks)
            rows.append((a, *_newest(marks)))
        await store.write_deps(rows, head)
        return left

    async def _called(self, links: Sequence[LinkRow]) -> Calls:
        """What the code of `links` calls or reads, utilities left out."""
        paths, names = {a["path"] for a in links}, {a["qualified_name"] for a in links}
        ids = await code.symbol_ids_at(
            self.org, self.cns, sorted(paths), sorted(names), members=True
        )
        callers = sorted({symbol_id for some in ids.values() for symbol_id in some})
        edges, full = await code.one_hop(self.org, self.cns, callers, direction="callees")
        self.result.deps_cut += full
        hubs = await code.utilities(
            self.org, self.cns, sorted({str(e["to_symbol_id"]) for e in edges})
        )
        busy = {str(e["to_qualified_name"]) for e in edges if e["to_symbol_id"] in hubs}
        self.result.deps_hubs += len(busy)
        callees = sorted({str(e["to_qualified_name"]) for e in edges} - busy)
        at: dict[str, set[Place]] = defaultdict(set)
        for d in await code.candidates(self.org, self.cns, qualified_names=callees):
            if d.kind not in TYPE_KINDS and not is_test_path(d.path):
                at[d.qualified_name].add((d.path, d.qualified_name))
        return _calls(edges, lambda e: at.get(str(e["to_qualified_name"]), set()))

    async def _changes_of(self, a: LinkRow, places: Sequence[Place], head: str) -> list[Change]:
        """Those of `places` whose print at `head` is not the one at the link's anchor."""
        base, changes = a["anchored_commit"], []
        for place in places:
            now = (await self._prints(head, place[0]) or {}).get(_local(place))
            then = await self._before(base, head, place) if now else None
            if now and then and now[1] != then[1]:
                changes.append(Change(base, then[0], place, then[1], now[1]))
        return changes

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

    async def _heads(self, links: Sequence[LinkRow]) -> dict[str, dict[str, Any]]:
        ids = sorted({a["memory_id"] for a in links})
        return {str(h["mid"]): h for h in await store.memory_heads(self.org, ids)}

    async def _prints(
        self, commit: str, path: str, *, walked: bool = False
    ) -> dict[str, tuple[str, str]] | None:
        """Name inside its module -> (qualified name, print) of what `path` defines at
        `commit`, overloads under one print and types left out: a type's text holds its
        methods'. None when the file does not parse. Each version read is one the pass may
        not read again; `walked` says that the walk that asks has counted it."""
        key = commit, path
        if key not in self._read:
            self.files.versions_left -= not walked
            try:
                file = await self.files.at(commit, path)
            except code.ParseFailed:
                self.result.deps_unparsed += 1
                self._read[key] = None
            else:
                self._read[key] = {
                    local_name(d.qualified_name, path): (d.qualified_name, d.doc_blind_hash)
                    for d in (file.defs if file else ())
                    if d.kind not in TYPE_KINDS
                }
        return self._read[key]

    async def _before(self, commit: str, end: str, place: Place) -> tuple[Place, str] | None:
        """Where the definition at `place` at `end` was at `commit`, its file followed
        through a rename, and its print there; None when it was not there or that cannot be
        told."""
        if not commit or not await self.files.has(commit):
            return None
        path, local = place[0], _local(place)
        here = await self._prints(commit, path)
        if here is not None and local not in here:
            renamed = await self.files.renamed_from(commit, end, [path])
            path = (renamed or {}).get(path, "")
            here = await self._prints(commit, path) if path else None
        if here is None or local not in here:
            return None
        name, text = here[local]
        return (path, name), text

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
                    texts.add((local, here[local][1]))
            return texts

        known = frozenset({(local, c.before)})
        return Asked(paths, c.base, known, (local, c.after), was_lost=False, read=read)


def _local(place: Place) -> str:
    return local_name(place[1], place[0])


def _calls(
    edges: Iterable[Mapping[str, Any]], places_of: Callable[[Mapping[str, Any]], set[Place]]
) -> Calls:
    called: dict[str, dict[str, set[Place]]] = defaultdict(lambda: defaultdict(set))
    for e in edges:
        if places := places_of(e):
            called[str(e["path"])][str(e["from_qualified_name"])] |= places
    return called


def _inside(name: str, scope: str) -> bool:
    return name == scope or name.startswith((f"{scope}::", f"{scope}."))


def _callees(a: LinkRow, called: Calls) -> list[Place]:
    """What the link's code calls or reads, a class through its methods; not what is
    declared inside it, whose change is the link's own."""
    path, scope = a["path"], a["qualified_name"]
    places = {
        place
        for caller, some in called.get(path, {}).items()
        if _inside(caller, scope)
        for place in some
    }
    return sorted(p for p in places if p[0] != path or not _inside(p[1], scope))


def _newest(marks: Iterable[ChangedCallee], *, more: int = 0) -> tuple[list[ChangedCallee], int]:
    """The `MARKS` newest of `marks`, and how many there are past them and `more`."""
    named = sorted(marks, key=itemgetter("path", "name"))
    named.sort(key=itemgetter("at"), reverse=True)
    return named[:MARKS], more + max(0, len(named) - MARKS)
