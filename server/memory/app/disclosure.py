"""Disclosure: a person publishes a kept or labelled row, or a new write, to the readers of
the namespace it is written to, past what its items' lists admit (docs/architecture/
labels.md, "Disclosure").

A disclosure is a two-step write on `memory.update_by_id` or `memory.set`. The call with
`dry_run`, or with no `preview_sha256`, is the preview: it stores nothing and answers
`disclosure_preview`, whose items the server fills from the row's item set or from the
label the write would carry, never from the call. The same call with that
`preview_sha256` is the confirm.

The target is bound before any check, from where the row is written: a new write's own
namespace, a labelled row's own target, and a kept row's own target for its person when
the row lies in a target's shadow. A row kept in its person's personal collection has no
target of its own. Both steps refuse, in this order: a target other than the bound one
(422, `field: disclosure.target`), a row carrying a person entry an audience read put
there (422 `audience_person_entry`), a disclosure of no item (422), a rollout that has
not reached every replica (503 `rollout_incomplete`), a call that is not a person's own
dashboard session (403 `disclosure_not_allowed`), a caller without the declassify role on
each item's collection, a place on every item's list or sources that allow disclosure
(403), and one without writer on the target (403). The preview runs the checks too, so
it counts readers only for a caller who could confirm. The confirm then refuses a hash
that moved (409 `preview_changed`): the target's readers, the items or the row changed
since the preview; and then a list of items that omits one of the preview's (422
`disclosure_incomplete`). No refusal names an item.

A write's disclosure is decided once, before the write runs, over the items of its own
label and of the version of its key it is served; the write then stores its label without
the items or a kept entry once that label is settled over the version it revises
(`settled`), and a confirm whose version brought another item since is refused (409
`preview_changed`). A write sent as a proposal is refused before anything is read (422,
`field: proposed`): no reader is served a proposal until an admin accepts it. So is one the
namespace's review rule would hold as a proposal, before its row is stored (403
`review_required`). The write's own receipt keeps none of the `derived_from` references
it sent: it is served to every reader of the target.

A confirm stores a copy of its items under a random id before its write
(`with_item_set`). Once the row is published, it writes one `memory.disclosed` audit row,
which carries the label of the published row alone, and a widening record in the
governance journal, and counts `disclosed` among the writes drawn from per-item reads.
Neither names an item nor holds anything derived from one: they hold the item count and
the copy's id, which an erasure of an item's document or mirror reaches as it reaches
every item set (`record`). A record that is not stored leaves the row published and the
answer says so (`degraded`). A write that merged into a row the target already states
stores nothing and is refused (409 `already_stated`), with nothing recorded.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from server.auth import authz, machines, namespace_labels, sharing
from server.auth.context import current_auth
from server.auth.fail_closed import note_answered_unverified
from server.auth.sign_in_client import is_dashboard_session
from server.core import audit_label, governance_journal, label_scope, naming
from server.core.datetimes import iso_utc_ms
from server.core.error_summary import error_summary
from server.core.errors import (
    DISCLOSURE_NO_TARGET_TEXT,
    DISCLOSURE_NOTHING_TEXT,
    DISCLOSURE_RIGHTS_TEXT,
    DISCLOSURE_SESSION_TEXT,
    DISCLOSURE_TARGET_TEXT,
    DISCLOSURE_WRITER_TEXT,
    AudiencePersonEntryError,
    AuthInsufficientError,
    DisclosureIncompleteError,
    LabelTooWideError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.logging_config import log_value
from server.identity.app import readers
from server.identity.domain import widening
from server.knowledge.app import item_check
from server.memory.api.models_labels import Disclosure, DisclosurePreview
from server.memory.app import declassify, labels, run_reads
from server.memory.app.provenance import writer_actor
from server.memory.domain import labels as label_rules
from server.observability import audit, degradations, metrics
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

EVENT: Final = "memory.disclosed"
# The governance journal's kind of a disclosure's widening record.
JOURNAL_KIND: Final = "memory.disclose"
# The reader set a preview hash takes when the target's readers cannot all be named.
UNCOUNTED: Final = "*"
CHANGED_TEXT: Final = (
    "The readers of the target, the items or the row changed since the preview: preview "
    "again and confirm its new preview hash."
)
HASH_ALONE_TEXT: Final = (
    "preview_sha256 confirms a disclosure: send it with the disclosure its preview answered."
)
ALREADY_STATED_TEXT: Final = (
    "{target} already states this value in another row: nothing was published."
)
PROPOSED_TEXT: Final = (
    "A disclosure publishes the write to every reader of its namespace, and a proposal is "
    "served to none until an admin accepts it: send the write without proposed, or propose "
    "it without a disclosure."
)
HELD_TEXT: Final = (
    "A disclosure publishes the write to every reader of its namespace, and this namespace "
    "holds your writes as proposals until an admin accepts them: ask an admin of the "
    "namespace to publish it, or propose it without a disclosure."
)


@dataclass(frozen=True, slots=True)
class Subject:
    """What one disclosure publishes: the items of the row `memory_id` at `version`, or of
    a new write of `op` (`memory_id` ''), to `target`, the namespace it is written to.
    `item_set_id`: the random id of the copy of the items its record names (0 until a
    confirm stores it, `with_item_set`). `has_audience_entry`: the row's label holds a
    person entry an audience read put there, which no disclosure removes."""

    op: str
    org: str
    target: str
    items: tuple[ItemRef, ...]
    item_set_id: int = 0
    memory_id: str = ""
    version: int = 0
    has_audience_entry: bool = False


def item_id(item: ItemRef) -> str:
    """An item as a disclosure names it: as a write names it in `derived_from`."""
    return labels.EvidenceRef("knowledge", item.mirror, item.source_uri).text


def own_target(namespace: str, entries: Sequence[str]) -> str:
    """The target a row stored in `namespace` with the label `entries` is published to for
    the current caller: a labelled row's own target, and a kept row's own target for its
    person when the row lies in a target's shadow. '' for a kept row of a personal
    collection, which has no target of its own, and for a row kept for anyone else."""
    target = naming.target_of(namespace)
    if not label_scope.holds_kept(entries):
        return target
    person = label_rules.kept_person(entries)
    if not person or person != labels.request_person() or sharing.is_personal(target):
        return ""
    return target


def bind(sent: Disclosure, target: str) -> None:
    """422 for a disclosure that names another target than `target`, the bound one."""
    if sent.target != target:
        raise ValidationError(
            DISCLOSURE_TARGET_TEXT.format(target=target), field="disclosure.target"
        )


def refuse_hash_alone(preview_sha256: str | None) -> None:
    """Refuse a `preview_sha256` sent without the disclosure it would confirm (422)."""
    if preview_sha256 is not None:
        raise ValidationError(HASH_ALONE_TEXT, field="preview_sha256")


def no_target() -> ValidationError:
    """The 422 of a row kept in its person's personal collection: it has no target."""
    return ValidationError(DISCLOSURE_NO_TARGET_TEXT, field="disclosure.target")


