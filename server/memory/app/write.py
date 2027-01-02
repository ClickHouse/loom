"""memory.set and memory.update / update_by_id: the Expand and Revise write
path. Its helpers are imported and patched here, where they live."""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.code.app.member_writes import assert_own_row
from server.core import audit_label, idempotency, label_scope, naming, org_quota, pg, pg_lease
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    ChecksRequiredError,
    LoomServerError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.hashing import sha256_value as _content_sha256
from server.core.nesting import MAX_NESTING, nests_past
from server.core.vectors import codes_state
from server.embedding import get_embedder
from server.identity.app.namespace_autoregister import ownerless_advisory
from server.identity.app.request_scope import request_scope
from server.llm import customer, embedding_route
from server.memory.api.models_common import proposal_next_hint
from server.memory.api.models_crud import (
    MemorySetInput,
    MemorySetOutput,
)
from server.memory.api.models_labels import Disclosure
from server.memory.app import (
    blacklist_guard,
    change_requests,
    decision_trust,
    disclosure,
    graph_holders,
    kind_status,
    labels,
    older_notes,
    pg_admission,
    pin_guard,
    private_notes,
    scan_ceiling,
    set_after_answer,
    set_chunks,
    write_notes,
)
from server.memory.app import provenance as app_provenance
from server.memory.app.provenance import stored_evidence_class
from server.memory.app.reused_vectors import ReusedVectors
from server.memory.app.set_commit import (
    VerdictStale,
    _refuse_as_commit,
    _set_after_write,
    _set_conflict_verdict,
    _set_dry_run_answer,
    _set_dual_write,
    _set_embed,
    _set_merge,
    _set_plain_insert,
    _set_revert,
    _SetWrite,
    _store_label_state,
    as_said,
    count_attribute_tags,
    count_write,
    finished,
    set_peers,
    settled,
)
from server.memory.domain import admission, fact_scope, memory_stage, protection, review_policy
from server.memory.domain import labels as label_rules
from server.memory.domain import lock as _lock
from server.memory.domain import provenance as _prov
from server.memory.domain.conflicts import pinned_key_text
from server.memory.domain.delete_marks import carried_trace
from server.memory.domain.entity_sentinels import PARSE_FAILED_SENTINEL, public_entities
from server.memory.domain.expire_reasons import carried_reason, is_sweep_tombstone
from server.memory.domain.files import files_for_set
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.labels import LabelSet, Pair
from server.memory.domain.procedural_contract import retype_for as _procedural_retype
from server.memory.domain.record_kinds import PRIVATE_TO, carry_state, state_writer
from server.memory.domain.resolved_head import stale_hash_refusal
from server.memory.domain.value_shape import value_shape_advisories
from server.memory.store import (
    conflict_candidates,
    key_write_lock,
    pg_memory,
    protection_gate,
    review_gate,
)
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.lifecycle import finish_followups
from server.memory.store.pg_memory import ContendedBeforeCommitError, HeadMoved
from server.memory.store.rows import (
    Identity,
    MemoryRow,
    identity_of,
    json_column,
    next_version,
    served_now,
    version_over,
)
from server.observability import degradations, metrics
from server.settings import settings

log = logging.getLogger(__name__)

MEMORY_SET = "memory.set"
# What the label of a kind's row refused as stored apart holds, the `{what}` of its text.
_NAMES_APART: Final = "names namespaces or a person not every reader there reads: {names}"
_ITEMS_APART: Final = "carries per-item content not every reader there reads"
# A kind's row, or a write over one, refused a label stored apart (`_set_fetch_existing`):
# its typed record is stored in the namespace, and a redaction pairs a record with the
# namespace's versions.
_KIND_ROW_APART: Final = (
    labels.KIND_ROW_STORED + " This write is such a row or replaces one, and would be stored "
    "under a label, its own or that of the version of the key it replaces, that {what}. "
    "Nothing was written. Write the key from a call that reads none of it and is served no "
    "labelled version of the key, or save the content with memory.set under a type of no "
    "kind and without the `decision` tag, at a key that holds no such row."
)
KIND_ROW_LABEL_TEXT: Final = _KIND_ROW_APART.replace("{what}", _NAMES_APART)
KIND_ROW_ITEMS_TEXT: Final = _KIND_ROW_APART.replace("{what}", _ITEMS_APART)
# A held restatement refused so (`_judge_kind_again`): it keeps the held row's type
# whatever type it sends (`_as_held`), so it is stored only under a label not stored apart.
_KIND_ROW_HELD: Final = (
    labels.KIND_ROW_STORED + " This write restates a protected row of the key, so it keeps "
    "that row's type whatever type it sends, and its row would be stored under a label, its "
    "own or that of the version of the key it replaces, that {what}. Nothing was written. "
    "Write the key from a call that reads none of the label and is served no labelled "
    "version of the key."
)
# A held memory.move whose source is stored apart (`_renamed_apart`): its label carries
# the source's whatever the call reads (`move._carried_label`, `rewritten_label`), so a
# call that reads none of it stores no such row at that key.
_KIND_ROW_HELD_MOVE: Final = (
    labels.KIND_ROW_STORED + " This move restates a protected row of the new key, so it "
    "keeps that row's type whatever type it sends, and its row would be stored under a "
    "label, its own or that of the version of the key it replaces, that {what}. Nothing "
    "was written. The row you move is stored apart under its own label, which a move keeps "
    "whatever the call reads, so move it to another key, one that holds no such row."
)
# A held restatement of a row stored apart (`_judge_kind_again`): every write of the key
# that is served that row takes its label (`_label_over`), so no call stores the
# restatement at that key.
_KIND_ROW_HELD_APART: Final = (
    labels.KIND_ROW_STORED + " This write restates a protected row of the key, so it keeps "
    "that row's type whatever type it sends, and its row would be stored under a label, its "
    "own or that of the version of the key it replaces, that {what}. Nothing was written. "
    "That row is stored apart, and every write of this key that is served it takes its "
    "label, so save the content with memory.set under a type of no kind and without the "
    "`decision` tag at another key, one that holds no such row."
)
# memory.move's row over such a row of the new key when the row it renames is stored apart
# (`_renamed_apart`): its label carries that row's whatever the call reads
# (`move._carried_label`, `rewritten_label`), so only another key stores it.
_KIND_ROW_MOVE_OVER: Final = (
    labels.KIND_ROW_STORED + " This move replaces such a row of the new key, and its row "
    "would be stored under a label, its own or that of the version of the key it replaces, "
    "that {what}. Nothing was written. The row you move is stored apart under its own "
    "label, which a move keeps whatever the call reads, so move it to another key, one "
    "that holds no such row."
)


# Leaf module (no internal imports) shared with memory.app.retrieval to
# avoid a circular import.
from server.memory.domain.memory_types import (  # noqa: E402
    NOT_SEARCHABLE_ADVISORIES,
    is_embedded,
    is_searchable_type,
)

# Terminal failure shapes of `memory.set`, keyed by the `code` of the refusal's detail: an
# HTTPException's `detail` or a LoomServerError's `to_detail()`. Mapped once at the handler
# boundary rather than counted at each raise site, so no refusal branch goes uncounted (a
# namespace whose writes are all refused must not look identical to one receiving no
# traffic). A code not mapped here counts by its status: `rejected` for a 4xx, `error`
# otherwise.
_WRITE_OUTCOME_BY_ERROR_CODE: dict[str, str] = {
    "PINNED_CONFLICT": "rejected",
    "BLACKLISTED": "blacklisted",
    "CHAR_LIMIT_EXCEEDED": "too_large",
    "PRECONDITION_FAILED": "precondition_failed",
}


# A failure that is no refusal: a 5xx, or an exception that carries no detail.
_WRITE_OUTCOME_UNMAPPED = "error"


async def _supersede_other_name(w: _SetWrite) -> None:
    """Tombstone the key's live versions under the other name than the row `w` stored
    (`labels.supersede_other_name`, which logs a failure and leaves it): those the caller
    is served on the request, and the rest after the answer as the process's work
    (`labels.supersede_hidden`, on the request past its bound), so the request sends and
    counts what a write at a new key does. A proposal, sent or made one by the review rule
    and stored as a duplicate too, retires no fact: an accepted version under the other
    name stays live, which past the proposal's guard (`_refuse_proposal_over_fact`) is one
    the caller is not served. Under Postgres each tombstone is its own commit, after the
    row's: a commit's idempotency record names every revision it holds, which a replay of
    the write answers with, and its erasure and refused-value checks judge every row, so a
    version the caller is not served would be named to it or refuse its write."""
    if w.pair is None:
        return
    # A kept row leaves the shared version as it was.
    others = w.pair.others(w.memory_row["namespace"], kept=labels.is_kept(w.label))
    if w.input.proposed:
        others = tuple(r for r in others if not review_policy.holds_fact(r))
    await labels.supersede_other_name(w.pair.admitted(others), MEMORY_SET)
    await labels.supersede_hidden(w.pair.hidden_of(others), MEMORY_SET)


def served_sha256(row: Any) -> str:
    """The hash `if_match_sha256` is checked against: the one memory.get serves for the row."""
    return "" if row is None else served_content_sha256(row.value)


def _absent(existing: Any) -> bool:
    """Whether `if_match_sha256='absent'` holds over the key's own row: none, or one that
    expired."""
    expires_at = getattr(existing, "expires_at", None)
    return existing is None or (expires_at is not None and expires_at <= naive_utc_now())


def _kept_tags(input: MemorySetInput, existing: Any) -> list[str]:
    """The tags of a restatement of `existing`, which keeps its scope when the write names
    none, and its repositories, unless the write's tags say it in full (`_states_scope`)."""
    if input._states_scope:
        return input.tags
    tags = input.tags
    if input._branch_unknown:
        tags = fact_scope.without_fallback(tags, existing.tags)
    protected = protection_gate.holds(existing)
    return fact_scope.restated_tags(tags, existing.tags, protected=protected)


def _writer(input: MemorySetInput) -> Identity:
    return identity_of(input)


async def _key_holder(
    input: MemorySetInput,
    tags: list[str],
    ch: Any,
    *,
    own_pin: bool = False,
    label: LabelSet | None,
) -> PinnedHolder | None:
    """The pinned row that holds the write's key in the scope of `tags`, under any identity,
    or under another one for a write that pins or says its own pinned row again (`own_pin`),
    among the rows a row of `label` (None: unlabelled) is judged beside: the target's, and
    for a labelled row those of its own set in the shadow, with the one of the other name
    beside it (`conflict_candidates.pinned_key_holders`, `PinnedHolder.beside`). A person's
    write that pins asks for none."""
    key, scope_id = input.memory_key, fact_scope.scope_id(tags, input.session_id)
    pins = input.pinned or own_pin
    guarded = [key] if not pins or protection_gate.judges() else []
    holders = await conflict_candidates.pinned_key_holders(
        ch,
        _writer(input),
        guarded,
        [scope_id],
        others=pins,
        written=pin_guard.written_label(label),
        held_now=pin_guard.entries_held,
    )
    return holders.get((key, scope_id))


async def _over_note(
    input: MemorySetInput,
    existing: MemoryRow | None,
    holder: PinnedHolder | None,
    ch: Any,
    *,
    label: LabelSet | None,
) -> tuple[MemorySetInput, PinnedHolder | None]:
    """A write over a private note with the tags its version stores, and the pinned row that
    holds the key in their scope, which the note's team is part of, beside a row of `label`:
    `holder` was read for the tags the write names. Over any other row, both as they
    are."""
    if existing is None or not private_notes.private_to(existing):
        return input, holder
    tags = carry_state(input.tags, existing.tags)
    if tags == input.tags:
        return input, holder
    held = await _key_holder(input, tags, ch, label=label)
    return input.model_copy(update={"tags": tags}), held


