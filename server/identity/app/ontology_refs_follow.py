"""The follow engine's subject for `loom.ontology_code_refs`: one instance per repository
slice, which reads the ref rows the engine follows and writes what it decided, with the
display state readers are told (docs/architecture/team-vocabulary.md#the-follow).

A changed definition flags its entry only when the change is material
(`ontology_refs.material_change`); a docstring, a comment or a member's body edit moves
the baseline quietly. Prints come from the engine's tree-sitter parse where the path's
language has a grammar, else from `symbol_prints`.

Rows never baselined (a register's pending rows) and rows checked at a commit past the
slice's head are left out of every read: `settle_owed` takes the first, and the second
belong to a later head.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.anchor_reads import MirrorLimits, RepoReads
from server.code.app.index.gitrepo import CommitRef
from server.code.domain.anchor import Definition, Link, bare_name, language
from server.code.domain.anchor_rows import FileRead, Move
from server.code.domain.declaration import CONTAINER_KINDS, fingerprint_version, has_grammar
from server.code.domain.symbol_prints import PRINTS_VERSION, Prints, symbol_prints
from server.core.datetimes import naive_utc_now_ms
from server.identity.app.ontology_refs import CURSOR_NS
from server.identity.domain.ontology_refs import (
    FILE_REF_PRINT,
    STALE_SHOWN,
    around_change,
    carried_since,
    change_kind,
    direct_members,
    material_change,
    section_lines,
    settled_state,
    shown_state,
)
from server.identity.store import ontology_refs as store
from server.identity.store.ontology_refs import RefRow, ref_row

if TYPE_CHECKING:
    from server.identity.app.ontology_refs_pass import RefsResult

log = logging.getLogger(__name__)

# the state key of the head a repository's refs were last checked at
CHECKED_MARK: Final = "ontology_refs_checked"
# not a setting: the rows one catch-up page reads; a page is not cut at the slice's end,
# so its size bounds how far a slice a confirm may be waiting on runs over
CATCH_UP_BATCH: Final = 200
# not a setting: the rows one page of owed baselines reads, which runs to its end inside
# the same slice
BASELINE_PAGE: Final = 500
# not settings: how far a refs pass searches the mirror for a lost definition (the memory
# link defaults, as document anchors keep them)
MIRROR_LIMITS: Final = MirrorLimits(
    changed_files=5_000,
    naming_files=200,
    changed_files_name="the 5000 changed files a vocabulary ref pass searches",
    naming_files_name="the 200 files naming a lost name it reads",
)


def prints_of(file: code.FileAt, d: Definition, def_kind: str) -> Prints:
    """`d`'s prints, as one repository file read gives them: the tree-sitter parse's where
    the path's language has a grammar (its head without the fields or methods a Go type
    lists, which its members print holds; its own statements without a Python class's string
    statements, so its docstring, an attribute docstring or a string after a method added,
    removed or edited beside a member's body edit is quiet, as each edit is alone; members
    only for a container), else `symbol_prints` over the file's lines."""
    if has_grammar(d.path):
        members = d.members_sig if def_kind == "container" else ""
        return Prints(d.head_hash, d.doc_blind_hash, d.docless_own_hash, d.body_hash, members)
    return symbol_prints(d, file.defs, file.lines, language(d.path))


def _stored(r: RefRow, prefix: str = "") -> Prints:
    """The baseline prints a row holds, or with `checked_` those of its last check."""
    body = r["checked_hash"] if prefix else r["body_hash"]
    return Prints(
        r[f"{prefix}sig_hash"],  # type: ignore[literal-required]
        r[f"{prefix}doc_blind_hash"],  # type: ignore[literal-required]
        r[f"{prefix}own_hash"],  # type: ignore[literal-required]
        body,
        r[f"{prefix}members_sig_hash"],  # type: ignore[literal-required]
    )


def _held(r: RefRow) -> Prints | None:
    """The baseline prints a row holds under this build's rules; None when it holds them
    under other rules, or holds none (a flag kept over a baseline that cannot be printed
    again, `_flag_kept`)."""
    return _stored(r) if r["prints_version"] == PRINTS_VERSION and r["sig_hash"] else None


def _kinds(d: Definition) -> dict[str, str]:
    return {"symbol_kind": d.kind, "def_kind": "container" if d.kind in CONTAINER_KINDS else "leaf"}