def already_stated(target: str, merged_into_key: str) -> PreconditionFailedError:
    """The 409 of a disclosure's write that merged into a row of `target` stating the value
    already: it stored nothing, so nothing is recorded. `merged_into_key` is named only
    when it is a row the caller reads, as memory.set names it ('' otherwise)."""
    named = {"memory_key": merged_into_key} if merged_into_key else {}
    return PreconditionFailedError(
        ALREADY_STATED_TEXT.format(target=target), reason="already_stated", **named
    )


# --- The checks -------------------------------------------------------------------------


def person_session() -> bool:
    """Whether the current request is a person's own dashboard session: a token the
    dashboard's sign-in minted, used by its person, under the person rules (no personal
    agent, bot, delegation or acting-for call). With auth off every request is the one
    person's."""
    auth = current_auth()
    if auth is None:
        return not settings.auth_actually_required()
    if not is_dashboard_session(auth):
        return False
    return label_rules.writer_of(run_reads.claims_of(auth)) == ("person", "person")


async def may_disclose(
    org: str, items: Sequence[ItemRef], *, decision: bool = False
) -> bool | None:
    """The one rights check of a disclosure of `items`: for every item, the caller holds
    the declassify role on the collection its mirror mirrors (on that collection, not on
    the target), every item's list admits the caller, and the item's source allows
    disclosure. Each fact is read once per request; with `decision` (a preview or a
    confirm, `decide`), as decision statements with sequential consistency, else (a row's
    facts) as plain reads. False for no item; None when a read fails (the mirrors'
    collections, the declassify role's settings and groups, the items' sources and their
    controls), which holds no right either. The declassify reach and the item check mark
    the request themselves and answer False for a grant they cannot verify or a list they
    cannot read."""
    wanted = list(dict.fromkeys(items))
    if not wanted:
        return False
    try:
        owners = await item_check.collections_of(org, {i.mirror for i in wanted}, decision=decision)
        if any(i.mirror not in owners for i in wanted):
            return False
        for collection in sorted(set(owners.values())):
            if not await _declassifies(org, collection):
                return False
        if len(await namespace_labels.items_admitted(org, wanted)) != len(wanted):
            return False
        return len(await item_check.disclosable(org, wanted, decision=decision)) == len(wanted)
    except Exception as e:  # noqa: BLE001 — a right that cannot be read is not held
        log.warning("disclosure rights of %s unread: %s", log_value(org), error_summary(e))
        return None


