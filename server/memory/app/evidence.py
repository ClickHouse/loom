"""Evidence-first provenance: store the raw source material behind a belief
and link the two. Append-only so write paths need no second transaction."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import naming
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.ch_writes import batched_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_text as _sha256_text
from server.memory.domain.labels import LabelIds, holds_kept, stands_for
from server.memory.store import apart_turns
from server.memory.store.reads import heads_of_ids_for_write, memory_rows_by_identity_keys
from server.memory.store.rows import IdentityKey


@dataclass(frozen=True)
class EvidenceInput:
    org: str
    namespace: str
    agent: str
    user_id: str = "-"
    session_id: str = "-"
    run_id: str = "-"
    source_type: str = "message"
    role: str = ""
    actor: str = ""
    content: str = ""
    source_resource_id: str = ""
    observed_at: datetime | None = None
    metadata: dict[str, Any] | None = None
    # Whom the turn belongs to (`session_owner()`), which session reach compares; '' is nobody's.
    writer: str = ""
    # How the turn entered Loom (`provenance.SOURCE_CLASSES`): the class its request's
    # write takes, which a read fences the turn by; '' names none and reads as copied.
    source_class: str = ""


@dataclass(frozen=True)
class EvidenceRow:
    evidence_id: str
    content_sha256: str


async def write_evidence_rows(
    evidence: list[EvidenceInput],
    *,
    ch: Any | None = None,
) -> list[EvidenceRow]:
    """Persist raw evidence rows and return their stable IDs.

    IDs are generated per row instead of using the content hash as the primary
    key because the same text can appear in different sessions and still be
    distinct evidence for erasure/audit purposes.
    """

    if not evidence:
        return []
    ch = ch or get_client()
    now = naive_utc_now()
    rows: list[dict[str, Any]] = []
    out: list[EvidenceRow] = []
    for item in evidence:
        evidence_id = str(uuid.uuid4())
        content = str(item.content or "")
        content_sha = _sha256_text(content)
        metadata_json = json.dumps(item.metadata or {}, sort_keys=True, default=str)
        rows.append(
            {
                "evidence_id": evidence_id,
                "org": item.org,
                "namespace": item.namespace,
                "agent": item.agent,
                "user_id": item.user_id,
                "session_id": item.session_id,
                "run_id": item.run_id,
                "source_type": item.source_type,
                "role": item.role,
                "actor": item.actor,
                "content": content,
                "content_sha256": content_sha,
                "source_resource_id": item.source_resource_id,
                "observed_at": (item.observed_at or now),
                "created_at": now,
                "metadata": metadata_json,
                "tombstoned_at": None,
                "writer": item.writer,
                "source_class": item.source_class,
            }
        )
        out.append(EvidenceRow(evidence_id=evidence_id, content_sha256=content_sha))
    from server.memory.store.refusals import insert_content_rows

    await insert_content_rows(ch, "loom.memory_evidence", rows)
    return out


async def link_belief_sources(
    *,
    org: str,
    namespace: str,
    memory_links: list[tuple[str, str]],
    evidence_ids: list[str],
    evidence_spans_by_memory_key: dict[str, list[tuple[str, int, int]]] | None = None,
    support_type: str = "source",
    ch: Any | None = None,
) -> None:
    """Link written memories to evidence rows.

    ``memory_links`` contains ``(memory_key, memory_id)`` pairs. With
    ``evidence_spans_by_memory_key``, each memory links only to its scoped
    ``(evidence_id, char_start, char_end)`` refs; without it, each memory links
    to every evidence row with an unknown span.
    """

    if not memory_links or not evidence_ids:
        return
    ch = ch or get_client()
    now = naive_utc_now()
    rows: list[dict[str, Any]] = []
    for memory_key, memory_id in memory_links:
        refs = (evidence_spans_by_memory_key or {}).get(memory_key) or [
            (evidence_id, 0, 0) for evidence_id in evidence_ids
        ]
        for evidence_id, char_start, char_end in refs:
            rows.append(
                {
                    "org": org,
                    "namespace": namespace,
                    "memory_key": memory_key,
                    "memory_id": memory_id,
                    "evidence_id": evidence_id,
                    "support_type": support_type,
                    "char_start": max(0, int(char_start or 0)),
                    "char_end": max(0, int(char_end or 0)),
                    "created_at": now,
                    "tombstoned_at": None,
                }
            )
    if not rows:
        return
    await ch.insert(
        "loom.memory_belief_sources",
        rows,
        settings=batched_insert_settings(),
    )


async def unlink_moved(
    org: str,
    shadow: str,
    linked: Mapping[str, tuple[str, int, LabelIds | None]],
    evidence_ids: Collection[str],
    *,
    ch: Any | None = None,
) -> None:
    """After links of rows stored apart in `shadow` are written to `evidence_ids`: read
    every head of each row's id under its key again, at every identity, deleted ones too,
    from the authority (`heads_of_ids_for_write`: Postgres's under its authority, else
    ClickHouse with sequential consistency, whatever read-your-writes is set to, and the
    decision settings), and retire the links just written of each row with no live head
    there that stands for the version the write stored (`linked`: memory id to its key,
    that version and its label, `labels.stands_for`), a row gone too
    (`apart_turns.retire_links_of` over `evidence_ids`). A later version under the same
    label set and removals, such as a pin's or the entity extractor's, keeps them. A link
    names a key and an id, not an identity, so every head of the id under the key reads
    it: a row whose id heads the key at another identity under a label that leaves out an
    entry, a removal or an item of the version stored (`labels.links_wider`), which a
    restore that rebinds its agent or files the row under its person writes, has its links
    retired too, and so does a deleted one, which a rollback or a restore can put back. A
    head whose key holds a newer live version in the target does not stand either: a
    declassification that moved the row there and failed to supersede it left it live in
    the shadow, and a later version stored there under its id would read the links. A
    person's kept version stands beside the target's, which may sit at its identity, and
    is not judged by it. A writer that stores such a row under a label admitting more
    readers retires its links before its insert and again after it, so a link written
    between those two is caught by one side: this read sees the new version, or the
    writer's second retirement sees the link. The reads, the judgement and the retirement
    depend on versions the capture may not be served, so they run as private work under
    the op's name (`labels.privately`)."""
    from server.memory.app.labels import privately

    if not linked:
        return
    with privately(True):
        await _unlink_moved(org, shadow, linked, evidence_ids, ch=ch)