async def _guard_existing_row(
    existing: Any,
    input: MemorySetInput,
    retyped_from: str,
    holder: PinnedHolder | None = None,
    *,
    label: LabelSet | None,
) -> tuple[bool, MemorySetOutput | None]:
    """What the live row under this key, and the pinned rows that hold the key and scope
    under any identity (`holder`, which ranks the writer's own row first, and those beside
    it under the write's other names, each judged by `pin_guard.refusing`), permit a
    memory.set to do.
    `label`: the label the row is stored with (None: unlabelled), beside whose rows a
    holder read again is read (`_key_holder`); a row it stores in the shadow offers no
    change request for its text (`pin_guard.held_change`).

    Returns ``(restated, refusal)``. A byte-identical value is a restatement: it passes every
    guard, and a restatement of a pinned row keeps the pin, but one stored for readers its
    served version does not reach meets the pins as a new text does
    (`pin_guard.reaches_past`). A changed value meets the lock first, then the pin: a write
    that does not itself pin never evicts a pinned row, nor stands beside one — 409
    PINNED_CONFLICT, the refusal a close write against a pinned peer gets, applied also to
    the same key the peer search excludes. A restatement that
    keeps its row's scope answers to the pin there. Where only people change protected
    memories, an agent's new pin, and a new text or scope under a pin it has, stands beside
    none either (423, `pin_guard.pin_refusal`), and an entry a bulk write writes alone is
    answered as one of its batch is, by the protection before the pin. A dry run answers the
    refusal as a verdict instead of raising. `existing` is the version the request is served
    (`_set_fetch_existing`): a version it is not served meets no guard.
    """
    assert_own_row(existing, op="memory.set")  # a code-namespace member's rows
    sha, restated = _content_sha256(input.value), False
    if existing is not None:
        existing_sha = getattr(existing, "content_sha256", "") or served_sha256(existing)
        restated = sha == existing_sha
        if not restated:
            _lock.assert_unlocked(existing, "value", op="memory.set")
        if input.clear_expiry or input.ttl_seconds is not None:
            _lock.assert_unlocked(existing, "expire", op="memory.set")
    if not restated and input._audited_as != MEMORY_SET:
        try:
            await protection_gate.refuse_early([existing], "text")
        except protection.MemoryProtectedError as e:
            if not input.dry_run:
                raise
            blocker: str = e.extra["memory_id"]
            return False, _pinned_dry_run_output(
                input, blocker, retyped_from, e.message, e.to_detail()
            )
    own_pin = bool(getattr(existing, "pinned", False))
    # A restatement stored where its served version is not read tells those readers its text
    # anew, so the pinned rows beside it judge it as a new text.
    said = restated and not pin_guard.reaches_past(existing, pin_guard.written_label(label))
    if restated and (
        (kept := _kept_tags(input, existing)) != input.tags or (holder is not None and holder.own)
    ):
        # A pinned row that reads serve stands where it stood. One they do not comes back to
        # them, beside whoever else holds the key there.
        holder = (
            None
            if own_pin and served_now(existing) and said
            else await _key_holder(input, kept, get_client(), own_pin=own_pin, label=label)
        )
    apart = label is not None and label.stored_apart
    if input.pinned or (own_pin and restated):
        over = None
        if holder is not None and not pin_guard.pin_stands(
            existing, holder.scope_id, restated=said
        ):
            over = await pin_guard.pin_refusal(holder, input, input.value, apart=apart)
        if over is None:
            input.pinned = True
            return restated, None
        if input.dry_run:
            return restated, _pinned_dry_run_output(
                input, over.extra["memory_id"], retyped_from, over.message, over.to_detail()
            )
        await change_requests.explain(over)
        raise over
    change: protection.RefusedChange | None
    if own_pin:
        blocker = str(getattr(existing, "memory_id", "") or "")
        change = protection.change_of(existing, "text", input.value, written=input)
    else:
        # A create over the writer's own row is told that the row exists.
        absent = input.if_match_sha256 == "absent" and not _absent(existing)
        head = existing if said else None
        blocking = (
            None if absent else pin_guard.refusing(holder, sha, head, valid_to=input.valid_to)
        )
        if blocking is None:
            return restated, None
        blocker = pin_guard.blocker_id(blocking)
        change = pin_guard.held_change(blocking, input, input.value, apart=apart)
    refusal = await pin_guard.offered_refusal(input.memory_key, blocker, change)
    if input.dry_run:
        return restated, _pinned_dry_run_output(
            input,
            blocker,
            retyped_from,
            pinned_key_text(input.memory_key),
            labels.refused_detail(refusal),
        )
    raise refusal


def _pinned_dry_run_output(
    input: MemorySetInput, blocker: str, retyped_from: str, why: str, refusal: dict[str, Any]
) -> MemorySetOutput:
    out = MemorySetOutput(
        retyped_from=retyped_from,
        version=0,
        pinned=False,
        memory_id=blocker,
        content_sha256=_content_sha256(input.value),
        namespace=input.namespace,
        memory_key=input.memory_key,
        conflict_verdict="rejected",
        next=f"verdict=rejected: {why}",
        noop=True,
        dry_run=True,
    )
    out._refusal = refusal
    return out


async def handle_memory_set_op(input: MemorySetInput) -> MemorySetOutput:
    """memory.set over the wire: the write's label is computed first (`handle_memory_set`
    with `labelled`), and the earlier notes near it are listed (`older_notes`). A write
    sent with `disclosure` is a disclosure (`_disclosed_set`). A write of a kind's type, or
    tagged a decision, is refused a label stored apart (`MemorySetInput._kind_row`), and so
    is any write over such a row of the namespace (`labels.retires_kind_row`)."""
    input._kind_row = labels.is_kind_row(input.memory_type, input.tags)
    if input.disclosure is not None:
        return await _disclosed_set(input, input.disclosure)
    disclosure.refuse_hash_alone(input.preview_sha256)
    near = input._near = [] if older_notes.wanted(input) else None
    out = await handle_memory_set(input, labelled=True)
    return await older_notes.beside(input, out, near) if near else out


async def _disclosed_set(input: MemorySetInput, sent: Disclosure) -> MemorySetOutput:
    """memory.set with `disclosure`: a person publishes the write to every reader of its
    namespace (`server/memory/app/disclosure.py`). Decided once, before any lock or retry,
    over the items of the write's own label and of the version of its key it is served:
    sent without `preview_sha256`, or with `dry_run`, it answers `disclosure_preview` from
    memory.set's dry run and stores nothing; a confirm stores the copy of the items its
    record names, then the write in its namespace without the items or a kept entry
    (`disclosure.settled`), then audits and journals it. Its receipt names none of the
    `derived_from` references sent. A confirm that merged into a row the namespace already
    states stored nothing: refused 409 `already_stated`, with nothing recorded, as a kept
    row's copy is. Sent with `proposed`, which no reader is served until an admin accepts
    it, it is refused 422 before anything is read; one the namespace's review rule would
    hold as a proposal is refused 403 `review_required` (`_review_outcome`)."""
    if input.proposed:
        raise ValidationError(disclosure.PROPOSED_TEXT, field="proposed")
    input.dry_run = input.dry_run or input.preview_sha256 is None
    label = await _write_label(input, MEMORY_SET)
    served = await _served_version(input)
    revising = await labels.revised_row(input.org, served) if served is not None else None
    entries = (*label.entries, *(label_rules.row_label(served)[0] if served is not None else ()))
    subject = disclosure.Subject(
        op=MEMORY_SET,
        org=input.org,
        target=input.namespace,
        items=tuple(sorted({*label.items, *(revising.items if revising else ())})),
        has_audience_entry=label_scope.holds_audience_entry(entries),
    )
    preview = await disclosure.decide(
        subject, sent, dry_run=input.dry_run, preview_sha256=input.preview_sha256
    )
    if preview is None:
        subject = await disclosure.with_item_set(subject)
    # The write's receipt is served to every reader of the target: it keeps none of the
    # references sent, any of which can name an item or a row those readers are not served.
    input._label = dataclasses.replace(label, derived_from=())
    input._disclosed = subject.items
    out = await handle_memory_set(input)
    if preview is not None:
        return out.model_copy(update={"disclosure_preview": preview})
    if out.noop:
        raise disclosure.already_stated(input.namespace, out.merged_into_key)
    await disclosure.record(subject, out._row)
    if revising is not None and revising.kept:
        from server.memory.app import publish_requests

        # The write published its person's kept row: the requests to publish it here close.
        await publish_requests.close_on_disclosure(input.org, out.memory_id, input.namespace)
    return out


async def _served_version(input: MemorySetInput) -> Any:
    """The version of `input`'s key the request is served, or None: what the write
    revises, read as `_set_fetch_existing` reads it."""
    pair = await labels.key_pair(_writer(input), input.memory_key, scope=request_scope())
    return pair.served


async def _write_label(input: MemorySetInput, op: str) -> LabelSet:
    """The label of a memory.set or memory.pin write (`labels.label_for_write`); the item
    set, label set and removal entries of the label its row stores, settled over the
    version it revises (`_set_fetch_existing`), are stored right before the row
    (`_store_label_state`). A label that holds a person's entry makes the row that
    person's (`user_id`), except for a disclosure, which is stored under the user it names
    without its kept entry and is refused a label with any other person entry."""
    ctx = _write_context(input, op)
    refs = [labels.parse_ref(r) for r in input.derived_from or ()]
    label = await labels.label_for_write(ctx, labels.Declared.of(input, refs))
    if input.disclosure is not None:
        return label
    return await labels.file_under_person(ctx, label, input)


def _write_context(input: MemorySetInput, op: str) -> labels.WriteContext:
    """The label context of a memory.set write of `op`: its user, the per-item outcome it
    asks for, and whether it is a dry run."""
    return labels.WriteContext.current(
        input.org,
        input.namespace,
        op,
        user_id=input.user_id,
        requested=input.per_item_outcome,
        dry_run=input.dry_run,
    )


async def handle_memory_set(
    input: MemorySetInput,
    *,
    op: str = MEMORY_SET,
    retry_what: str = "the write",
    labelled: bool = False,
) -> MemorySetOutput:
    """Count the write outcome for every terminal shape, then delegate; a write that stored
    a row flags its namespace's scan ceiling (`scan_ceiling.flag_write`).

    Successful shapes are counted inside `_handle_memory_set` where the conflict
    verdict is known; failures as it raises them (`outcome_counted`).

    The write's ontology notes are read once its row is built, before it writes anything
    (`_set_read_notes`), and answered only when it states its facts on a row
    (`_states_facts`).

    `labelled` (the wire handlers) computes the write's label first, once, before any
    lock or retry, so a refusal of the label is counted as the write's own are. The label
    rides the input to the row it stores (in the target's derived shadow when it names a
    namespace) and to the audit receipt, and the answer says whether it was computed and,
    for a row it stored, the namespaces the row's label names: the computed label with
    the served version's added (`labels.stored_label`). A stored label resting on what it
    declared is counted under `op` (`labels.count_stored`).
    """
    with outcome_counted(input):
        if labelled:
            input._label = await _write_label(input, op)
        out = await _handle_memory_set(input, op=op, retry_what=retry_what)
    # A first write that registered the name with no owner says who completes it.
    if ownerless := ownerless_advisory(input.org, input.namespace):
        out.advisories = [*out.advisories, ownerless]
    label = input._label
    if not out.noop:  # a merge or a dry run stores nothing
        scan_ceiling.flag_write(input.org, input.namespace)
        if label is not None:
            labels.count_stored(op, label)
    if label is None:
        return out
    # The answer names the namespaces of the label the row stores, the served version's
    # added (`_SetWrite.label`).
    stored = out._label or label
    return out.model_copy(update=labels.answer_fields(stored, stored=not out.noop))


@contextmanager
def outcome_counted(input: MemorySetInput) -> Iterator[None]:
    """Count the outcome of `input`'s write that the block raises, then raise it: inside
    memory.set, and around a label its caller computes before it (memory.move's), so a
    refusal of that label is counted as the write's own are. Counted here so a branch
    added later cannot silently stop being counted: mapped codes get their specific
    outcome, an unmapped 4xx (an HTTPException or a Loom error, a refused body among them)
    and a required suite's refusal are `rejected`, and anything else — including the
    driver failures a ClickHouse outage actually raises — is `error`. A dry run is no
    write: what it raises counts no outcome, as the verdict it answers counts none. A write
    committed but not yet published that carries its answer (`PublicationPending.answer`)
    is stored, so it is counted as one, not here."""

    def count(outcome: str) -> None:
        if not input.dry_run:
            count_write(outcome)

    try:
        yield
    except protection.MemoryProtectedError:
        count("protected")
        raise
    except ChecksRequiredError as e:
        # A required suite's refusal is the namespace's rule, not a failure of the store.
        # The request carried the held value, so the hash of a `high` row is its own.
        count("rejected")
        e.mark_value_carried()
        raise
    except (HTTPException, LoomServerError) as e:
        detail = e.detail if isinstance(e, HTTPException) else e.to_detail()
        code = detail.get("code", "") if isinstance(detail, dict) else ""
        outcome = _WRITE_OUTCOME_BY_ERROR_CODE.get(str(code))
        if outcome is None:
            # Classify an UNMAPPED shape on the HTTP status, not the code string. A 4xx is
            # still a caller/policy refusal even when its code is not one of the four we map;
            # only 5xx is infrastructure, so a policy problem never points the operator at
            # infrastructure.
            outcome = "rejected" if 400 <= e.status_code < 500 else _WRITE_OUTCOME_UNMAPPED
        if not (isinstance(e, pg_lease.PublicationPending) and e.answer is not None):
            count(outcome)
        raise
    except Exception:
        # Infrastructure failures do NOT arrive as HTTPException: server/core/ch.py raises driver
        # exceptions or a bare RuntimeError, and the repository and namespace_types modules
        # raise no HTTPException at all. Counted here so a ClickHouse outage shows as
        # `error`, then re-raised untouched — this is an accounting hook, not error handling.
        count(_WRITE_OUTCOME_UNMAPPED)
        raise