async def _declassifies(org: str, collection: str) -> bool:
    """`declassify.declassifies` of `collection`, decided once per principal of the
    request: the answer is the caller's."""
    memo: dict[tuple[str, str], bool] = namespace_labels.principal_memo(
        "memory.disclosure.declassifies"
    )
    if (org, collection) not in memo:
        memo[(org, collection)] = await declassify.declassifies(org, collection)
    return memo[(org, collection)]


async def writes_target(org: str, target: str, *, hides_answer: bool = True) -> bool:
    """Whether the caller holds writer on `target`. A check that cannot be verified answers
    False and marks the request the server's (`authz.row_in_scope`), so a disclosure it
    refuses is the server's refusal; `hides_answer=False` for a row's facts, which are
    served whole either way."""
    return await authz.row_in_scope(org, target, Role.WRITER, hides_answer=hides_answer)


async def _allowed(subject: Subject) -> None:
    """The checks a preview and a confirm both run, in order: the fleet mark, the session,
    the rights on every item, writer on the target."""
    if not await labels.per_item_ready():
        raise machines.rollout_refusal()
    target = subject.target
    if not person_session():
        raise AuthInsufficientError(
            DISCLOSURE_SESSION_TEXT.format(target=target), reason="disclosure_not_allowed"
        )
    rights = await may_disclose(subject.org, subject.items, decision=True)
    if rights is not True:
        if rights is None:
            # A right that could not be read refuses as one not held: the server's refusal.
            note_answered_unverified()
        raise AuthInsufficientError(
            DISCLOSURE_RIGHTS_TEXT.format(target=target), reason="disclosure_not_allowed"
        )
    if not await writes_target(subject.org, target):
        raise AuthInsufficientError(
            DISCLOSURE_WRITER_TEXT.format(target=target), reason="disclosure_not_allowed"
        )


# --- Preview and confirm ----------------------------------------------------------------


def preview_hash(subject: Subject, people: frozenset[str] | None) -> str:
    """The preview hash: the op, the row and version disclosed (none for a new write), the
    sorted item ids, the target and its sorted readers, or `UNCOUNTED` when they cannot
    all be named, so a confirm sees a target that came back under the bound."""
    return widening.decision_hash(
        {
            "op": subject.op,
            "org": subject.org,
            "target": subject.target,
            "row": [subject.memory_id, subject.version],
            "items": sorted(item_id(i) for i in subject.items),
            "readers": UNCOUNTED if people is None else sorted(p.lower() for p in people),
        },
        grants=(),
    )


