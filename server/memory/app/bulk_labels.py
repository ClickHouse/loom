"""Each entry of a bulk memory write labelled on its own (docs/architecture/labels.md).

`memory.bulk_set`, `memory.import` and a `memory.set_from_messages` write that per-item
reads attribute read every key's live versions under the target and its derived shadow
(`labels.key_pairs`, version and label columns only), then compute every entry's label
before anything is written, from one read of the request's run evidence
(`labels.one_call`), the entry's own declarations (`derived_from`, `derived_from_run`,
`labels`, `derived_from_complete`) and the label of the version it replaces when that
version is served to the writer. An entry whose label is refused
answers that refusal's reason as its verdict and is not written; the others are. An entry
whose label names and drops no namespace, over a key with no version in the shadow and
none hidden from the writer, is written with the rest by the batch path. Every other
entry, and every entry of its key, is written alone as `memory.set` stores a labelled
write: in the target's derived shadow, over the one current version of its key, answered
as the batch answers an entry (a merge with no version, a dry run with a version above 0,
a dry run's pinned rejection as the refusal of the write it stands for) and audited as
the call's op. The entries of one key are written one after another in request order,
`labels.ALONE_AT_ONCE` keys at once. The first `labels.ALONE_MAX` of them are written;
each one past them answers `labelled_entries_over_limit`, and so does every later entry
of its key. A read that fails refuses the whole call before any write; a 5xx of an entry
written alone fails the call once the batch and every other key's writes have ended, the
later entries of its key unwritten, which a retry restates. A repeat of a
`memory.bulk_set` call under its idempotency key would not, once the call has committed a
row (`idempotency.committed`): it answers what was committed. So such a call answers those
entries `write_refused` in place of the 5xx (`_write_keys`), and an entry whose commit's
answer was lost, which may be stored, with the reason `outcome_unknown`, the later ones of
its key, not written, with `not_tried`. A write that is
committed but not yet published (`PublicationPending`) stops no other: the call answers
that refusal, which forbids a retry, only once every entry is settled. An extraction's
entry written alone keeps the batch's scope and extracted marks; an extraction no per-item
read attributes goes whole to the batch path unless a key of it holds a version in the
shadow or one hidden from the writer.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from fastapi import HTTPException
from pydantic import ValidationError as InvalidBody

from server.core import idempotency, naming
from server.core.background import bounded_gather
from server.core.error_summary import error_summary
from server.core.errors import (
    ChecksRequiredError,
    LoomServerError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.core.pg_lease import PublicationPending
from server.memory.api.models_bulk import (
    BLACKLISTED,
    CHECKS_REQUIRED,
    LOCKED,
    PINNED,
    PROTECTED,
    REJECTED,
    REVIEW_REQUIRED,
    WRITE_REFUSED,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
    is_refused,
)
from server.memory.api.models_common import ChecksHeld
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import bulk_set, labels, suite_holds
from server.memory.app.bulk_verdicts import NOT_LANDING
from server.memory.app.set_commit import count_write
from server.memory.domain import labels as label_rules
from server.memory.domain import protection
from server.memory.domain.labels import LabelSet, Pair, RowLabel
from server.memory.store.rows import identity_of, next_version
from server.observability.event_args import validation_error_text
from server.settings import settings

log = logging.getLogger(__name__)

MEMORY_BULK_SET: Final = "memory.bulk_set"
MEMORY_SET_FROM_MESSAGES: Final = "memory.set_from_messages"

# In one word, why an entry that may be stored is not answered as stored.
OUTCOME_UNKNOWN: Final = "outcome_unknown"
# In one word, why an entry after such a one of its key is not written.
NOT_TRIED: Final = "not_tried"
# What `next` says of an entry left out of a call whose key a repeat only replays.
_RESEND: Final = "send it again under another idempotency key"

# The verdict of an entry written alone that its write refused, by the refusal's code; any
# other 4xx answers `WRITE_REFUSED`.
_VERDICT_OF_CODE: Final[dict[str, str]] = {
    "PINNED_CONFLICT": PINNED,
    "LOCKED": LOCKED,
    "BLACKLISTED": BLACKLISTED,
    "CHECKS_REQUIRED": CHECKS_REQUIRED,
    "KEY_HOLDS_FACT": REVIEW_REQUIRED,
}
# The fields of an entry a write alone stores no column or row for, each with its default:
# an entry that leaves one at it loses nothing.
_BATCH_ONLY: Final[dict[str, Any]] = {
    name: _BulkSetEntry.model_fields[name].get_default(call_default_factory=True)
    for name in (
        "concepts",
        "derived",
        "question_topic",
        "temporal_anchor",
        "temporal_confidence",
        "topics",
    )
}
# The fields of the call a labelled entry's write takes as its own.
_CALL_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & (
    set(MemoryBulkSetInput.model_fields) - {"entries"}
)
_ENTRY_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & set(_BulkSetEntry.model_fields)


class Labelled(NamedTuple):
    """What `write_labelled` came to: its answer, each entry's label (None for one its label
    refused), and the refusal its caller raises once all that follows the write is done, for a
    write committed but not yet published. When that refusal has no `answer`, a step after a
    commit failed: `out` still answers each entry a refusal left out, and what it says of a
    stored one is not whole."""

    out: MemoryBulkSetOutput
    found: list[LabelSet | None]
    unpublished: PublicationPending | None


async def handle_memory_bulk_set_op(input: MemoryBulkSetInput) -> MemoryBulkSetOutput:
    """memory.bulk_set over the wire: each entry labelled on its own. The refusal of a write
    not yet published names every entry that was not stored, or may not be."""
    # A long searchable value is chunked as memory.set chunks one. Extraction and
    # memory.append_batch leave the option off.
    wrote = await write_labelled(input, op=MEMORY_BULK_SET, chunk_long_values=True)
    if wrote.unpublished is not None:
        raise wrote.unpublished.naming(
            (i, r.memory_key, r._refusal_word or r.conflict_verdict)
            for i, r in enumerate(wrote.out.written)
            if is_refused(r)
        )
    return wrote.out


async def write_extracted(
    input: MemoryBulkSetInput, *, attributed: bool
) -> tuple[MemoryBulkSetOutput, frozenset[str], PublicationPending | None]:
    """The bulk write of an extraction (`memory.set_from_messages`), the keys of the rows
    it stores apart from the target, in its derived shadow, and the refusal its caller
    raises, once the rest of the call is written, when rows of it are committed but not yet
    published. One that per-item reads attribute (`attributed`) has each entry settled by
    them (`write_labelled`): labelled with their items, kept in their person's own scope or
    withheld for their writer. So does one with a key whose live version only a write alone
    handles (`_written_alone`), which the batch path would leave live beside a second
    version. Any other takes the batch path, which stores none apart. A refusal that does not
    know its results is raised."""
    pairs = None if attributed else await _key_versions(input)
    if pairs is not None and not any(map(_written_alone, pairs.values())):
        batch, unpublished = await _write_batch(input)
        return _known(batch, unpublished), frozenset(), unpublished
    wrote = await write_labelled(input, op=MEMORY_SET_FROM_MESSAGES, pairs=pairs)
    raise_unknown(wrote.unpublished)
    apart = frozenset(
        e.memory_key
        for e, label in zip(input.entries, wrote.found, strict=True)
        if label is not None and label.stored_apart
    )
    return wrote.out, apart, wrote.unpublished


async def _key_versions(input: MemoryBulkSetInput) -> dict[str, Pair[dict[str, Any]]]:
    """The live versions of an unattributed extraction's keys (`labels.key_pairs`); none
    for a capture held for review, whose facts wait beside them, and none with auth off,
    when no read is served the shadow. A queued capture's replay binds no token, so it is
    served no shadow version: a fact over one is written alone into the target, unlabelled
    and compared against no hidden version, and its write supersedes that version."""
    if input._propose or not settings.auth_actually_required():
        return {}
    return await labels.key_pairs(identity_of(input), [e.memory_key for e in input.entries])


async def write_labelled(
    input: MemoryBulkSetInput,
    *,
    op: str,
    dry_run: bool = False,
    reinforce: bool = True,
    pairs: Mapping[str, Pair[dict[str, Any]]] | None = None,
    **batch: Any,
) -> Labelled:
    """The bulk write of `input` for `op`, each entry labelled first. `reinforce`: whether
    the batch reinforces the row that holds a restated or merged fact, and a write alone the
    row it merges into.
    `pairs`: the keys' live versions when the caller read them (`labels.key_pairs`).
    `batch`: the other options of the batch path (`handle_memory_bulk_set`) for the
    entries it writes. Every result carries `label_checked` and `input_namespaces`. The
    entries' labels and the settle of each entry written alone over the version it revises
    share one read of the call's evidence, readers and item sets (`labels.one_call`). An
    entry refused before a write counts `rejected` on `loom.memory.writes`, as memory.set
    counts the refusal of its label, also in a call that then raises; the batch path and a
    write alone count their own. A batch that fails before its commit counts none, and each
    entry that was to be written alone after it counts `error`.
    A write committed but not yet published leaves the other entries to be written, and its
    refusal is returned, that of one whose own follow-up failed before any other's."""
    with labels.one_call():
        ctx = labels.WriteContext.current(
            input.org,
            input.namespace,
            op,
            user_id=input.user_id,
            requested=input.per_item_outcome,
            dry_run=dry_run,
        )
        keys = [e.memory_key for e in input.entries]
        if pairs is None:
            pairs = await labels.key_pairs(identity_of(input), keys)
        found = [
            await labels.entry_label(ctx, _declared(e), replaced=_served(pairs.get(e.memory_key)))
            for e in input.entries
        ]
        results: list[_BulkSetResult | None] = [None] * len(found)
        apart: set[str] = set()
        for i, f in enumerate(found):
            if isinstance(f, ValidationError):
                results[i] = _refused(keys[i], f)
            elif labels.carries_label(f) or _written_alone(pairs.get(keys[i])):
                apart.add(keys[i])
        # A key with one entry written alone has all of them written alone, in request order,
        # so an entry past the bound is followed only by entries of its key past it too.
        alone = [i for i, k in enumerate(keys) if results[i] is None and k in apart]
        plain = [i for i, k in enumerate(keys) if results[i] is None and k not in apart]
        past = labels.past_alone_max()
        for i in alone[labels.ALONE_MAX :]:
            results[i] = _refused(keys[i], past)
        bodies: dict[int, MemorySetInput] = {}
        for i in alone[: labels.ALONE_MAX]:
            try:
                bodies[i] = _alone_body(
                    input,
                    input.entries[i],
                    _label(found[i]),
                    op=op,
                    dry_run=dry_run,
                    reinforce=reinforce,
                )
            except InvalidBody as e:
                refused = _write_refused_result(
                    keys[i], "VALIDATION_FAILED", validation_error_text(e.errors())
                )
                update = labels.reply_fields(_label(found[i]), stored=False)
                results[i] = refused.model_copy(update=update)
        for i in plain:  # recorded by the batch's audit row
            input.entries[i]._label = _label(found[i])
        if not dry_run:  # a dry run is no write
            for _ in range(len(found) - len(plain) - len(bodies)):
                count_write("rejected")
        writes = {i: (body, _label(found[i])) for i, body in bodies.items()}
        out, unpublished = await _write_plain(
            input, plain, len(bodies), dry_run=dry_run, reinforce=reinforce, **batch
        )
        for i, r in zip(plain, out.written, strict=True):
            # A batch entry stored a row when it answers a version, but on a dry run.
            stored = bool(r.version) and not dry_run
            if stored:
                labels.count_stored(op, _label(found[i]))
            results[i] = r.model_copy(update=labels.row_fields(_label(found[i]), stored=stored))
        skipped = _call_options_skipped(input)
        done, late = await _write_keys(ctx, writes)
        listed = MemoryBulkSetOutput(written=[])  # the lists of the entries written alone
        for i in bodies:
            results[i] = _answer_alone(
                input.entries[i], _label(found[i]), done[i], listed, skipped=skipped
            )
        _merge_lists(out, listed, keys)
        if any(e.entity_types is not None for e in input.entries):
            # The pairs that resolved for each entry written alone; none for one stored apart,
            # which states no fact in the target.
            answers = (done[i] for i in bodies)
            typed = sum(a._types_resolved for a in answers if isinstance(a, MemorySetOutput))
            out.types_resolved = (out.types_resolved or 0) + typed
        out.written = [r for r in results if r is not None]
        out.applied = labels.per_item_applied(f for f in found if isinstance(f, LabelSet))
        out.labels_applied = sum(
            e.labels is not None and isinstance(f, LabelSet)
            for e, f in zip(input.entries, found, strict=True)
        )
        _raise_lone_lost(out)
        labelled = [f if isinstance(f, LabelSet) else None for f in found]
        return Labelled(out, labelled, _first_pending(unpublished, *late))


