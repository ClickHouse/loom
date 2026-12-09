"""What a run was served, as it was then, beside what each item says now.

`run.reliance` lists the revisions a run's read receipts name. With `include_content`
this module reads the text of each from where it is retained: a memory version from
the version history, a document's passages from the stored chunks of the ingestion,
a skill's revision from its rows. A receipt holds identifiers and a hash, never text,
so every text comes from a history under that history's own removal rules:

- memory: the head check, the erasure fence, the label check and the refusal probe of
  a read by key at an exact version (`server.memory.app.past_time.read_versions`);
- documents: the rules of a document read at a past time
  (`server.knowledge.app.past_time.passages_as_served`);
- skills: the rules of a skill read at a past time
  (`server.identity.app.skills.revisions_as_served`).

A revision those rules hide answers `match: "none"`, as one the history never held.
Nothing is written: no touch, no recall count, no usage credit and no receipt.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.past_time import (
    Coverage,
    Gap,
    Instants,
    Kind,
    KindCoverage,
    bound_time,
    build_coverage,
    kind_coverage,
    record_bound_ns,
)
from server.identity.app.request_scope import request_scope
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, SKILL
from server.tasks.api.models_run import (
    RunRelianceNow,
    RunReliancePassage,
    RunRelianceRevision,
    RunRelianceServed,
)
from server.tasks.domain.reliance import (
    Held,
    Match,
    Reliance,
    Resolved,
    Revision,
    resolve,
    unrecorded,
)
from server.tasks.store import runs as runs_store

# not a setting: the items one answer with content holds; more sets `truncated`, and
# `keys` reaches the rest
CONTENT_ITEMS = 200

_ItemId = tuple[str, str]


@dataclass
class Content:
    """The content of one answer's items, and what its coverage counts."""

    # By (kind, key): one entry a revision, in the item's order.
    revisions: dict[_ItemId, list[RunRelianceRevision]] = field(default_factory=dict)
    now: dict[_ItemId, RunRelianceNow] = field(default_factory=dict)
    # Revisions with `match: "none"`, by kind; a key past the memory retention window
    # is counted apart.
    not_recorded: dict[str, int] = field(default_factory=dict)
    retention_window: int = 0
    # A memory revision matched by the nearest version.
    nearest: bool = False
    pending: bool = False
    cut: bool = False

    def none(self, kind: str) -> RunRelianceRevision:
        self.not_recorded[kind] = self.not_recorded.get(kind, 0) + 1
        return RunRelianceRevision(match="none")


def _versions(revision: Revision) -> list[str]:
    return [str(v) for v in revision.versions]


def _stamped(revision: Revision, match: Match, served: RunRelianceServed) -> RunRelianceRevision:
    return RunRelianceRevision(
        versions=_versions(revision), past_time=revision.past_time, match=match, served=served
    )


def _unmatched(revision: Revision, content: Content, kind: str) -> RunRelianceRevision:
    return content.none(kind).model_copy(
        update={"versions": _versions(revision), "past_time": revision.past_time}
    )


# ------------------------------------------------------------------------- memory


def _expired(at: datetime | None, now: datetime) -> bool:
    return at is not None and as_aware_utc(at) <= now


