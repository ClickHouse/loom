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
from math import inf
from typing import Any, NamedTuple

from server.code.app import memory_links as code
from server.code.app.anchor_reads import Cursor, RepoReads
from server.code.app.anchor_since import Asked, Found, Text, change_commits, file_names
from server.code.app.index.gitrepo import GitError
from server.code.domain.anchor import language, local_name, pathless
from server.code.domain.extract.lang_go import go_dir_scope
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.successor import TYPE_KINDS
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.state_keys import scope_key
from server.memory.app.code_link_pass import PassResult
from server.memory.domain import code_change
from server.memory.store import code_links as store
from server.memory.store.code_links import ChangedCallee, DepsWrite, LinkedMemory, LinkRow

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
        self.backfilled_to = ""  # the uncomputed links are done up to it
        # (commit, path) -> `_prints`
        self._read: dict[tuple[str, str], dict[str, Print] | None] = {}
        # path -> the ids whose calls were read for the links of that file, and those reads
        # (`_callees_with_own_file`)
        self._own: dict[str, tuple[frozenset[str], tuple[Called, ...]]] = {}
        # (direction, id) of the symbols a read found more call sites of than it reads
        self._cut: set[tuple[str, str]] = set()

    async def follow(self, head: str) -> None:
        """The cursor of a cut pass holds the head it was at, `next` while its range is not
        followed to the end, and the path its uncomputed links are done up to."""
        base = await code.checked_head(self.org, self.cns, mark=CHECKED)
        if base == head:
            return
        name = scope_key("deps/", self.org, self.cns)
        cursor = Cursor[dict[str, Any]](name, {}, namespace=code.MEMORY_CURSOR_NS)
        cut = await cursor.read()
        to, start = cut.get("head", head), cut.get("next")
        self.backfilled_to = cut.get("path", "")
        if to != head and not await self.files.has(to):
            # gone with a rewrite: what that pass wrote is in no range, and following from
            # it has every link computed whole, as a force-push has
            base, to, start = to, head, None
        elif cut and start is None:
            base = to
        for end in dict.fromkeys((to, head)):  # each head in turn, as `follow_to` does
            if base and base != end:
                left = await self._follow_range(base, end, start if end == to else None)
                if left:
                    await cursor.write({"head": end, "next": left, "path": self.backfilled_to})
                    return
            if end != head:
                await code.set_checked_head(self.org, self.cns, end, mark=CHECKED)
            base = end
        more = await self._backfill(head, self.backfilled_to)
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
        self.backfilled_to = ""

    async def _changed(
        self, base: str, end: str, ends: Sequence[tuple[str, str]], first: tuple[str, ...]
    ) -> tuple[dict[Place, Change], Place | None]:
        """The definitions both ends of the files `ends` (path at `end`, path at `base`)
        hold with another print or place, by where they are at `end`, and every one of a
        file that parses at one end only: at most `CALLEES` in (path, name) order from
        `first`, and where to go on. As `_prints_at_anchors` and `_backfill` do, it leaves
        half of what the pass may still read to what follows it, and reads one file whatever
        is left, so that every pass gets on."""
        spare = self.files.versions_left // 2
        found: list[Change] = []
        left: Place | None = None
        for i, (now, old) in enumerate(ends):
            if i and (len(found) >= CALLEES or self.files.versions_left <= spare):
                left = now, ""
                break
            before, after = await self._prints(base, old), await self._prints(end, now)
            before = _unparsed(after) if before is None else before
            after = _unparsed(before) if after is None else after
            for local in before.keys() & after.keys():
                change = _change(base, old, before[local], now, after[local])
                if change.now >= first and (change.edited or change.was != change.now):
                    found.append(change)
        found.sort(key=lambda c: c.now)
        if len(found) > CALLEES:
            left = found[CALLEES].now
        return {c.now: c for c in found[:CALLEES]}, left

    async def _callers(self, changes: Mapping[Place, Change]) -> Called:
        """The product code that calls or reads what changed, utilities left out. Of the
        call sites read for an id, those in the changed C, C++ and Go files come first:
        other files' sites of an id they share (`_shares_ids`), such as a static function's,
        could fill them."""
        stored = await code.symbol_ids_at(self.org, self.cns, sorted(changes))
        at, busy = await self._by_id(
            {place: c.ids.union(stored.get(place, ())) for place, c in changes.items()}
        )
        self.result.deps_hubs += sum(changes[place].edited for place in busy)
        changed = sorted({path for path, _ in changes if _shares_ids(path)})
        edges, full = await code.one_hop(
            self.org, self.cns, sorted(at), direction="callers", first_paths=changed
        )
        self._count_cut("callers", full)
        return Called(_by_caller(edges), at)

    def _count_cut(self, direction: str, full: Set[str]) -> None:
        """Count in `deps_cut` the symbols of `full` that no read of `direction` in this
        pass filled the room of before: two ranges, or two links, may read one."""
        new = {(direction, symbol_id) for symbol_id in full} - self._cut
        self.result.deps_cut += len(new)
        self._cut |= new

    async def _mark(
        self, links: Sequence[LinkRow], called: Called, changes: Mapping[Place, Change], end: str
    ) -> Place | None:
        """Mark on each link the callees whose print is not the one at its anchor, and
        answer the callee to go on from. One marked already keeps its commit and time, in
        another file too, unless somebody said since then that the memory is still true. A
        link is left uncomputed when nothing tells a callee's text at its anchor or at `end`,
        and, while it only counts some, when one it does not name changed or one it names was
        reverted: a count alone tells neither whether the first is among them nor which of
        them to name."""
        moved = {c.was: place for place, c in changes.items() if c.was != place}
        callees = []
        for a in links:
            places = [p for p in _callees(a, called) if changes[p].edited]
            if places or any((m["path"], m["name"]) in moved for m in a["deps_changed"]):
                callees.append((a, places))
        heads = await self._heads([a for a, _ in callees])
        callees = [(a, places) for a, places in callees if store.linked_memory(a) in heads]
        anchored, left = await self._prints_at_anchors(callees, end)
        differ = sorted(
            {p for (*_, p), text in anchored.items() if text and changes[p].after not in ("", text)}
        )
        found = await self._found([changes[place] for place in differ], end)
        commits = {place: at.commit or end for place, at in zip(differ, found, strict=True)}
        now = naive_utc_now()
        rows: list[DepsWrite] = []
        uncomputed: list[DepsWrite] = []
        for a, places in callees:
            read = ((p, anchored.get((a["path"], a["anchored_commit"], p))) for p in places)
            texts = {p: text for p, text in read if text is not None}
            stored = [_placed(m, moved) for m in a["deps_changed"]]
            shown = _shown({**a, "deps_changed": stored}, heads[store.linked_memory(a)])
            marks = _by_place(stored)
            # no revert of a mark older than the anchor: the text there is the changed one
            reverted = {
                p
                for p, text in texts.items()
                if p in marks and text == changes[p].after and not await self._older(marks[p], a)
            }
            # a callee without a mark may be one of those counted, as when a cut pass reads its
            # range again, and one of those takes the place of a mark that a revert takes away
            counted = shown["deps_more"] > 0 and bool(reverted or texts.keys() - marks.keys())
            if counted or any(not text or not changes[p].after for p, text in texts.items()):
                uncomputed.append((a, stored, a["deps_more"]))
                continue
            answered = [m for m in stored if m not in shown["deps_changed"]]
            for place, text in texts.items():
                mark = marks.get(place)
                if place in reverted:
                    del marks[place]
                    self.result.deps_cleared += 1
                elif text != changes[place].after and (mark is None or mark in answered):
                    # answered: it changed since
                    self.result.deps_marked += 1
                    marks[place] = ChangedCallee(
                        path=place[0], name=place[1], commit=commits[place], at=now
                    )
            if marks != _by_place(a["deps_changed"]):
                hidden = [m for m in marks.values() if m in answered]
                others = [m for m in marks.values() if m not in hidden]
                named = await self._newest(others, end)
                more = shown["deps_more"] + len(others) - len(named)
                # an answered mark shows again once the answer is revoked
                named += await self._newest(hidden, end, room=MARKS - len(named))
                rows.append((a, named, more))
        await store.write_deps(rows, end)
        await store.write_deps(uncomputed, "")
        return left

    async def _prints_at_anchors(
        self, callees: Sequence[tuple[LinkRow, list[Place]]], end: str
    ) -> tuple[dict[tuple[str, str, Place], str], Place | None]:
        """(a link's path, the commit it is anchored at, callee) -> the callee's print there,
        '' where that cannot be told, for the callees the link has and that were there; and
        the callee to go on from."""
        anchors: dict[Place, set[tuple[str, str]]] = defaultdict(set)
        for a, places in callees:
            for place in places:
                anchors[place].add((a["path"], a["anchored_commit"]))
        prints: dict[tuple[str, str, Place], str] = {}
        spare = self.files.versions_left // 2
        for i, place in enumerate(sorted(anchors)):
            if i and self.files.versions_left <= spare:
                return prints, place
            for path, commit in sorted(anchors[place]):
                if await self._definition_called(path, place, end) != place:
                    continue
                _, was = await self._prints_before_rename(commit, end, place)
                if was is None:
                    prints[path, commit, place] = ""
                elif at_anchor := was.get(_local(place)):
                    prints[path, commit, place] = at_anchor.text
        return prints, None

    # ---- links not computed --------------------------------------------------------

    async def _backfill(self, head: str, after: str) -> str | None:
        """Compute the callees of up to `BACKFILL` links that are not computed, in path order
        after `after`; the path to go on after while there may be more: a path cut half way
        is read again, without the links done. A link stays as it is when nothing tells what
        a callee was at its anchor, or is at `head`: a pass that computed none yet stops
        between two paths only, or the next one would read the same links again."""
        links = await store.deps_unchecked(self.org, self.cns, after=after, limit=BACKFILL)
        left = links[-1]["path"] if len(links) >= BACKFILL else None
        heads = await self._heads(links)
        known = [
            a
            for a in links
            if store.linked_memory(a) in heads
            and a["anchored_commit"]
            and await self.files.has(a["anchored_commit"])
        ]
        called, indexed, placed = await self._called(known)
        spare = self.files.versions_left // 2
        read: list[tuple[LinkRow, dict[Place, ChangedCallee], list[Change]]] = []
        for a in known:
            if self.files.versions_left <= spare and (read or a["path"] != known[0]["path"]):
                left = max((k["path"] for k in known if k["path"] < a["path"]), default=after)
                break
            places = await self._callees_with_own_file(a, called, indexed, placed, head)
            changes = await self._changes_of(a, places, head)
            if changes is not None:
                changed = {c.now for c in changes}
                kept = await self._marks_kept(a, heads[store.linked_memory(a)], changed, head)
                read.append((a, kept, [c for c in changes if c.now not in kept]))
        found = iter(await self._found([c for *_, changes in read for c in changes], head))
        now = naive_utc_now()
        rows: list[DepsWrite] = []
        for a, kept, changes in read:
            memory = heads[store.linked_memory(a)]
            said = code_change.last_said(*code_change.clear_times(memory))
            made = {
                c.now: ChangedCallee(path=c.now[0], name=c.now[1], commit=commit, at=now)
                for c in changes
                if (commit := await self._commit_after_said(next(found), said, head))
            }
            marks = kept | made
            self.result.deps_marked += len(made)
            shown = _by_place(_shown(a, memory)["deps_changed"])
            self.result.deps_cleared += len(shown.keys() - marks.keys())
            named = await self._newest(marks.values(), head)
            rows.append((a, named, len(marks) - len(named)))
        await store.write_deps(rows, head)
        return left

    async def _called(
        self, links: Sequence[LinkRow]
    ) -> tuple[Called, frozenset[str], frozenset[Place]]:
        """What the code of `links` calls or reads under the ids the index holds at their
        places, utilities left out, those ids, and the places that hold one."""
        linked = sorted({(a["path"], a["qualified_name"]) for a in links})
        ids = await code.symbol_ids_at(self.org, self.cns, linked, members=True)
        indexed = frozenset(symbol_id for some in ids.values() for symbol_id in some)
        placed = frozenset(ids)
        called = await self._calls_of(indexed, sorted({path for path, _ in linked}))
        return called, indexed, placed

    async def _calls_of(self, callers: Set[str], paths: Sequence[str]) -> Called:
        """What the definitions with the ids `callers` call or read, utilities left out. Of
        the call sites read for an id, those in `paths` come first: an id that many files
        share, such as `main`'s, could fill them with other files' sites."""
        edges, full = await code.one_hop(
            self.org, self.cns, sorted(callers), direction="callees", first_paths=paths
        )
        self._count_cut("callees", full)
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

    async def _callees_with_own_file(
        self,
        a: LinkRow,
        called: Called,
        indexed: frozenset[str],
        placed: frozenset[Place],
        head: str,
    ) -> list[Place]:
        """`_callees` of `a`, with what its definition, and what is declared inside it,
        calls under the ids its own file has at `head` that are not among `indexed`, those
        `called` read. Two C, C++ or Go files that define one name with one signature
        share an id (`_shares_ids`), whose row names one of them (`_definition_called`):
        the index holds no id at the other's place. Files of other languages may too
        (`_definition_called`), so the file of any other link is read when the index holds
        no id at the link's place (`placed`). A link on a class that holds its own id there
        is not read, so the calls of a method whose id's row names another file are not
        followed: a change to what the method calls made between the link's anchor and this
        computation is never marked, and a later range marks only the changes of its own
        commits. The loop of `_backfill` asks, so the read of the file counts against its
        budget. The calls of an id are read once for the links of one file, whichever of
        them asks first: a class and each of its methods ask for some of the same ids. A
        file of tests is not read: the read of calls leaves out their call sites."""
        path, name = a["path"], a["qualified_name"]
        places = _callees(a, called)
        if is_test_path(path) or (not _shares_ids(path) and (path, name) in placed):
            return places
        prints = await self._prints(head, path) or {}
        own = {i for p in prints.values() if _inside(p.name, name) for i in p.ids}
        missing = own - indexed
        if not missing:
            return places
        ids_read, reads = self._own.get(path, (frozenset(), ()))
        if new := missing - ids_read:
            reads += (await self._calls_of(new, [path]),)
            self._own[path] = ids_read | new, reads
        return sorted({*places, *(p for c in reads for p in _callees(a, c))})

    async def _changes_of(
        self, a: LinkRow, places: Sequence[Place], head: str
    ) -> list[Change] | None:
        """Those of `places` whose print at `head` is not the one at the link's anchor; None
        when one of the two cannot be told."""
        base, changes = a["anchored_commit"], []
        called = {await self._definition_called(a["path"], place, head) for place in places}
        for place in sorted(called):
            if _holds(a, place):
                continue
            path, local = place[0], _local(place)
            after = await self._prints(head, path)
            if after is not None and local not in after:
                continue
            old, before = await self._prints_before_rename(base, head, place)
            if after is None or before is None:
                return None
            if (was := before.get(local)) and was.text != after[local].text:
                changes.append(_change(base, old, was, path, after[local]))
        return changes

    async def _marks_kept(
        self, a: LinkRow, memory: Mapping[str, Any], changed: Set[Place], head: str
    ) -> dict[Place, ChangedCallee]:
        """The marks of `a` that no one answered and that stay as they are when it is
        computed whole: those of the callees `changed` since its anchor, by a commit still
        in the history, and those older than the anchor (`_older`)."""
        return {
            place: m
            for place, m in _by_place(_shown(a, memory)["deps_changed"]).items()
            if (
                await self.files.is_ancestor(m["commit"], head)
                if place in changed
                else await self._older(m, a)
            )
        }

    async def _commit_after_said(self, at: Found, said: datetime | None, head: str) -> str:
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

    async def _newest(
        self, marks: Collection[ChangedCallee], head: str, *, room: int = MARKS
    ) -> list[ChangedCallee]:
        """The `room` of `marks` that a link keeps: those with the newest commits in the
        history of `head`, of one commit those marked first. The time alone does not tell:
        a link computed whole gets its marks at one time, and a callee that was only counted
        is marked anew then."""
        if len(marks) <= room:
            return list(marks)
        refs = {m["commit"]: await self.files.ranked_commit(m["commit"], head) for m in marks}

        def age(m: ChangedCallee) -> tuple[float, datetime, str, str]:
            ref = refs[m["commit"]]
            return ref.rank if ref else inf, m["at"], m["path"], m["name"]

        return sorted(marks, key=age)[:room]

    async def _heads(self, links: Sequence[LinkRow]) -> dict[LinkedMemory, dict[str, Any]]:
        """The rows `links` were made from, by the memory each holds: a link's marks are
        cleared by its own row's answers, never by another row of its id."""
        ids = sorted({a["memory_id"] for a in links})
        return {store.head_memory(h): h for h in await store.memory_heads(self.org, ids)}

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

    async def _prints_before_rename(
        self, commit: str, end: str, place: Place
    ) -> tuple[str, dict[str, Print] | None]:
        """Where the file that defines `place` at `end` was at `commit`, followed through a
        rename when it does not define it there, and its `_prints` there, empty when it was
        not there. None when that cannot be told: the file does not parse, the mirror does
        not hold `commit`, or git does not say what the file was named."""
        path = place[0]
        if not commit or not await self.files.has(commit):
            return path, None
        prints = await self._prints(commit, path)
        if prints is not None and _local(place) not in prints:
            renamed = await self.files.renamed_from(commit, end, [path])
            if renamed is None:
                return path, None
            path = renamed.get(path, "")
            prints = await self._prints(commit, path) if path else {}
        return path, prints

    async def _definition_called(self, path: str, place: Place, end: str) -> Place:
        """The definition that code in `path` calls where the index says `place`. Two files
        may each define a function of one qualified name and signature: they share an id,
        whose row names one of the files, and each file calls its own. A definition of
        `path` has that id only under the qualified name of `place`, which `_prints` keys by
        `local_name(place[1], path)`, so the two files are read only where that is the name
        `place` has in its own file. C and C++ names never hold the file, so two C or C++
        files always are. Other names hold a module or package scope that two files can
        share: `web/app.service.ts` and `web/app/service.ts`, `lib/index.mjs` and
        `lib/index.cjs`, or a TypeScript file and the Go package of the same directory path.
        A Go file that defines it builds only where the other does not, and nothing calls
        `init`. Of two Go files, one whose directory has another package scope
        (`go_dir_scope`) is in another package, and its names hold that scope (`go_scope`),
        so no id of the two is the same and neither file is read, though the local names of
        `a/` and `a/b/` may match. Two directories may have one scope: `a/b/` and `a.b/`.
        The top level's name, `/` (`name_scope.TOP_LEVEL_SCOPE`), is in no dotted
        directory's scope: HCL's top-level module is `/`, a top-level file of a lane that
        scopes by file is `/.` and its stem (`lane_units.dotted_scope`), and a top-level Go
        package is `/.` and its clause (`go_dir_scope`), so `main.tf` and
        `root/variables.tf`, `app.rb` and `root/app.rb`, or `main.go` and `root/main.go`,
        share no id. The condition is necessary. It is not sufficient: some files it reads
        can hold no definition with the id.
        `local_name` falls back to the caller's own directory, so a caller in a directory
        named like the callee's file (`web/app/x.ts` calling `web/app.ts`, `pkg/` beside
        `pkg.py`) gives the callee its own local name, though the caller's names hold its
        own file. Two HCL files of one module give a name one local name, and a valid
        module declares it once. A Rust caller gives a C or C++ callee its own name, and
        Rust names always hold the crate. Such a file is read once a pass and finds
        nothing."""
        if path == place[0] or local_name(place[1], path) != _local(place):
            return place
        if language(path) == language(place[0]) == "go" and _go_scope(path) != _go_scope(place[0]):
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
                prints = await self._prints(commit, path, walked=True)
                if prints is None:
                    return None
                if local in prints:
                    texts.add((local, prints[local].text))
            return texts

        known = frozenset({(local, c.before)})
        return Asked(paths, c.base, known, (local, c.after), was_lost=False, read=read)