async def _set_resolve_type(input: MemorySetInput) -> tuple[MemorySetInput, str, str]:
    """Phase 1 of memory.set: settle the memory type the write is stored under.

    Returns the (possibly rebound) input, the type resolved after the classify
    hook but before the procedural retype — the retention default and the
    non-searchable warning key off it — and the type a retype moved away from
    ("" when none).
    """
    from server.observability.otel import traced

    # Optional classify hook overrides the caller-supplied type. Fail-open:
    # any failure falls back to input.memory_type. Rebind via model_copy so
    # every downstream reference sees the resolved type.
    if input.classify:
        try:
            from server.memory.app.classify import classify as _classify
            from server.memory.app.classify import get_namespace_classify_config
            from server.memory.app.namespace_types import list_type_configs

            # Spanned so the classify hook's share of the write path's cost is attributable.
            with traced("classify.config"):
                endpoint, prompt_template = await get_namespace_classify_config(
                    input.org,
                    input.namespace,
                )
            if endpoint:
                with traced("classify.type_configs"):
                    registered = await list_type_configs(input.org, input.namespace)
                valid_types = [r["memory_type"] for r in registered]
                # An outbound HTTP call to a namespace admin's endpoint, on the write path.
                with traced("classify.call", endpoint_configured=True):
                    classified = await _classify(
                        org=input.org,
                        namespace=input.namespace,
                        endpoint=endpoint,
                        prompt_template=prompt_template,
                        value=json.dumps(input.value),
                        valid_types=valid_types,
                    )
                if classified:
                    input = input.model_copy(update={"memory_type": classified})
                    # A namespace may register a kind's type, so the classified type
                    # decides whether the row is a kind's: only a caller's write asks for
                    # classify, and its flag is computed from its type.
                    input._kind_row = labels.is_kind_row(classified, input.tags)
        except customer.HOLDS:
            raise  # a refusal or an unread switch, not a classifier fault
        except Exception as e:  # noqa: BLE001 — classify failure keeps the caller-supplied type
            degradations.partial("classify", "caller_type_kept", e)
            log.warning("classify failed (non-fatal); using caller-supplied type: %s", e)
    resolved_memory_type = input.memory_type

    # The procedural type keeps its contract at every door: a procedural declaration on a
    # value that is not a procedure body is stored as semantic, tagged with where it came
    # from, and the response says so. The value is untouched.
    retyped_from = ""
    _retype = _procedural_retype(input.memory_type, input.value)
    if _retype is not None:
        retyped_from = input.memory_type
        input = input.model_copy(
            update={
                "memory_type": _retype.memory_type,
                "tags": [
                    *(input.tags or []),
                    *[t for t in _retype.tags if t not in (input.tags or [])],
                ],
            }
        )
        log.info(
            "memory.set retyped procedural→%s key=%r ns=%s: %s",
            _retype.memory_type,
            input.memory_key,
            input.namespace,
            _retype.reason,
        )

    # Server-side non-searchable-type guard. memory.search never returns episodic or
    # profile rows (an episodic row has no embedding; a profile row's serves only
    # profile.render and search.query) — durable, recallable content written there (e.g. PR
    # summaries stored as episodic) is invisible to recall. MCP strips these from the type
    # enum, but the SDK/HTTP path can still send them, so the guard belongs HERE,
    # server-side. Warn loudly (greppable + a telemetry counter) rather than reject, since a
    # caller may deliberately store a non-searchable record.
    if not is_searchable_type(resolved_memory_type):
        log.warning(
            "memory.set wrote a NON-SEARCHABLE memory_type=%r (org=%s ns=%s "
            "key=%s): memory.search will NOT return it. Use 'semantic' for recallable "
            "memories.",
            resolved_memory_type,
            input.org,
            input.namespace,
            input.memory_key,
        )
    return input, resolved_memory_type, retyped_from


class _KeyReads(NamedTuple):
    """What phase 2 of memory.set read (`_set_fetch_existing`)."""

    # The scheduled write-config prefetch.
    cfg_task: Any
    # The key's head under the name the row lands in, of whichever label set wrote it, a
    # deleted one too: what the row's version and commit are held to.
    head: Any
    # The pinned row that holds the key and scope under any identity, beside a row of the
    # stored label's set (`_key_holder`).
    holder: PinnedHolder | None
    # The key's live versions under its target and the target's derived shadow, split by
    # the request's label scope (`labels.split_key`).
    pair: Pair[Any]
    # The label the row stores (`labels.stored_label`), None for an unlabelled row.
    label: LabelSet | None
    # The key as the request read it under the user it named, for a kept row filed under
    # its person's user (`_kept_beside`): its served version is the one `if_match_sha256`
    # is matched against. None when the row stays under the user the request named.
    asked: Pair[Any] | None


async def _set_fetch_existing(input: MemorySetInput, ch: Any) -> _KeyReads:
    """Phase 2 of memory.set: the key's versions, the pinned row that holds the key and
    scope under any identity, and the write-config prefetch.

    The key's live versions under its target and the target's derived shadow are read in
    one statement, whatever the caller's label scope admits, and split by it: the guards,
    the precondition and every value carried forward read only the version the request is
    served (`pair.served`), and a hidden version is never compared, inherited, counted or
    named. The stored label adds the served version's label and items to the write's own
    (`labels.stored_label`) and settles it again over them (`labels.with_revised_items`),
    refused `label_too_wide` where that widens it past the limit
    (`labels.held_to_width`), and, with cause `record`, for a kind's or a decision's row
    (`MemorySetInput._kind_row`) whose label, settled beside a kept version, is stored
    apart, or for any row whose label stored apart would supersede such a row of the
    namespace that the request reads (`labels.retires_kind_row`). For memory.move's new
    text it is refused where it would not land under its row's user with its row's kept
    entries (`labels.refuse_renamed_readers`). It selects the name the row lands in; the head under
    that name, whatever the label scope admits, a deleted one too, is what the row's
    version and commit are held to. One a blacklist sweep deleted has the pattern check that
    follows read the patterns again (`blacklist_guard.read_again`). A write that pins asks
    for no pinned row, but for an agent's, which may stand beside no protected one.

    The pinned row is read beside the key's versions for a row of the write's own label
    set, the target's and, for a labelled row, those of that set in the shadow
    (`_key_holder`), and read again once the stored label names another set: a write
    that adds the served version's label, or one that computed none and keeps it.
    """
    # Fetch existing up front to preserve fields that survive an update
    # (created_at, expires_at). The namespace's write config rides the same round trip.
    import server.memory.store as _mr
    from server.memory.app import conflicts as _cf
    from server.observability.otel import traced

    _cfg_task = _cf.start_write_config(
        input.org, input.namespace, input.memory_type, input.memory_key
    )
    identity = _writer(input)
    with traced("ch.query.existing_memory"):
        # The guard sees the latest version under either name; a deleted head comes in the
        # same read, and the write goes above it.
        found: list[Any] = await gather_or_cancel(
            _mr.live_heads_of_key(
                identity,
                input.memory_key,
                scope=request_scope(),
                strong=True,
                include_tombstoned=True,
            ),
            _key_holder(input, input.tags, ch, label=input._label),
        )
    heads, holder = found
    head, pair, stored, asked = await _settled_at_key(input, identity, heads)
    if head is not None and is_sweep_tombstone(head):
        blacklist_guard.read_again()
    if label_rules.set_id_of(stored) != label_rules.set_id_of(input._label):
        holder = await _key_holder(input, input.tags, ch, label=stored)
    return _KeyReads(_cfg_task, head, holder, pair, stored, asked)


async def _settled_at_key(
    input: MemorySetInput, identity: Identity, heads: list[Any]
) -> tuple[Any, Pair[Any], LabelSet | None, Pair[Any] | None]:
    """`_set_fetch_existing`'s settling of the write's label over the key's `heads`, read
    under both names: the head under the name the row lands in, the key's versions split
    by the request's label scope, the label the row stores and the key as the request
    read it under the user it named (`_KeyReads`), refused as the write is refused."""
    pair = _compared(input, await labels.split_key(identity, _live(heads)))
    # A write the server makes (no label) keeps the served version's items as they are.
    ctx = _write_context(input, input._audited_as) if input._label is not None else None
    stored = await _label_over(input, ctx, input._label, pair.served)
    heads, pair, asked, stored = await _kept_beside(input, ctx, heads, pair, stored)
    stored_in = _stored_in(input, stored)
    _refuse_kind_row_apart(input, pair, stored_in, stored)
    if input._renamed_user is not None:
        labels.refuse_renamed_readers(
            stored, input.user_id, input._renamed_label, input._renamed_user
        )
    head = next((h for h in heads if h.namespace == stored_in), None)
    labels.refuse_over_other_side(pair, head, stored)
    return head, pair, stored, asked


def _refuse_kind_row_apart(
    input: MemorySetInput, pair: Pair[Any], stored_in: str, stored: LabelSet | None
) -> None:
    """Refuse, cause `record`, a kind's or a decision's row whose label stores it apart
    (`MemorySetInput._kind_row`), and any row whose label stored apart would supersede such
    a row of the namespace that the request reads (`labels.retires_kind_row`): for
    memory.move of a row stored apart (`MemorySetInput._renamed_apart`), whose label no
    call's reads clear, in a text that says to move it to another key
    (`_KIND_ROW_MOVE_OVER`)."""
    if stored is None:
        return
    if input._kind_row and stored.stored_apart:
        move_over = False
    elif labels.retires_kind_row(pair, stored_in, stored):
        move_over = input._renamed_apart
    else:
        return
    if move_over:
        text = _KIND_ROW_MOVE_OVER.replace("{what}", _apart_by(stored))
    else:
        text = KIND_ROW_LABEL_TEXT if stored.names else KIND_ROW_ITEMS_TEXT
    raise labels.not_carried(text, stored.names, cause="record")


def _apart_by(label: LabelSet) -> str:
    """What `label` holds that stores a kind's row apart, the `{what}` of its refusal."""
    return _NAMES_APART if label.names else _ITEMS_APART


async def refuse_as_stored(input: MemorySetInput) -> None:
    """Raise what memory.set of `input`, its label computed (`_label`), would raise as it
    settles that label at its key, and store nothing: for the dry run of a write made
    through memory.set (memory.move's preview), which runs no memory.set. The key's heads
    are read under both names in one statement, whatever the request's label scope admits,
    as the write reads them, and split by it, so it answers what the move would,
    `row_key_held` included (`_settled_at_key`). A kept row filed
    under its person's user is settled under that user, as the write runs again holding
    that key's lock too (`_FiledUnderPerson`)."""
    import server.memory.store as _mr

    input = input.model_copy()
    identity = _writer(input)
    heads = await _mr.live_heads_of_key(
        identity, input.memory_key, scope=request_scope(), strong=True, include_tombstoned=True
    )
    try:
        await _settled_at_key(input, identity, heads)
    except _FiledUnderPerson as moved:
        input._locked_person = moved.user_id
        await _settled_at_key(input, identity, heads)


def _live(heads: Sequence[Any]) -> list[Any]:
    return [h for h in heads if h.tombstoned_at is None]


def _row_label(served: Any) -> label_rules.RowLabel:
    """The stored label of the version a write is served, none for no version."""
    return label_rules.row_label(served) if served is not None else label_rules.UNLABELLED