def _first_pending(*refusals: PublicationPending | None) -> PublicationPending | None:
    """The refusal a call answers: one that does not know its results before any other."""
    pending = [e for e in refusals if e is not None]
    return min(pending, key=lambda e: e.answer is not None, default=None)


def raise_unknown(refusal: PublicationPending | None) -> None:
    """Raise a refusal that does not know its results (`Labelled`), for a caller whose next
    steps need them."""
    if refusal is not None and refusal.answer is None:
        raise refusal


def _raise_lone_lost(out: MemoryBulkSetOutput) -> None:
    """Raise the error that lost the answer of the call's one commit, when that commit holds
    every entry the call left out: a repeat then answers it if it landed, and runs the call
    if not. Beside any other entry not stored, a repeat would lose that one."""
    rows = idempotency.committed()
    errors = {id(r.lost): r.lost for r in rows}
    lost = rows[0].lost if len(errors) == 1 else None
    left_out = {r._refusal_word for r in out.written if is_refused(r)}
    if lost is not None and left_out == {OUTCOME_UNKNOWN}:
        raise lost


async def _write_plain(
    input: MemoryBulkSetInput, plain: list[int], alone: int, **options: Any
) -> tuple[MemoryBulkSetOutput, PublicationPending | None]:
    """`_write_batch` of the entries at `plain`, none for an empty list. A batch that fails
    in a step after its commit still answers what it stored and refused, when it is not yet
    published or a repeat of the request would answer the commit (`idempotency.committed`)
    and so leave out what the batch refused and every entry still to be written; one whose
    commit's answer was lost answers its rows as unknown. When its error is raised, the
    `alone` entries still to be written alone each count `error`, but on a dry run."""
    if not plain:
        return MemoryBulkSetOutput(written=[]), None
    batch = input.model_copy(update={"entries": [input.entries[i] for i in plain]})
    batch._answer = []
    try:
        out, unpublished = await _write_batch(batch, **options)
    except Exception as e:
        rows = idempotency.committed()
        if not rows:
            for _ in range(0 if options["dry_run"] else alone):  # never sent: the call ends
                count_write("error")
            raise
        out, unpublished = batch._answer[0](), None
        if any(r.lost for r in rows):
            _answer_lost(out)
        else:
            failure = _failure(e, "a step after a bulk write's commit")
            code = labels.refused_detail(failure)["code"]
            for r in out.written:
                if r.version:
                    r.next = " ".join(filter(None, [r.next, _late_step(code)]))
    return out or batch._answer[0](), unpublished