class OntologyRefs:
    """The follow engine's subject for vocabulary refs in one repository."""

    cursor_namespace = CURSOR_NS
    checked_mark = CHECKED_MARK

    def __init__(self, org: str, cns: str, head: str, files: RepoReads, result: RefsResult) -> None:
        self.org, self.cns, self.head, self.files, self.result = org, cns, head, files, result
        self.uncovered_left = False

    def key_of(self, row: RefRow) -> tuple[str, ...]:
        return store.key_of(row)

    async def _ready(self, rows: list[RefRow]) -> list[RefRow]:
        """`rows` but those never baselined and those checked at a commit that descends
        from the slice's head (a register at a newer index head anchored them). A row of
        another fingerprint version is kept: the engine parks its path."""
        out = []
        for r in rows:
            if not r["fingerprint_version"]:
                continue
            ahead = r["checked_commit"] not in ("", self.head) and await self.files.is_ancestor(
                self.head, r["checked_commit"]
            )
            if not ahead:
                out.append(r)
        return out

    async def rows_in_namespace(self, org: str, cns: str) -> list[RefRow]:
        return await self._ready(await store.in_code_namespace(org, cns))

    async def rows_for_paths(self, org: str, cns: str, paths: Sequence[str]) -> list[RefRow]:
        return await self._ready(await store.for_paths(org, cns, paths, include_former=True))

    async def rows_for_commits(self, org: str, cns: str, commits: Sequence[str]) -> list[RefRow]:
        return await self._ready(await store.for_commits(org, cns, commits))

    async def lost(self, org: str, cns: str, *, days: int) -> list[RefRow]:
        return await self._ready(await store.lost(org, cns, days=days))

    async def uncovered(
        self, org: str, cns: str, head: str, *, after: tuple[str, ...] | None, limit: int
    ) -> tuple[list[RefRow], tuple[str, ...] | None]:
        rows, nxt = await store.uncovered(org, cns, head, after=after, limit=limit)
        self.uncovered_left = nxt is not None
        return await self._ready(rows), nxt

    async def file_reads(
        self, org: str, cns: str, rows: Sequence[tuple[RefRow, str]], head: str, files: RepoReads
    ) -> list[FileRead | None]:
        """A file ref present at `head` reads its constant print, so it never changes; a
        file ref gone, and a symbol ref, read nothing here."""
        out: list[FileRead | None] = []
        for row, path in rows:
            present = not row["qualified_name"] and path and await files.at(head, path) is not None
            out.append(
                FileRead(cited=FILE_REF_PRINT, replaced=False, defined=[]) if present else None
            )
        return out

    async def current(self, org: str, moves: Sequence[Move[RefRow]]) -> list[Move[RefRow]]:
        """The moves whose row is still the version read."""
        if not moves:
            return []
        live = {
            (*store.key_of(r), r["version"])
            for r in await store.for_keys(org, self.cns, [store.key_of(m.row) for m in moves])
        }
        return [m for m in moves if (*store.key_of(m.row), m.row["version"]) in live]

    async def write_moves(
        self, org: str, cns: str, moves: Sequence[Move[RefRow]], head: str
    ) -> None:
        """One version per move above the row read, a tombstone of its old key when it
        moved, in one insert."""
        moved = [m for m in moves if m.link is not None]
        if not moved:
            return
        commits = await self._commits(moved, head)
        signatures = await self._signatures(moved)
        at = naive_utc_now_ms()
        writes: list[RefRow] = []
        for m in moved:
            assert m.link is not None
            writes += await self._moved(m.row, m.link, commits, signatures, head, at)
        await store.insert(writes)

    async def write_covered(self, org: str, cns: str, rows: Sequence[RefRow], head: str) -> None:
        """`rows`, found unchanged at `head`, written covered above the version read; a row
        a lost state holds keeps the time it was lost at."""
        live = {
            (*store.key_of(r), r["version"])
            for r in await store.for_keys(org, cns, [store.key_of(r) for r in rows])
        }
        at = naive_utc_now_ms()
        await store.insert(
            [
                ref_row(
                    r,
                    follows=r["version"],
                    covered=1,
                    checked_commit=anchor_follow.checked_at(r, r["state"], head),
                    checked_at=anchor_follow.check_time(r["state"], r["checked_at"], at),
                )
                for r in rows
                if (*store.key_of(r), r["version"]) in live
            ]
        )

    async def _commits(
        self, moves: Sequence[Move[RefRow]], head: str
    ) -> dict[str, dict[str, CommitRef]]:
        """checked commit -> path -> the newest commit of checked..head that changed it,
        for each move's old and new path."""
        paths: dict[str, set[str]] = defaultdict(set)
        for m in moves:
            assert m.link is not None
            paths[m.row["checked_commit"]] |= {m.row["checked_path"] or m.row["path"], m.link.path}
        return {
            base: await self.files.last_commits(base, head, sorted(p - {""}))
            for base, p in paths.items()
            if base
        }

    async def _signatures(self, moves: Sequence[Move[RefRow]]) -> dict[tuple[str, str], str]:
        """(path, qualified name) -> the index's declaration head of each symbol the moves
        land on: one read per distinct path."""
        by_path: dict[str, set[str]] = defaultdict(set)
        for m in moves:
            assert m.link is not None
            if m.link.qualified_name and m.link.path:
                by_path[m.link.path].add(m.link.qualified_name)
        out: dict[tuple[str, str], str] = {}
        for path, names in by_path.items():
            found = await code.indexed_file_definitions(
                self.org,
                self.cns,
                path,
                names=sorted({bare_name(n) for n in names}),
                qualified_names=sorted(names),
            )
            out |= {(path, d.qualified_name): sig for d, sig in found}
        return out

    async def _at(self, commit: str, path: str, name: str) -> tuple[code.FileAt, Definition] | None:
        """The file at `commit` and the definition of `name` in it; None when the file or
        the definition is not there, or when the mirror no longer holds `commit` (a
        history rewrite took it), where a read would raise."""
        if not (commit and path) or not await self.files.has(commit):
            return None
        file = await self.files.at(commit, path)
        found = [d for d in file.defs if d.qualified_name == name] if file else []
        return (file, found[0]) if file is not None and found else None

    async def _prints_at(self, commit: str, path: str, name: str, def_kind: str) -> Prints | None:
        found = await self._at(commit, path, name)
        return prints_of(found[0], found[1], def_kind) if found else None

    async def _members(self, commit: str, path: str, name: str) -> list[str]:
        found = await self._at(commit, path, name)
        if found is None:
            return []
        file, d = found
        return direct_members(d, file.defs, file.lines, language(path))

    async def _section_lines(self, commit: str, path: str, name: str) -> list[str] | None:
        found = await self._at(commit, path, name)
        return section_lines(found[1], found[0].lines, language(path)) if found else None

    async def _member_lists(
        self, r: RefRow, base: tuple[str, str, str], now: tuple[str, str, str], *, newest: bool
    ) -> tuple[list[str], list[str]]:
        """What a reviewer compares of a members or columns change, at `base` (the
        baseline's commit, path and name) and `now`: the direct members, the baseline's
        kept from the first such change until the baseline moves. A Markdown section's
        are its lines around their difference, which depends on both texts, so its
        baseline is read again at each change. When it cannot be, the lists the row
        holds stay while they show its newest change (`newest`). Lists of an older change
        would show text from before the commit the ref names, so after a later change, as
        with none held, the section is listed at `now` from its start, as a container
        lists its members at head."""
        if r["symbol_kind"] != "section":
            before = r["members_before"] or await self._members(*base)
            return before, await self._members(*now)
        lines = await self._section_lines(*base)
        if lines is None and newest and (r["members_before"] or r["members_now"]):
            return r["members_before"], r["members_now"]
        return around_change(lines or [], await self._section_lines(*now) or [])

    @staticmethod
    def _material(r: RefRow, a: Prints, b: Prints) -> bool:
        return material_change(r["symbol_kind"], r["def_kind"], a, b)

    async def _last_checked(self, r: RefRow) -> Prints | None:
        """What `r` was last checked against, under this build's rules: printed again at
        its checked commit for a row printed under other rules. None when that cannot be
        read (a kept flag whose checked text could not be read holds none, `_flag_kept`)."""
        if r["prints_version"] == PRINTS_VERSION:
            return _stored(r, "checked_") if r["checked_sig_hash"] else None
        path = r["checked_path"] or r["path"]
        return await self._prints_at(r["checked_commit"], path, r["qualified_name"], r["def_kind"])

    async def _changed_again(self, r: RefRow, now: Prints | None) -> bool:
        """Whether the code changed materially since `r`'s last check. Code not read at
        head, or a check that cannot be read, counts as changed."""
        if now is None:
            return True
        last = await self._last_checked(r)
        return last is None or self._material(r, last, now)

    async def _judged_base(
        self, r: RefRow, link: Link, now: Prints | None, head: str
    ) -> tuple[Prints | None, tuple[str, str, str] | None]:
        """The baseline prints a change of `r` is judged against, under this build's rules,
        None when they cannot be had; and the (commit, path, name) of their text when
        that is no longer where `baseline_source` places it."""
        at_head = (head, link.path, link.qualified_name)
        if anchor_follow.baseline_moved(r, link, head):
            # the baseline moves onto the renamed text at head, whose prints are `now`,
            # read from the parse the engine found it in; the stored prints are the old
            # text's, which hold the old name
            return now, at_head
        held = _held(r)
        if held is not None or now is None:
            return held, None
        # printed under other rules, or none held: printed again where `baseline_source`
        # places it
        printed = await self._prints_at(*anchor_follow.baseline_source(r), r["def_kind"])
        if printed is not None:
            return printed, None
        if link.state != "changed":
            # read fresh or moved: the text at head has the baseline's fingerprint
            return now, at_head
        if r["shown_state"] in STALE_SHOWN and r["checked_hash"] == r["body_hash"]:
            # flagged, and last checked at its baseline's text (a Renamed ref, or a Missing
            # one removed unchanged): that check stands in for the baseline. An unflagged
            # row is taken at head instead, as `settle_owed` takes it
            last = await self._last_checked(r)
            if last is not None:
                path = r["checked_path"] or r["path"]
                return last, (r["checked_commit"], path, r["qualified_name"])
        return None, None

    async def _moved(
        self,
        r: RefRow,
        link: Link,
        commits: dict[str, dict[str, CommitRef]],
        signatures: dict[tuple[str, str], str],
        head: str,
        at: datetime,
    ) -> list[RefRow]:
        """The rows a move writes: the new version, which carries the follow state and the
        display state readers are told, and a tombstone of the old key when it moved. A
        change that is not material moves the baseline, its head and members with it. A
        flagged row whose baseline cannot be had keeps its flag, and a changed one its
        kind."""
        symbol = bool(link.qualified_name) and link.state not in anchor_follow.LOST_STATES
        now = (
            (await self._prints_at(head, link.path, link.qualified_name, r["def_kind"]))
            if symbol
            else None
        )
        judged_base, based_at = await self._judged_base(r, link, now, head)
        bc, bp, bn = based_at or anchor_follow.baseline_source(r)
        changed = link.state == "changed"
        # flagged and no baseline to judge against: there is no false flag to avoid, and
        # a change read as quiet against nothing would clear it unconfirmed
        kept = changed and judged_base is None and r["shown_state"] in STALE_SHOWN
        # judged only against a baseline under this build's rules: one that cannot be
        # printed again is taken at head, as `settle_owed` takes one that left the mirror
        quiet = (
            changed
            and now is not None
            and not kept
            and (judged_base is None or not self._material(r, judged_base, now))
        )
        if quiet and judged_base is None:
            self.result.baselined_at_head += 1
            self.result.errors.append(
                f"rehash {self.org}/{self.cns}: the baseline at {bc[:12]} cannot be printed "
                "again; baselined at the pass head"
            )
        kind = ""
        if changed and not quiet:
            # a change whose code cannot be read at head, or that nothing can be judged
            # against, is shown as a change of its head; a Changed ref keeps its kind
            kind = r["change_kind"] if kept and r["change_kind"] else "signature"
            if now is not None and judged_base is not None:
                kind = change_kind(r["symbol_kind"], judged_base, now)
        baseline = judged_base if judged_base is not None else _stored(r)
        relinked = (link.path, link.qualified_name) != (r["path"], r["qualified_name"])
        signature = signatures.get((link.path, link.qualified_name), r["checked_signature"])
        fields: dict[str, Any] = {
            "path": link.path,
            "qualified_name": link.qualified_name,
            "body_hash": link.body_hash,
            "checked_hash": link.checked_hash,
            "state": link.state,
            "changed_since": link.changed_since,
            "start_line": link.start_line,
            "end_line": link.end_line,
            "carried": int(link.carried),
            "checked_commit": anchor_follow.checked_at(r, link.state, head),
            "covered": 1,
            "checked_path": link.checked_path,
            "checked_at": at,
            "checked_signature": signature,
            "change_kind": kind,
            # the baseline the decision was made against; the stored one, under other
            # rules, when none could be printed under these
            "sig_hash": baseline.sig,
            "doc_blind_hash": baseline.doc_blind,
            "own_hash": baseline.own,
            "members_sig_hash": baseline.members_sig,
            **anchor_follow.former_of(r, relinked and bool(r["path"] and r["qualified_name"])),
        }
        if based_at:
            fields |= {"baseline_commit": bc, "baseline_path": bp, "baseline_name": bn}
        if now is not None:
            fields |= {
                "checked_sig_hash": now.sig,
                "checked_doc_blind_hash": now.doc_blind,
                "checked_own_hash": now.own,
                "checked_members_sig_hash": now.members_sig,
            }
            # stamped only when every print the row keeps is under this build's rules;
            # else the row stays owed and `settle_owed` prints it again
            if judged_base is not None or quiet:
                fields["prints_version"] = PRINTS_VERSION
        if quiet:
            assert now is not None
            anchored = (link.path, link.qualified_name) == (r["anchored_path"], r["anchored_name"])
            fields |= {
                "body_hash": link.checked_hash,
                "sig_hash": now.sig,
                "doc_blind_hash": now.doc_blind,
                "own_hash": now.own,
                "members_sig_hash": now.members_sig,
                # the baseline text is the head's now: a later change is read against it
                "baseline_commit": head,
                "baseline_path": link.path,
                "baseline_name": link.qualified_name,
                "baseline_signature": signature,
                "members_before": [],
                "members_now": [],
                "state": "fresh" if anchored else "moved",
                "changed_since": "",
            }
            self.result.quiet += 1
        shown = shown_state(
            fields["state"], qualified_name=link.qualified_name, anchored_name=r["anchored_name"]
        )
        fields["shown_state"] = shown
        fields["state_since"] = carried_since(r["shown_state"], shown, r["state_since"], at)
        if shown in STALE_SHOWN:
            # changed again since the last check: the newest change is the one to read
            if (
                shown != r["shown_state"]
                or not r["last_change_commit"]
                or (changed and not quiet and await self._changed_again(r, now))
            ):
                found = commits.get(r["checked_commit"], {})
                ref = found.get(link.path) or found.get(r["checked_path"] or r["path"])
                fields["last_change_commit"] = ref.sha if ref else head
            if shown != r["shown_state"]:
                self.result.flagged += 1
        else:
            fields |= {"last_change_commit": "", "members_before": [], "members_now": []}
        if shown == "changed" and fields["change_kind"] in ("members", "columns"):
            # the members moved and the head did not: show them, not two equal heads. The
            # row's lists show its newest change unless this pass stamped a later one
            at_head = (head, link.path, link.qualified_name)
            newest = "last_change_commit" not in fields
            lists = await self._member_lists(r, (bc, bp, bn), at_head, newest=newest)
            fields["members_before"], fields["members_now"] = lists
        new = ref_row(r, follows=r["version"], **fields)
        if not relinked:
            return [new]
        return [ref_row(r, follows=r["version"], tombstoned_at=at), new]