async def _label_over(
    input: MemorySetInput,
    ctx: labels.WriteContext | None,
    label: LabelSet | None,
    served: Any,
    *over: label_rules.RowLabel,
) -> LabelSet | None:
    """The label the write stores over `served`, the version it is served: `label` with
    that version's label and items joined (`labels.stored_label`) and settled again over
    them (`labels.with_revised_items`; a stored label the write carries as it is keeps its
    own outcome, `_label_carried`), then for a disclosure without the items or a kept
    entry (`disclosure.settled`), refused `label_too_wide` where that widens it past the
    limit and past the labels it was built over, that version's, `over` and that of the
    row a rename writes again (`_renamed_label`, `labels.held_to_width`): a rename stored
    under a higher limit that adds no namespace keeps its row's width."""
    replaced = _row_label(served)
    stored = label_rules.stored_label(replaced, label)
    carried = input._label if input._label_carried else None
    stored = await labels.with_revised_items(input.org, stored, served, ctx=ctx, carried=carried)
    if input._disclosed is not None and stored is not None:
        stored = disclosure.settled(input._disclosed, stored)
    if stored is not None:
        labels.held_to_width(stored, replaced, *over, input._renamed_label)
    return stored


async def _rewriter_label(ctx: labels.WriteContext) -> LabelSet:
    """The label of what a writer puts in place of a stored row's text, tags or entities
    (a move's override, a revision): its own, as memory.set computes a write's from what
    its runs read (`labels.label_for_write`). These ops take no declaration, so the write
    stands on an implicit `labels: []` when no run of the request recorded a read
    (`Declared.implicit_empty`): what it writes then takes the row's label alone."""
    return await labels.label_for_write(ctx, labels.Declared.implicit_empty())


async def rewritten_label(input: MemorySetInput, row: Any) -> LabelSet:
    """The label of `input`, what its writer wrote in place of `row`'s text, tags or
    entities, a stored row its request is served, under another key (memory.move with an
    override): the writer's own label (`_rewriter_label`), a person's entry filing the row
    under that person (`labels.file_under_person`), with `row`'s joined and settled again
    over both labels' items, as memory.set stores a revision of a version of its key it is
    served (`_label_over`): refused as memory.set refuses that label, 422
    `label_too_wide` where the join widens past the limit and past `row`'s label among
    them. The write then stores it over the version of its own key it is served, as any
    labelled memory.set does. `input.user_id` is the user a person's entry files the row
    under."""
    ctx = _write_context(input, MEMORY_SET)
    label = await labels.file_under_person(ctx, await _rewriter_label(ctx), input)
    # Read again: the row's outcome is settled for the user the person's entry filed it under.
    filed = _write_context(input, MEMORY_SET)
    stored = await _label_over(input, filed, label, row)
    assert stored is not None  # a computed label is joined, never dropped
    return stored


# A kind row's revision whose label would store it in the derived shadow
# (`_refuse_kind_apart`), by what the label rests on: per-item reads alone, or namespaces
# or a person. Its record is kept only beside a row of its namespace.
REVISION_KIND_FROM_ITEMS_TEXT: Final = (
    "This revision draws on restricted documents this writer read, each served through "
    "its own access list, and a decision, requirement, hypothesis or experiment is served "
    "to every reader of its namespace; nothing was written. Save the content under another "
    "type, without the decision tag, or send it from a run that read none once this "
    "writer's reads of them have left labels_token_run_window_s."
)
REVISION_KIND_LABEL_TEXT: Final = (
    "A decision, requirement, hypothesis or experiment is stored in its namespace and "
    "served to every reader there, and this revision's label names namespaces or a person "
    "that not every reader there reads: {names}. Nothing was written. Save the content "
    "under another type, without the decision tag, or revise the memory from a run that "
    "read none of them."
)
# A revision leaves who its row is served to as it was (`revised_label`).
REVISION_OUTCOME_TEXT: Final = (
    "This revision was refused: what it draws on would change who its memory is served "
    "to, keeping for one person or one writer a memory others read, sharing one kept for "
    "one person, or filing it under another user. A revision leaves its memory's readers "
    "as they are. Nothing was stored; save it with memory.set, which stores such text "
    "beside the version every other reader reads."
)
# A revision whose writer reads for a person other than the user its row is stored under
# (`_filed_user`): memory.update_by_id and memory.amend take no user_id to name theirs.
REVISION_PERSON_ENTRY_USER_TEXT: Final = (
    "This revision carries the entry of a person other than the user its memory is stored "
    "under, and a revision keeps its memory's user. Nothing was stored; save the text with "
    "memory.set under that person's user_id."
)


def _revision_context(org: str, row: Any) -> labels.WriteContext:
    """The label context of what a revision writes over `row` in place: a write into its
    target under its user that asks for the outcome the row holds, kept when its label
    holds a kept entry and labelled otherwise, so the per-item reads that attribute it
    settle it as the row is settled, or `revised_label` refuses it."""
    return labels.WriteContext.current(
        org,
        naming.target_of(str(row.namespace)),
        MEMORY_SET,
        user_id=str(row.user_id),
        requested="kept" if label_rules.holds_kept(row) else "labelled",
    )


async def revision_label(
    org: str, row: Any, *, drawn_from: Mapping[str, Any] | None = None
) -> LabelSet:
    """The label the writer's reads give what a revision of `row` in place sends
    (memory.update, memory.update_by_id, memory.amend), computed once, before any lock, as
    memory.set computes a write's (`_rewriter_label`): refused as memory.set refuses it,
    503 `derivation_pending` when a run record or the label state cannot be read, 422
    `label_too_wide` or `per_item_label_over_limit`, 503 `rollout_incomplete`.
    `drawn_from`: the stored label the sent text came from (an accepted change request's
    ask, as the label entry of a row that carries it; None for none), joined to the
    writer's and settled again over its items, as a revision joins the label of the row it
    revises (`labels.with_revised_items`), so the text reaches no reader it did not."""
    ctx = _revision_context(org, row)
    label = await _rewriter_label(ctx)
    if drawn_from is None:
        return label
    joined = label_rules.union(label_rules.row_label(drawn_from), label)
    return await labels.with_revised_items(org, joined, drawn_from, ctx=ctx)


class StoredApart(Exception):
    """Raised by `revised_label` for a revision whose label only a row of the derived
    shadow carries (`stored`) over `row`, a row stored in its target itself, which a
    revision in place cannot carry. memory.update and memory.update_by_id hand the revision
    to memory.set, which stores it in the shadow and supersedes `row`
    (`update._revise_apart`); memory.amend refuses it (`amend.refused_apart`)."""

    def __init__(self, row: Any, stored: LabelSet) -> None:
        super().__init__("the revision's label stores its row in the derived shadow")
        self.row, self.stored = row, stored


def revises_kind_row(row: Any, tags: Collection[str]) -> bool:
    """Whether a revision of `row` that stores `tags` writes a kind row
    (`labels.is_kind_row`): `row` is one, or the revision's tags make it a decision."""
    memory_type = str(row.memory_type)
    return labels.is_kind_row(memory_type, row.tags or ()) or labels.is_kind_row(memory_type, tags)


def _refuse_kind_apart(row: Any, stored: LabelSet, tags: Collection[str]) -> None:
    """Refuse `stored`, the label a revision of `row` storing `tags` would store, when the
    revision writes a kind row (`revises_kind_row`) of the namespace itself and only a row
    of the derived shadow carries `stored`: its record is kept only beside a row of that
    namespace, so it is refused in a kind row's words, 422 `label_too_wide` with limit 0
    and cause `record`: naming the namespaces and people the label names, or, for a label
    that names none and rests on per-item reads alone, saying the revision draws on
    restricted documents, which it does not name (counted as a refused write drawn from a
    mirror)."""
    if not stored.stored_apart or naming.is_shadow(str(row.namespace)):
        return
    if not revises_kind_row(row, tags):
        return
    if stored.items:
        metrics.count_write_derived_from_mirror("refused", stored.writer_kind)
    text = REVISION_KIND_LABEL_TEXT if stored.names else REVISION_KIND_FROM_ITEMS_TEXT
    raise labels.not_carried(text, stored.names, cause="record")


async def revised_label(
    org: str, label: LabelSet, row: Any, *, tags: Collection[str]
) -> LabelSet | None:
    """The label a revision of `row`, the head it is written over, that stores `tags`
    stores in place, given the writer's `label` (`revision_label`): None when `label` adds
    no entry, removal or item to the row's, which keeps its own; else the row's label with
    `label`'s joined and settled again over both labels' items for the outcome the row
    holds, as memory.set stores a revision of a version it is served (`label_rules.union`,
    `labels.with_revised_items`), refused 422 `label_too_wide` where the join widens past
    the limit and past the row's label. A revision keeps its row's user and readers, so a
    label that would not be read by them is refused with nothing written
    (`labels.same_readers`, 422 `renamed_readers` as a move's is,
    `labels.refuse_renamed_readers`): other kept entries, which would keep for one person
    or one writer the version every reader reads, or the reverse, or a person entry that
    files it under another user than the row's (`_filed_user`, 422 `person_entry_user`). A
    person entry over that person's own row leaves its readers as they are. A revision that
    writes a kind row of the namespace, one already or one its `tags` make a decision,
    refuses a label that would store it apart (`_refuse_kind_apart`); over any other row of
    the target such a label raises `StoredApart`, for the caller to hand the revision to
    memory.set or refuse it. Nothing is stored here: the revision stores the label's set
    and removal entries right before its row (`labels.record_write`)."""
    replaced = label_rules.row_label(row)
    if not label.items and label_rules.joined(replaced, (label.entries, label.reach_removed)) == (
        replaced
    ):
        return None
    ctx = _revision_context(org, row)
    stored = await labels.with_revised_items(org, label_rules.union(replaced, label), row, ctx=ctx)
    labels.held_to_width(stored, replaced)
    _refuse_kind_apart(row, stored, tags)
    user = str(row.user_id)
    if not labels.same_readers(stored, await _filed_user(ctx, stored, user), replaced, user):
        raise ValidationError(REVISION_OUTCOME_TEXT, reason=labels.RENAMED_READERS)
    if stored.stored_apart and not naming.is_shadow(str(row.namespace)):
        raise StoredApart(row, stored)
    return stored


async def _filed_user(ctx: labels.WriteContext, label: LabelSet, user: str) -> str:
    """The user memory.set would file a row of `label` written under `user` under: the
    person a person entry names (`labels.person_user`, which refuses 422
    `person_entry_user` for a row of another named user, in a revision's words), `user`
    itself when it is that person or the label holds no person entry."""
    if not label.person:
        return user
    handle = await labels.person_user(ctx, label, user, text=REVISION_PERSON_ENTRY_USER_TEXT)
    return user if handle.lower() == user.lower() else handle


def _compared(input: MemorySetInput, pair: Pair[Any]) -> Pair[Any]:
    """`pair` as the write's `if_match_sha256` reads it: a person who reads both their kept
    version and the shared one revises whichever of the two the hash names, the older one
    too, so either version they read can be the one a compare-and-set names."""
    sha = input.if_match_sha256
    if not sha or sha == "absent" or pair.kept is None or pair.shared is None:
        return pair
    other = pair.shared if pair.serves_kept else pair.kept
    if served_sha256(pair.served) == sha or served_sha256(other) != sha:
        return pair
    return dataclasses.replace(pair, served=other)


def _needs_key_lock(input: MemorySetInput) -> bool:
    """Whether memory.set holds the key's write lock from its read to its insert: a write
    held to the version it read (`MemorySetInput.held_to_read`), a pin, and a decision,
    whose recording again must wait for a review checking the same row."""
    return bool(input.held_to_read or input.pinned or input.memory_type == "decision")