def _answer_lost(out: MemoryBulkSetOutput) -> None:
    """Answer the entries `out` says are stored as unknown: their commit's answer was lost."""
    out.written = [_lost_result(r.memory_key) if r.version else r for r in out.written]
    out.proposed, out.duplicates, out.conflicted, out.retyped = [], [], [], []


def _lost_result(memory_key: str) -> _BulkSetResult:
    result = _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=WRITE_REFUSED,
        next="POSTGRES_UNAVAILABLE: the commit's answer was lost, so the entry may be stored. "
        f"Read its key; if it is not there, {_RESEND}",
    )
    result._refusal_word = OUTCOME_UNKNOWN
    return result


def _not_tried(memory_key: str) -> _BulkSetResult:
    result = _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=WRITE_REFUSED,
        next="not tried: an earlier entry of this key has an unknown outcome. "
        f"Read the key, then {_RESEND}",
    )
    result._refusal_word = NOT_TRIED
    return result


def _late_step(code: str) -> str:
    return f"stored; a step after the write failed: {code}"


async def _write_batch(
    batch: MemoryBulkSetInput, **options: Any
) -> tuple[MemoryBulkSetOutput | None, PublicationPending | None]:
    """The batch write's answer, and its refusal when it is committed but not yet published:
    then the answer is None when what it stored is not known."""
    try:
        return await bulk_set.handle_memory_bulk_set(batch, **options), None
    except PublicationPending as e:
        return e.answer, e


