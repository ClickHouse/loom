"""memory.import: items another memory system distilled, written under keys derived from
their text through `bulk_labels.write_labelled`, which labels each entry from the request's
reads and the entry's own declarations before the batch writes it. What each entry
answers is in docs/features/memory/writing.md#importing-from-another-memory-system.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any, NamedTuple, cast

import server.memory.store as memory_repo
from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.core.pg_lease import PublicationPending
from server.identity.app.request_scope import request_scope
from server.memory.api.models_bulk import (
    BLACKLISTED,
    CHECKS_REQUIRED,
    LOCKED,
    PINNED,
    PROTECTED,
    REFUSED,
    REJECTED,
    REVIEW_REQUIRED,
    UNCHECKED,
    WRITE_REFUSED,
    MemoryBulkSetInput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_import import (
    MemoryImportInput,
    MemoryImportOutput,
    _MemoryImportEntry,
    _MemoryImportResult,
    _MemoryImportTotals,
)
from server.memory.app import labels
from server.memory.app.bulk_labels import raise_unknown, write_labelled
from server.memory.app.provenance import writer_actor
from server.memory.domain.import_keys import import_key
from server.memory.domain.labels import LabelSet
from server.memory.domain.memory_import import (
    LABEL_REFUSALS,
    Outcome,
    Reason,
    category_note,
    repeat_outcome,
    skip_reasons,
)
from server.memory.domain.set_chunk_session import SetChunks
from server.memory.store import categories
from server.observability import audit

log = logging.getLogger(__name__)

MEMORY_IMPORT = "memory.import"

# The check behind each verdict of `models_bulk.REFUSED`, the entries a bulk write refuses.
_CHECK_OF: dict[str, Reason] = {
    BLACKLISTED: "blacklist",
    UNCHECKED: "blacklist_unchecked",
    PROTECTED: "memory_protected",
    PINNED: "pinned",
    LOCKED: "locked",
    REJECTED: "pinned_peer",
    CHECKS_REQUIRED: "checks_required",
    REVIEW_REQUIRED: "review_required",
    WRITE_REFUSED: "write_refused",
}
# The reason of a written entry whose verdict is not a plain write.
_STORED_AS: dict[str, Reason] = {
    "duplicate": "duplicate",
    "conflict": "conflicted",
    "refines": "refines",
}


class _Answer(NamedTuple):
    """An entry's outcome, its reason, for an identity_duplicate the key holding it, for a
    refused entry why, as its bulk result's `next` says it, and for a written one what its
    row's chunk step did with its text (on a dry run, would do). `word`: a refused entry's
    reason where `reason` is the general `write_refused`."""

    outcome: Outcome
    reason: Reason
    held_by: str = ""
    message: str = ""
    chunks: SetChunks = SetChunks()
    word: str = ""


async def handle_memory_import(input: MemoryImportInput) -> MemoryImportOutput:
    """Write the first entry of each text through memory.bulk_set (a later one shares
    its key), unless its key's newest version leaves it as it is, then link the
    registered categories of the entries whose key holds the item. Answers each entry's
    outcome and the totals. The refusal of a write not yet published is raised once the
    links are in, naming the entries that were refused; when it does not know what the write
    stored, the keys are read again for the links, as a repeat of the call would."""
    keys = [import_key(entry.value) for entry in input.entries]
    first: dict[str, int] = {}
    for i, key in enumerate(keys):
        first.setdefault(key, i)
    scope = request_scope()
    # A token bounded below the namespace links no category: a link has no user or session
    # axis, so it would reach every row under the key (memory.assign_category refuses it too).
    linkable = not scope.narrowed
    named = [entry.category for entry in input.entries if entry.category] if linkable else []
    # Every read runs before the write; only the new links' insert runs after it. If that
    # insert fails, a retry finds the rows unchanged and adds the links.
    category_ids = await categories.registered_ids(input.org, input.namespace, named)
    categorized = [
        k for k, e in zip(keys, input.entries, strict=True) if e.category in category_ids
    ]
    stored_links = await categories.link_states(input.org, input.namespace, categorized)
    heads = await _key_heads(input, list(first), scope)
    content_shas = {key: sha256_value(input.entries[i].value) for key, i in first.items()}
    sensitivities = {key: input.entries[i].sensitivity for key, i in first.items()}
    valid_tos = {key: input.entries[i].valid_to for key, i in first.items()}
    skip = skip_reasons(heads, content_shas, sensitivities, valid_tos)
    unknown = [key for key, reason in skip.items() if reason == "unknown"]
    if unknown:
        log.warning(
            "memory.import: %d key(s) have an unknown head status, skipped: %s",
            len(unknown),
            unknown[:5],
        )
    try:
        answers, labelled, unpublished = await _write(input, keys, first, skip)
    except PublicationPending as e:  # raised with no answer: only the keys say what is stored
        stored_now = skip_reasons(
            await _key_heads(input, list(first), scope), content_shas, sensitivities, valid_tos
        )
        answers = {key: _Answer("skipped", stored_now.get(key, "unknown")) for key in first}
        labelled, unpublished = {}, e
    results: list[_MemoryImportResult] = []
    for i, key in enumerate(keys):
        outcome, reason, held_by, message, *_ = answers[key]
        label = labelled.get(key) if first[key] == i else None
        stored = outcome == "written" and not input.dry_run
        if first[key] != i:
            outcome, reason = repeat_outcome(outcome, reason)
        results.append(
            _MemoryImportResult(
                index=i,
                key=key,
                outcome=outcome,
                reason=reason,
                held_by=held_by,
                # The hash results are recorded under, for an entry a required suite holds.
                content_sha256=content_shas[key] if reason == "checks_required" else "",
                message=message,
                **(labels.row_fields(label, stored=stored) if label is not None else {}),
            )
        )
    await _categorize(input, results, category_ids, stored_links, linkable=linkable)
    if unpublished is not None:  # a refusal that forbids a retry: the links are in
        if unpublished.answer is not None:
            unpublished.naming(
                (r.index, r.key, answers[r.key].word or r.reason)
                for r in results
                if r.outcome == "refused"
            )
        raise unpublished
    # Only the first entry of a key is labelled; a repeat is answered as it was.
    applied = sum(input.entries[i].labels is not None for k, i in first.items() if k in labelled)
    out = _output(
        input, results, labels_applied=applied, chunks=[a.chunks for a in answers.values()]
    )
    out.applied = labels.per_item_applied(labelled.values())
    return out


async def _key_heads(input: MemoryImportInput, keys: list[str], scope: Any) -> list[dict[str, Any]]:
    """The newest version of each key across the identity's sessions that the request is
    served, under the namespace or its derived shadow (`labels.served_by` under the
    request's label scope of the namespace, on the memory rows' terms), as a keyed write
    compares against it (`labels.key_pairs`): the writer's own version of a set it reads on
    its own rows alone (`LabelScope.own_only`) among them, judged by the head's writer. A
    key with no live version the request is served answers the namespace's deleted head,
    if any: a version the request is not served is never compared, so no entry is skipped
    against text its writer cannot read, nor one an open publication request lets in
    (`label_scope.without_requested`), whose head names no memory id or content hash a
    request names. The derived shadow is read only when the request may read a row there
    (`label_scope.reads_shadows`), its own rows included, since no version under it is
    served otherwise."""
    label = label_scope.without_requested(await label_scope.scope(input.org, [input.namespace]))
    shadows = label_scope.reads_shadows(label, [input.namespace], table="loom.memory")
    names = [input.namespace, *shadows]
    held = await asyncio.gather(
        *(
            memory_repo.key_heads_across_sessions(
                input.org, ns, input.agent, input.user_id, keys, scope=scope
            )
            for ns in names
        )
    )
    versions: dict[str, list[dict[str, Any]]] = {}
    for ns, found in zip(names, held, strict=True):
        for r in found:
            versions.setdefault(str(r["memory_key"]), []).append(_labelled_head(ns, r))
    # Every key's live versions at once: a capped shadow's unknown sets take one read.
    served = await labels.served_by(
        input.org,
        {key: [r for r in rows if not r["deleted"]] for key, rows in versions.items()},
        label,
        table="loom.memory",
    )
    heads: list[dict[str, Any]] = []
    for key, rows in versions.items():
        own = next((r for r in rows if r["namespace"] == input.namespace), None)
        head = served[key] or (own if own is not None and own["deleted"] else None)
        if head is not None:
            heads.append(head)
    return heads


def _labelled_head(namespace: str, row: dict[str, Any]) -> dict[str, Any]:
    """A key's head under `namespace` with the columns `label_scope.admits` reads, its
    writer among them."""
    return {
        **row,
        "namespace": namespace,
        "version": int(row.get("head_version") or 0),
        "actor": str(row.get("head_actor") or ""),
        "input_namespaces": list(row.get("head_input_namespaces") or ()),
        "label_set_id": int(row.get("head_label_set_id") or 0),
        "reach_removed": list(row.get("head_reach_removed") or ()),
    }


async def _write(
    input: MemoryImportInput,
    keys: list[str],
    first: dict[str, int],
    skip: dict[str, Reason],
) -> tuple[dict[str, _Answer], dict[str, LabelSet], PublicationPending | None]:
    """Key → the answer of the first entry of its text: skipped with its `skip` reason,
    or written through memory.bulk_set, each entry labelled first; key → the label computed
    for its entry; and the refusal of a write committed but not yet published."""
    answers: dict[str, _Answer] = {}
    pending: list[int] = []
    for key, i in first.items():
        reason = skip.get(key, "")
        if reason:
            answers[key] = _Answer("skipped", reason)
        else:
            pending.append(i)
    if not pending:
        return answers, {}, None
    # The source exports in any order, and under newest_wins the later of two statements
    # of one attribute in a batch retires the earlier: oldest first, an undated one as said now.
    now = naive_utc_now()
    entries = input.entries
    pending.sort(key=lambda i: entries[i].valid_at or now)  # stable
    bulk, found, unpublished = await write_labelled(
        _bulk_input(input, [(entries[i], keys[i]) for i in pending]),
        op=MEMORY_IMPORT,
        dry_run=input.dry_run,
        # Every entry is checked, whatever bulk_conflict_check_max_entries caps a bulk at.
        conflict_check_cap=len(pending),
        # A re-run must not reinforce the same rows again, so no run reinforces any.
        reinforce=False,
        # A long item is found by the passages past its excerpt too, as a memory.set value is.
        chunk_long_values=True,
    )
    raise_unknown(unpublished)
    proposed = set(bulk.proposed)
    for i, result in zip(pending, bulk.written, strict=True):
        key = keys[i]
        answers[key] = _entry_outcome(
            key, result, bulk.identity_duplicates.get(key), proposed=key in proposed
        )
    labelled = {
        keys[i]: label for i, label in zip(pending, found, strict=True) if label is not None
    }
    return answers, labelled, unpublished


def _entry_outcome(
    key: str, result: _BulkSetResult, held_by: str | None, *, proposed: bool = False
) -> _Answer:
    """The answer of an entry the bulk write answered. A result with no version that no
    check refused, no merge took and no other key holds is the skip gate's or identity
    dedup's answer for this key: the key holds the text already. `proposed`: the entry
    is stored as a proposal, whatever its verdict."""
    verdict = result.conflict_verdict
    if result.version:
        reason: Reason = "proposed" if proposed else _STORED_AS.get(verdict, "")
        return _Answer("written", reason, chunks=result._set_chunks)
    if verdict in REFUSED:
        word = result._refusal_word
        return _Answer("refused", _CHECK_OF[verdict], message=result.next, word=word)
    if verdict in LABEL_REFUSALS:
        return _Answer("refused", cast("Reason", verdict), message=result.next)
    if verdict == "merge":
        return _Answer("held", "merge")
    if held_by is not None and held_by != key:
        return _Answer("held", "identity_duplicate", held_by)
    return _Answer("skipped", "unchanged")


def _bulk_input(
    input: MemoryImportInput, entries: list[tuple[_MemoryImportEntry, str]]
) -> MemoryBulkSetInput:
    """The bulk write of `entries`, each under its key, in the caller's identity."""
    return MemoryBulkSetInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        run_id=input.run_id,
        per_item_outcome=input.per_item_outcome,
        # The source already distilled these facts; the conflict verdict judges updates.
        detect_updates=False,
        entries=[
            _BulkSetEntry(
                memory_key=key,
                value=entry.value,
                tags=entry.tags,
                valid_at=entry.valid_at,
                valid_to=entry.valid_to,
                # An item that names no source is traced by its key, `import:<digest>`.
                source_trace=entry.source_trace or key,
                # Copied from another system: a declared downgrade, never `asserted`.
                source_class="imported",
                sensitivity=entry.sensitivity,
                derived_from=entry.derived_from,
                derived_from_run=entry.derived_from_run,
                labels=entry.labels,
                derived_from_complete=entry.derived_from_complete,
            )
            for entry, key in entries
        ],
    )