async def _kept_beside(
    input: MemorySetInput,
    ctx: labels.WriteContext | None,
    heads: list[Any],
    pair: Pair[Any],
    stored: LabelSet | None,
) -> tuple[list[Any], Pair[Any], Pair[Any] | None, LabelSet | None]:
    """The key as a kept write stores it beside the shared version, which it never
    replaces, and, for a kept row filed under its person's user, the key as the request
    read it under the user it named (`_KeyReads.asked`). A version settled kept for its
    person over one of another user is that person's own row (`labels.kept_user`), so the
    key is read again under the person's user, and its label is settled again over the
    version served there (`_label_over`), which the row replaces: a person's earlier kept
    version keeps its items in the next one. A conditional write or a pin, which holds
    the named key's lock, first runs again holding the person's key's lock too
    (`_FiledUnderPerson`). A write its own reads filed under its person before the key was
    read (`labels.file_under_person`) reads the key under the user it named, and its label
    is settled again over the version there its `if_match_sha256` names, which it revises,
    so the row keeps that version's items. The answer
    names the shared version left as it was (`labels.with_shared_unchanged`): the one under
    the user the request named, or else the one this write was served."""
    import server.memory.store as _mr

    if not labels.is_kept(stored):
        return heads, pair, None, stored
    asked: Pair[Any] | None = None
    if (handle := await labels.kept_user(ctx, stored, input.user_id)) is not None:
        if _needs_key_lock(input) and input._locked_person != handle:
            raise _FiledUnderPerson(handle)
        asked = pair
        input._asked_user = input._asked_user or input.user_id
        input.user_id = handle
        identity = _writer(input)
        heads = await _mr.live_heads_of_key(
            identity, input.memory_key, scope=request_scope(), strong=True, include_tombstoned=True
        )
        pair = await labels.split_key(identity, _live(heads))
        stored = await _label_over(input, ctx, stored, pair.served, _row_label(asked.served))
        stored = labels.stored_under(stored, handle) if stored is not None else None
    elif input._asked_user not in ("", input.user_id):
        named = _writer(input).model_copy(update={"user_id": input._asked_user})
        read = await labels.key_pair(named, input.memory_key, scope=request_scope())
        asked = _compared(input, read)
        sha = input.if_match_sha256
        if sha and asked.served is not None and served_sha256(asked.served) == sha:
            # The version its hash names is the one it revises: the row keeps its items.
            stored = await _label_over(input, ctx, stored, asked.served, _row_label(pair.served))
    shared = asked.shared if asked is not None and asked.shared is not None else pair.shared
    return heads, pair, asked, labels.with_shared_unchanged(stored, shared)


class _FiledUnderPerson(PreconditionFailedError):
    """A conditional write or a pin, holding the write lock of the key its request named,
    settled kept for a person under whose user its row lands (`_kept_beside`): it runs
    again holding that key's lock too (`_handle_memory_set`), so its check holds to its
    insert under both. Raised again within that run, it answers 409, as a key whose head
    moved does."""

    def __init__(self, user_id: str) -> None:
        super().__init__("this write's key changed while it was read; re-read and retry")
        self.user_id = user_id


async def _set_expiry(
    input: MemorySetInput,
    existing: Any,
    _cfg_task: Any,
    resolved_memory_type: str,
    *,
    held: bool = False,
) -> datetime | None:
    """Phase 3 of memory.set: the expiry the new version row carries. `held`: an agent's
    restatement of a protected row, which sets none the caller did not send."""
    from server.memory.app import conflicts as _cf
    from server.observability.otel import traced

    expires_at = None
    if input.clear_expiry:
        # Explicit "never expire" — skip defaults so a tag retention can't
        # immediately re-stamp an expiry.
        expires_at = None
    elif input.ttl_seconds is not None:
        expires_at = datetime.now(UTC) + timedelta(seconds=input.ttl_seconds)
    elif input._revises is not None:
        # A revision keeps its row's expiry, none included; `revive` clears it above.
        expires_at = getattr(existing, "expires_at", None)
    elif (
        existing is not None
        and existing.expires_at is not None
        and existing.expires_at > naive_utc_now()
    ):
        # Preserve a LIVE expiry — edits to other fields must not silently
        # change the user's expiry choice. A past expiry is not preserved:
        # re-setting an expired key is a fresh write, not a revival of a
        # row the reads already hide.
        expires_at = existing.expires_at
    elif held or _lock.refuses(existing, "expire"):
        # A read_only lock and a protected row refuse an expiry change, so the type's
        # retention is not applied.
        expires_at = None
    else:
        # New row (or had no expiry) — apply per-type retention default
        # if declared. NULL → table-level TTL.
        with traced("ch.query.type_config"):
            type_cfg = await _cf.type_config_for(_cfg_task, input, resolved_memory_type)
        if type_cfg.retention_days > 0:
            expires_at = datetime.now(UTC) + timedelta(days=type_cfg.retention_days)
    return expires_at


def nested_value_refusal() -> HTTPException:
    """The 422 of a write whose value nests past `MAX_NESTING`, and of one that would keep
    the string a read served in place of such a value (`rows.serves_unread_text`)."""
    return HTTPException(
        status_code=422,
        detail=ValidationError(
            f"the value to store nests arrays and objects more than {MAX_NESTING} deep"
        ).to_detail(),
    )


async def _set_prepare_value(w: _SetWrite) -> None:
    """Phase 4 of memory.set: serialize the value and gate it before any write.

    Sets serialized_value, new_sha, the reinforcement fields, the sensitivity
    tier, the sensitive retention (expires_at, on_expire) and the label tags
    on `w.input`. Raises 422 VALIDATION_FAILED for a value nested past `MAX_NESTING`,
    CHAR_LIMIT_EXCEEDED / BLACKLISTED.
    """
    from server.observability.otel import traced

    input, existing, expires_at, restated = w.input, w.existing, w.expires_at, w.restated

    # Every `memory.set` passes here, one a handler builds around an argument too, so none
    # stores a value nested past what a restore accepts.
    if nests_past(input.value, MAX_NESTING):
        raise nested_value_refusal()
    serialized_value = json.dumps(input.value)
    new_sha = _content_sha256(input.value)

    # The set path honors the caller's key (no cross-key consolidation), so a new or changed
    # value starts at 1. A byte-identical restatement of the live value is the frequency
    # signal: the version row carries base + 1, and the usage fold propagates the base to the
    # embeddings row's search-side boost.
    reinforcement_count_for_insert = (
        int(getattr(existing, "reinforcement_count", 1) or 1) + 1 if restated else 1
    )
    last_reinforced_at_for_insert = naive_utc_now()
    # When the fact was last said, for the maintenance age rule: a restatement is a fresh
    # mention; a new value keeps the caller's/extractor's date (NULL here — the bulk path
    # sets it).
    mentioned_at_for_insert = last_reinforced_at_for_insert if restated else None

    # Server-enforced char cap, measured against the canonical JSON form
    # (what we store). NULL = no cap.
    if input.char_limit is not None and len(serialized_value) > input.char_limit:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CHAR_LIMIT_EXCEEDED",
                "message": (
                    f"value length {len(serialized_value)} exceeds char_limit {input.char_limit}"
                ),
                "value_length": len(serialized_value),
                "char_limit": input.char_limit,
            },
        )

    # Blacklist enforcement ("Refuse") — raises 422 BLACKLISTED before any
    # write if `value` matches a global/org/namespace pattern.
    from server.memory.app.blacklist_guard import enforce_on_insert

    with traced("blacklist.enforce"):
        await enforce_on_insert(
            org=input.org,
            namespace=input.namespace,
            value=serialized_value,
            policy=w.policy if pg.enabled() else None,
        )

    # Sensitivity tier: the caller's level, else a held row's own, as memory.bulk_set keeps it,
    # else detected from the value. 'high' rows take the non-embedded path below.
    from server.memory.app.sensitivity_level import decoded_text, resolve_level

    # Detected on the decoded value: in the stored JSON a token after a newline loses its
    # word boundary.
    decoded_value = await decoded_text(serialized_value)
    if w.held and not input.sensitivity:
        effective_sensitivity = existing.sensitivity
    else:
        effective_sensitivity = await resolve_level(input.sensitivity, decoded_value)
    # A sensitive row carries its retention window: the caller's or the type's expiry stays
    # when shorter; on_expire defaults to the sensitive post-action when the caller set none.
    from server.memory.domain.sensitive_retention import sensitive_retention

    # A restatement of a held row that leaves its level and end alone starts no window, which
    # would end sooner what a person stands behind; nor does a revision, which keeps its
    # row's expiry as one stored in place does (`_set_expiry`).
    unchanged = w.held and (effective_sensitivity, expires_at) == (
        existing.sensitivity,
        existing.expires_at,
    )
    expires_at, _sens_on_expire, _sens_windowed = sensitive_retention(
        sensitivity="" if unchanged or input._revises is not None else effective_sensitivity,
        expires_at=expires_at,
        on_expire=input.on_expire
        or ((getattr(existing, "on_expire", "") or "") if existing is not None else ""),
        now=datetime.now(UTC),
        settings=settings,
    )
    # A new expiry from the retention window is an expiry change: a read_only lock refuses
    # it as it refuses a ttl_seconds (423, refused_action 'expire'), as memory.bulk_set does.
    if expires_at != w.expires_at:
        _lock.assert_unlocked(existing, "expire", op="memory.set")
    # Protected-attribute label: a tag, never a refusal.
    from server.memory.domain.sensitivity import attribute_tags

    _attr_tags = attribute_tags(decoded_value, input.tags or [])
    if _attr_tags:
        input = input.model_copy(update={"tags": [*(input.tags or []), *_attr_tags]})
    # The sensitivity tier rides the tags too: the embeddings table has no sensitivity
    # column, and the ranking demotes labelled rows on questions that did not ask for a
    # contact detail.
    from server.memory.domain.sensitivity import sensitivity_tags

    _sens_tags = sensitivity_tags(effective_sensitivity, input.tags or [])
    if _sens_tags:
        input = input.model_copy(update={"tags": [*(input.tags or []), *_sens_tags]})
        count_attribute_tags(_attr_tags)
    w.input = input
    w.serialized_value = serialized_value
    w.new_sha = new_sha
    w.reinforcement_count = reinforcement_count_for_insert
    w.last_reinforced_at = last_reinforced_at_for_insert
    w.mentioned_at = mentioned_at_for_insert
    w.effective_sensitivity = effective_sensitivity
    w.expires_at = expires_at
    w.on_expire = _sens_on_expire


async def _set_check_if_match(w: _SetWrite) -> None:
    """Phase 5 of memory.set: the if_match_sha256 precondition (409 PRECONDITION_FAILED).

    The hash is checked against the version the request is served
    (`_set_fetch_existing`), read strongly under the key lock, which a conditional write
    holds from that read to its insert: the hash, the stored label and the versions the
    write supersedes come from that one read. `absent` holds when the request is served no
    version, or one that expired. A version the request is not served is never compared,
    so a key whose only version is hidden answers as a key with none. A kept row filed
    under its person is checked against the version served under the user the request
    named (`_SetWrite.asked`), the one it read. Under Postgres the commit holds the write
    to the served version under whichever name it is stored, and to that version
    (`commit_set_rows`). Absence keeps an expired physical row for exact commit admission.
    """
    input = w.input
    existing = w.existing if w.asked is None else w.asked.served
    if not input.if_match_sha256:
        return
    if input.if_match_sha256 == "absent" and _absent(existing):
        return
    current_sha = served_sha256(existing)
    if current_sha != input.if_match_sha256 or (
        input._reviewed_head is not None
        and (
            existing is None or (str(existing.memory_id), existing.version) != input._reviewed_head
        )
    ):
        raise stale_hash_refusal(existing, current_sha)


def _refuse_moved_revision(input: MemorySetInput, served: Any) -> None:
    """For a revision memory.update or memory.update_by_id hands to memory.set
    (`_revises`), which holds the key's write lock from its read and holds its commit to
    the heads it read, as a conditional write does: refused 503
    `ContendedBeforeCommitError`, which a resend reads again, before the guards that read
    the version it is `served`, when that version is not the one the revision read and
    drew its unsent fields from, since a write over another would retire a change it never
    saw, and one over none would store a new memory."""
    if input._revises is None:
        return
    if served is not None and (str(served.memory_id), int(served.version)) == input._revises:
        return
    raise ContendedBeforeCommitError(f"{input.memory_key!r} changed while it was revised")


async def _set_read_notes(w: _SetWrite) -> write_notes.Noted:
    """The write's ontology notes and the entity types it stores (`write_notes`), read from
    the namespace's cached vocabulary before anything is written. Its `entity_types` are
    judged against the entities its built row names: those it sends, else those of the
    head whose value it restates (`_head_entities`). A dry run states nothing, so it reads
    nothing."""
    input = w.input
    if input.dry_run:
        return write_notes.Noted([], None)
    entities = public_entities(w.memory_row["entities"])
    stated = write_notes.Stated(input.relations, input.entity_types, entities)
    (noted,) = await write_notes.for_writes(input.org, input.namespace, [stated])
    return noted