def _known(
    out: MemoryBulkSetOutput | None, unpublished: PublicationPending | None
) -> MemoryBulkSetOutput:
    """A batch's answer, or its refusal raised when that does not know it."""
    if out is not None:
        return out
    assert unpublished is not None  # `_write_batch` answers one or the other
    raise unpublished


def _merge_lists(out: MemoryBulkSetOutput, alone: MemoryBulkSetOutput, keys: list[str]) -> None:
    """Merge the lists that name the entries written alone (`alone`'s) into the batch's
    (`out`'s), each such list then in request order: each key at the place of its first
    entry in the request (`keys`). No key is in both."""
    place = {k: n for n, k in enumerate(dict.fromkeys(keys))}

    def at(item: str | ChecksHeld) -> int:
        return place[item if isinstance(item, str) else item.memory_key]

    for name, items in alone:
        if isinstance(items, list) and items:
            setattr(out, name, sorted([*getattr(out, name), *items], key=at))


def _call_options_skipped(input: MemoryBulkSetInput) -> tuple[str, ...]:
    """The options of the call that the batch would run and a write alone does not: the
    model-written context line, and value-update detection when it is on for the call."""
    on = {
        "contextualize": input.contextualize,
        "detect_updates": bulk_set.value_updates_enabled(input.detect_updates),
    }
    return tuple(name for name, enabled in on.items() if enabled)


