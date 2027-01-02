"""memory.cross_promote and memory.copy_to: a memory copied into another
namespace as a fresh row that names its source, stored with its search document. `copy_one`
is the write of a copy rule's run: one source memory proposed as the destination's copy of
it, which the embedding worker embeds.

Every copy computes its own label from the row it copies (`labels.label_for_copy`): a copy
whose label names a namespace is stored in the destination's derived shadow, and its
removals are entered in the destination's summary. A copy of a decision's or another kind's
row whose label would store it there is refused by `labels.label_for_copy`."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from server.auth.context import current_auth
from server.core import label_scope, naming, pg, pg_lease
from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.hashing import served_row_value
from server.core.listed_names import quoted_name, quoted_scope
from server.core.naming import WILDCARD_REFUSED
from server.core.vectors import codes_state
from server.embedding import get_embedder
from server.embedding.documents import document_vectors
from server.identity.app.namespace_autoregister import refuse_new_name
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.llm.embedding_route import Stored
from server.memory.api.models_lifecycle import (
    MemoryCopyToInput,
    MemoryCopyToOutput,
    MemoryCrossPromoteInput,
    MemoryCrossPromoteOutput,
)
from server.memory.app import after_write, labels, pin_guard
from server.memory.app.expiry import anonymizes
from server.memory.app.provenance import acting_actor
from server.memory.domain import admission, lock, protection, review_policy, trust
from server.memory.domain import labels as label_rules
from server.memory.domain.copy_outcome import (
    Outcome,
    deciding_copy,
    is_copy_of,
    outcome_with,
    source_exclusion,
    without_hidden_rows,
)
from server.memory.domain.copy_rules import UNATTENDED_TRIGGERS, LabelBound, LabelKey, label_key
from server.memory.domain.delete_marks import copied_trace, copy_rule_of, set_aside_marked
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.grounding import CITED
from server.memory.domain.memory_types import is_embedded
from server.memory.domain.record_kinds import CLEAN_UP, PRIVATE_TO
from server.memory.domain.sensitive_retention import sensitive_retention
from server.memory.store import pg_memory, protection_gate, review_gate
from server.memory.store.lifecycle import hear_new_rows
from server.memory.store.rows import ROW_SIGNALS, next_version, search_document_row, version_over
from server.settings import settings

if TYPE_CHECKING:
    from server.core.label_scope import LabelScope
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.domain.labels import LabelSet, Pair
    from server.memory.store import IdentityKey, MemoryRow

# What a copy into another namespace resets: the row is a new memory there,
# so its lifecycle, usage, lock and capture timer start over, and it holds no capture
# origin (no capture token for that namespace wrote it). Its label columns are its own
# (`copied_memory_row`'s `label`), never the source's as stored, and it cites no run: no
# read checks `derived_from_run`, and the destination's snapshot refuses a namespace that
# holds a row citing one during an upgrade (`labels_not_in_release`). Everything else —
# facets, validity anchors, sensitivity, grounding (a `cited` source's excepted, see
# `copied_memory_row`), attestation (bound to the content, which is the same) — is carried
# from the source. The expiry is neither: `copied_memory_row` carries one that anonymizes
# the source and resets any other (`_NO_EXPIRY`).
_COPY_RESETS: dict[str, Any] = {
    "user_id": "-",
    "session_id": "-",
    "run_id": "-",
    "derived_from_run": "",
    "tombstoned_at": None,
    "capture_demote_days": None,
    "pinned": 0,
    "status": "active",
    "conflict_with": [],
    "duplicate_of": "",
    "superseded_by": "",
    "rejection_reason": "",
    "invalid_at": None,
    "redacted_at": None,
    "redaction_reason": "",
    "recall_count": 0,
    "last_recalled_at": None,
    "evidence_count": 1,
    "reinforcement_count": 1,
    "lock_mode": "",
    "lock_reason": "",
    "lock_until": None,
    "locked_by": "",
    "locked_at": None,
    "source_class": "imported",
    "capture_origin": "",
    "capture_sha256": "",
}
# The expiry columns of a copy that carries none of its source's.
_NO_EXPIRY: dict[str, Any] = {"expires_at": None, "on_expire": "", "expire_reason": ""}


def copied_memory_row(
    src: MemoryRow,
    *,
    org: str,
    namespace: str,
    agent: str,
    memory_key: str,
    memory_id: str,
    version: int,
    value: str,
    from_memory_id: str | None,
    from_namespace: str,
    actor: str,
    now: datetime | None = None,
    proposed: bool = False,
    origin: str | None = None,
    label: Mapping[str, Any] | None = None,
    user_id: str = "-",
) -> dict[str, Any]:
    """The loom.memory row memory.copy_to / memory.cross_promote write: every persisted
    column through the builder, so a copy keeps the source's `sensitivity`, validity
    anchors, grounding and attestation; the references of a `cited` source are dropped
    with its grade, unless the source is namespace-wide and the copy stays in its
    namespace. `proposed` stores the copy as a proposal, which is served only once a
    review accepts it. `origin` is stored as the copy's
    `source_trace`; without it the source's trace is carried, less a marker only the
    server writes (`copied_trace`). A set-aside decision's trace takes memory.set_aside's
    prefix (`set_aside_marked`), which tells the upstream rule to read its state. A copy of
    a private note is an ordinary memory: it drops the tag that names the note's team. A
    copy also drops the mark of the automatic clean-up, which never took it. `label`: the
    label columns the copy stores (`labels.label_columns`); without it the copy stores
    none, whatever the source's columns hold. `user_id`: the user the copy is filed under,
    the person of its label's person entry, '-' for a label with none.

    An expiry that anonymizes the source (`expiry.anonymizes`) is a promise to remove its
    text, which the copy holds too: the copy carries the source's `expires_at`,
    `on_expire` and `expire_reason`. An expiry that deletes or demotes the source is that
    row's own and is not carried. A `medium` or `high` copy then takes the sensitive
    retention window as a memory.set of its text does (`sensitive_retention`): one with no
    expiry starts a window, and a carried end later than the window is pulled in."""
    from server.memory.store import build_memory_version_row, uuid_or_none

    stamp = now or naive_utc_now()
    review: dict[str, Any] = {"status": "proposed", "requires_review": 1} if proposed else {}
    if getattr(src, "grounding", "") == CITED and not (
        namespace == src.namespace and (src.user_id, src.session_id) == ("-", "-")
    ):
        # A copy is read by every reader of its namespace. The references name documents
        # of the source's namespace, and those of a user's or a session's row may name
        # another namespace's or one user's: only a copy of a namespace-wide row inside
        # its namespace keeps them and the grade.
        review.update(grounding="", evidence="")
    trace = copied_trace(getattr(src, "source_trace", "")) if origin is None else origin
    trace = set_aside_marked(trace, src.memory_type, src.tags)
    # No override for a carried expiry: the builder carries the source's three columns and
    # drops a blacklist sweep's marker from the reason.
    expiry = {} if anonymizes(src) else _NO_EXPIRY
    row = build_memory_version_row(
        src,
        org=org,
        namespace=namespace,
        agent=agent,
        memory_key=memory_key,
        memory_id=memory_id,
        version=version,
        value=value,
        source_trace=trace,
        tags=[t for t in src.tags if not t.startswith((PRIVATE_TO, CLEAN_UP))],
        actor=actor,
        created_at=stamp,
        updated_at=stamp,
        last_reinforced_at=stamp,
        cross_promoted_from_memory_id=uuid_or_none(from_memory_id),
        cross_promoted_from_namespace=from_namespace,
        **{
            **_COPY_RESETS,
            **expiry,
            "user_id": user_id,
            **review,
            **(label or label_scope.head_defaults()),
        },
    )
    row["expires_at"], row["on_expire"], _ = sensitive_retention(
        sensitivity=row["sensitivity"],
        expires_at=row["expires_at"],
        on_expire=row["on_expire"],
        now=stamp,
        settings=settings,
    )
    return row


async def search_document(row: dict[str, Any], value: Any) -> dict[str, Any] | None:
    """The search document of the copy `row`, whose value is `value`, embedded now from the
    texts memory.set embeds (`embedding_texts`) under this deployment's embedder; None for
    a copy no search leg serves, a 'high' one or a type with no vector (`is_embedded`). A
    failed embedding raises, before anything is written."""
    if not is_embedded(row["memory_type"], str(row.get("sensitivity") or "")):
        return None
    embedder = get_embedder()
    # Before the version row lands beside an embedding the coded table refuses.
    await codes_state.refuse_width("memory_embeddings", embedder.dim)
    excerpt, embed_text, key_text = embedding_texts(
        row["memory_type"], value, row["value"], row["memory_key"]
    )
    # The copy's text is the namespace's it lands in.
    stored = Stored(row["org"], row["namespace"], row.get("reach_removed") or ())
    vectors = await document_vectors(
        embedder, [embed_text, key_text] if key_text else [embed_text], path="memory", stored=stored
    )
    document = search_document_row(
        row,
        embedding_model=embedder.model_name,
        embedding=vectors[0],
        key_embedding=vectors[1] if key_text else [0.0] * embedder.dim,
        key_text=key_text,
        excerpt=excerpt,
    )
    # The copy's dates and concepts (a copied extraction memory stays in a dated query's
    # anchor pool), and its row's age.
    return {**document, **{c: row[c] for c in ("created_at", *ROW_SIGNALS)}}


async def _write_copy(
    row: dict[str, Any],
    document: dict[str, Any] | None,
    *,
    ch: Any,
    policy: Mapping[tuple[str, str], int] | None,
) -> bool:
    """Store a copy a person asked for with its search document (`search_document`), so a
    search finds it as soon as the call answers, as one memory.set wrote; a copy that has
    none is stored alone. Whether it reached ClickHouse: False while its publication is
    pending under the Postgres authority, which the caller answers after its audit.
    `policy`: the policy generations the copy took before it read a rule its commit
    keeps (`_policy`), so a rule changed since refuses the commit."""
    import server.memory.store as memory_repo

    if document is None:
        try:
            await memory_repo.insert_memory_versions([row], ch=ch, policy=policy)
        except pg_lease.PublicationPending:
            return False
        return True
    published = await memory_repo.insert_documented_versions(
        [row], [document], ch=ch, policy=policy
    )
    # Its version was drawn before the embedding call: a slow one indexes its own BM25
    # stats, as memory.set's does (under Postgres the lane that sends it does).
    if not pg.enabled():
        after_write.index_late_rows([document], ch=ch)
    return published


async def copy_heads(keys: Sequence[IdentityKey], *, ch: Any) -> dict[IdentityKey, MemoryRow]:
    """The heads at a copy's identity under both names, a deleted one too, read with
    sequential consistency and the decision settings: they decide what the copy replaces
    and whose links it retires."""
    import server.memory.store as memory_repo

    with decision_reads():
        return await memory_repo.memory_rows_by_identity_keys(
            keys, ch=ch, sequential=True, include_tombstoned=True
        )


class Proposed(NamedTuple):
    """What a copy rule's call did with one candidate, an evaluation or a write
    (`copy_one`): its outcome, and the source's copy it was judged beside
    (`deciding_copy`), or the locked or pinned copy a write would replace or supersede,
    with the name it is stored under and its label columns, which decided the outcome
    unless it is a collision; None for an outcome no copy decided, a proposal written
    included.
    `everyone` holds when the proposal written is stored under the destination's own name
    with no label set and no removal entry, so every reader of the destination reads it."""

    outcome: Outcome
    decided_by: Mapping[str, Any] | None = None
    everyone: bool = False


def judged_as_served(trigger: str) -> bool:
    """Whether a copy rule's call started by `trigger` judges the destination as its
    caller is served it, so that a row the caller is not served is no row for it
    (`copy_outcome.without_hidden_rows`): a person's preview or the owner's run, which
    answers that person. A run with nobody present judges every row: a scheduled run has
    no caller, and a requested run's service account is no writer of the run, which
    writes on the owner's standing, so its label scope would have each requested run
    write again over every copy the account does not read, a rejected or accepted one
    included. A service account's preview judges every row too, so it predicts the
    account's run. A call with auth off has no caller to hide a row from."""
    caller = current_auth()
    if trigger in UNATTENDED_TRIGGERS or caller is None:
        return False
    return not caller.is_service_account


