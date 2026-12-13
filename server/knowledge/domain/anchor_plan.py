"""The merge of a document's stored anchor rows with what its new revision declares.

`to_resolve` says which declarations need the code index; `plan` merges what resolution
found with the stored rows. A declaration in a section whose text did not change keeps
its row untouched, whoever writes: its follow state and its marks stay, as does a row
resolved in a scope repository the writer cannot read. A changed section re-anchors
its rows at the head, a removed declaration or section tombstones them, and each
decision carries its cause for the marks that follow.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, TypedDict

from server.knowledge.domain.anchor_rows import (
    AnchorRow,
    anchor_row,
    full_key,
    tombstones,
    version_after,
    version_ns,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, changed_keys

RemovalCause = Literal["declaration_removed", "section_removed", "context_changed"]
ReanchorCause = Literal["section_changed", "context_changed", "declaration_changed"]

# What resolution decides about a row; a stored row with the same place and all of these
# equal is the same anchor.
_RESOLUTION = (
    "repo_id",
    "resolvable",
    "reason",
    "state",
    "tracks",
    "cited_names",
    "channel",
    "declared_in",
    "kind",
    "declared",
    "glob_class",
    "glob_key",
    "glob_re2",
    "glob_rank",
    "def_kind",
    "start_line",
    "end_line",
)
_PLACE = ("code_namespace", "path", "qualified_name")
# carried from the stored row of the same anchor: its mark and whether it is muted
_CARRIED = ("mark_id", "muted_at", "muted_by")


@dataclass(frozen=True)
class Wanted:
    """One anchor key the text declares now."""

    anchor_key: str
    section_key: str
    channel: str
    kind: str
    declared: str


class AnchorRowIn(TypedDict):
    """What resolution decided about one anchor."""

    anchor_key: str
    section_key: str
    section_path: list[str]
    section_sha256: str
    channel: str
    declared_in: str
    kind: str
    declared: str
    repo_id: str
    code_namespace: str
    path: str
    qualified_name: str
    start_line: int
    end_line: int
    state: str
    reason: str
    resolvable: int
    tracks: int
    cited_names: list[str]
    glob_class: str
    glob_key: str
    glob_re2: str
    glob_rank: int
    def_kind: str
    head: str  # the indexed head resolution read; '' when none


@dataclass(frozen=True)
class PlanInput:
    identity: Mapping[str, str]  # org, namespace, source_uri, agent, user_id, session_id, actor
    sections: Sequence[DocSection]
    previous_hashes: Mapping[str, str]  # section key -> text hash of the previous record
    previous_scope: tuple[str, ...] | None  # the previous record's repo ids; None: no record
    scope: tuple[str, ...]
    text_changed: bool  # the text differs from the previous record's
    rules_changed: bool  # the rules differ from the previous record's (a first index)
    wanted: Sequence[Wanted]
    stored: Sequence[AnchorRow]  # the document's rows, tombstones included
    anchor_commit: Mapping[str, str]  # code namespace -> the commit re-anchored rows take
    unread: frozenset[str]  # code namespaces of scope repositories the writer cannot read


@dataclass(frozen=True)
class Resolve:
    """The declarations to resolve on the index."""

    explicit: tuple[Wanted, ...]


@dataclass(frozen=True)
class AnchorPlan:
    rows: tuple[AnchorRow, ...]  # everything one insert writes: new rows, versions, tombstones
    removed: tuple[tuple[AnchorRow, RemovalCause], ...]  # stored rows no longer declared
    reanchored: tuple[tuple[AnchorRow, AnchorRow, ReanchorCause], ...]  # (stored, new)
    live: tuple[AnchorRow, ...]  # every live row after the insert, rewritten or not
    changed_sections: frozenset[str]


def _changed(inp: PlanInput) -> frozenset[str]:
    """Sections whose text hash moved, and sections the previous record did not have."""
    new = {s.key for s in inp.sections if s.key not in inp.previous_hashes}
    return frozenset(changed_keys(inp.previous_hashes, inp.sections) | new)


def _never_resolved(row: AnchorRow) -> bool:
    return row["qualified_name"] == "*" or not row["anchored_commit"]


def to_resolve(inp: PlanInput) -> Resolve:
    """The declarations that need the index: new ones, all of them when the scope
    changed, those of a changed section, a document-level container whose sections
    changed (it follows the names they cite), refused ones (this writer may read their
    repository), and, on a text write or once the rules changed, those never resolved
    (a repository's first index resolves what waited for it). Otherwise a metadata
    write in an unchanged scope under the same rules resolves nothing. A row resolved
    in a scope repository the writer cannot read is never resolved again by them: they
    cannot see whether it still holds, so it is kept as it is."""
    live = {r["anchor_key"]: r for r in inp.stored if r["tombstoned_at"] is None}
    changed = _changed(inp)
    context = inp.previous_scope != inp.scope

    def needs(w: Wanted) -> bool:
        p = live.get(w.anchor_key)
        if p is not None and p["resolvable"] == 1 and p["code_namespace"] in inp.unread:
            return False
        if p is None or context or w.section_key in changed or p["resolvable"] == 0:
            return True
        if w.section_key == DOCUMENT_KEY and p["def_kind"] == "container" and changed:
            return True
        return (inp.text_changed or inp.rules_changed) and _never_resolved(p)

    return Resolve(tuple(w for w in inp.wanted if needs(w)))


class _Merge:
    """The rows `plan` decides, gathered in one pass."""

    def __init__(self, inp: PlanInput, at: datetime) -> None:
        self.inp = inp
        self.at = at
        self.actor = inp.identity["actor"]  # the act that writes every version of the plan
        self.changed = _changed(inp)
        self.context = inp.previous_scope != inp.scope
        self.live = {r["anchor_key"]: r for r in inp.stored if r["tombstoned_at"] is None}
        self.dead = {full_key(r): r for r in inp.stored if r["tombstoned_at"] is not None}
        self.paths = {s.key: list(s.path) for s in inp.sections}
        self.rows: list[AnchorRow] = []
        self.removed: list[tuple[AnchorRow, RemovalCause]] = []
        self.reanchored: list[tuple[AnchorRow, AnchorRow, ReanchorCause]] = []
        self.final: list[AnchorRow] = []

    def cause(self, section_key: str) -> ReanchorCause:
        if section_key in self.changed:
            return "section_changed"
        return "context_changed" if self.context else "declaration_changed"

    def commit(self, r: AnchorRowIn) -> str:
        return self.inp.anchor_commit.get(r["code_namespace"], r["head"])

    def resolved_row(self, r: AnchorRowIn, p: AnchorRow | None, version: int) -> AnchorRow:
        """The row `r` becomes, anchored at the head where it was found."""
        commit = self.commit(r)
        fresh = r["state"] == "fresh"
        fields: dict[str, Any] = {k: v for k, v in r.items() if k != "head"}
        if p is not None:
            fields |= {k: p.get(k) for k in _CARRIED}
        return anchor_row(
            self.inp.identity,
            version=version,
            **fields,
            checked_commit=commit,
            checked_path=r["path"],
            anchored_commit=commit if fresh else (p["anchored_commit"] if p else ""),
            anchored_path=r["path"] if fresh else (p["anchored_path"] if p else ""),
            anchored_name=r["qualified_name"] if fresh else (p["anchored_name"] if p else ""),
            checked_at=self.at,
        )

    def insert(self, r: AnchorRowIn, p: AnchorRow | None) -> AnchorRow:
        """A row at a key that holds no live row, past any tombstone of that key."""
        dead = self.dead.get(full_key({**self.inp.identity, **r}))
        version = version_after(dead["version"], self.at) if dead else version_ns(self.at)
        row = self.resolved_row(r, p, version)
        self.rows.append(row)
        self.final.append(row)
        return row

    def merge(self, r: AnchorRowIn) -> None:
        p = self.live.get(r["anchor_key"])
        if p is None:
            self.insert(r, None)
            return
        if all(p[k] == r[k] for k in _PLACE):  # type: ignore[literal-required]
            self.same_place(r, p)
        elif self.still_cited(r, p):
            self.lost(r, p)
        else:
            self.rows.extend(tombstones([p], self.at, actor=self.actor))
            self.reanchored.append((p, self.insert(r, p), self.cause(r["section_key"])))

    def still_cited(self, r: AnchorRowIn, p: AnchorRow) -> bool:
        """Whether `p` was followed once and its changed section still declares it, while
        the definition is gone or no longer one."""
        return (
            r["section_key"] in self.changed
            and p["qualified_name"] != "*"
            and r["resolvable"] == 1
            and r["reason"] in ("not_found", "ambiguous")
        )

    def same_place(self, r: AnchorRowIn, p: AnchorRow) -> None:
        equal = all(p[k] == r[k] for k in _RESOLUTION)  # type: ignore[literal-required]
        if r["section_key"] in self.changed or not equal:
            row = self.resolved_row(r, p, version_after(p["version"], self.at))
            self.rows.append(row)
            self.final.append(row)
            self.reanchored.append((p, row, self.cause(r["section_key"])))
        else:
            self.keep(p, r["section_path"], r["section_sha256"])

    def lost(self, r: AnchorRowIn, p: AnchorRow) -> None:
        """A followed anchor the changed section still declares, now with no definition:
        it keeps its place and follow state, and says what is wrong. Its commit is its own
        repository's: `r` may sit in another one, or in none."""
        commit = self.inp.anchor_commit.get(p["code_namespace"], p["checked_commit"])
        fields: dict[str, Any] = {
            "section_path": r["section_path"],
            "section_sha256": r["section_sha256"],
            "checked_commit": commit,
            "reason": r["reason"],
            "checked_at": self.at,
            "actor": self.actor,
        }
        if p["muted_at"] is None:
            ambiguous = r["reason"] == "ambiguous"
            fields["state"] = "unresolved" if ambiguous else "missing"
            fields["changed_since"] = "" if ambiguous else commit
        row = anchor_row(p, version=version_after(p["version"], self.at), **fields)
        self.rows.append(row)
        self.final.append(row)
        self.reanchored.append((p, row, "section_changed"))

    def keep(self, p: AnchorRow, section_path: list[str], section_sha256: str) -> None:
        """A row left as it is; a renamed heading versions only its section path."""
        if p["section_path"] == section_path and p["section_sha256"] == section_sha256:
            self.final.append(p)
            return
        row = anchor_row(
            p,
            version=version_after(p["version"], self.at),
            actor=self.actor,
            section_path=section_path,
            section_sha256=section_sha256,
        )
        self.rows.append(row)
        self.final.append(row)

    def removal(self, p: AnchorRow) -> RemovalCause:
        if p["section_key"] != DOCUMENT_KEY and p["section_key"] not in self.paths:
            return "section_removed"
        return "context_changed" if self.context else "declaration_removed"


def plan(inp: PlanInput, resolved: Sequence[AnchorRowIn], *, at: datetime) -> AnchorPlan:
    """The rows one insert writes for the new revision. `resolved` holds a row for every
    declaration `to_resolve` named. Declarations not resolved again keep their rows (a
    heading rename versions only the section path); stored rows no longer declared are
    tombstoned with their cause."""
    m = _Merge(inp, at)
    section_hashes = {s.key: s.text_hash for s in inp.sections}
    for r in resolved:
        m.merge(r)
    resolved_keys = {r["anchor_key"] for r in resolved}
    wanted = {w.anchor_key: w for w in inp.wanted}
    for key, p in m.live.items():
        if key in resolved_keys:
            continue
        w = wanted.get(key)
        if w is None:
            cause = m.removal(p)
            m.rows.extend(tombstones([p], at, actor=m.actor))
            m.removed.append((p, cause))
        else:
            path = m.paths.get(w.section_key, [])
            m.keep(p, path, section_hashes.get(w.section_key, ""))
    return AnchorPlan(
        tuple(m.rows), tuple(m.removed), tuple(m.reanchored), tuple(m.final), m.changed
    )