def _local(place: Place) -> str:
    return local_name(place[1], place[0])


def _go_scope(path: str) -> str:
    """The package scope of a Go file's directory, as its names hold it."""
    return go_dir_scope(path.rpartition("/")[0])


def _shares_ids(path: str) -> bool:
    """A C, C++ or Go file: its names do not carry the file, so a definition of another
    file may have the same id. In C and C++: a static function, one in an anonymous
    namespace, `main`. In Go: a function of two files that build for two platforms by
    their names (`open_linux.go`, `open_windows.go`) with no `//go:build` line or the same
    one, or two `init` functions on the same line (`init@L<n>`). Two files of one module
    path in another language, such as `lib/index.mjs` and `lib/index.cjs`, can share an id
    too, but are not counted here: a link's own file is read only when the index holds no
    id at the link's place (`_callees_with_own_file`), and a caller's file only where the
    callee has its local name there (`_definition_called`)."""
    return pathless(path) or language(path) == "go"


def _unparsed(prints: Mapping[str, Print] | None) -> dict[str, Print]:
    """The same definitions at an end where their file does not parse."""
    return {local: p._replace(text="") for local, p in (prints or {}).items()}


def _change(base: str, old: str, was: Print, path: str, now: Print) -> Change:
    return Change(base, (old, was.name), (path, now.name), was.text, now.text, was.ids | now.ids)


def _placed(m: ChangedCallee, moved: Mapping[Place, Place]) -> ChangedCallee:
    """The mark `m` where its callee is now."""
    at = m["path"], m["name"]
    path, name = moved.get(at, at)
    return ChangedCallee(path=path, name=name, commit=m["commit"], at=m["at"])


def _shown(a: Mapping[str, Any], memory: Mapping[str, Any]) -> dict[str, Any]:
    """The link `a` of `memory` as a read shows it: without the marks that were answered."""
    (shown,) = code_change.standing([a], *code_change.clear_times(memory))
    return shown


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