async def _categorize(
    input: MemoryImportInput,
    results: list[_MemoryImportResult],
    category_ids: dict[str, str],
    stored: dict[tuple[str, str], bool],
    *,
    linkable: bool,
) -> None:
    """Note each entry's category (`category_note`) and link each key with no note and no
    stored link; the new links get one audit row of keys and category names, never the
    text."""
    links: set[tuple[str, str]] = set()
    for result, entry in zip(results, input.entries, strict=True):
        if not entry.category:
            continue
        link = (result.key, category_ids.get(entry.category, ""))
        note = category_note(
            result.outcome,
            result.reason,
            linkable=linkable,
            registered=entry.category in category_ids,
            stored_live=stored.get(link),
        )
        result.note = note
        if not note and link not in stored:
            links.add(link)
    new = sorted(links)
    if not new or input.dry_run:
        return
    await categories.link(input.org, input.namespace, new)
    names = {cid: name for name, cid in category_ids.items()}
    await audit.emit(
        "memory.import",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor("-"),
        subject={
            "count": len(new),
            "category_links": [{"memory_key": k, "category": names[c]} for k, c in new],
        },
    )


def _output(
    input: MemoryImportInput,
    results: list[_MemoryImportResult],
    *,
    labels_applied: int,
    chunks: list[SetChunks],
) -> MemoryImportOutput:
    """The response: the totals, each entry's result, how many entries' `labels` were
    applied, and how many written texts had chunks stored and of those were clipped
    (`chunks`, one per text the import answered)."""
    counts = Counter(r.outcome for r in results)
    return MemoryImportOutput(
        totals=_MemoryImportTotals(
            written=counts["written"],
            held=counts["held"],
            skipped=counts["skipped"],
            refused=counts["refused"],
        ),
        results=results,
        dry_run=input.dry_run,
        valid_to_written=sum(
            1
            for r in results
            if r.outcome == "written" and input.entries[r.index].valid_to is not None
        ),
        skipped_protected=[r.key for r in results if r.reason == PROTECTED],
        labels_applied=labels_applied,
        chunked=sum(c.chunked for c in chunks),
        clipped=sum(c.clipped for c in chunks),
    )