async def caller_served(org: str, namespace: str) -> Callable[[Any], bool]:
    """Whether the caller is served a row at a copy's identity in `namespace` or its
    derived shadow, as a test of one stored row: the request's label scope of `namespace`
    as the evaluation's read of the rows at the candidates' keys applies it to the live
    heads (`label_scope.admits` of `loom.memory`), a version an open publication request
    names included. A worker, and a request with auth off, has no caller to hide a row
    from, and is served every row."""
    if current_auth() is None:
        return lambda _row: True
    scope = await label_scope.scope(org, [namespace])
    return partial(label_scope.admits, scope=scope, table="loom.memory")


def bound_of(namespace: str, label: LabelSet) -> LabelKey | None:
    """The label whose bound of undecided proposals holds a copy of `label` into
    `namespace` (`LabelBound`): the name the copy is stored under and its label columns.
    None for a copy every reader of `namespace` reads, stored under its own name with no
    label set and no removal entry, which the evaluation's bound holds."""
    store = labels.store_namespace(namespace, label)
    if store == namespace and not label.label_set_id and not label.reach_removed:
        return None
    return label_key(store, label.label_set_id, label.entries, label.reach_removed)


def waits_for_label(read: MemoryRow, label_bound: LabelBound, replaces: str) -> bool:
    """Whether a run's copy of the candidate `read`, judged beside the copy `replaces`,
    waits with no write: the label a write of the run computed for a source of `read`'s
    name and label columns (`LabelBound.copy_of`) holds its bound (`LabelBound.waits`),
    and does not store `read` apart as a kind's or a decision's row, which the write
    refuses (`labels.kind_row_apart`). False when the write decides."""
    copy = label_bound.copy_of(read)
    if copy is None:
        return False
    key, label = copy
    if key is None or not label_bound.waits(key, replaces):
        return False
    return not labels.kind_row_apart(label, read.memory_type, read.tags)