async def _memory(
    org: str, namespace: str, items: Sequence[Reliance], content: Content, started_s: int
) -> None:
    """The memory items: each revision resolved on the key's ladder (`resolve`), then
    read as a read by key of that exact version reads it."""
    import server.memory.store as memory_repo
    from server.memory.app import past_time
    from server.memory.store.past_time import KeyId

    ladder, cut = await past_time.version_ladder(org, namespace, [item.key for item in items])
    content.cut = content.cut or cut
    resolved: dict[_ItemId, list[Resolved]] = {}
    # The identity each item's `now` is judged under: that of its newest matched
    # revision, else the one identity that holds the key.
    identity: dict[str, KeyId] = {}
    asked: list[tuple[KeyId, int]] = []
    for item in items:
        held = [Held(key_id[:3], version, sha) for key_id, version, sha in ladder.get(item.key, [])]
        matches = [resolve(revision, held) for revision in item.revisions]
        resolved[(MEMORY, item.key)] = matches
        found = [(*m.held.identity, item.key) for m in matches if m.held is not None]
        holders = {h.identity for h in held}
        if found:
            identity[item.key] = found[0]
        elif len(holders) == 1:
            identity[item.key] = (*next(iter(holders)), item.key)
            asked.append((identity[item.key], 0))
        asked += [((*m.held.identity, item.key), m.held.version) for m in matches if m.held]
    read = await past_time.read_versions(org, namespace, asked, started_s=started_s, admitted=True)
    now = utc_now()
    # The items whose text changed since, by the identity their head is read under.
    changed: dict[tuple[str, str, str], list[str]] = {}
    for item in items:
        item_id = (MEMORY, item.key)
        out: list[RunRelianceRevision] = []
        newest_since: str | None = None
        for revision, match in zip(item.revisions, resolved[item_id], strict=True):
            target = (
                None
                if match.held is None
                else ((*match.held.identity, item.key), match.held.version)
            )
            answer = None if target is None else read.answers[target]
            if answer is None or target is None or not answer.found or answer.row is None:
                if answer is not None and answer.verdict == "not_retained":
                    content.retention_window += 1
                    out.append(
                        RunRelianceRevision(
                            versions=_versions(revision), past_time=revision.past_time, match="none"
                        )
                    )
                else:
                    content.pending = content.pending or (
                        answer is not None and answer.verdict == "pending"
                    )
                    out.append(_unmatched(revision, content, "memory"))
                continue
            key_id, row = target[0], answer.row
            head = read.heads.get(key_id)
            live = (
                head is not None
                and head.tombstoned_at is None
                and not _expired(head.expires_at, now)
            )
            since = answer.since if live else "deleted"
            newest_since = newest_since or since
            redacted = answer.verdict == "redacted"
            bounds = read.bounds.get(key_id)
            above = [v for k, v, _ in ladder[item.key] if k == key_id and v > row.version]
            content.nearest = content.nearest or match.match == "nearest_version"
            out.append(
                _stamped(
                    revision,
                    match.match,
                    RunRelianceServed(
                        value=row.value if answer.serves_value and not answer.high else None,
                        withheld="high" if answer.high else "refused" if answer.refused else "",
                        redacted_at=(
                            row.redacted_at or (bounds.anonymized_at if bounds else None)
                            if redacted
                            else None
                        ),
                        redaction_reason=(
                            str(row.redaction_reason or ANONYMIZED_REASON) if redacted else ""
                        ),
                        version=str(row.version),
                        recorded_at=bound_time(row.version),
                        actor=row.actor,
                        source_class=row.source_class,
                        status=row.status,
                        valid_from=answer.decision.valid_from,
                        valid_to=row.valid_to,
                        valid_basis=answer.decision.valid_basis,
                        since=since,
                        superseded_at=bound_time(min(above)) if above else None,
                    ),
                )
            )
        content.revisions[item_id] = out
        holder = identity.get(item.key)
        answers = [a for (k, _), a in read.answers.items() if k == holder]
        head = None if holder is None else read.heads.get(holder)
        hidden = any(a.dropped or a.verdict == "not_retained" for a in answers)
        if (
            holder is None
            or head is None
            or hidden
            or head.tombstoned_at is not None
            or _expired(head.expires_at, now)
        ):
            content.now[item_id] = RunRelianceNow()
            continue
        high = any(a.high for a in answers)
        content.now[item_id] = RunRelianceNow(
            found=True,
            version=str(head.version),
            recorded_at=bound_time(head.version),
            withheld="high" if high else "",
        )
        if newest_since == "changed" and not high:
            changed.setdefault(holder[:3], []).append(item.key)
    # Today's text of the items that changed, as a bulk read by key reads it.
    for (agent, user_id, session_id), keys in changed.items():
        rows = await memory_repo.get_many_by_keys(
            memory_repo.Identity(
                org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id
            ),
            keys,
            scope=request_scope(),
        )
        for row in rows:
            was = content.now[(MEMORY, row.memory_key)]
            if row.sensitivity == "high":
                content.now[(MEMORY, row.memory_key)] = was.model_copy(update={"withheld": "high"})
            elif str(row.version) == was.version:
                content.now[(MEMORY, row.memory_key)] = was.model_copy(update={"value": row.value})