async def settle_owed(subject: OntologyRefs, *, until: float) -> bool:
    """Baseline the rows never baselined (a register's pending rows, at the commit they
    were resolved at) and print again the rows printed under other fingerprint or
    symbol-print rules (at their baseline, keeping the commit they were checked at), a
    page at a time until `until`. True when no owed row is left. A row whose file does
    not parse stays owed; the pass's errors count it."""
    version = fingerprint_version()
    after: tuple[str, ...] | None = None
    while time.monotonic() < until:
        rows, after = await store.owed(
            subject.org, subject.cns, version, PRINTS_VERSION, after=after, limit=BASELINE_PAGE
        )
        writes: list[RefRow] = []
        for r in rows:
            try:
                writes += await _settled(subject, r, version)
            except code.ParseFailed as e:
                where = f"{subject.org}/{subject.cns}"
                log.warning("ontology refs: baseline %s did not parse: %s", where, e)
                subject.result.errors.append(f"baseline {where}: {e.path} did not parse")
        await store.insert(writes)
        if after is None:
            return True
    return False


async def _settled(subject: OntologyRefs, r: RefRow, version: str) -> list[RefRow]:
    """The rows that bring `r` to this build's prints."""
    owed = not r["fingerprint_version"]
    at = r["anchored_commit"] if owed else anchor_follow.baseline_source(r)[0]
    fields: dict[str, Any] | None = None
    if not owed and not r["qualified_name"]:
        fields = {}  # a file ref's print is constant: only the versions move
    elif not owed:
        fields = await _rehashed(subject, r, at)
        if fields is not None:
            subject.result.rehashed += 1
        else:
            # the baseline cannot be printed again: a flagged row keeps its flag, as there
            # is no false flag to avoid; any other is baselined at head
            kept = r["shown_state"] in STALE_SHOWN
            outcome = "its flag is kept" if kept else "baselined at the pass head"
            subject.result.errors.append(
                f"rehash {subject.org}/{subject.cns}: the baseline at {at[:12]} cannot be "
                f"printed again; {outcome}"
            )
            fields = await _flag_kept(subject, r) if kept else None
            at = ""
    if fields is None:
        if not at or not await subject.files.has(at):
            subject.result.baselined_at_head += 1
            if owed:
                subject.result.errors.append(
                    f"baseline {subject.org}/{subject.cns}: {at[:12] or 'no commit'} is not in "
                    "the mirror; taken at the pass head"
                )
            at = subject.head
        fields = await _baseline(subject, r, at, owed=owed)
        subject.result.baselined += 1
    stamp = naive_utc_now_ms()
    new = ref_row(
        r,
        follows=r["version"],
        fingerprint_version=version,
        prints_version=PRINTS_VERSION,
        **fields,
    )
    if new["shown_state"] != r["shown_state"]:
        new["state_since"] = stamp
    if (new["path"], new["qualified_name"]) == (r["path"], r["qualified_name"]):
        return [new]
    return [ref_row(r, follows=r["version"], tombstoned_at=stamp), new]