async def refuse_blacklisted(read: MemoryRow, namespace: str) -> None:
    """Refuse a copy of the candidate `read` into `namespace` whose value the
    destination's blacklist matches (422 `BLACKLISTED`). The blacklist reads only the
    destination and the value, never a row some reader does not read or the copy's label,
    so a run judges it before any label's bound: first in `copy_one` (`_source_again`),
    and for a match that would wait with no write (`waits_for_label`), alike. A source
    whose text changed since the evaluation is refused as changed before it is written."""
    from server.memory.app.blacklist_guard import enforce_on_insert

    await enforce_on_insert(org=read.org, namespace=namespace, value=json.dumps(read.value))


async def _source_again(
    read: MemoryRow,
    *,
    namespace: str,
    selects: Callable[[MemoryRow], bool],
    scope: ReadFilters,
    source_label: LabelScope,
    now: datetime,
) -> MemoryRow | None:
    """The source of a run's copy of the candidate `read` into `namespace`, judged again
    before the copy's label is computed, or None for a write `refused: changed`. The
    destination's blacklist judges the candidate's value first (`refuse_blacklisted`),
    and refuses by raising. The source is then read again in `scope`, under the request's
    label scope as every key read is (`memory_repo.get_by_key`): one that is gone, is
    another row than the one evaluated (another id, or the same id in another namespace),
    is a row `source_label` leaves out, holds another text or other label columns, is
    excluded or that `selects` no longer selects is None."""
    import server.memory.store as memory_repo

    await refuse_blacklisted(read, namespace)
    at = memory_repo.Identity(
        org=read.org,
        namespace=read.namespace,
        agent=read.agent,
        user_id=read.user_id,
        session_id=read.session_id,
    )
    src = await memory_repo.get_by_key(at, read.memory_key, fresh=True, scope=scope)
    # The key's head may be another row than the one evaluated: a row of the source's
    # derived shadow at the same identity, which the read picks over the namespace's
    # own. That row was never this proposal's source.
    if src is None or (src.memory_id, src.namespace) != (read.memory_id, read.namespace):
        return None
    if (
        not label_scope.admits(src, source_label)
        or src.content_sha256 != read.content_sha256
        # Another label: its copy's label is not the one the evaluation placed it by, nor
        # the one the run keeps for the candidate's label (`LabelBound.copy_of`).
        or label_rules.row_label(src) != label_rules.row_label(read)
        or source_exclusion(src, now=now) is not None
        or not selects(src)
    ):
        return None
    return src