def _head_entities(w: _SetWrite) -> list[str]:
    """The entities a write that sends none takes from the head it replaces when it keeps
    the head's text, as a revision that keeps its value does, so the entity worker does not
    tag the same text again. The parse-failure mark is not taken: it is about the model's
    replies, not the text, and an empty list lets the worker try again."""
    existing = w.existing
    if existing is None or existing.content_sha256 != w.new_sha:
        return []
    return [e for e in existing.entities if e != PARSE_FAILED_SENTINEL]


def _stored_in(input: MemorySetInput, label: LabelSet | None) -> str:
    """The namespace the write's row is stored in: the target, or its derived shadow for a
    row whose label (`_SetWrite.label`) names a namespace."""
    return input.namespace if label is None else labels.store_namespace(input.namespace, label)


def _set_build_memory_row(w: _SetWrite) -> None:
    """Phase 6 of memory.set: the loom.memory version row, every column filled.

    Sets memory_id, had_existing_row, the server-stamped writer_actor and
    source_class, and memory_row itself: under the target's derived shadow with the label
    columns of the label it stores (`_SetWrite.label`) when that names a namespace
    (`labels`). Nothing is written here.
    """
    import uuid as _uuid

    input, existing, version = w.input, w.existing, w.version
    serialized_value, new_sha, expires_at = w.serialized_value, w.new_sha, w.expires_at
    reinforcement_count_for_insert = w.reinforcement_count
    last_reinforced_at_for_insert = w.last_reinforced_at
    mentioned_at_for_insert = w.mentioned_at
    effective_sensitivity, _sens_on_expire = w.effective_sensitivity, w.on_expire

    # Carry forward the original created_at across updates (else the RMT
    # winner takes the schema-default now() and loses the creation moment).
    # updated_at always stamps to now.
    now_naive = naive_utc_now()
    preserved_created_at = (
        existing.created_at if existing is not None and existing.created_at else now_naive
    )
    memory_id = (
        existing.memory_id
        if existing is not None and bool(getattr(existing, "memory_id", ""))
        else str(_uuid.uuid4())
    )
    # Server-decided provenance: the writer from the token, the class from the op +
    # source_trace convention; the body may only downgrade to external / imported.
    writer_actor = app_provenance.writer_actor()
    source_trace, source_class, source_resource_id = _stored_source(w)

    memory_row = {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "run_id": input.run_id,
        "memory_key": input.memory_key,
        "memory_type": input.memory_type,
        "value": serialized_value,
        "value_json": json_column(input.value, serialized_value),
        "confidence": input.confidence,
        "source_trace": source_trace,
        "actor": writer_actor,
        "source_class": source_class,
        # A new value states its own class: one the caller left out stores '', and a
        # restatement keeps the live value's (`_evidence_class`).
        "evidence_class": w.evidence_class,
        # The embedding row below carries it too; the row every mirror copies from must.
        "source_resource_id": source_resource_id,
        "version": version,
        "tombstoned_at": None,
        "expires_at": expires_at,
        "valid_at": input.valid_at,
        "valid_to": input.valid_to,
        "char_limit": input.char_limit,
        "pinned": 1 if input.pinned else 0,
        "pinned_by": protection.pin_mark(existing, persons=w.persons_pin, mark=w.hold_mark),
        "memory_id": memory_id,
        # The head's reserved tags (kind status, set-aside, decision people) are the
        # server's: a caller's tags replace only the others.
        "tags": carry_state(input.tags or (), existing.tags if existing is not None else ()),
        "created_at": preserved_created_at,
        "updated_at": now_naive,
        "content_sha256": new_sha,
        "reinforcement_count": reinforcement_count_for_insert,
        "last_reinforced_at": last_reinforced_at_for_insert,
        "mentioned_at": mentioned_at_for_insert,
        # A lock rides every version row: a permitted write (a no_delete value change, a
        # read_only restatement) keeps it.
        "lock_mode": getattr(existing, "lock_mode", "") or "" if existing is not None else "",
        "lock_reason": getattr(existing, "lock_reason", "") or "" if existing is not None else "",
        "lock_until": getattr(existing, "lock_until", None) if existing is not None else None,
        "locked_by": getattr(existing, "locked_by", "") or "" if existing is not None else "",
        "locked_at": getattr(existing, "locked_at", None) if existing is not None else None,
        # Expiry post-action: the caller's, else the row's.
        "on_expire": _sens_on_expire,
        "expire_reason": (input.expire_reason or "")[:512]
        or (carried_reason(getattr(existing, "expire_reason", "")) if existing is not None else ""),
        # Canonical, as search reads them; the embedding row copies them. This key must be
        # present: `ch.insert` derives its column list from `rows[0].keys()`, so an omission
        # silently writes the schema default. `find_unentitied_memories` selects on
        # `empty(loom.memory.entities)`, so a row without the caller's entities looks
        # unentitied to the entity_extractor worker, which re-extracts, finds nothing for a
        # short value, and writes its `["_none_"]` sentinel to BOTH tables — destroying the
        # caller's entities. The caller's, else the head's when the text is unchanged.
        "entities": canonical_entities(input.entities or []) or _head_entities(w),
        # The caller's files, else those the value names, else the row's.
        "files": files_for_set(input.files, input.value, serialized_value, existing),
        "applies_when": input.applies_when
        if input.applies_when is not None
        else list(getattr(existing, "applies_when", None) or []),
        "concepts": list(input._concepts),
        "sensitivity": effective_sensitivity,
        # A keyed memory.update or memory.update_by_id records its key on the row, as its
        # own revision does, so a resend answers this version (`update._replayed_revision`);
        # '' for any other request (`idempotency.client_op_id`).
        "client_op_id": idempotency.client_op_id(),
    }
    if "seq" in input.model_fields_set:
        # Omitted keeps the stored position on a revision and stores none on a new row.
        memory_row["seq"] = input.seq
    # None keeps the stored list. A list, including an empty one, replaces it.
    if input.readers is not None:
        memory_row["readers"] = list(input.readers)
    if not input._extracted:
        memory_row |= app_provenance.vouched(existing, new_sha, at=now_naive)
    memory_row |= _stored_support(w, source_trace, source_resource_id)
    if existing is not None:
        # A revision: every column not set above (usage counters, lineage) comes
        # from the live row; the builder resets the ones about the old value.
        import server.memory.store as memory_repo

        memory_row = memory_repo.build_revision_row(
            existing,
            memory_row,
            clear_expiry=input.clear_expiry,
            capture_origin=app_provenance.revision_capture_origin(
                str(existing.content_sha256 or ""), str(memory_row.get("content_sha256") or "")
            ),
        )
    else:
        import server.memory.store as memory_repo

        memory_row = memory_repo.build_first_version_row(
            memory_row, now=now_naive, capture_origin=app_provenance.capture_origin()
        )
    # A revision memory.update or memory.update_by_id hands over keeps what a revision in
    # place keeps.
    memory_row.update(input._kept_columns)
    if w.label is not None:
        # The stored label, in place of the one carried from the row it replaces.
        memory_row.update(namespace=_stored_in(input, w.label), **labels.label_columns(w.label))
        # The request's other audit rows name the row it stores only to its readers.
        audit_label.note(memory_row)
    w.memory_id = memory_id
    # False for a write served no live version of the key, which takes a new memory_id;
    # true for a new version, which takes the row's own. The commit and the steps after
    # the answer read it as `created` or `updated`.
    w.had_existing_row = existing is not None
    w.writer_actor = writer_actor
    w.source_class = source_class
    w.memory_row = memory_row


async def _handle_memory_set(
    input: MemorySetInput, *, op: str = "memory.set", retry_what: str = "the write"
) -> MemorySetOutput:
    """A conditional write, a pin and a decision hold the key lock from their read
    to their insert, as a resolver write does, so a retirement never lands between them
    unseen: under Postgres, one on another replica sends the write back at its commit."""
    if input.private:
        note, addressed = await private_notes.as_note(input)
        # About the person's own namespace it is a plain save: a note under its key stays one.
        with state_writer((PRIVATE_TO,) if addressed.home != addressed.team else ()):
            out = await _handle_memory_set(note, op=op, retry_what=retry_what)
        return await private_notes.told(out, addressed)
    input = as_said(input, input.session_id)
    if input.if_match_sha256 == "absent" and input.agent == "*":
        raise ValidationError("if_match_sha256='absent' requires a concrete agent")
    if input.citations:
        # Once, before any lock and any retry: the checked references ride the input.
        from server.memory.app import proposal_citations

        await proposal_citations.attach(input)
    if not _needs_key_lock(input):
        return await _memory_set_phases(input)

    # A pin rewrites the row from its read: a retirement landing between the two would be
    # written over by the pinned copy, active again, so the pin holds the lock across both.
    # Under Postgres that keeps out this process's retirements; the commit's head recheck
    # sends the pin back when another replica's landed. The key has one lock for its
    # target and the target's derived shadow (`key_write_lock.lock_name`), so a write
    # stored under either name and an unpin or a retirement of that row serialize on it.
    # A kept row filed under its person's user is checked against the key its request named
    # and lands under the person's: it holds both locks, the named key's first.
    def lock(user_id: str) -> AbstractAsyncContextManager[None]:
        key = (input.org, input.namespace, input.agent, user_id, input.session_id, input.memory_key)
        if input.held_to_read or not input.pinned:
            return key_write_lock.key_write_locks.hold(*key)
        # A pin: busy, the answer says what to retry.
        return key_write_lock.key_lock_for(*key, what=retry_what, operation=op)

    async with AsyncExitStack() as held:
        for user_id in dict.fromkeys(filter(None, (input._asked_user, input.user_id))):
            await held.enter_async_context(lock(user_id))
        try:
            return await _memory_set_phases(input)
        except _FiledUnderPerson as moved:
            await held.enter_async_context(lock(moved.user_id))
            input._locked_person = moved.user_id
            return await _memory_set_phases(input)


async def _memory_set_phases(input: MemorySetInput) -> MemorySetOutput:
    """memory.set, as its phases in order (each `_set_*` above says what it does). A pass
    reads the namespace's rules once: what its guard or its review step reads, its commit
    check takes (`review_policy.known`).

    A write whose key's head changed before its commit starts over (HeadMoved), reusing its
    vectors, at most LOOM_PG_ADMISSION_ROUNDS times: under the Postgres authority for any
    change, on ClickHouse for a blacklist sweep's deletion, which the patterns the write
    was checked against may predate."""
    embedder = ReusedVectors(get_embedder)
    spent = blacklist_guard.regex_work_spent()
    for _ in range(settings.pg_admission_rounds):
        blacklist_guard.rewind_regex_work(spent)
        try:
            with review_policy.known():
                return await _memory_set_once(input.model_copy(), embedder=embedder)
        except HeadMoved:
            continue
    raise ContendedBeforeCommitError(f"{input.memory_key!r} kept changing during this write")


async def _verdict_generations(w: _SetWrite) -> dict[tuple[str, str], int]:
    """The generations a Postgres-authority verdict is reached at: the check must see
    every commit through them, in the target and, for a write stored apart, in the shadow,
    whose rows of the write's own label set are its peers too (`label_scope.beside_write`);
    the commit judges both. A verdict that reads no peer (`memory_stage.reads_no_peer`)
    captures only the policy's: no commit to the namespace in between can move it."""
    if memory_stage.reads_no_peer(w.memory_row):
        return dict(w.policy)
    namespaces = dict.fromkeys((w.input.namespace, w.stored_in))
    captured: dict[tuple[str, str], int] = {}
    for generations in await gather_or_cancel(
        *(pg_admission.capture(w.input.org, ns) for ns in namespaces)
    ):
        captured |= generations
    return {**captured, **w.policy}


async def _evidence_class(input: MemorySetInput, restated: MemoryRow | None) -> str:
    """The evidence class a set stores: the caller's (`stored_evidence_class`), else, on a
    restatement of the live value, the class that value holds, so a reinforcement that
    states none, or one before every live process stores the class, keeps what its first
    writer stated; else ''."""
    declared = await stored_evidence_class(input.evidence_class)
    if not declared and restated is not None:
        return restated.evidence_class
    return declared or ""