async def decide(
    subject: Subject, sent: Disclosure, *, dry_run: bool, preview_sha256: str | None
) -> DisclosurePreview | None:
    """Bind and check the disclosure `sent` of `subject`: its preview when the call is a
    dry run or carries no `preview_sha256`, else None once the confirm may be written.
    Each refusal stores nothing (module docstring)."""
    bind(sent, subject.target)
    if subject.has_audience_entry:
        raise AudiencePersonEntryError()
    if not subject.items:
        raise ValidationError(DISCLOSURE_NOTHING_TEXT, field="disclosure")
    await _allowed(subject)
    people = await readers.people_reading(subject.org, subject.target)
    digest = preview_hash(subject, people)
    if dry_run or preview_sha256 is None:
        return await _preview(subject, people, digest)
    # The hash first: once it holds, the server's items are the preview's, so a list short
    # of them omits what the preview named.
    if preview_sha256 != digest:
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    served = {item_id(i) for i in subject.items}
    if omitted := served - set(sent.disclose_items):
        raise DisclosureIncompleteError(len(omitted))
    if set(sent.disclose_items) != served:
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    return None


async def _preview(
    subject: Subject, people: frozenset[str] | None, digest: str
) -> DisclosurePreview:
    """The preview's answer: every item (the checks admitted the caller to each), how many
    people read the target and how many of them some item's list leaves out; neither when
    the readers cannot all be named (`readers_over`), and no check runs then."""
    items = sorted(item_id(i) for i in subject.items)
    if people is None:
        return DisclosurePreview(
            items=items,
            item_count=len(items),
            readers_over=readers.READERS_EXPAND_MAX,
            preview_sha256=digest,
        )
    admitted = await item_check.check_for_readers(subject.org, subject.items, people)
    return DisclosurePreview(
        items=items,
        item_count=len(items),
        target_readers=len(people),
        newly_reading=None if admitted is None else len(people) - len(admitted),
        preview_sha256=digest,
    )


async def with_item_set(subject: Subject) -> Subject:
    """`subject` with the id its record names: a copy of its items stored under a random id
    (`labels.record_opaque_item_set`), never the id of the items' own set, which a viewer
    of the target could check a guessed item against. A confirm stores it before its
    write, so the record names a set that is stored; a write refused after leaves the copy
    named by nothing. Raises `DerivationPendingError` when the store fails, before
    anything else is stored."""
    set_id = await labels.record_opaque_item_set(subject.org, subject.items)
    return dataclasses.replace(subject, item_set_id=set_id)


def settled(items: Iterable[ItemRef], label: label_rules.LabelSet) -> label_rules.LabelSet:
    """The label a write decided as a disclosure of `items` stores, once its own label is
    settled over the version it revises (`label`): without the items or a kept entry
    (`disclosed_label`). Refused when that version brought what the decision did not see:
    an item (409 `preview_changed`; the confirm was decided over other items) or an
    audience person entry (422)."""
    if not set(label.items) <= set(items):
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    if label_scope.holds_audience_entry(label.entries):
        raise AudiencePersonEntryError()
    return disclosed_label(label)


# A decision's or another kind's row whose publication would store it apart
# (`kind_disclosure_refusal`); `{outcome}` says what the refused call did not do: a
# disclosure's here, a publication request's in `publish_requests.KIND_ROW_REQUEST_TEXT`.
KIND_ROW_PUBLISH_TEMPLATE: Final = (
    labels.KIND_ROW_STORED + " Published, this row would be stored under its label, which "
    "names namespaces not every reader of the target reads: {names}. {outcome} Save the "
    "text with memory.set under a type of no kind and without the `decision` tag to "
    "publish it."
)
KIND_ROW_DISCLOSURE_TEXT: Final = KIND_ROW_PUBLISH_TEMPLATE.replace(
    "{outcome}", "Nothing was published."
)