def _declared(entry: _BulkSetEntry) -> labels.Declared:
    refs = [labels.parse_ref(r) for r in entry.derived_from or ()]
    return labels.Declared.of(entry, refs)


def _served(pair: Pair[dict[str, Any]] | None) -> RowLabel | None:
    """The label of the version the writer is served at the key, None for none."""
    return None if pair is None or pair.served is None else label_rules.row_label(pair.served)


def _written_alone(pair: Pair[dict[str, Any]] | None) -> bool:
    """Whether the key holds a live version only a write alone handles: one under the
    derived shadow, which only a write alone supersedes, or one hidden from the writer,
    which the batch path, reading the key with no label scope, would compare against."""
    return pair is not None and (
        bool(pair.hidden) or any(naming.is_shadow(str(r["namespace"])) for r in pair.live)
    )


def _label(found: LabelSet | ValidationError) -> LabelSet:
    assert isinstance(found, LabelSet)  # a refused entry is answered, never written
    return found


def _refused(memory_key: str, e: ValidationError) -> _BulkSetResult:
    """The result of an entry whose label a write of it alone would refuse, or that the
    call's bound on writes alone refuses: the refusal's reason as its verdict."""
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=str(e.to_detail()["reason"]),
        next=labels.refusal_text(e),
    )


def _alone_body(
    input: MemoryBulkSetInput,
    entry: _BulkSetEntry,
    label: LabelSet,
    *,
    op: str,
    dry_run: bool,
    reinforce: bool,
) -> MemorySetInput:
    """`entry` as the memory.set its write alone is, under `label`, audited as `op`; a merge
    reinforces the row merged into only with `reinforce`. It waits for its verdict, as every
    entry of the batch does."""
    body = MemorySetInput.model_validate(
        {
            **input.model_dump(include=_CALL_FIELDS),
            **entry.model_dump(include=_ENTRY_FIELDS),
            "dry_run": dry_run,
            "wait_for_verdict": True,
        }
    )
    body._grounding, body._evidence = entry.grounding, entry.evidence
    body._label, body._reinforce, body._audited_as = label, reinforce, op
    body._states_scope, body._extracted = input._states_scope, input._extracted
    return body


# What an entry's write alone came to: the result of an entry whose label that write
# refused, the write's answer, or the 4xx that refused the write.
type _Done = _BulkSetResult | MemorySetOutput | HTTPException | LoomServerError