def _stored_source(w: _SetWrite) -> tuple[str, str, str]:
    """The source trace, class and resource id the write's row stores. The server's own
    trace (`MemorySetInput._trace`) stands in for the caller's, and the class is the one
    the server decides from the op and the trace, which the body may only downgrade
    (`source_class_for`). A memory.pin that restates the live value
    (`MemorySetInput._pin_op`) says nothing about where the text came from: the row keeps
    each of the three its request does not change, as the version the request is served
    holds them. A trace or a resource id sent back as that version holds it is kept, not
    named: a caller that pins a row it read sends both back. So is a class sent back as
    a read of that version names it, which is not always the class the row stores: the
    class the row is read by (`fenced_class`, `imported` for a row that stores none), or
    on a decision the one a read names with the people of its record (`_class_as_read`).
    The class is the stored one unless the request names another class or another trace,
    which decide it as on any write, so no version stores a trace beside the class of
    another one. The trace is kept, and compared, as a new version of the row carries it
    (`carried_trace`), one only the server writes included: a trace that a read serves
    and a request may carry (`caller_trace`) is that one. The class is kept as it is
    stored, so a row that stores none keeps none and reads as copied text
    (`fenced_class`)."""
    input = w.input
    trace = getattr(input, "_trace", "") or input.source_trace
    requested = getattr(input, "source_class", None)
    decided = _prov.source_class_for(default="asserted", requested=requested, source_trace=trace)
    if "source_class" in input._kept_columns:
        # A revision memory.update or memory.update_by_id hands over keeps its row's class,
        # as one in place does.
        decided = str(input._kept_columns["source_class"])
    if not _restating_pin(w):
        return trace, decided, input.source_resource_id
    served = w.existing
    carried = carried_trace(served.source_trace)
    as_read = ("", _prov.fenced_class(served.source_class), w.class_as_read)
    named = trace not in ("", carried) or (requested or "").strip() not in as_read
    return (
        trace or carried,
        decided if named else served.source_class,
        input.source_resource_id or served.source_resource_id,
    )


async def _class_as_read(w: _SetWrite) -> str:
    """The class a read of the version the request is served names with the people of its
    decision's active record (`decision_trust.class_with_people`), for a memory.pin that
    restates a decision row (`_restating_pin`) and names a copied class the row alone is
    not read by (`fenced_class`): a record adds a copied class to a read and no other,
    and none to a row read as `imported`. A caller that pins a row it read sends that
    class back, and `_stored_source` then keeps the stored one. This is the one record
    read of the write path: '' for any other write, which reads none, a pin of another
    memory type among them. '' too where the record's people were not read, for want of
    a record or because the read failed (`decision_trust: people_unread` in `degraded`):
    the class the request names is then stored, as on any write. Of the classes a read
    can name, only `imported` over a stored `external` is looser than the stored one,
    since it ends the row's hold (`probation`): a read names it where the record stores
    `imported` or a class Loom does not know, so a pin that names it keeps the stored
    class with no record read, whatever the record stores now: a class a read may have
    named never ends a hold."""
    existing = w.existing
    requested = (getattr(w.input, "source_class", None) or "").strip()
    if (
        not _restating_pin(w)
        or existing.memory_type != "decision"
        or not _prov.names_copied(requested)
        or _prov.fenced_class(existing.source_class) in (requested, "imported")
    ):
        return ""
    if (existing.source_class, requested) == ("external", "imported"):
        return requested
    # `trust_fields` reads for a decision alone, here its people and nothing else.
    found = await decision_trust.trust_fields(
        w.input.org, [existing], want=decision_trust.ROW_PEOPLE_WIRE
    )
    read = found.get(str(existing.memory_id))
    if read is None or read.people is None:
        return ""
    return decision_trust.class_with_people(
        _prov.fenced_class(existing.source_class), read.people_class
    )


def _stored_support(w: _SetWrite, trace: str, resource_id: str) -> dict[str, str]:
    """The `grounding` and `evidence` columns the write sets, given the trace and the
    resource id its row stores (`_stored_source`). What the row rests on, when the
    server set it for the write (`MemorySetInput._grounding`): the document an accepted
    curator's draft cites, or the checked references of a proposal's citations. Else,
    for a memory.pin that restates the live value and stores the trace and the resource
    id of the version the request is served, the grade and the evidence of that version:
    they are about that trace and that resource. A pin that names another trace or
    another resource id sets neither, as any other write, and a revision resets both
    (`REVISION_RESETS`)."""
    input = w.input
    if input._grounding:
        return {"grounding": input._grounding, "evidence": input._evidence}
    if not _restating_pin(w):
        return {}
    served = w.existing
    if (trace, resource_id) != (carried_trace(served.source_trace), served.source_resource_id):
        return {}
    return {"grounding": served.grounding, "evidence": served.evidence}


def _restating_pin(w: _SetWrite) -> bool:
    """Whether the write is a memory.pin (`MemorySetInput._pin_op`) of the value the
    version the request is served holds: as it was written (`_SetWrite.restated`), or as
    a read serves it (`served_sha256`), which is what a caller that pins a memory it read
    sends back. On ClickHouse a read serves an object without its null members and empty
    objects, and a whole float as an integer, so the two hashes of such a value differ.
    This decides the source fields and the grade alone (`_stored_source`,
    `_stored_support`): the rest of the write reads `_SetWrite.restated`, so a value sent
    as a read serves it is a changed value there."""
    if w.existing is None or not getattr(w.input, "_pin_op", False):
        return False
    return w.restated or w.new_sha == served_sha256(w.existing)


async def _pin_maker(input: MemorySetInput) -> str:
    """Who a new pin of the write records as its maker: the maker of the pin it carries
    from a stored row, else the request (`provenance.hold_mark`)."""
    if input._carried_pin is not None:
        return input._carried_pin
    return await app_provenance.hold_mark() if input.pinned else ""


def _as_restated(input: MemorySetInput, head: MemoryRow) -> tuple[MemorySetInput, str]:
    """A restatement of the live `head`: refused when it would make a pinned row undecided
    (a pin decides), else with the tags `_kept_tags` keeps, and the advisory that names a
    scope it kept ("" for none)."""
    if head.pinned and input.stage == "undecided":
        raise ValidationError(
            "A pin decides: unpin the memory before stage='undecided'.",
            field="stage",
            memory_key=input.memory_key,
        )
    kept = _kept_tags(input, head)
    if kept == input.tags:
        return input, ""
    return input.model_copy(update={"tags": kept}), fact_scope.kept_advisory(input.tags, kept)


def _as_held(input: MemorySetInput, head: MemoryRow) -> MemorySetInput:
    """An agent's restatement of the protected `head`, which weakens nothing it holds: its
    type and end stay, as its scope and repositories do (`_kept_tags`), and its confidence is
    not lowered. A scope or an end the write names itself stays in it, for the commit to
    refuse another scope or an earlier end. An end that has passed is not kept, as a past
    expiry is not (`_set_expiry`): reads would hide the text the write says is true."""
    valid_to = input.valid_to
    if valid_to is None and head.valid_to is not None and head.valid_to > naive_utc_now():
        valid_to = head.valid_to
    return input.model_copy(
        update={
            "memory_type": head.memory_type,
            "valid_to": valid_to,
            "confidence": max(input.confidence, head.confidence),
        }
    )


async def _memory_set_once(input: MemorySetInput, *, embedder: Any = None) -> MemorySetOutput:
    """One pass of memory.set's phases. The shared request state is `w` (_SetWrite).
    Early returns: a lock/pin refusal, the non-embedded path, a dry-run 'rejected', a
    merge, a dry run. `embedder`: one holding the vectors an earlier pass computed."""
    ch = get_client()
    version = next_version()

    input, resolved_memory_type, retyped_from = await _set_resolve_type(input)
    _cfg_task, head, holder, pair, stored_label, asked = await _set_fetch_existing(input, ch)
    # Whether the write's own type and tags make a kind's row, before a held head lends
    # its type (`_judge_kind_again`).
    own_kind_row = labels.is_kind_row(input.memory_type, input.tags)
    existing = pair.served
    _refuse_moved_revision(input, existing if asked is None else asked.served)
    input, holder = await _over_note(input, existing, holder, ch, label=stored_label)
    if existing is None and not input.dry_run:
        # A new live head as the caller sees the key, refused at the org's limit before
        # anything is embedded: a hidden version is never counted.
        await org_quota.refuse(input.org, org_quota.MEMORIES, 1)

    # As sent: the guard sets `pinned` for a restatement of a pinned row too.
    carried = input._carried_pin
    persons_pin = input.pinned and (
        protection_gate.own_call() if carried is None else carried == ""
    )
    # Before the guards: what they checked, the namespace's rules among it, is what the commit
    # holds the write to.
    policy = await pg_memory.policy_generations(input.org) if pg.enabled() else {}
    # Same key, same bytes → a reinforcement. A lock or a pin refuses a changed value before
    # anything is embedded.
    _restated, _pin_refusal = await _guard_existing_row(
        existing, input, retyped_from, holder, label=stored_label
    )
    held = _restated and protection_gate.holds(existing)
    if held and existing is not None:
        resolved_memory_type = existing.memory_type  # `_as_held` keeps it
    # A base64, double-encoded or over-cap value is stored as given (a value is a value), and
    # so is a type memory.search leaves out: the answer says so once per line, a dry run
    # included, by the type the classify hook resolved or a held row keeps, so the agent can
    # fix its side.
    advice = _shape_advice(input.value, resolved_memory_type)
    if _pin_refusal is not None:
        _pin_refusal.advisories = [*_pin_refusal.advisories, *advice]
        return _pin_refusal
    if _restated and existing is not None:
        input, kept_advice = _as_restated(input, existing)
        if kept_advice:
            advice.append(kept_advice)
    if input._branch_unknown and fact_scope.fact_scope_of(input.tags) == "session":
        advice.append(input._branch_unknown)

    if held and existing is not None:
        input = _as_held(input, existing)
    if not input._kind_row and not own_kind_row:
        _judge_kind_again(input, stored_label, existing)
    expires_at = await _set_expiry(input, existing, _cfg_task, resolved_memory_type, held=held)

    w = _SetWrite(
        input=input,
        version=version,
        retyped_from=retyped_from,
        existing=existing,
        expires_at=expires_at,
        restated=_restated,
        held=held,
        persons_pin=persons_pin,
        hold_mark=await _pin_maker(input),
        head=head,
        evidence_class=await _evidence_class(input, existing if _restated else None),
        policy=policy,
        pair=pair,
        label=stored_label,
        asked=asked,
    )
    review = await _review_outcome(w, ch)
    pin_step = await _agents_pin_step(w, ch)
    try:
        # A version the request is not served counts as one of another text in the pass's
        # commit, so the write sends what it sends whether or not that version holds its text.
        with admission.unserved(pair.hidden):
            out = await _set_decided(w, ch, _cfg_task, embedder, review=review)
    except pg_lease.PublicationPending as e:
        if e.answer is not None:  # read by a bulk write that made this one alone
            _answer_stored(e.answer, w, pin_step)
        raise
    finally:
        if w.sent:  # the row may be in, whether a follow-up failed or not
            await _after_stored(w)
    _answer_stored(out, w, pin_step)
    _answer_advice(out, review, advice, input.namespace)
    return out


def _answer_advice(out: MemorySetOutput, review: str, advice: list[str], namespace: str) -> None:
    """What the answer advises: the review rule's advisory first when the row waits for
    review, the value's `advice` last, and a proposal's `next` when it has none."""
    if review and _waits_for_review(out):
        out.advisories = [review_policy.set_advisory(review), *out.advisories]
    out.advisories = [*out.advisories, *advice]
    if out.status == "proposed" and not out.next:
        out.next = proposal_next_hint(namespace)


def _shape_advice(value: Any, memory_type: str) -> list[str]:
    """The advisories of a value stored as given (base64, double-encoded, over the cap) and
    of a type memory.search leaves out, once per line, by the type the write resolved."""
    advice = value_shape_advisories(value, memory_type)
    if unsearchable := NOT_SEARCHABLE_ADVISORIES.get(memory_type):
        advice.append(unsearchable)
    return advice