def copy_label(entries: Sequence[str], removed: Sequence[str] = ()) -> label_rules.LabelSet:
    """The label a disclosure publishes a row of the label `entries` and the removals
    `removed` under, without its items or a kept entry (`disclosed_label`): a kept row's
    copy's, and a labelled row's rewritten in place."""
    return disclosed_label(label_rules.LabelSet(tuple(entries), tuple(removed), "person", "person"))


def kind_disclosure_refusal(
    memory_type: str,
    tags: Collection[str],
    entries: Sequence[str],
    *,
    text: str = KIND_ROW_DISCLOSURE_TEXT,
) -> LabelTooWideError | None:
    """The 422 `label_too_wide`, cause `record`, of a disclosure of a decision's or another
    kind's row (`labels.is_kind_row`) of the label `entries` that would store it apart, in
    the target's shadow: the label it is published under (`copy_label`, as
    `disclosed_label` gives it for a kept row's copy and a labelled row rewritten in place)
    still names a namespace, and its typed record is stored in the namespace. Its preview
    and confirm raise it, a request for its publication too (with its own `text`), and its
    facts offer neither. None for any other row. The names are those of the row's own
    label, which its caller reads."""
    if not labels.is_kind_row(memory_type, tags):
        return None
    label = copy_label(entries)
    if not label.stored_apart:
        return None
    return labels.not_carried(text, label.names, cause="record")


def disclosed_label(label: label_rules.LabelSet) -> label_rules.LabelSet:
    """`label` as a disclosure stores it: its namespace entries and removals, with neither
    its item set nor a kept entry."""
    entries, removed = label_rules.declassified(
        label.entries, label.reach_removed, (), drop_items=True
    )
    return label_rules.LabelSet(
        entries=entries,
        reach_removed=removed,
        writer_rule=label.writer_rule,
        writer_kind=label.writer_kind,
        derived_from_run=label.derived_from_run,
        checked=label.checked,
    )


# --- What the drawer offers on a row ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class RowFacts:
    """What a row's label view says the caller may do with the row's items: disclose them
    to `disclosure_target` (set exactly when `can_disclose`), share a kept row of its own
    with the readers its items admit, or ask for the publication of a kept row of its own
    that it cannot disclose."""

    can_disclose: bool = False
    disclosure_target: str | None = None
    can_share: bool = False
    can_request_publication: bool = False


NO_FACTS: Final = RowFacts()


def _offered_target(namespace: str, entries: Sequence[str], label_set_id: int) -> str:
    """The target a row's facts are decided for, before anything is read: '' for a row
    outside a shadow, without a label set, with an audience person entry, or without a
    target for the caller (`own_target`), and off a person's dashboard session for every
    row but a kept one, since only its person's Share may be offered there."""
    if (
        not naming.is_shadow(namespace)
        or not label_set_id
        or label_scope.holds_audience_entry(entries)
    ):
        return ""
    if not person_session() and not label_rules.kept_person(entries):
        return ""
    return own_target(namespace, entries)


async def prime_row_facts(org: str, rows: Iterable[Any]) -> None:
    """Read together, for a page of rows, what `row_facts` reads of each: the item sets
    their label sets carry and, on a person's dashboard session, what a disclosure reads of
    the items of the rows it may be offered for (`_declassified`, `item_check.sources_of`),
    so each row's facts come from the request's memos and the page costs no statement per
    row. A read that fails is left to each row's own, which then offers nothing."""
    pairs = set()
    for row in rows:
        namespace = str(label_rules.column(row, "namespace") or "")
        label_set_id = int(label_rules.column(row, "label_set_id") or 0)
        entries = label_rules.row_label(row)[0]
        if _offered_target(namespace, entries, label_set_id) or _own_kept(
            namespace, entries, label_set_id
        ):
            pairs.add((namespace, label_set_id))
    if not pairs:
        return
    try:
        found = await labels.items_of_sets(org, pairs)
        if person_session():
            sets = [items for _, items in found.values()]
            await item_check.sources_of(org, await _declassified(org, sets))
    except Exception as e:  # noqa: BLE001 — each row's own read decides, and offers nothing then
        log.info("disclosure facts of a page unread: %s", type(e).__name__)