async def _baseline(subject: OntologyRefs, r: RefRow, at: str, *, owed: bool) -> dict[str, Any]:
    """A baseline taken at `at`: a symbol where its definition is there (it may have moved
    since the index the register read), else unresolved; a file ref present, else missing
    with its change commit `at`. A row owed its first baseline is taken at its anchored
    place, one whose baseline left the mirror where it is now."""
    path = r["anchored_path"] if owed else r["path"]
    name = r["anchored_name"] if owed else r["qualified_name"]
    common = {
        "checked_commit": at,
        "covered": 0,
        "change_kind": "",
        "members_before": [],
        "members_now": [],
    }
    if not name:
        if await subject.files.at(at, path) is None:
            return common | {
                "state": "missing",
                "shown_state": "missing",
                "changed_since": at,
                "last_change_commit": at,
            }
        return common | {
            "body_hash": FILE_REF_PRINT,
            "checked_hash": FILE_REF_PRINT,
            "state": "fresh",
            "shown_state": "current",
            "def_kind": "file",
            "last_change_commit": "",
        }
    found = await subject.files.defs(at, path, name)
    files, org, cns = subject.files, subject.org, subject.cns
    d = found[0] if found else await anchor_follow.resolve_at(files, org, cns, name, path, at)
    file = await files.at(at, d.path) if d is not None else None
    if d is None or file is None:
        return common | {
            "state": "unresolved",
            "shown_state": "unresolved",
            "changed_since": at,
            "last_change_commit": "",
        }
    kinds = _kinds(d)
    p = prints_of(file, d, kinds["def_kind"])
    return (
        common
        | kinds
        | {
            **anchor_follow.baseline_prints(d),
            "sig_hash": p.sig,
            "checked_sig_hash": p.sig,
            "doc_blind_hash": p.doc_blind,
            "checked_doc_blind_hash": p.doc_blind,
            "own_hash": p.own,
            "checked_own_hash": p.own,
            "members_sig_hash": p.members_sig,
            "checked_members_sig_hash": p.members_sig,
            "path": d.path,
            "qualified_name": d.qualified_name,
            "anchored_path": d.path,
            "anchored_name": d.qualified_name,
            "anchored_hash": d.body_hash,
            "anchored_commit": at,
            "baseline_commit": "",
            "start_line": d.start_line,
            "end_line": d.end_line,
            "state": "fresh",
            "shown_state": "current",
            "changed_since": "",
            "last_change_commit": "",
        }
    )