async def copy_one(
    read: MemoryRow,
    *,
    namespace: str,
    origin: str,
    selects: Callable[[MemoryRow], bool],
    scope: ReadFilters,
    source_label: LabelScope,
    label_bound: LabelBound,
    replaces: str,
    actor: str,
    audit_actor: str,
    trigger: str,
    now: datetime,
    ch: Any,
) -> Proposed:
    """Propose `read`, a source memory an evaluation judged new, as `namespace`'s copy of
    it under the trace `origin`: `applied` with the copy's id, or the outcome that wrote
    nothing (`Proposed`).

    The run's caller names who it runs for: the source is read in `scope` and kept only
    where `source_label`, the label scope the evaluation read the source's own rows in,
    admits it; the proposal is stored under `actor`, the rule's owner, and the audit row is
    written under `audit_actor`, the subject that asked for the run, with `trigger`, what
    started it. The label scope of the destination the run's evaluation read
    (`caller_served`) says whether the caller is served a copy at the key.

    The destination's blacklist judges the candidate's value first, and the source is then
    read again in that scope (`_source_again`): one that changed since the evaluation is
    `refused: changed`. The copy's label is computed from the source as the owner's copy
    (`labels.label_for_copy`), and the run keeps it by the source's name and label
    columns: a copy that names a namespace is stored in the destination's derived shadow,
    its label entries first. A copy some reader of the destination would not read waits,
    `noop` with `deferred`, when the rule holds its bound of undecided proposals of that
    label (`label_bound`) and `replaces`, the copy the evaluation judged it beside, is no
    undecided proposal every reader reads, before the destination is read; one it writes
    counts there once its insert is sent. The heads at the copy's identity under both
    names are read with sequential consistency and judged again
    (`copy_outcome.outcome_with`), the owner's run less the rows its caller is not served
    (`judged_as_served`), and the insert holds the key to the head under the name it is
    stored in, so two runs at once write one copy. A write replaces only the source's
    copy: a head under that name that is another memory refuses it as a collision whether
    or not the caller is served it, as a served one written there since the evaluation
    does. The copy keeps the id of the source's undecided or rejected copy it replaces
    when the caller is served that copy, and otherwise takes a new one, so no answer or
    audit row names a copy the caller is not served. A live version of the source's copy
    under the other name is superseded, as private work when the caller is not served it
    (`labels.supersede_unserved`), so the run sends and counts what it does with no such
    version; a run with no caller supersedes it as its own work. An accepted one, and
    another memory, either of which the judgement leaves only when the caller is not
    served it, stay live beside the copy: a proposal retires no fact and no other memory.
    A label that cannot be stored, or that stores a kind's or a decision's row apart,
    refuses before the destination is read. A copy stored in the shadow over a deleted
    head, a head of another id, or a live head under a label that leaves out an entry, a
    removal or an item of the head's, or with its copy's id from the other name over no
    head there and wider than every live head of that id at another identity, or than none
    (`labels.landings_wider`), has its id's links to the turns stored there retired before
    its insert and again once it was sent. A lock or a pin on a row the copy would replace
    or supersede answers `refused` with `held` beside that row. The destination's
    blacklist, a retirement that fails before the insert and the fences of the insert
    funnel refuse by raising."""
    import server.memory.store as memory_repo
    from server.memory.app.embed_queue import queue_written
    from server.observability import audit

    src = await _source_again(
        read, namespace=namespace, selects=selects, scope=scope, source_label=source_label, now=now
    )
    if src is None:
        return Proposed(Outcome("refused", "changed", ""))
    label = await labels.label_for_copy(src.org, src, namespace, trust.subject_of(actor))
    store = labels.store_namespace(namespace, label)
    # A copy every reader reads took its place under the evaluation's bound.
    bounded = bound_of(namespace, label)
    everyone = bounded is None
    label_bound.keep_label(src, bounded, label)
    if bounded is not None and label_bound.waits(bounded, replaces):
        return Proposed(Outcome("noop", "deferred", ""))
    other_name = naming.shadow_of(namespace) if store == namespace else namespace
    keys = [(src.org, n, "-", "-", "-", src.memory_key) for n in (store, other_name)]
    heads = await copy_heads(keys, ch=ch)
    head, other = heads.get(keys[0]), heads.get(keys[1])
    served = await caller_served(src.org, namespace)
    lands, beyond = (h.model_dump() if h is not None else None for h in (head, other))
    at_key = [r for r in (lands, beyond) if r is not None]
    if judged_as_served(trigger):
        at_key = without_hidden_rows(src, at_key, served, lands=lands)
    copy = deciding_copy(src, at_key)
    outcome = outcome_with(src, at_key, copy)
    if outcome.status != "would_apply":
        return Proposed(outcome, copy)
    # A proposal retires no fact and no other memory: a live accepted version under the
    # other name, or another memory there, which a judgement above leaves only when the
    # caller is not served it, stays beside the copy.
    beside = (
        beyond is not None
        and beyond["tombstoned_at"] is None
        and (review_policy.holds_fact(beyond) or not is_copy_of(src, beyond))
    )
    # The live heads the copy replaces or supersedes, under either name: this source's
    # undecided or rejected copy, or in the owner's run a copy in any state that its caller
    # is not served, which the judgement above left out. The copy resets the lock and pin
    # columns, so it never lands over a locked or pinned row.
    live = [
        h for h in (head, None if beside else other) if h is not None and h.tombstoned_at is None
    ]
    # A lock or a pin on a copy the write would replace or supersede decides the outcome, as
    # the copy's state does, served or not, as either refuses `memory.copy_to`
    # (`_refuse_held`): the write is `held`, beside that row.
    held = next((h for h in live if lock.refuses(h, "value") or h.pinned), None)
    if held is not None:
        return Proposed(Outcome("refused", "held", str(held.memory_id)), held.model_dump())
    # The new row keeps the id of the copy it replaces that the caller is served, as a write
    # to a held key does; over a copy the caller is not served it takes a new one, as over
    # none.
    replaced = next((h for h in live if served(h)), None)
    memory_id = str(replaced.memory_id) if replaced is not None else str(uuid.uuid4())
    if labels.carries_label(label):
        await labels.record_write(src.org, namespace, label, actor=actor)
    row = copied_memory_row(
        src,
        org=src.org,
        namespace=store,
        agent="-",
        memory_key=src.memory_key,
        memory_id=memory_id,
        version=version_over(head) if head is not None else next_version(),
        value=json.dumps(src.value),
        from_memory_id=src.memory_id,
        from_namespace=src.namespace,
        actor=actor,
        now=now,
        proposed=True,
        origin=origin,
        label=labels.label_columns(label),
    )
    # A copy that replaces a version in the shadow under a label admitting more readers
    # would serve the turns that version's links name to them (`labels.links_retired`);
    # one that carries its copy's id from the other name onto no head there is judged by
    # the live heads of that id under its key at other identities, or retires with none,
    # which the request may not be served, so they are read as private work. A fresh id
    # has no link.
    shadowed = False
    if naming.is_shadow(store) and (head is not None or replaced is not None):
        with labels.privately(True):
            (shadowed,) = await labels.landings_wider([(head, row)], ch=ch)
    wider = [row] if shadowed else []
    async with labels.links_retired(wider, op="memory.copy_rule.run", ch=ch) as landing:

        def sending() -> None:
            # Counted once the row may land: a write that raises after this still holds a
            # place of its label. On ClickHouse this is past every refusal before the
            # insert, so one the retirement or the fences refused holds none; under
            # Postgres the commit's admission can still refuse it, which holds the label's
            # bound one proposal early, never late.
            if bounded is not None:
                label_bound.took(bounded)
            landing.send()

        # `exact`: the key is held to the head read, under the fences every memory insert
        # takes (a deleted value's refusal, an unfinished erasure, the review fence).
        await memory_repo.insert_versions_over_heads(
            [row], [head], ch=ch, exact=True, on_send=sending, on_commit=landing.confirm
        )
    await _supersede_beyond(label, other, beside=beside, served=served)
    # The copy is stored without a vector: its stub queues it for the embedding worker.
    await queue_written([row], ch=ch)
    await audit.emit(
        event_type="memory.copy_to",
        org=src.org,
        namespace=namespace,
        actor=audit_actor,
        subject={
            "from_namespace": src.namespace,
            "from_memory_key": src.memory_key,
            "to_namespace": namespace,
            "to_memory_id": memory_id,
            "memory_key": src.memory_key,
            "memory_type": src.memory_type,
            "rationale": "",
            "proposed": True,
            "copy_rule": copy_rule_of(origin),
            "trigger": trigger,
            "executed_as": origin,
            "authorized_by": trust.subject_of(actor),
            **labels.audit_fields(label),
        },
        request_id=memory_id,
    )
    return Proposed(Outcome("applied", "", memory_id), everyone=everyone)