def _judge_kind_again(input: MemorySetInput, stored_label: Any, held: Any) -> None:
    """A held restatement takes the head's type after `_set_fetch_existing` judged the write
    by its own. A write whose own type and tags make no kind's row, and which the held head
    makes one, is judged again here, whether its writer computed `MemorySetInput._kind_row`
    (false here) or sets none, and refused when its label stores it apart, in a text that
    offers no other type at the key: `_KIND_ROW_HELD_MOVE` for memory.move's new row when
    the row it renames is stored apart (`MemorySetInput._renamed_apart`), whose label no
    call's reads clear; `_KIND_ROW_HELD_APART` when the `held` head is stored apart, since
    every write of the key that is served it takes its label (`_label_over`) and only
    another key stores the content; `_KIND_ROW_HELD` otherwise, a kept write's restatement
    of a held row of the namespace (a write that is not kept is refused over such a row by
    `_refuse_kind_row_apart` first). A writer that set the flag true, memory.move's kept
    redirect among them, was judged there whatever its own type and tags. A write whose
    own type and tags already make a kind's row and whose writer sets no flag (an
    in-process copy of a stored row) is stored where its label puts it."""
    input._kind_row = labels.is_kind_row(input.memory_type, input.tags)
    if input._kind_row and stored_label is not None and stored_label.stored_apart:
        if input._renamed_apart:
            text = _KIND_ROW_HELD_MOVE
        elif held is not None and naming.is_shadow(str(held.namespace)):
            text = _KIND_ROW_HELD_APART
        else:
            text = _KIND_ROW_HELD
        text = text.replace("{what}", _apart_by(stored_label))
        raise labels.not_carried(text, stored_label.names, cause="record")


def _answer_stored(out: MemorySetOutput, w: _SetWrite, pin_step: str) -> None:
    """What the answer says of what the write stored: its label, the row (none on a noop),
    what its chunk step did with the row's value (a dry run's would do), the step an
    agent's pin takes, and, once the row it stored or merged into states its facts
    (`_set_merge` decides a merge's), its notes and the count of its types."""
    out._label = w.label
    if not out.noop or out.dry_run:
        # Planned here for every write, though only a batch entry written alone reads it
        # (`bulk_labels._answer_alone`): a dry run's answer carries no `_row` that reader
        # could plan from.
        planned = set_chunks.planned(w.memory_row, w.input.value)
        out._set_chunks = planned if out.dry_run else planned.stored(out.chunks_written)
    if not out.noop:
        out._row = w.memory_row
        if w.memory_row["pinned_by"] == protection.AGENT:  # not a person's pin said again
            out.next = " ".join(filter(None, [out.next, pin_step]))
        # A row stored apart states no fact in the target (`_relations_and_follow`).
        out._states_facts = graph_holders.states_graph_facts(w.memory_row) and not w.stored_apart
    if out._states_facts:
        out.ontology_notes = write_notes.answered(w.noted.notes)
        out._types_resolved = len(w.noted.types or {})


async def _after_stored(w: _SetWrite) -> None:
    """What follows once the row's insert or commit was sent. Once the row is in, the key's
    versions under the other name go (`_supersede_other_name`, which never raises: the row
    stands): a crash between the two leaves two live versions, which reads resolve by the
    served one, never a key with neither. Then the status of the hypotheses this row's
    evidence or retype changes, judged over the version the caller is served, which the
    row's fields come from (over a hidden one it is a new row): a retry finds the row as
    the head. Last, whatever those did, and whether or not the row was answered as in, the
    links the row reads in the derived shadow are retired again when the judgement before
    the insert retired them (`_SetWrite.retiring`): the row drops a kept entry of a version
    it is written over, lands on a deleted head at its identity there or reads them for more
    readers than the live one, or, with none there, than every live head of its id under its
    key at the others, or finds none. That catches a capture's link written since the
    retirement before the insert; a failure, or a write not confirmed in, is recorded for
    repair, never answered (`labels.retire_narrowed_links_landed`)."""
    try:
        if w.inserted:
            await _supersede_other_name(w)
            await kind_status.after_set([w.memory_row], [w.existing])
    finally:
        await labels.retire_narrowed_links_landed(
            w.memory_row, w.retiring, confirmed=w.inserted, op="memory.set"
        )


async def _review_outcome(w: _SetWrite, ch: Any) -> str:
    """The rule that makes this write a proposal, or the empty string. Asked
    once a pass. Under the rule a covered write is stored as a proposal, as a write that
    sent `proposed` is; a restatement of the served row is stored as it is. A failed read
    refuses the write with 503. A write that sent `proposed` itself reads no rule: its
    row is never one the commit check judges. A write stored apart (`_stored_in` of the
    label it stores) is never held for review, since no reviewer of the target may read
    what it was derived from: one that sends `proposed`, or that the rule would hold, is
    refused 403 `review_required`. So is a disclosure the rule would hold, before it stores
    a row: it publishes its write, and its record would name a row no reader is served."""
    input = w.input
    apart = _stored_in(input, w.label) != input.namespace
    if apart and input.proposed:
        raise _held_apart()
    if input.proposed:
        return ""
    rule = await review_gate.writer_rule(
        ch, input.org, input.namespace, input.user_id, input.session_id, dry_run=input.dry_run
    )
    if not review_policy.proposes(rule, w.existing, w.restated):
        return ""
    if apart:
        raise _held_apart()
    if input._disclosed is not None:
        raise AuthInsufficientError(disclosure.HELD_TEXT, reason="review_required")
    w.input = input.model_copy(update={"proposed": True})
    return rule


async def _agents_pin_step(w: _SetWrite, ch: Any) -> str:
    """The `next` of a pin an agent makes where only people change protected memories; '' for
    any other write. Asked before the commit, which takes the same read of the rule."""
    input = w.input
    if input.dry_run or not input.pinned or w.hold_mark != protection.AGENT:
        return ""
    guarded = await protection_gate.of(input.org, input.namespace, ch=ch)
    return protection.AGENTS_PIN if guarded else ""


def _held_apart() -> AuthInsufficientError:
    """The refusal of a write stored apart that would be held as a proposal."""
    return AuthInsufficientError(review_policy.HELD_APART, reason="review_required")


def _waits_for_review(out: MemorySetOutput) -> bool:
    """Whether the answer is of a row stored as a proposal, or of a dry run of one: a
    merge, a duplicate and a rejection add no served content."""
    if out.dry_run:
        return out.conflict_verdict not in ("merge", "duplicate", "rejected")
    return out.status == "proposed"


async def _set_decided(
    w: _SetWrite, ch: Any, _cfg_task: Any, embedder: Any, *, review: str
) -> MemorySetOutput:
    """The phases of a pass once the review rule's outcome is known. `review`: the rule
    stores the write as a proposal, so a key that holds a fact refuses it after the
    refusals a direct write meets."""
    input, head = w.input, w.head
    await _set_prepare_value(w)
    if input.proposed and not review:
        await _refuse_proposal_over_fact(w)
    await _set_check_if_match(w)
    if review:
        await _refuse_proposal_over_fact(w, review=review)
    if input.held_to_read:
        # The precondition's head was read under the key lock: the version is drawn after
        # it, so only a delete that lands after the read is above it (write_fence).
        w.version = next_version()
    # Above the head it writes over, one from a replica whose clock is ahead included:
    # under Postgres the commit keeps the newer head, a delete's tombstone too.
    if head is not None:
        w.version = version_over(head, w.version)
    if w.existing is not None and w.existing is not head:
        # Above the served version under the other name too, so the new row is the
        # newest the pair serves even before that version is tombstoned.
        w.version = version_over(w.existing, w.version)
    w.class_as_read = await _class_as_read(w)
    _set_build_memory_row(w)
    w.noted = await _set_read_notes(w)

    # Non-searchable type, or a 'high' sensitivity row: single insert is the
    # only work — no embedding row means no search leg can return it.
    if not is_embedded(w.input.memory_type, w.effective_sensitivity):
        _stamp_lifecycle(w.memory_row, None, w.input)
        await _store_label_state(w)
        return await finished(w, _set_plain_insert(w, ch))

    # Searchable: prepare the embedding too, validating its width before calling
    # the embedder. Memory commits before its embedding row is published.
    await codes_state.refuse_width("memory_embeddings", get_embedder().dim)
    if set_after_answer.answers_before_verdict(w) and not await embedding_route.holds_writes(
        w.input.org
    ):
        # An ordinary new memory, or under ClickHouse alone a key's next value: its vectors
        # and verdict follow the answer. An org whose embedding route holds its text when it
        # fails embeds first, so a held call refuses the write with nothing stored.
        return await finished(w, set_after_answer.insert_then_judge(w, ch, _cfg_task, embedder))
    await _set_embed(w, embedder)

    deadline = time.monotonic() + settings.pg_admission_deadline_ms / 1000
    w.admission_deadline = deadline
    while True:
        if pg.enabled() and w.peer_rows is None:
            w.generations = await _verdict_generations(w)
        _cfg, conflict_result, peers_out, _rejected_dry_run = await _set_conflict_verdict(
            w, _cfg_task
        )
        if _rejected_dry_run is not None:
            return _rejected_dry_run

        if conflict_result.verdict == "merge":
            return await _set_merge(w, ch, _cfg, conflict_result, peers_out)
        if conflict_result.verdict == "reverts":
            reverted = await _set_revert(w, ch, conflict_result, peers_out)
            if reverted is not None:
                return reverted
            conflict_result = dataclasses.replace(
                conflict_result,
                verdict="clear",
                peers=[],
                refined_peers=[],
                restore_peer=None,
            )

        # duplicate tier: very-high similarity, canonical-form mismatch.
        # Insert proceeds (unlike merge) with status='duplicate' +
        # duplicate_of pointing at the canonical, surfaced to the caller.
        duplicate_of_id = _stamp_lifecycle(w.memory_row, conflict_result, w.input)

        if w.input.dry_run:
            # The verdict is the answer, unless the commit would refuse the row's value.
            # No loom.memory row, no embedding row, no conflict marks, no supersession, no
            # entity projection, no audit hash (that row records writes; none happened),
            # no write tick. The version is 0 so nothing can mistake it for one.
            await _refuse_as_commit(w, ch)
            return _set_dry_run_answer(w, conflict_result, peers_out, duplicate_of_id)

        await _store_label_state(w)
        try:
            conflict_result = await settled(w, _set_dual_write(w, ch, _cfg, conflict_result))
            break
        except VerdictStale:
            # Writes that are each other's peers commit one at a time; past the
            # deadline the namespace is busier than its admissions can follow.
            if time.monotonic() >= deadline:
                raise ContendedBeforeCommitError(
                    f"commits to {input.namespace!r} kept changing this write's verdict"
                ) from None
            _set_build_memory_row(w)  # the next verdict stamps a fresh row
    if conflict_result.verdict == "clear":
        peers_out = []  # a conflict the mark found no live peer for: none to resolve
    elif conflict_result.verdict == "conflict":
        # As it landed: a refused substitution answers with the peers left live.
        peers_out = set_peers(conflict_result)

    return await finished(
        w,
        finish_followups(
            _set_after_write(w, ch, _cfg, conflict_result, duplicate_of_id, peers_out),
            name="memory.set.after_write",
        ),
    )


def _stamp_lifecycle(
    memory_row: dict[str, Any], conflict_result: Any, input: MemorySetInput
) -> str:
    """The row's lifecycle status before either insert; returns `duplicate_of`.
    A duplicate verdict (the canonical already holds the fact) wins over
    `proposed` (a fact on trial). The plain insert checks no peer and passes no
    verdict: its proposal waits for review like any other."""
    if conflict_result is not None and conflict_result.verdict == "duplicate":
        dup = conflict_result.duplicate_of_id or ""
        memory_row["status"], memory_row["duplicate_of"] = "duplicate", dup
        return dup
    if input.proposed:
        memory_row["status"] = "proposed"
        memory_row["requires_review"] = 1
    return ""


async def _refuse_proposal_over_fact(w: _SetWrite, *, review: str = "") -> None:
    """A proposal may not land on a key that holds an established fact: under any identity
    of the namespace, or in a version of the key under either name that the request is
    served (`w.pair`) — same-key supersession would retire that fact in favour of an
    untested one. A version the request is not served refuses nothing, under either name
    (`key_holds_established_fact` reads both names through the label scope): under the
    other name the proposal leaves it live (`_supersede_other_name`), and under the name
    it lands in it is written over, as by any write. `review`: the namespace's review rule
    made the write a proposal, and the refusal names the correction."""
    import server.memory.store as memory_repo

    input, pair = w.input, w.pair
    held = pair is not None and any(map(review_policy.holds_fact, pair.admitted(pair.live)))
    if not held:
        held = await memory_repo.key_holds_established_fact(
            input.org, input.namespace, input.memory_key
        )
    if held:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "KEY_HOLDS_FACT",
                "message": review_policy.over_fact(review)
                if review
                else (
                    f"{input.memory_key!r} already holds an accepted fact in "
                    f"{input.namespace}; a proposal would retire it. Propose "
                    "under a new key, or revise the fact without `proposed`; under a "
                    "required regression suite the direct write needs passing results "
                    "first."
                ),
            },
        )