async def _flag_kept(subject: OntologyRefs, r: RefRow) -> dict[str, Any]:
    """The prints of a flagged row whose baseline cannot be printed again: no baseline
    prints, and what it was last checked against printed again at its checked commit
    (none when that cannot be read either). Its state, place, change commit and members
    are kept. A check that found the baseline's text also gives the baseline's
    fingerprint under this build's rules. The follow judges its next change against that
    check, and else reads no change as quiet (`OntologyRefs._judged_base`)."""
    no_baseline = {"sig_hash": "", "doc_blind_hash": "", "own_hash": "", "members_sig_hash": ""}
    read_path = r["checked_path"] or r["path"]
    found = await subject._at(r["checked_commit"], read_path, r["qualified_name"])
    if found is None:
        no_checked = {
            "checked_sig_hash": "",
            "checked_doc_blind_hash": "",
            "checked_own_hash": "",
            "checked_members_sig_hash": "",
        }
        return no_baseline | no_checked
    file, checked = found
    p = prints_of(file, checked, r["def_kind"])
    fields = no_baseline | {
        "checked_hash": checked.body_hash,
        "checked_sig_hash": p.sig,
        "checked_doc_blind_hash": p.doc_blind,
        "checked_own_hash": p.own,
        "checked_members_sig_hash": p.members_sig,
    }
    if r["checked_hash"] == r["body_hash"]:
        # the checked text is the baseline's: after a fingerprint rule change the engine
        # compares the code with this fingerprint, and `_judged_base` reads the two as
        # equal, so neither sees a change that is only the rules'
        fields["body_hash"] = checked.body_hash
    return fields