async def _unlink_moved(
    org: str,
    shadow: str,
    linked: Mapping[str, tuple[str, int, LabelIds | None]],
    evidence_ids: Collection[str],
    *,
    ch: Any | None,
) -> None:
    """`unlink_moved`'s reads, judgement and retirement."""
    from server.memory.app.labels import links_wider

    target = (org, naming.target_of(shadow))
    own: dict[str, Any] = {}
    beside: dict[str, list[Any]] = {}
    with sequential_reads(), decision_reads():
        found = await heads_of_ids_for_write(
            org, shadow, sorted(linked), ch=ch, strong=True, include_tombstoned=True
        )
        for memory_id, (memory_key, version, label) in sorted(linked.items()):
            under = [h for h in found.get(memory_id, []) if h.memory_key == memory_key]
            standing = [
                h for h in under if h.tombstoned_at is None and stands_for(h, version, label)
            ]
            if standing:
                own[memory_id] = max(standing, key=lambda h: h.version)
                beside[memory_id] = [h for h in under if h is not own[memory_id]]
        shared = {mid: h for mid, h in own.items() if not holds_kept(h)}
        moved = await memory_rows_by_identity_keys(
            sorted({_in(target, h) for h in shared.values()}), ch=ch, sequential=True
        )
    judged = iter(await links_wider([(own[m], h) for m in sorted(own) for h in beside[m]]))
    stale = []
    for memory_id, (memory_key, _, _) in sorted(linked.items()):
        head = own.get(memory_id)
        if head is None:
            stale.append((memory_key, memory_id))
            continue
        over = moved.get(_in(target, head)) if memory_id in shared else None
        wider = [next(judged) for _ in beside[memory_id]]
        if (over is not None and over.version > head.version) or any(wider):
            stale.append((memory_key, memory_id))
    await apart_turns.retire_links_of(org, shadow, stale, only=evidence_ids, ch=ch)


def _in(at: tuple[str, str], row: Any) -> IdentityKey:
    """`row`'s identity key under `at`, an org and a namespace, in place of its own."""
    return (*at, row.agent, row.user_id, row.session_id, row.memory_key)