# ---------------------------------------------------------------------- documents


async def _documents(
    org: str,
    namespace: str,
    items: Sequence[Reliance],
    content: Content,
    label: runs_store.ReceiptLabel,
    ch: Any,
) -> None:
    """The document items: the passages the receipts name, as their ingestions hold
    them now. A receipt of the whole document answers a pointer and no text."""
    from server.knowledge.app import past_time

    named, cut = await runs_store.receipted_passages(
        ch, org, namespace, label, [item.key for item in items]
    )
    content.cut = content.cut or cut
    read = await past_time.passages_as_served(
        org, namespace, {uri: [(v, idx) for _, v, idx in triples] for uri, triples in named.items()}
    )
    for item in items:
        uri, item_id = item.key, (DOCUMENT, item.key)
        live = read.live.get(uri)
        out: list[RunRelianceRevision] = []
        for revision in item.revisions:
            number = max(revision.versions, default=0)
            mine = [(v, idx) for r, v, idx in named.get(uri, []) if r == number]
            passages = [
                RunReliancePassage(chunk_idx=idx, text=read.text[(uri, v, idx)])
                for v, idx in mine
                if (uri, v, idx) in read.text
            ]
            stored = [v for v, _ in mine if (uri, v) in read.stored]
            whole = any(idx < 0 and (uri, v) in read.stored for v, idx in mine)
            if not stored or not (passages or whole):
                out.append(_unmatched(revision, content, "documents"))
                continue
            ingestion = max(stored)
            out.append(
                _stamped(
                    revision,
                    "version",
                    RunRelianceServed(
                        passages=passages,
                        whole_document=whole,
                        version=str(number),
                        recorded_at=bound_time(ingestion),
                        since=(
                            "deleted"
                            if live is None
                            else "current"
                            if live[1] == ingestion
                            else "changed"
                        ),
                        superseded_at=(
                            as_aware_utc(retired)
                            if (retired := read.retired.get((uri, ingestion)))
                            else None
                        ),
                    ),
                )
            )
        content.revisions[item_id] = out
        content.now[item_id] = (
            RunRelianceNow()
            if live is None
            else RunRelianceNow(found=True, version=str(live[0]), recorded_at=bound_time(live[1]))
        )


# ------------------------------------------------------------------------- skills


async def _skills(org: str, namespace: str, items: Sequence[Reliance], content: Content) -> None:
    """The skill items: each revision the receipts name, as the skill's rows hold it."""
    from server.identity.app.skills import revisions_as_served

    for item in items:
        item_id = (SKILL, item.key)
        asked = [(max(r.versions, default=0), r.sha256) for r in item.revisions]
        read = await revisions_as_served(org, namespace, item.key, asked)
        out: list[RunRelianceRevision] = []
        for revision, named in zip(item.revisions, asked, strict=True):
            found = read.revisions.get(named)
            if found is None:
                out.append(_unmatched(revision, content, "skills"))
                continue
            out.append(
                _stamped(
                    revision,
                    found.match,
                    RunRelianceServed(
                        value=found.content,
                        version=str(named[0]),
                        recorded_at=found.recorded_at,
                        since=found.since,
                    ),
                )
            )
        content.revisions[item_id] = out
        content.now[item_id] = (
            RunRelianceNow()
            if read.now is None
            else RunRelianceNow(
                found=True,
                version=str(read.now[0]),
                recorded_at=read.now[1],
                value=read.now_content,
            )
        )