async def _declassified(org: str, sets: Sequence[tuple[ItemRef, ...]]) -> list[ItemRef]:
    """The items of each of `sets`, a row's items, whose every item lies in a collection
    whose declassify role the caller holds, sorted: no other row may be offered Publish,
    so a page reads no source for it. Each mirror's collection and each role is read once
    per request, plainly."""
    owners = await item_check.collections_of(
        org, {i.mirror for items in sets for i in items}, decision=False
    )
    held = {c for c in sorted(set(owners.values())) if await _declassifies(org, c)}
    wanted: set[ItemRef] = set()
    for items in sets:
        if all(owners.get(i.mirror) in held for i in items):
            wanted.update(items)
    return sorted(wanted)


def _own_kept(namespace: str, entries: Sequence[str], label_set_id: int) -> bool:
    """Whether a row is kept in a shadow for the caller, with no audience person entry: one
    its person may ask to have published."""
    if (
        not naming.is_shadow(namespace)
        or not label_set_id
        or label_scope.holds_audience_entry(entries)
    ):
        return False
    person = label_rules.kept_person(entries)
    return bool(person) and person == labels.request_person()


async def _requested_target(
    org: str, namespace: str, version: label_scope.Version, entries: Sequence[str]
) -> str:
    """The target of the newest open publication request naming the caller that lets it
    read `version` of a kept row (`namespace_labels.requested_rows`); '' for none, and off
    a person's dashboard session."""
    if (
        not version[0]
        or not naming.is_shadow(namespace)
        or label_scope.holds_audience_entry(entries)
    ):
        return ""
    if not person_session() or not label_rules.kept_person(entries):
        return ""
    targets = await namespace_labels.requested_targets(org, namespace, version)
    return targets[0] if targets else ""


async def row_facts(
    org: str,
    namespace: str,
    entries: Sequence[str],
    label_set_id: int,
    memory_id: str = "",
    content_sha256: str = "",
    *,
    memory_type: str,
    tags: Sequence[str],
) -> RowFacts:
    """The facts of a row stored in `namespace` under the label set `label_set_id` with the
    label `entries`, a row the caller is served, from what the request reads once (a page
    reads it for all its rows first, `prime_row_facts`): none for a row that carries no
    item set or carries an audience person entry. The target is the row's own for the
    caller (`own_target`) when the caller writes it, else, for the kept row `memory_id`
    with the content hash `content_sha256` (as `hash_text` gives it), that of an open
    publication request naming the caller that lets it read this version: the row's person
    named in their own request publishes to its target as any holder does. `can_share`: a
    kept row of the caller's own with a target of its own, which the caller writes, whose
    items are within `write_label_max_items`: a requested target is no share's, and a row
    kept in a personal collection has none (sharing it is a move). `can_disclose`: a
    person's dashboard session that writes the target and `may_disclose` the items.
    `can_request_publication`: a kept row of the caller's own it cannot disclose. A row of
    the type `memory_type` and the `tags` whose disclosure is refused
    (`kind_disclosure_refusal`) is offered neither, and a decision's or another kind's row
    no share, which revises it in its shadow (`labels.refuse_kind_row_in_shadow`). None
    names an item; a fact that cannot be read offers nothing."""
    offered = _offered_target(namespace, entries, label_set_id)
    own = _own_kept(namespace, entries, label_set_id)
    try:
        writes_own = bool(offered) and await writes_target(org, offered, hides_answer=False)
        version = (memory_id.lower(), label_set_id, content_sha256)
        target = (
            offered if writes_own else await _requested_target(org, namespace, version, entries)
        )
        if not target and not own:
            return NO_FACTS
        item_set, items = await labels.items_of_set(org, namespace, label_set_id)
        if not item_set:
            return NO_FACTS
        writes = writes_own or (
            bool(target) and await writes_target(org, target, hides_answer=False)
        )
    except Exception as e:  # noqa: BLE001 — a row whose facts cannot be read offers no action
        log.info("disclosure facts unread: %s", type(e).__name__)
        return NO_FACTS
    can_share = (
        writes_own
        and own
        and len(items) <= settings.write_label_max_items
        and not labels.is_kind_row(memory_type, tags)
    )
    refused = kind_disclosure_refusal(memory_type, tags, entries) is not None
    can_disclose = (
        not refused and writes and person_session() and await may_disclose(org, items) is True
    )
    return RowFacts(
        can_disclose=can_disclose,
        disclosure_target=target if can_disclose else None,
        can_share=can_share,
        can_request_publication=own and not can_disclose and not refused,
    )