async def handle_memory_cross_promote(
    input: MemoryCrossPromoteInput,
) -> MemoryCrossPromoteOutput:
    """Copy a source memory into the target namespace with cross_promoted_from_*
    lineage set. Requires admin on both source and target, and enforces the
    target's blacklist. The copy is stored with its search document, embedded in the
    call under this deployment's embedder (`_stored_copy`).
    """
    import uuid as _uuid

    import server.memory.store as memory_repo
    from server.auth.authz import Role as _Role
    from server.auth.authz import row_in_scope
    from server.core.ch import get_client as _get_client
    from server.core.errors import NotFoundError
    from server.memory.app.blacklist_guard import enforce_on_insert

    if input.to_namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)
    ch = _get_client()
    caller = _resolve_subject_local(input.from_org)

    # ADMIN on both ends, by the canonical check: a scoped token's ns_roles
    # entry is its ceiling there, whatever its flat roles say.
    for ns in (input.from_namespace, input.to_namespace):
        if not await row_in_scope(
            input.from_org, ns, _Role.ADMIN, files_row=ns == input.to_namespace
        ):
            raise AuthInsufficientError(
                f"{quoted_name(caller)} is not an admin of "
                f"{quoted_scope(input.from_org, ns)}; cannot cross-promote"
            )
    # A copy starts its target as a first write does, judged once the caller may write it.
    await refuse_new_name(input.from_org, input.to_namespace)
    await gate_row("memory.cross_promote")

    # In from_namespace, the one the ADMIN check above covered: a row of the id in any
    # other namespace reads as not found, so the answer doesn't confirm it exists.
    src = await memory_repo.get_by_id(
        input.from_memory_id,
        org=input.from_org,
        namespace=input.from_namespace,
        fresh=True,
        scope=request_scope(),
    )
    # The id read keeps a row past its expiry, which reads as gone, as memory.get reads it.
    if src is None or protection.expired(src):
        raise NotFoundError(
            f"source memory {input.from_memory_id!r} not found in "
            f"{input.from_org}/{input.from_namespace}"
        )
    _refuse_redacted(src)

    import json as _json

    target_key = input.target_key or src.memory_key
    target_memory_id = str(_uuid.uuid4())
    version = next_version()
    serialized_value = _json.dumps(src.value)
    label, user = await _shared_label(
        input.from_org, src, input.to_namespace, "memory.cross_promote"
    )

    await enforce_on_insert(
        org=input.from_org,
        namespace=input.to_namespace,
        value=serialized_value,
    )

    # A full version row through the builder: the copy keeps the source's facets and
    # attestation and resets its lifecycle.
    row, published = await _stored_copy(
        src,
        label,
        user,
        org=input.from_org,
        namespace=input.to_namespace,
        agent=input.target_agent,
        memory_key=target_key,
        memory_id=target_memory_id,
        version=version,
        value=serialized_value,
        from_memory_id=input.from_memory_id,
        from_namespace=input.from_namespace,
        actor=acting_actor(),
        op="memory.cross_promote",
        ch=ch,
    )
    # A copied hypothesis holds status tags set against the source namespace's evidence.
    await hear_new_rows([row])

    from server.observability import audit as _audit

    await _audit.emit(
        event_type="memory.cross_promote",
        org=input.from_org,
        namespace=input.to_namespace,
        actor=caller,
        subject={
            "from_namespace": input.from_namespace,
            "from_memory_id": input.from_memory_id,
            "to_namespace": input.to_namespace,
            "to_memory_id": target_memory_id,
            "memory_key": target_key,
            "memory_type": src.memory_type,
            "rationale": {"chars": len(input.rationale)} if input.rationale else "",
            **labels.audit_fields(label),
        },
        request_id=target_memory_id,
    )
    if not published:
        raise pg_lease.PublicationPending()

    return MemoryCrossPromoteOutput(
        promoted=True,
        target_memory_id=target_memory_id,
        target_namespace=input.to_namespace,
        target_key=target_key,
        cross_promoted_from_memory_id=input.from_memory_id,
    )