async def read_content(
    org: str,
    namespace: str,
    items: Sequence[Reliance],
    label: runs_store.ReceiptLabel,
    ch: Any,
    *,
    started_s: int,
) -> Content:
    """The content of `items`, which are of `namespace`: each revision's `match` and
    `served`, and each item's `now`. An item the receipts hold no revision of has no
    content. A store, a ledger or a probe that fails fails the request."""
    content = Content()
    by_kind: dict[str, list[Reliance]] = {MEMORY: [], DOCUMENT: [], SKILL: []}
    for item in items:
        if item.revisions and item.kind in by_kind:
            by_kind[item.kind].append(item)
    with query_tag("run.reliance.content"):
        if by_kind[MEMORY]:
            await _memory(org, namespace, by_kind[MEMORY], content, started_s)
        if by_kind[DOCUMENT]:
            await _documents(org, namespace, by_kind[DOCUMENT], content, label, ch)
        if by_kind[SKILL]:
            await _skills(org, namespace, by_kind[SKILL], content)
    return content


# ----------------------------------------------------------------------- coverage


def _now_instants() -> Instants:
    return Instants("record", record_bound_ns(utc_now()), record_defaulted=True)


def reliance_coverage(
    namespace: str,
    items: Sequence[Reliance],
    *,
    kept: bool,
    truncated: bool,
    content: Content | None,
) -> Coverage:
    """The block of a `run.reliance` answer: receipts at `identified`, and every reason
    the list may be incomplete. `kept` is false when the namespace holds no receipt as
    old as the run's start: its receipts may never have been kept. An answer with no
    served item, or with reported items the record does not hold, lists `not_recorded`,
    so it is never complete. With `content`, the kinds read and what they left out."""
    gaps: list[Gap] = []
    if not kept:
        gaps.append(Gap(kind="receipts", reason="before_retained_history"))
    reported_alone = unrecorded(items)
    if reported_alone:
        gaps.append(Gap(kind="receipts", reason="not_recorded", count=reported_alone))
    elif not items:
        gaps.append(Gap(kind="receipts", reason="not_recorded"))
    if truncated:
        gaps.append(Gap(kind="receipts", reason="cut"))
    kinds = [kind_coverage("receipts")]
    todays = ["access"]
    if content is not None:
        memory = kind_coverage("memory")
        if content.nearest:
            memory = KindCoverage(
                kind="memory",
                level="identified",
                reason="a revision is answered by the nearest retained version",
            )
        kinds += [memory, kind_coverage("documents"), kind_coverage("skills")]
        todays = ["access", "title", "tags"]
        if content.retention_window:
            gaps.append(
                Gap(kind="memory", reason="retention_window", count=content.retention_window)
            )
        read_kinds: tuple[Kind, ...] = ("memory", "documents", "skills")
        gaps += [
            Gap(kind=kind, reason="not_recorded", count=content.not_recorded[kind])
            for kind in read_kinds
            if content.not_recorded.get(kind)
        ]
        if content.pending:
            gaps.append(Gap(kind="memory", reason="pending"))
        if content.cut:
            gaps.append(Gap(kind="memory", reason="cut"))
    return build_coverage(
        _now_instants(),
        namespace=namespace,
        kinds=kinds,
        gaps=gaps,
        todays=todays,
        retention_days=None,
        gap_phrases={"not_recorded": "a read left no receipt, or its revision is not retained"},
    )


def served_runs_coverage(namespace: str, *, cut: bool) -> Coverage:
    """The block of a `run.list` by served item: receipts at `identified`, and `cut`
    when the item's receipts name more runs than the list keeps."""
    return build_coverage(
        _now_instants(),
        namespace=namespace,
        kinds=[kind_coverage("receipts")],
        gaps=[Gap(kind="receipts", reason="cut")] if cut else [],
        todays=["access"],
        retention_days=None,
    )
