"""Confirm (FR-12c): a person or an agent says a marked section still holds after the
change of its code, and the section's mark closes `confirmed`.

`plan_confirm` runs under the document's claim, before any write of the call, and reads
only: it refuses an agent without a note, an address that names no single section, a
`seen_commit` that is no commit, and a caller who cannot read a repository of a mark it
names (403 naming none, 503 when the grant could not be read). When the code of any
listed mark changed again since the commit its entry names, the plan is a conflict and
nothing of the call is written: those entries answer `conflict`, and the others whose
mark would have closed answer `skipped`. Otherwise each listed mark closes with the
note, and its anchors are settled: one whose code moved or changed is anchored again
where the code is now, one whose code is missing or no longer resolves is muted (until
its declaration changes, which makes a new anchor). `apply` writes marks, then anchors,
in one wave.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

from server.auth.authz import Role, row_reach
from server.core.ch import sequential_reads
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.app import mark_refs
from server.knowledge.app.mark_writes import MarkWrites, WavePlan, write_wave
from server.knowledge.domain import hidden_text, marks
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, version_after
from server.knowledge.domain.mark_notes import refusal_text
from server.knowledge.domain.marks import ClientChannel, Close, Mark, open_parts
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, from_record, keyed
from server.knowledge.domain.sections import resolve_address as resolve_section
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentRow

_SEEN = re.compile(r"[0-9a-fA-F]{7,40}")
_MUTED_STATES = frozenset({"missing", "unresolved"})


@dataclass(frozen=True)
class ConfirmEntry:
    index: int
    section: str
    seen_commit: str


@dataclass(frozen=True)
class ConfirmResult:
    """What one entry did, in the order sent."""

    index: int
    section: str
    mark_id: str
    result: Literal["cleared", "conflict", "skipped", "not_open"]
    latest_commit: str = ""
    state: str = ""


@dataclass(frozen=True)
class ConfirmPlan:
    """What a confirm writes: nothing on a conflict."""

    results: list[ConfirmResult]
    conflict: bool
    marks: MarkWrites = field(default_factory=MarkWrites)
    anchors: list[AnchorRow] = field(default_factory=list)
    cleared: list[MarkRef] = field(default_factory=list)  # the marks it closes
    still_open: list[MarkRef] = field(default_factory=list)  # the document's marks left open
    moved_on: str = ""  # on a conflict: the first conflicting entry's sentence


async def _sections(doc: DocumentRow) -> list[DocSection]:
    """The keyed sections of the live revision: its parse record's when that is current,
    else the text keyed from the record (the one rule a parse keys by)."""
    with sequential_reads():
        rec = (await document_parses.records(doc.org, doc.namespace, [doc.source_uri])).get(
            doc.source_uri
        )
    held = from_record(rec["sections"]) if rec is not None else []
    if document_parses.is_current(rec, content_sha256=doc.content_sha256, version=doc.version):
        return held
    shape = hidden_text.blank_ranges(doc.content, hidden_text.row_ranges(doc))
    return keyed(doc.source_uri, doc.content, held, shape=shape)


def _keys(
    doc: DocumentRow, entries: Sequence[ConfirmEntry], sections: Sequence[DocSection]
) -> list[str]:
    """The section key each entry names ('' for the document level); 422 for an address
    no single section has and for a `seen_commit` that is no commit, in entry order."""
    out: list[str] = []
    for e in entries:
        key = DOCUMENT_KEY
        if e.section:
            found = resolve_section(e.section, sections)
            if found is None:
                text = refusal_text(
                    "confirm_section_unknown", index=e.index, uri=doc.source_uri, section=e.section
                )
                raise ValidationError(text, reason="section_unknown", index=e.index)
            key = found.key
        if not _SEEN.fullmatch(e.seen_commit.strip()):
            text = refusal_text("confirm_seen_commit_required", index=e.index)
            raise ValidationError(text, reason="seen_commit_required", index=e.index)
        out.append(key)
    return out


async def _require_readers(org: str, listed: Sequence[Mark]) -> None:
    """403 `cannot_read_change` unless the caller reads every repository of the open parts
    of `listed`, naming none (an unknown repository answers as an unreadable one); 503
    when a grant could not be read."""
    cnss = sorted({p["code_namespace"] for m in listed for p in open_parts(m)})
    for cns in cnss:
        reach = await row_reach(org, cns, Role.VIEWER) if cns else False
        if reach is None:
            raise BackendUnavailableError("the grants of a repository could not be read")
        if not reach:
            raise AuthInsufficientError(
                refusal_text("cannot_read_change"), reason="cannot_read_change"
            )


def _result(e: ConfirmEntry, mark: Mark | None) -> ConfirmResult:
    if mark is None:
        return ConfirmResult(e.index, e.section, "", "not_open")
    state = marks.worst_state(mark)
    if latest := marks.confirm_conflict(mark, e.seen_commit):
        return ConfirmResult(e.index, e.section, mark.mark_id, "conflict", latest, state)
    return ConfirmResult(e.index, e.section, mark.mark_id, "cleared", "", state)


def _skipped(results: Sequence[ConfirmResult]) -> list[ConfirmResult]:
    """`results` of a conflicting plan, which writes nothing: an entry that would have
    cleared answers `skipped`."""
    return [replace(r, result="skipped") if r.result == "cleared" else r for r in results]


def settled_anchor(a: AnchorRow, *, actor: str, at: datetime) -> AnchorRow | None:
    """`a` once its section is confirmed: muted when its code is missing or no longer
    resolves, else anchored where the code is now (fresh, its baseline owed to nothing);
    None when `a` already holds that."""
    fields: dict[str, Any]
    if a["state"] in _MUTED_STATES:
        if a["muted_at"] is not None and not a["mark_id"]:
            return None
        fields = {"muted_at": at, "muted_by": actor, "mark_id": ""}
    else:
        fields = {
            "anchored_commit": a["checked_commit"],
            "anchored_path": a["path"],
            "anchored_name": a["qualified_name"],
            "anchored_hash": a["checked_hash"],
            "body_hash": a["checked_hash"],
            "sig_hash": a["checked_sig_hash"],
            "doc_blind_hash": a["checked_doc_blind_hash"],
            "own_hash": a["checked_own_hash"],
            "baseline_commit": "",
            "baseline_path": "",
            "baseline_name": "",
            "state": "fresh",
            "changed_since": "",
            "change_kind": "",
            "mark_id": "",
        }
        held: Mapping[str, Any] = a
        if all(held[k] == v for k, v in fields.items()):
            return None
    return anchor_row(a, version=version_after(a["version"], at), **fields)


async def _settled_anchors(
    doc: DocumentRow, closing: Sequence[Mark], *, actor: str, at: datetime
) -> list[AnchorRow]:
    """The new versions of the document's live anchors that `closing`'s open parts name."""
    parts = [p for m in closing for p in open_parts(m)]
    if not parts:
        return []
    keys = {p["key"] for p in parts}
    cnss = sorted({p["code_namespace"] for p in parts} | {""})
    with sequential_reads():
        found = await document_anchors.for_documents(
            doc.org, doc.namespace, [doc.source_uri], code_namespaces=cnss, with_tombstones=False
        )
    rows = [r for r in found.get(doc.source_uri, []) if r["anchor_key"] in keys]
    return [a for r in rows if (a := settled_anchor(r, actor=actor, at=at)) is not None]


async def plan_confirm(
    doc: DocumentRow,
    entries: Sequence[ConfirmEntry],
    *,
    note: str,
    actor: str,
    channel: ClientChannel,
    at: datetime,
) -> ConfirmPlan:
    """What confirming `entries` of the live `doc` as `actor` through `channel` writes,
    read under the document's claim; raises before anything is written (module doc)."""
    kind = marks.actor_kind(actor)
    if kind != "person" and not note.strip():
        raise ValidationError(refusal_text("confirm_note_required"), reason="note_required")
    sections = await _sections(doc)
    keys = _keys(doc, entries, sections)
    with sequential_reads():
        found = await document_marks.open_of_documents(doc.org, [(doc.namespace, doc.source_uri)])
    held = found.get((doc.namespace, doc.source_uri), [])
    by_key = {m.section_key: m for m in held if m.cause == "code"}
    listed = {by_key[k].mark_id: by_key[k] for k in keys if k in by_key}
    await _require_readers(doc.org, list(listed.values()))
    results = [_result(e, by_key.get(k)) for e, k in zip(entries, keys, strict=True)]
    first = next((r for r in results if r.result == "conflict"), None)
    if first is not None:
        _, still = mark_refs.settled(held, (), sections)
        # the document level is named by its address
        section = first.section or doc.source_uri
        moved_on = refusal_text(
            "confirm_moved_on", section=section, commit=first.latest_commit[:12]
        )
        return ConfirmPlan(_skipped(results), True, still_open=still, moved_on=moved_on)
    close = Close(
        how="confirmed", by=actor, by_kind=kind, channel=channel, at=at, note=note.strip()
    )
    changes: list[tuple[Mark, Mark]] = []
    for m in listed.values():
        after = marks.close_parts(m, {p["key"] for p in open_parts(m)}, close)
        if after is not None:
            changes.append((m, after))
    writes = MarkWrites()
    identity = DocIdentity(doc.agent, doc.user_id, doc.session_id)
    for before, after in changes:
        writes.add(doc.org, identity, before=before, after=after, actor=actor)
    anchors = await _settled_anchors(doc, [b for b, _ in changes], actor=actor, at=at)
    cleared, still = mark_refs.settled(held, changes, sections)
    return ConfirmPlan(results, False, writes, anchors, cleared, still)


async def apply(p: ConfirmPlan | None) -> None:
    """Write `p` (None: the call confirms nothing) under the document's claim: marks, then
    anchors with the write stamps of their repositories."""
    if p is None or p.conflict or not (p.marks or p.anchors):
        return
    touched = {(a["org"], a["code_namespace"]) for a in p.anchors if a["code_namespace"]}
    await write_wave(WavePlan(marks=p.marks, anchors=p.anchors, touched=touched))