async def handle_memory_copy_to(
    input: MemoryCopyToInput,
) -> MemoryCopyToOutput:
    """Self-service copy of a memory into another namespace.

    Unlike memory.cross_promote (operator-only: ADMIN on BOTH ends, addressed by
    UUID), this lets any user copy a memory they can READ into any namespace they
    can WRITE — no ADMIN required — and is addressed by (namespace, memory_key)
    the way the UI holds memories. Non-destructive: the source row stays; the
    target row records cross_promoted_from_* lineage and is stored with its search
    document, embedded in the call under this deployment's embedder (`_stored_copy`).
    """
    import json as _json
    import uuid as _uuid

    import server.memory.store as memory_repo
    from server.auth.authz import Role as _Role
    from server.auth.authz import row_in_scope
    from server.core.ch import get_client as _get_client
    from server.core.errors import NotFoundError
    from server.memory.app.blacklist_guard import enforce_on_insert
    from server.observability import audit as _audit

    if input.to_namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)
    ch = _get_client()
    caller = _resolve_subject_local(input.from_org)

    # READ on the source, WRITE on the target (the guard that keeps a user
    # from injecting into a namespace they can't write), by the canonical
    # check: a scoped token's ns_roles entry is its ceiling there.
    if not await row_in_scope(input.from_org, input.from_namespace, _Role.VIEWER):
        raise AuthInsufficientError(
            f"{quoted_name(caller)} cannot read "
            f"{quoted_scope(input.from_org, input.from_namespace)}; cannot copy from it"
        )
    if not await row_in_scope(input.from_org, input.to_namespace, _Role.WRITER, files_row=True):
        raise AuthInsufficientError(
            f"{quoted_name(caller)} is not a writer of "
            f"{quoted_scope(input.from_org, input.to_namespace)}; cannot copy into it"
        )
    # A copy starts its target as a first write does, judged once the caller may write it.
    await refuse_new_name(input.from_org, input.to_namespace)
    await gate_row("memory.copy_to")

    identity = memory_repo.Identity(
        org=input.from_org,
        namespace=input.from_namespace,
        agent=input.from_agent,
        user_id=input.from_user_id,
        session_id=input.from_session_id,
    )
    src = await memory_repo.get_by_key(
        identity,
        input.memory_key,
        fresh=True,
        include_expired=False,  # a row past its expiry reads as gone, as memory.get reads it
        scope=request_scope(),
    )
    if src is None:
        raise NotFoundError(
            f"source memory {input.memory_key!r} not found in "
            f"{input.from_org}/{input.from_namespace}"
        )
    _refuse_redacted(src)

    target_key = input.target_key or src.memory_key
    target_memory_id = str(_uuid.uuid4())
    version = next_version()
    serialized_value = _json.dumps(src.value)
    label, user = await _shared_label(input.from_org, src, input.to_namespace, "memory.copy_to")

    await enforce_on_insert(
        org=input.from_org,
        namespace=input.to_namespace,
        value=serialized_value,
    )

    # A full version row through the builder.
    row, published = await _stored_copy(
        src,
        label,
        user,
        org=input.from_org,
        namespace=input.to_namespace,
        agent=input.target_agent,
        memory_key=target_key,
        memory_id=target_memory_id,
        version=version,
        value=serialized_value,
        from_memory_id=getattr(src, "memory_id", None),
        from_namespace=input.from_namespace,
        actor=acting_actor(),
        op="memory.copy_to",
        ch=ch,
    )
    # A copied hypothesis holds status tags set against the source namespace's evidence.
    await hear_new_rows([row])

    await _audit.emit(
        event_type="memory.copy_to",
        org=input.from_org,
        namespace=input.to_namespace,
        actor=caller,
        subject={
            "from_namespace": input.from_namespace,
            "from_memory_key": input.memory_key,
            "to_namespace": input.to_namespace,
            "to_memory_id": target_memory_id,
            "memory_key": target_key,
            "memory_type": src.memory_type,
            "rationale": {"chars": len(input.rationale)} if input.rationale else "",
            **labels.audit_fields(label),
        },
        request_id=target_memory_id,
    )
    if not published:
        raise pg_lease.PublicationPending()

    return MemoryCopyToOutput(
        copied=True,
        target_memory_id=target_memory_id,
        target_namespace=input.to_namespace,
        target_key=target_key,
    )