async def _rehashed(subject: OntologyRefs, r: RefRow, at: str) -> dict[str, Any] | None:
    """A symbol row printed again under this build's rules: the baseline at its source,
    what it was last checked against at its checked commit. Its state follows the new
    prints (a change they find not material reads fresh or moved, a material one
    changed); its checked commit and signatures are kept, and a container's members
    while it reads changed, so the engine's retry compares it against every change
    since. None when the baseline cannot be read: its commit left the mirror, or holds
    no such definition. A checked text that cannot be read, the same way, reads as the
    baseline."""
    _, bp, bn = anchor_follow.baseline_source(r)
    found = await subject._at(at, bp, bn)
    if found is None:
        return None
    read_at, read_path = r["checked_commit"] or at, r["checked_path"] or r["path"]
    checked_found = await subject._at(read_at, read_path, r["qualified_name"])
    (base_file, base), (checked_file, checked) = found, checked_found or found
    base_p = prints_of(base_file, base, r["def_kind"])
    now_p = prints_of(checked_file, checked, r["def_kind"])
    fields: dict[str, Any] = {
        **anchor_follow.baseline_prints(base),
        "checked_hash": checked.body_hash,
        "sig_hash": base_p.sig,
        "doc_blind_hash": base_p.doc_blind,
        "own_hash": base_p.own,
        "members_sig_hash": base_p.members_sig,
        "checked_sig_hash": now_p.sig,
        "checked_doc_blind_hash": now_p.doc_blind,
        "checked_own_hash": now_p.own,
        "checked_members_sig_hash": now_p.members_sig,
    }
    if r["state"] in anchor_follow.LOST_STATES:
        return fields
    anchored = (r["path"], r["qualified_name"]) == (r["anchored_path"], r["anchored_name"])
    state = settled_state(
        r["symbol_kind"], r["def_kind"], base_p, now_p, at_anchored_place=anchored
    )
    shown = shown_state(state, qualified_name=r["qualified_name"], anchored_name=r["anchored_name"])
    fields |= {"state": state, "shown_state": shown}
    if state == "changed":
        kind = change_kind(r["symbol_kind"], base_p, now_p)
        fields |= {
            "change_kind": kind,
            "last_change_commit": r["last_change_commit"] or r["checked_commit"],
        }
        # a section's lists depend on both texts, so they are read again: the lists an
        # older build wrote can be equal where the texts are not
        if kind in ("members", "columns") and (
            not r["members_before"] or r["symbol_kind"] == "section"
        ):
            # the re-hash keeps the row's newest change
            lists = await subject._member_lists(
                r,
                (at, bp, base.qualified_name),
                (read_at, read_path, checked.qualified_name),
                newest=True,
            )
            fields["members_before"], fields["members_now"] = lists
    else:
        # no change to show: a rename read as a change under other rules lists no members
        # either, and stays flagged from the commit it was first flagged at
        stale = shown in STALE_SHOWN
        fields |= {
            "change_kind": "",
            "last_change_commit": (r["last_change_commit"] or r["checked_commit"]) if stale else "",
            "members_before": [],
            "members_now": [],
        }
    return fields