async def _write_keys(
    ctx: labels.WriteContext,
    labelled: Mapping[int, tuple[MemorySetInput, LabelSet]],
) -> tuple[dict[int, _Done], list[PublicationPending]]:
    """What each write alone of `labelled` (entry index -> its body and label) came to
    (`_write_alone`), and the refusals of those committed but not yet published: the entries
    of one key one after another in request order, so the later one is written over the
    earlier, and `labels.ALONE_AT_ONCE` keys at once. A 5xx fails the call once every other
    key's writes have ended; the later entries of its key are not written.

    Once the request has committed a row under its idempotency key, in this call's batch
    too, a repeat runs nothing (`idempotency.committed`), so a 5xx does not fail the call:
    an entry whose own row is in comes to that row (`_stored_past`), one whose commit's
    answer was lost to `_lost_result`, with the later ones of its key to `_not_tried`, and
    any other to the error, with the later ones of its key (`_left_out`)."""
    by_key: dict[str, list[int]] = {}
    for i, (body, _) in labelled.items():
        by_key.setdefault(body.memory_key, []).append(i)

    done: dict[int, _Done] = {}
    unpublished: list[PublicationPending] = []
    failed: dict[int, Exception] = {}
    unsent: dict[int, int] = {}  # an entry after a failed one of its key -> that one

    async def one_key(indices: list[int]) -> None:
        for n, i in enumerate(indices):
            key = labelled[i][0].memory_key
            before = len(idempotency.committed())
            error: Exception | None = None
            try:
                done[i] = got = await _write_alone(ctx, *labelled[i])
                error = got if isinstance(got, HTTPException | LoomServerError) else None
            except PublicationPending as e:
                unpublished.append(e)
                done[i] = e.answer or _stored_past(key, _row_since(before, key), e)
            except Exception as e:  # noqa: BLE001 — raised below, or answered on its entries
                error = failed[i] = e
            if error is None:
                continue
            if row := _row_since(before, key):
                failed.pop(i, None)
                if row.lost is None:
                    done[i] = _stored_past(key, row, error)
                    continue
                for j in indices[n:]:
                    if j != i:
                        count_write("error")
                    answer = _lost_result(key) if j == i else _not_tried(key)
                    update = labels.reply_fields(labelled[j][1], stored=False)
                    done[j] = answer.model_copy(update=update)
                return
            if i in failed:
                unsent.update(dict.fromkeys(indices[n + 1 :], i))
                return

    keys = list(by_key.values())
    ended = await bounded_gather(
        labels.ALONE_AT_ONCE, [one_key(k) for k in keys], return_exceptions=True
    )
    for got in ended:
        if isinstance(got, BaseException):
            raise got
    if failed:
        for j in unsent:
            if not labelled[j][0].dry_run:
                count_write("error")
        if not idempotency.committed():
            raise failed[min(failed)]
        ended_in = {i: _failure(e, "a labelled entry's write") for i, e in failed.items()}
        done.update(ended_in)
        for j, i in unsent.items():
            done[j] = _left_out(labelled[j][0].memory_key, ended_in[i], labelled[j][1])
    return done, unpublished


def _row_since(before: int, key: str) -> idempotency.CommittedRow | None:
    """The row of `key` the request committed, or may have, past its first `before` rows."""
    return next((r for r in idempotency.committed()[before:] if r.memory_key == key), None)


def _failure(e: Exception, what: str) -> HTTPException | LoomServerError:
    """What an entry answers for `e`, in which `what` ended: an error with no code of its own
    as the transports answer it, its text, which can quote a statement, in the log alone."""
    if isinstance(e, HTTPException | LoomServerError):
        log.warning("%s failed: %s", what, error_summary(e))
        return e
    log.error("%s failed", what, exc_info=e)
    return HTTPException(500, {"code": "INTERNAL_ERROR", "message": "internal error"})


def _stored_past(key: str, row: idempotency.CommittedRow | None, e: Exception) -> MemorySetOutput:
    """The answer of a write alone that is committed and failed with `e` after it: its `row`,
    as a repeat of the call answers it (None: not noted, under no key). Its verdict and what
    followed it are not known."""
    failure = _failure(e, "a step after a labelled entry's commit")
    code = str(labels.refused_detail(failure)["code"])
    return MemorySetOutput(
        version=row.version if row is not None else 0,
        memory_id=row.memory_id if row is not None else "",
        memory_key=key,
        status=row.status if row is not None else "",
        next=_late_step(code),
    )