def _refuse_redacted(src: MemoryRow) -> None:
    """Refuse a copy by hand of a redacted row (422, `reason` `redacted`): a redaction,
    and the shell an `anonymize` expiry leaves, hold a marker in place of the row's text,
    and a copy would store the marker as an unredacted memory of the destination. Asked
    before the copy's label is computed or anything is embedded. A copy rule leaves such
    a source out (`copy_outcome.source_exclusion`)."""
    if src.redacted_at is not None:
        raise ValidationError("a redacted memory holds no text to copy", reason="redacted")


async def _shared_label(
    org: str, src: MemoryRow, namespace: str, op: str
) -> tuple[LabelSet | None, str]:
    """The label of a copy of `src` into `namespace` the caller asked for by `op`
    (`labels.label_for_copy`, as the caller's write into `namespace`), and the user the
    copy is filed under: the person of a label's person entry, as every labelled write is
    filed (`labels.person_user`), '-' otherwise. None and '-' with auth off, where no write
    is labelled. Raises the label's refusal (422 `label_too_wide`, with cause `record` for a
    kind's or a decision's row the label stores apart, `derived_from_mirror`; 503
    `derivation_pending`, `rollout_incomplete`) before anything is written."""
    if not settings.auth_actually_required():
        return None, "-"
    ctx = labels.WriteContext.current(org, namespace, op)
    label = await labels.label_for_copy(org, src, namespace, ctx)
    return label, await labels.person_user(ctx, label, "-") or "-"


async def _stored_copy(
    src: MemoryRow,
    label: LabelSet | None,
    user: str,
    *,
    org: str,
    namespace: str,
    actor: str,
    op: str,
    ch: Any,
    **fields: Any,
) -> tuple[dict[str, Any], bool]:
    """The copy `_shared_row` builds, embedded (`search_document`), committed with its label
    state (`_committed_copy`), whether it reached ClickHouse, then the versions of its key
    under the other name tombstoned, those the caller is not served as private work
    (`labels.supersede_others`). It is embedded before the policy generations are
    taken and before any rule is read, so no rule or generation is held across the call."""
    shared = await _shared_row(
        src, label, user, org=org, namespace=namespace, actor=actor, op=op, ch=ch, **fields
    )
    document = await search_document(shared.row, src.value)
    published = await _committed_copy(
        shared, document, label, org=org, namespace=namespace, actor=actor, ch=ch
    )
    await labels.supersede_others(shared.pair, shared.superseded, op)
    return shared.row, published


async def _committed_copy(
    shared: _Shared,
    document: dict[str, Any] | None,
    label: LabelSet | None,
    *,
    org: str,
    namespace: str,
    actor: str,
    ch: Any,
) -> bool:
    """Store the label state of `shared` (`_store_label_state`) and commit its row with
    `document` (`_write_copy`), in one pass of the namespace's rules
    (`review_policy.known`): the rule read for a protected version of the key is the one
    the commit judges the copy by, so such a version, served or not, costs no read of its
    own. The commit judges a version the request is not served as one of another text
    (`admission.unserved`), so the copy sends the same statements whether or not such a
    version holds its text.

    Under the Postgres authority the policy generations are taken before the pass, where
    the commit reads a rule (`_policy`). A generation that moved by the commit, the label
    state's own where it is new to the namespace (`grant_cache.changed`) or a rule or
    access change, refuses the commit, and the pass runs again over the generations as
    they are, as memory.set's does, at most LOOM_PG_ADMISSION_ROUNDS passes in all. A
    commit refused on the last pass, or where no generation moved, answers 503
    `ADMISSION_CONTENDED`."""
    policy = await _policy(shared.row)
    left = settings.pg_admission_rounds
    while True:
        left -= 1
        try:
            with review_policy.known(), admission.unserved(shared.pair.hidden):
                await _store_label_state(
                    shared, label, org=org, namespace=namespace, actor=actor, ch=ch
                )
                return await _write_copy(shared.row, document, ch=ch, policy=policy)
        except pg_memory.AdmissionContendedError:
            moved = await _policy(shared.row) if left and policy else None
            if moved is None or moved == policy:
                raise
            policy = moved


async def _policy(row: Mapping[str, Any]) -> dict[tuple[str, str], int] | None:
    """Under the Postgres authority, the policy generations of each organisation whose
    rules the commit of `row` reads (`review_gate.orgs_asked`), which the commit takes
    before its own read of them and so reads none when they are handed to it. None on
    ClickHouse and where the commit reads no rule."""
    if not pg.enabled():
        return None
    generations: dict[tuple[str, str], int] = {}
    for org in review_gate.orgs_asked([row]):
        generations.update(await pg_memory.policy_generations(org))
    return generations or None


async def _store_label_state(
    shared: _Shared,
    label: LabelSet | None,
    *,
    org: str,
    namespace: str,
    actor: str,
    ch: Any,
) -> None:
    """For a copy whose label carries one, judge its row by the namespace's protection over
    the live versions of its key, which judges any other at the commit, a version the
    request is not served as one of another text, as the commit does
    (`admission.unserved`), then store the label's set and removal entries
    (`labels.record_write`)."""
    if label is None or not labels.carries_label(label):
        return
    await protection_gate.refuse_row(shared.row, shared.pair.live, ch=ch)
    await labels.record_write(org, namespace, label, actor=actor)