# --- The record of a confirm ------------------------------------------------------------


async def record(subject: Subject, published: Mapping[str, Any]) -> None:
    """A confirmed disclosure's audit row, its widening record and its count, once the row
    is published. `published` is the row now read by the target's readers as it is stored
    (a kept row's copy, a labelled row rewritten in place, the new write): its id and its
    label columns. The audit row carries that row's label alone
    (`audit_label.subject_field`, none for a row stored in the target), never the label of
    the row it came from, which the request noted under the ids the audit row names: every
    reader of the published row reads the audit row (`audit.list`). An item's list may not
    admit them, so neither row names an item or holds anything derived from one that a
    guessed item could be checked against (the item ids, their set's id, the preview
    hash): both hold the item count and the random id of the copy of the items
    (`item_set`, decimal text, `with_item_set`), which Labelled outputs → Disclosures
    reads the items through for a viewer every item's list admits. A record that is not
    stored cannot take the publication back, so neither raises: a dropped audit row is
    counted with every dropped audit row, a refused journal record as
    `governance_journal.record_widening` counts one (`widening_after_write`), and the
    answer names each in `degraded`."""
    auth = current_auth()
    session_at = (
        iso_utc_ms(datetime.fromtimestamp(auth.issued_at, UTC))
        if auth is not None and auth.issued_at
        else ""
    )
    actor = writer_actor() or ""
    body: dict[str, Any] = {
        "op": subject.op,
        "target": subject.target,
        "memory_id": str(published["memory_id"]),
        "from_memory_id": subject.memory_id,
        "item_count": len(subject.items),
        "item_set": str(subject.item_set_id),
    }
    audited = await audit.emit(
        EVENT,
        org=subject.org,
        namespace=subject.target,
        actor=actor,
        subject={
            **body,
            "person": labels.request_person(),
            "session_at": session_at,
            **audit_label.subject_field(published),
        },
    )
    if not audited:
        degradations.partial("disclosure", "audit_row_unwritten")
    change = governance_journal.Change(
        kind=JOURNAL_KIND,
        effect="widening",
        org=subject.org,
        namespace=subject.target,
        filed_on="namespace",
        body=body,
        actor=actor,
    )
    if not await governance_journal.record_widening(change, what=JOURNAL_KIND):
        degradations.partial("disclosure", "journal_record_unwritten")
    writer_kind = "person" if auth is None else label_rules.writer_of(run_reads.claims_of(auth))[1]
    metrics.count_write_derived_from_mirror("disclosed", writer_kind)


__all__ = [
    "ALREADY_STATED_TEXT",
    "CHANGED_TEXT",
    "EVENT",
    "HASH_ALONE_TEXT",
    "JOURNAL_KIND",
    "KIND_ROW_DISCLOSURE_TEXT",
    "KIND_ROW_PUBLISH_TEMPLATE",
    "NO_FACTS",
    "PROPOSED_TEXT",
    "UNCOUNTED",
    "RowFacts",
    "Subject",
    "already_stated",
    "bind",
    "copy_label",
    "decide",
    "disclosed_label",
    "item_id",
    "kind_disclosure_refusal",
    "may_disclose",
    "no_target",
    "own_target",
    "person_session",
    "preview_hash",
    "prime_row_facts",
    "record",
    "refuse_hash_alone",
    "row_facts",
    "settled",
    "with_item_set",
    "writes_target",
]