async def _write_alone(ctx: labels.WriteContext, body: MemorySetInput, label: LabelSet) -> _Done:
    """`body` written as memory.set writes a labelled write, counted and refused as the
    call's op: a label that holds a person's entry makes the row that person's
    (`labels.file_under_person`), and the write stores the label set and removal entries
    of the label its row stores right before the row. The result of an entry whose label
    that refuses, the write's answer, or the 4xx that refused the write, which offers no
    request to a person, as the batch's own entries offer none. A 5xx is raised."""
    from server.memory.app import write

    try:
        body._label = await labels.file_under_person(ctx, label, body)
    except ValidationError as e:  # a label for one person, sent for another user
        if not body.dry_run:
            count_write("rejected")
        return _refused(body.memory_key, e)
    except Exception:
        if not body.dry_run:
            count_write("error")  # the write below, which counts its own, is not reached
        raise
    # A kind's row is refused a label stored apart, as memory.set refuses it.
    body._kind_row = labels.is_kind_row(body.memory_type, body.tags)
    try:
        with protection.unanswered():
            return await write.handle_memory_set(body, op=body._audited_as)
    except (HTTPException, LoomServerError) as e:
        if e.status_code >= 500:
            raise
        return e


def _answer_alone(
    entry: _BulkSetEntry,
    label: LabelSet,
    done: _Done,
    out: MemoryBulkSetOutput,
    *,
    skipped: tuple[str, ...],
) -> _BulkSetResult:
    """The result of `entry` written alone under `label` (`done`, what the write came to),
    as the batch answers an entry: with the version and id the batch would answer
    (`_stored`) and, for a row it stores, what its chunk step did with the value, listed
    in `out` where the batch lists its verdict; a 4xx refusal of the write, and the one a
    dry run's pinned rejection stands for, as the batch answers it. Its `next` names the
    call options (`skipped`) and the entry fields, set off their defaults, that the write
    alone did not apply. A stored row's label columns ride it too, off the wire
    (`_BulkSetResult._stored_label`)."""
    if isinstance(done, _BulkSetResult):
        return done
    if isinstance(done, HTTPException | LoomServerError):
        return _write_refused(entry.memory_key, done, out, label)
    if done._refusal is not None:
        refused = _answer_refusal(entry.memory_key, done._refusal, out, label)
        if done.advisories:
            refused.advisories = [*refused.advisories, *done.advisories]
        return refused
    _list(out, entry.memory_key, done)
    dropped = [*skipped, *(f for f, unset in _BATCH_ONLY.items() if getattr(entry, f) != unset)]
    note = f"stored alone for its label, without {', '.join(dropped)}" if dropped else ""
    version, memory_id = _stored(done)
    result = _BulkSetResult(
        memory_key=entry.memory_key,
        version=version,
        memory_id=memory_id,
        conflict_verdict=done.conflict_verdict,
        peers=done.peers,
        ontology_notes=done.ontology_notes,
        next=" ".join(n for n in (done.next, note) if n),
        advisories=list(done.advisories),
        **labels.row_fields(done._label or label, stored=not done.noop),
    )
    if version:
        result._set_chunks = done._set_chunks
        if done._row:
            result._stored_label = label_rules.label_ids(done._row)
    return result


def _stored(written: MemorySetOutput) -> tuple[int, str]:
    """The version and row id an entry written alone answers, as the batch answers its
    own: none for a merge, which stores no row (memory.set answers it with the version it
    drew before the verdict and the id of the row merged into); a version above 0 for any
    other verdict of a dry run, which memory.set answers as 0 and an import would read as
    a key that holds the text already."""
    if written.conflict_verdict == "reverts":
        # The row stored is the one restored, which memory.set names.
        return written.version, written.memory_id
    if written.conflict_verdict in NOT_LANDING:
        return 0, ""
    return (next_version() if written.dry_run else written.version), written.memory_id