class _Shared(NamedTuple):
    """A copy's row (`_shared_row`), the live versions of its key under the other name it
    supersedes once it is in, and the versions of its key the request reads."""

    row: dict[str, Any]
    superseded: list[MemoryRow]
    pair: Pair[MemoryRow]


async def _shared_row(
    src: MemoryRow,
    label: LabelSet | None,
    user: str,
    *,
    org: str,
    namespace: str,
    agent: str,
    memory_key: str,
    actor: str,
    op: str,
    ch: Any,
    **fields: Any,
) -> _Shared:
    """The row `copied_memory_row` builds of `src` and `fields` for a copy into `namespace`
    the caller asked for by `op`, stored in the namespace's derived shadow with its label
    columns when `label` names a namespace, with its label's removals otherwise, and filed
    under `user`. Also the live versions of its key under the other name, which the write
    supersedes once the row is in, those the caller is not served as private work
    (`labels.supersede_others`): none for a kept copy, and never a kept version
    (`Pair.others`); and the versions of its key. A copy whose row would land on a version
    of its row key it does not revise, a kept copy over the shared version or a copy over a
    kept one, is refused (`labels.refuse_over_other_side`); so is a copy stored apart that
    would supersede a kind's or a decision's row of the namespace the caller reads, whose
    record stays beside the namespace's versions (`labels.retires_kind_row`, 422
    `label_too_wide`, cause `record`), and one over a version it replaces or supersedes
    that is held (`_refuse_held`). Nothing is written: the label state is stored in the
    copy's pass (`_store_label_state`)."""
    import server.memory.store as memory_repo

    stored, columns = namespace, None
    if label is not None:
        stored, columns = labels.store_namespace(namespace, label), labels.label_columns(label)
    identity = memory_repo.Identity(
        org=org, namespace=namespace, agent=agent, user_id=user, session_id="-"
    )
    pair = await labels.key_pair(identity, memory_key, scope=request_scope())
    under = next((r for r in pair.live if r.namespace == stored), None)
    labels.refuse_over_other_side(pair, under, label)
    if label is not None and labels.retires_kind_row(pair, stored, label):
        raise labels.not_carried(labels.KIND_COPY_OVER_TEXT, label.names, cause="record")
    superseded = list(pair.others(stored, kept=labels.is_kept(label)))
    row = copied_memory_row(
        src,
        org=org,
        namespace=stored,
        agent=agent,
        memory_key=memory_key,
        actor=actor,
        label=columns,
        user_id=user,
        **fields,
    )
    await _refuse_held(row, pair, [r for r in (under, *superseded) if r is not None], op, ch=ch)
    return _Shared(row, superseded, pair)


async def _supersede_beyond(
    label: LabelSet, other: MemoryRow | None, *, beside: bool, served: Callable[[Any], bool]
) -> None:
    """Supersede what a run's copy of `label` leaves of the source's copy under the other
    name (`_superseded`), unless the copy stays `beside` it: as the request's own work when
    the caller is served `other`, and otherwise as private work
    (`labels.supersede_unserved`), so the run sends and counts what it does with no such
    version."""
    superseded = [] if beside else _superseded(label, other)
    if superseded and served(other):
        await labels.supersede_other_name(superseded, "memory.copy_rule.run")
    else:
        await labels.supersede_unserved(superseded, "memory.copy_rule.run")


def _superseded(label: LabelSet | None, other: MemoryRow | None) -> list[MemoryRow]:
    """The key's head under the other name than a copy of `label` lands in that the copy
    supersedes: the live one, unless either is a person's kept version
    (`label_rules.holds_kept`), which stays beside the other."""
    if other is None or other.tombstoned_at is not None:
        return []
    return [] if labels.is_kept(label) or label_rules.holds_kept(other) else [other]


async def _refuse_held(
    row: dict[str, Any], pair: Pair[MemoryRow], touched: Sequence[MemoryRow], op: str, *, ch: Any
) -> None:
    """Refuse the copy `row` where its key is held, as memory.set judges a write: a version
    of `pair` it `touched`, the live one at its row key it replaces and those under the
    other name it supersedes, refuses it while locked (423) or pinned (409
    PINNED_CONFLICT, with the request that puts the change in front of a person), naming
    nothing of one the caller is not served, while a version it leaves as it was (a kept
    one beside it) refuses nothing; and a pinned row of another identity refuses a new text
    beside it (`pin_guard.refuse_beside_pin`, which reads the holders memory.set reads for
    a row of the copy's label set: the target's, and for a labelled copy those of its set
    in the shadow)."""
    key = str(row["memory_key"])
    for held in touched:
        hidden = any(held is h for h in pair.hidden)
        lock.assert_unlocked(held, "value", op=op, hidden=hidden)
        if held.pinned:
            blocker, change = "", None
            if not hidden:
                value = served_row_value(row)
                blocker = str(held.memory_id)
                change = protection.change_of(held, "text", value, written=row)
            raise await pin_guard.offered_refusal(key, blocker, change)
    await pin_guard.refuse_beside_pin(row, ch=ch)


def _resolve_subject_local(org: str) -> str:
    """The caller's subject in `org` (`acting_subject`: the token's, or the single user of
    a single-user server only this machine reaches); refuses a caller with none."""
    from server.auth.single_user import acting_subject

    subject = acting_subject(org)
    if subject:
        return subject
    raise ValidationError(
        "copying between namespaces needs an authenticated caller; enable LOOM_AUTH_REQUIRED=true"
    )