def _list(out: MemoryBulkSetOutput, memory_key: str, written: MemorySetOutput) -> None:
    """Name an entry written alone in the call's lists the batch fills for its verdict."""
    if written.status == "proposed" and memory_key not in out.proposed:
        out.proposed.append(memory_key)
    listed = {
        "merge": out.merged,
        "duplicate": out.duplicates,
        "conflict": out.conflicted,
    }.get(written.conflict_verdict)
    if listed is not None:
        listed.append(memory_key)
    if written.retyped_from:
        out.retyped.append(memory_key)


def _write_refused(
    memory_key: str, e: HTTPException | LoomServerError, out: MemoryBulkSetOutput, label: LabelSet
) -> _BulkSetResult:
    """The result of a labelled entry its own write refused with a 4xx (`_answer_refusal`),
    or that a 5xx left unwritten (`_left_out`);
    a refusal that names no code is answered by its status. Past `kept_label_max_items`
    once settled over the version it revises, the entry is answered as when its own reads
    pass it (`_refused`): one cause, one reason."""
    if isinstance(e, PerItemLabelOverLimitError):
        return _refused(memory_key, e)
    if e.status_code >= 500:
        return _left_out(memory_key, e, label)
    # Served as the batch serves its own: the entry carried its value.
    held = [
        suite_holds.held_entry(h, value_carried=True)
        for h in (e.held if isinstance(e, ChecksRequiredError) else ())
    ]
    return _answer_refusal(memory_key, labels.refused_detail(e), out, label, held=held)


def _left_out(
    memory_key: str, e: HTTPException | LoomServerError, label: LabelSet
) -> _BulkSetResult:
    """The result of an entry the 5xx `e` of its write, or of an earlier one of its key, left
    unwritten in a call whose repeat replays its commit (`_write_keys`)."""
    no = labels.refused_detail(e)
    # Not the error's message, which can say to retry the call.
    code, reason = str(no["code"]), str(no.get("reason", ""))
    result = _write_refused_result(memory_key, code, _RESEND, reason)
    return result.model_copy(update=labels.reply_fields(label, stored=False))


def _answer_refusal(
    memory_key: str,
    detail: Mapping[str, Any],
    out: MemoryBulkSetOutput,
    label: LabelSet,
    *,
    held: Sequence[ChecksHeld] = (),
) -> _BulkSetResult:
    """The result of a labelled entry its write alone refuses with `detail` (its message saying
    why; `held`, a required suite's entries): a code the batch path answers per entry (a
    pinned, protected or locked key, a pinned peer, the blacklist, a required suite, a key that
    holds an accepted fact) as the batch answers and lists it, any other as `WRITE_REFUSED`
    with the code in `next`."""
    code = str(detail.get("code", ""))
    verdict = _VERDICT_OF_CODE.get(code)
    message = str(detail.get("message", ""))
    if verdict is None:
        result = _write_refused_result(memory_key, code, message, str(detail.get("reason", "")))
        return result.model_copy(update=labels.reply_fields(label, stored=False))
    blocker = str(detail.get("pinned_blocker_id", ""))
    if verdict == PINNED and detail.get("memory_key") != memory_key:
        verdict = REJECTED  # a pinned peer, not the key's own row
    if verdict == LOCKED and detail.get("reason") == PROTECTED:
        # A memory only a person changes, which the refusal names by its id.
        verdict, blocker = PROTECTED, str(detail.get("memory_id", ""))
    if verdict == CHECKS_REQUIRED:
        out.skipped_checks_required.extend(held)
    else:
        {
            PINNED: out.skipped_pinned,
            REJECTED: out.rejected_pinned,
            PROTECTED: out.skipped_protected,
            LOCKED: out.skipped_locked,
            BLACKLISTED: out.skipped_blacklisted,
            REVIEW_REQUIRED: out.skipped_review_required,
        }[verdict].append(memory_key)
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=verdict,
        next=message,
        pinned_blocker_id=blocker,
        **labels.reply_fields(label, stored=False),
    )


def _write_refused_result(
    memory_key: str, code: str, message: str, reason: str = ""
) -> _BulkSetResult:
    """The result of an entry its write alone refused with a code the batch path does
    not answer per entry: `WRITE_REFUSED`, `next` naming the code and why."""
    result = _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=WRITE_REFUSED,
        next=f"{code}: {message}" if message else code,
    )
    result._refusal_word = labels.refusal_word(code, reason)
    return result
