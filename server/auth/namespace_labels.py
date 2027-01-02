"""Every read of a namespace's label state: its label settings and its incarnation
(docs/architecture/labels.md).

One value per org holds every `loom.namespace_label_settings` row, kept as the grant cache
keeps an org's groups (`grant_cache.org_value` under the kind `labels`): until a change in
the org moves the watermark of that kind, or `grant_cache_ttl_seconds` passes. Settings
change rarely, and a namespace with no row answers the defaults. The gate reads only that
value. An erasure adds a `loom.namespace_incarnations` row for good, so those rows grow with
every namespace name an org ever erased: `facts` reads the incarnations of the names it is
asked, by key. A read that fails, or an org holding more settings rows than one read takes,
raises `LabelStateUnavailable`: a request is refused, never served as if no namespace had a
setting.

A namespace whose settings carry a default label is served only to a request that reads
every namespace the label names: the gate answers it to any other as a name that does not
exist (`filter_reach`), on every request form, and org-wide scopes leave it out
(`hidden_names`). A caller who reads them all while its audience does not is refused as
withheld for the label (`LabelWithheld`). Nothing is forked or moved out of such a
namespace into another one (`refuse_labelled_source`); a copy computes its own label from
its source. With auth off every caller reads every namespace. Only a build that applies
the label writes one (`label_scope.LABEL_READER_MIGRATION`).

The read condition of a labelled table comes from `request_scope`, the loader boot installs
behind `label_scope.scope` (`install`): per request and per set of targets, the removal
entries whose rule lapsed and which the caller does not hold, from one cached read per org
of `loom.label_removals`, and the label sets of each target's shadow every entry of which
the request's reach holds now (`shadow_sets`). A label set that carries items is readable
only once its whole item set loads (`item_sets`) and every item's current list admits the
request (`items_admitted`); one whose every list admits it but whose item's collection sets
a limit the request's clamp refuses is read on the reader's own rows alone (`own_only`),
and each read that takes the scope counts the items that limit refuses and names it, as it
counts the items of the sets whose rows the request's rows leave out, its other writers'
under `own` and every row under `none` (`left_out`). A request that serves its own per-item
rows and no per-item document (`include_per_item: "own"`) checks the items of the sets
that hold a memory row its writer wrote as one that serves them, and reads every set its
check admits on its own rows alone; one that serves no per-item document and counts what
it leaves out checks the items of every set as a count does, and only counts them. A read
of the removals that fails, or an org that holds more than `label_removals_max` entries,
hides every row that carries a removal; a failed read is tried again a watermark poll
interval later, not on every request. A read of the label sets that fails serves no shadow
row, and an item set or a check that fails serves no row whose label carries items; each,
and a gate check that could not verify a grant where a set that carries items is refused,
names no per-item count.
Whether an entry's rule still holds is decided from the org's grants to everyone and to the
public, its collection tree, its org-readable code and the label state (`primitives`), each
read as its own cache keeps it, so a revoke, a move or a setting change hides the rows in
place within a grant poll.

The dry run of a grant, audience or default label change that would lapse removals previews
them (`lapse_preview`, `newly_lapsing`): the entries whose rule holds now and would not
after it, with their estimated rows, per target the caller reads; the hash its confirm
checks covers those entries, with the ones a count cleared, which still lapse
(`lapse_entries`). The org's public grants switch (`org.set_public_grants`) has no dry run:
turning it off lapses every `public` entry of the places its public grants reach, turning it
on the `everyone` and `org_readable` entries of each target the public then reaches, and the
dashboard's confirm warns instead.

A labelled write waits for every live build to serve a labelled row only through the label
predicate (`label_writes_ready`), and a write whose label drops a namespace for every reader
of its target waits for every build to apply removals (`removals_ready`). The write-labels
capability waits for every live build to store labelled writes (`capability`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from itertools import batched
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from server.auth import fail_closed, reach
from server.auth.directory import code_entries_once
from server.core import (
    ch,
    ch_params,
    grant_cache,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
    set_ids,
)
from server.core.background import bounded_gather, gather_or_cancel, retrieve_task
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.label_scope import (
    AdmitContext,
    GrantChange,
    ItemRef,
    LabelScope,
    LapseReason,
    Primitives,
    Removal,
    SummaryEntry,
    TargetGrants,
    Withheld,
)
from server.core.listed_names import quoted_scope
from server.core.logging_config import log_value
from server.core.per_item_scope import Items, Rows
from server.core.principals import EVERYONE, PUBLIC, is_platform, subject_in
from server.core.read_envelope import WithheldReason
from server.core.ttl_cache import TtlCache
from server.observability import degradations, metrics
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo, AuthorizationClaims
    from server.operations.base import Role

log = logging.getLogger(__name__)

# The grant cache watermark kind a change of label state moves.
KIND: Final = "labels"
# The grant cache watermark kind a new removal entry moves.
REMOVALS: Final = "label_removals"
# The grant cache watermark kind a new label set moves.
SETS: Final = "label_sets"
# The settings rows one org's read takes; an org holding more fails closed.
# not a setting: a bound on the value each process keeps per org, not a policy
ROWS_MAX: Final = 10_000
# The names an org-level check passes: the org's own rows and every namespace.
_ORG_LEVEL: Final = frozenset({"-", "*"})


@dataclass(frozen=True, slots=True)
class NamespaceLabelFacts:
    """One namespace's label state: its incarnation (0 for a namespace never erased) and
    its label settings. `default_label` names the namespaces every row of it is labelled
    with; `working_for` the bots a working namespace works for; `declassify_role` who may
    declassify ('admin', or 'group:<id>' on a collection)."""

    incarnation: int = 0
    default_label: tuple[str, ...] = ()
    working_for: tuple[str, ...] = ()
    declassify_role: str = "admin"
    label_person_writes: bool = False
    declassify_review: bool = False


# The settings `put_settings` writes: every field but the incarnation.
SETTINGS_FIELDS: Final = tuple(
    f.name for f in fields(NamespaceLabelFacts) if f.name != "incarnation"
)
_DEFAULT: Final = NamespaceLabelFacts()


class LabelStateUnavailable(BackendUnavailableError):
    """503: the org's namespace label state could not be read, or holds more settings rows
    than one read takes; nothing was decided. Resend after `retry_after_s`. `retryable`
    True says it was raised before the op ran, so an op that is not idempotent answers it
    as safe to resend too. `retryable` False says the same request is refused again: it
    carries no retry hint and is classed `configuration`, which no SDK resends."""

    def __init__(self, message: str = "", *, retryable: bool | None = None) -> None:
        super().__init__(
            message or "The namespace label state could not be read; nothing was changed.",
            retry_after_s=None if retryable is False else 5,
            reason="label_state_unavailable",
            retryable=retryable,
        )
        if retryable is False:
            self.extra["category"] = "configuration"


class LabelSetsPastBound(LabelStateUnavailable):
    """503: more label sets hold what a read asks for than it takes, they carry more item
    rows than it loads, or the org holds more removal entries than `label_removals_max`.
    Unlike a read that failed, a bound on one shadow, on items or on entries refuses again
    until fewer sets, items or entries hold it, or until `label_removals_max` is raised
    past the entries. A cut across several shadows is not kept: a later request reads again
    the cut shadow whose own sets did not fill the read, and every shadow after it
    (`shadow_sets`), and may load them whole."""


class LabelWithheld(reach.AudienceWithheld):
    """The caller reads every namespace of a namespace's default label and the request's
    audience does not read one: refused as an audience cut, the namespace counted as
    withheld for its label (`labelled_namespace`)."""

    reason = "labelled_namespace"


@dataclass(frozen=True, slots=True)
class _OrgState:
    # Each namespace's stored settings, at incarnation 0.
    settings: Mapping[str, NamespaceLabelFacts]
    labelled: frozenset[str]  # the namespaces whose settings carry a default label
    # What the lapse rule reads of them (`label_scope.Primitives`): the default labels and
    # the working namespaces.
    default_labels: Mapping[str, tuple[str, ...]] = MappingProxyType({})
    working: frozenset[str] = frozenset()


async def facts(org: str, names: Iterable[str]) -> Mapping[str, NamespaceLabelFacts]:
    """Each of `names` answered: its stored settings and incarnation, or the defaults for a
    namespace with no row. Raises `LabelStateUnavailable` when the org's state cannot be
    read."""
    asked = list(dict.fromkeys(names))
    # `gather_or_cancel` takes awaitables of one type: the results are typed apart instead,
    # here and in this module's other gathers of mixed reads.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (_state(org), _incarnations(org, asked))
    state: _OrgState
    incarnations: dict[str, int]
    state, incarnations = await gather_or_cancel(*reads)
    out: dict[str, NamespaceLabelFacts] = {}
    for name in asked:
        stored = state.settings.get(name, _DEFAULT)
        incarnation = incarnations.get(name, 0)
        out[name] = replace(stored, incarnation=incarnation) if incarnation else stored
    return out


async def settings_of(org: str, names: Iterable[str]) -> dict[str, NamespaceLabelFacts]:
    """Each of `names`' stored settings, the defaults for a namespace with no row, from the
    org's cached settings: no incarnation is read. Raises `LabelStateUnavailable` when
    unread."""
    settings = (await _state(org)).settings
    return {name: settings.get(name, _DEFAULT) for name in dict.fromkeys(names)}


async def working_for_bot(org: str, bot: str) -> list[str]:
    """The namespaces whose stored settings carry a default label and name `bot` in
    `working_for`, sorted, from the org's cached settings. Raises `LabelStateUnavailable`
    when unread."""
    state = await _state(org)
    return sorted(name for name in state.labelled if bot in state.settings[name].working_for)


async def hidden_names(
    auth: AuthorizationClaims | None, org: str, among: Iterable[str] | None = None
) -> list[str]:
    """The org's namespaces with a default label that `auth`'s request does not hold,
    sorted: the gate reads each as missing to it (`filter_reach`), one whose label it could
    not verify too. With `among`, only those of it are judged. Empty with auth off. Raises
    `LabelStateUnavailable` when unread."""
    holdings = await _holdings(auth, org, among)
    return [name for name, holding in holdings.items() if holding != "yes"]


# Which checks a True verdict of `admits` keeps for the call's stored answer.
LabelKeep = Literal["labels", "namespace", "labels_or_namespace"]


async def admits(
    auth: AuthorizationClaims | None, org: str, namespace: str, *, keep: LabelKeep
) -> bool | None:
    """Whether the label step admits `namespace` to `auth`'s request, judged as
    `hidden_names` judges each name: True for a namespace with no default label and with
    auth off, None where the caller's reach of a namespace the label names could not be
    verified and none is refused for sure, else False. A True verdict for the request's
    principal on a namespace with a default label keeps checks at viewer
    (`authz.note_admitted`), so the stored answer of a call it let through is served to a
    repeat of its key only while those checks admit the caller
    (`gates.idempotency_check`). With `keep="labels"` they are on each namespace the label
    names; a check there also takes that namespace's own default label, which this step
    leaves out. With `keep="namespace"` it is the one check on `namespace` itself, for a
    caller whose check there takes this label step again; with
    `keep="labels_or_namespace"`, that one where the label names a namespace with a
    default label of its own, else those of `keep="labels"`. Raises
    `LabelStateUnavailable` when unread."""
    from server.auth import authz
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    if auth is None:
        return True
    state = await _state(org)
    labels = state.settings.get(namespace, _DEFAULT).default_label
    if not labels:
        return True
    holding = await _judged(auth, org, namespace, labels)
    if holding == "yes" and isinstance(auth, AuthInfo):
        own = keep == "namespace" or (
            keep == "labels_or_namespace" and not state.labelled.isdisjoint(labels)
        )
        for kept in (namespace,) if own else labels:
            authz.note_admitted(auth, org, kept, Role.VIEWER)
    return None if holding == "unverified" else holding == "yes"


async def _holdings(
    auth: AuthorizationClaims | None, org: str, among: Iterable[str] | None
) -> dict[str, Holding]:
    """Each namespace of the org with a default label (of `among` when given), in name
    order, with whether `auth`'s request holds it (`_judged`). Empty with auth off."""
    if auth is None:
        return {}
    state = await _state(org)
    labelled = state.labelled if among is None else state.labelled.intersection(among)
    return {
        name: await _judged(auth, org, name, state.settings[name].default_label)
        for name in sorted(labelled)
    }


async def _judged(
    auth: AuthorizationClaims, org: str, namespace: str, labels: Iterable[str]
) -> Holding:
    """Whether `auth`'s request holds `labels`, the default label of `namespace`; where the
    gate would refuse `namespace` at the label step alone, as `LabelWithheld`, it is noted
    as withheld for the label, as the gate notes it."""
    holding = await _holding(auth, org, labels)
    if holding == "audience" and await _passes_before_labels(auth, org, namespace):
        reach.note_withheld(namespace, LabelWithheld.reason)
    return holding


async def _passes_before_labels(auth: AuthorizationClaims, org: str, namespace: str) -> bool:
    """Whether the gate's steps before the label step admit `namespace`: its caller reads
    it by its own check and the request's audience step does not cut it
    (`authz.audience_cuts`)."""
    from server.auth import authz
    from server.operations.base import Role

    return bool(await _caller_reads(auth, org, namespace)) and not (
        await authz.audience_cuts(auth, Role.VIEWER, org, namespace)
    )


async def holds(auth: AuthorizationClaims, org: str, labels: Iterable[str]) -> bool:
    """Whether the request holds every namespace of `labels` as the gate judges it
    (`filter_reach`): its caller reads each and its audience does too."""
    return await _holding(auth, org, labels) == "yes"


# Whether a request holds a namespace a default label names:
# - `yes`: its caller reads it and the request's audience does too;
# - `audience`: its caller reads it and the request's audience does not;
# - `no`: its caller does not read it;
# - `unverified`: its caller's reach of it could not be verified.
Holding = Literal["yes", "audience", "no", "unverified"]
# The holdings that refuse, in the order one decides a label's: a namespace refused for
# sure, then one unverified, then an audience cut.
_REFUSALS: Final[tuple[Holding, ...]] = ("no", "unverified", "audience")


class _Read(NamedTuple):
    """A shared check's answer (None: unverified), and whether a read it needed failed."""

    reads: bool | None
    unreadable: bool


# The current request's caller's own check of each (org, namespace) a default label names,
# in flight or done (`_caller_reads`), kept with the principal it was read for: binding a
# principal binds a new, empty one (`context.set_current_auth`), which every task the
# request spawns shares, and a principal bound another way starts its own. The audience is
# asked at each check, since the gate binds it after a first check may run.
reads_memo: ContextVar[
    tuple[AuthorizationClaims, dict[tuple[str, str], asyncio.Future[_Read]]] | None
] = ContextVar("loom_label_reads", default=None)


async def default_label(org: str, namespace: str) -> frozenset[str]:
    """The namespaces `namespace`'s default label names, from the org's cached settings
    alone: no incarnation is read. Raises `LabelStateUnavailable` when unread."""
    return frozenset((await _state(org)).settings.get(namespace, _DEFAULT).default_label)


async def labelled_names(org: str) -> frozenset[str]:
    """The org's namespaces whose settings carry a default label, from the org's cached
    settings alone: no incarnation is read. Raises `LabelStateUnavailable` when unread."""
    return (await _state(org)).labelled


async def label_person_writes(org: str, namespace: str) -> bool:
    """Whether `namespace`'s settings label people's writes from their runs, from the org's
    cached settings alone: no incarnation is read. Raises `LabelStateUnavailable` when
    unread."""
    return (await _state(org)).settings.get(namespace, _DEFAULT).label_person_writes


async def configured_names(org: str) -> list[str]:
    """The org's namespaces whose stored settings differ from the defaults, sorted. Raises
    `LabelStateUnavailable` when unread."""
    return sorted(name for name, f in (await _state(org)).settings.items() if f != _DEFAULT)


async def filter_reach(
    auth: AuthorizationClaims | None, org: str | None, namespace: str | None, required_role: Role
) -> None:
    """The label step of the gate (the last of `authz._check_authorized_claims`): admit a
    namespace whose settings carry a default label only when the request holds every
    namespace the label names. One its caller does not read refuses it in the words of a
    namespace that does not exist; one its caller reads and its audience does not refuses
    it as `LabelWithheld`, noted as withheld. Every role's check takes it, since a write
    shows peers. Auth off admits every namespace. One cached value per org, and one check
    of each label namespace per request. An org-level check (`-`, `*`) names no namespace
    that holds a setting, so it reads nothing."""
    if auth is None or not org or not namespace or namespace in _ORG_LEVEL:
        return
    labels = (await _state(org)).settings.get(namespace, _DEFAULT).default_label
    if not labels:
        return
    holding = await _holding(auth, org, labels)
    if holding == "yes":
        return
    from server.auth import authz  # authz calls this function

    words = authz._missing_words(auth, required_role, org, namespace)
    if holding != "audience":
        raise PermissionError(words)
    reach.note_withheld(namespace, LabelWithheld.reason)
    raise LabelWithheld(words)


async def _holding(auth: AuthorizationClaims, org: str, labels: Iterable[str]) -> Holding:
    """`no` when the caller does not read one of `labels`, else `unverified` when its reach
    of one could not be verified, which marks the request's answer unverified, else
    `audience` when the request's audience does not read one, else `yes`. A name refused
    for sure is refused whatever else could not be verified."""
    verdicts = {await _held(auth, org, k) for k in labels}
    for holding in _REFUSALS:
        if holding in verdicts:
            return holding
    return "yes"


async def _held(auth: AuthorizationClaims, org: str, namespace: str) -> Holding:
    """Whether the request holds `namespace`: its caller's own check at viewer, kept for
    the rest of the request when `auth` is its principal, then the audience bound now.
    The namespace's own default label is never applied."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified

    reads = await _caller_reads(auth, org, namespace)
    if reads is None:
        # A namespace hidden because its grant could not be read is the server's answer.
        note_answered_unverified()
        return "unverified"
    if not reads:
        return "no"
    return "audience" if await authz.audience_withholds(org, namespace) else "yes"


async def _caller_reads(auth: AuthorizationClaims, org: str, namespace: str) -> bool | None:
    """Whether the caller reads `namespace` by its own check (None: unverified), which
    takes no label step (`authz.claims_reach`): a label namespace's own default label is
    not applied, so a cycle refuses no one. The request's principal checks each namespace
    once: checks that overlap await the one in flight, and each notes a read it needed
    that failed, as its own check would. An unverified answer is not kept: it is asked
    again, so each check it refuses is marked."""
    from server.auth import authz
    from server.auth.context import current_auth

    if auth is not current_auth():
        return await authz.claims_reach(auth, org, namespace)
    kept = reads_memo.get()
    if kept is None or kept[0] is not auth:
        kept = (auth, {})
        reads_memo.set(kept)
    memo, key = kept[1], (org, namespace)
    if (read := memo.get(key)) is None:
        read = memo[key] = asyncio.ensure_future(_shared_read(auth, org, namespace))
        read.add_done_callback(lambda done: _keep_verified(memo, key, done))
    # Shielded: a sibling check may still await the read when this one is cancelled.
    shared = await asyncio.shield(read)
    if shared.unreadable:
        fail_closed.note_unreadable()
    return shared.reads


async def _shared_read(auth: AuthorizationClaims, org: str, namespace: str) -> _Read:
    """`authz.claims_reach` in a task of its own, whose copy of the context starts with no
    failed read noted, so it reports only its own."""
    from server.auth import authz

    fail_closed.reset()
    return _Read(await authz.claims_reach(auth, org, namespace), fail_closed.unreadable())


def _keep_verified(
    memo: dict[tuple[str, str], asyncio.Future[_Read]],
    key: tuple[str, str],
    done: asyncio.Future[_Read],
) -> None:
    """Forget a read that raised or answered unverified, so the next check asks again. Its
    failure is retrieved here, so the loop never logs it unretrieved."""
    if not _verified(done):
        memo.pop(key, None)


def _verified(read: asyncio.Future[_Read]) -> bool:
    """Whether `read` is done with a verified answer: it neither raised nor was cancelled,
    and answered other than None."""
    return (
        read.done()
        and not read.cancelled()
        and read.exception() is None
        and (read.result().reads is not None)
    )


def take_verified_reads(
    mine: dict[tuple[str, str], asyncio.Future[_Read]],
    theirs: Mapping[tuple[str, str], asyncio.Future[_Read]],
) -> dict[tuple[str, str], asyncio.Future[_Read]]:
    """`mine`, with each check of `theirs` (a `reads_memo` dict) it does not hold that is
    done with a verified answer. One that still runs is left to `theirs`: `_keep_verified`
    forgets it there if it raises or answers unverified, so the next check asks again, and
    a copy that held it would answer its failure to every later check."""
    for key, read in theirs.items():
        if key not in mine and _verified(read):
            mine[key] = read
    return mine


async def refuse_labelled_source(
    org: str, source: str, destination: str, *, destination_org: str | None = None
) -> None:
    """Refuse a fork or a move of rows out of `source` into another namespace (of
    `destination_org`, `org` when None) while its settings carry a default label: 422
    `source_labelled`. Every reader of `destination` is served what lands there, and the
    rows carry no entry for `source` or its label, so they would reach readers who do not
    hold it. One that stays in `source` stays behind its label. With auth off every caller
    reads every namespace, so nothing is refused and no label state is read. Raises
    `LabelStateUnavailable` (503) when that state is unread."""
    stays = (destination_org or org, destination) == (org, source)
    if stays or not settings.auth_actually_required():
        return
    if await default_label(org, source):
        raise ValidationError(
            f"{quoted_scope(org, source)} has a default label, which a fork or a moved "
            "document does not carry: nothing is forked or moved out of it",
            reason="source_labelled",
        )


async def label_writes_ready() -> bool:
    """Whether this build may store a labelled write: every live build serves a labelled
    row only through the label predicate, since each runs the label-write migration
    (`label_scope.LABEL_MIGRATION`). The build before this one runs it too, and stores
    such a write unlabelled in its target while it serves."""
    from server.core import instances

    return await instances.fleet_at_cached(label_scope.LABEL_MIGRATION)


async def removals_ready() -> bool:
    """Whether every live build applies a row's removals: each runs the migration that adds
    the label columns (`label_scope.LABEL_READER_MIGRATION`)."""
    from server.core import instances

    return await instances.fleet_at_cached(label_scope.LABEL_READER_MIGRATION)


# Whether every live build labels a write from what its caller read (`capability`).
WriteLabelsState = Literal["pending", "enforced"]


async def capability() -> WriteLabelsState:
    """Whether this deployment labels a write from what its caller read: `enforced` once
    every live build labels each write that computes a label, the working-memory writes
    included, since each runs `label_scope.LABELLED_BLOCKS_MIGRATION`, and `pending` before.
    A build before `label_scope.WRITE_LABELS_MIGRATION` stores every such write unlabelled,
    and one before the working-memory gate a working-memory write, though this one stores
    them labelled while it serves. A build at that gate that computes no label for a bulk
    write's entries answers `enforced` too, and stores them unlabelled."""
    from server.core import instances

    ready = await instances.fleet_at_cached(label_scope.LABELLED_BLOCKS_MIGRATION)
    return "enforced" if ready else "pending"


async def bump_incarnation(org: str, namespace: str | Sequence[str], incarnation: int) -> None:
    """Record `incarnation` as each namespace's, as an erasure of it does: a label entry
    written under an earlier one is held by no reader. The incarnation is the row's
    version, so a rerun writes the same row and a replay of an older erasure never takes a
    newer one back. No cache holds it: `facts` reads it by key."""
    names = [namespace] if isinstance(namespace, str) else list(namespace)
    if not names:
        return
    rows = [
        {"org": org, "namespace": n, "incarnation": incarnation, "version": incarnation}
        for n in names
    ]
    # A quorum insert, as a removal's: a quorum the replicas cannot form is retried with the
    # active ones, and concurrent erasures never refuse each other's.
    with ch.quorum_writes():
        await ch.get_client().insert("loom.namespace_incarnations", rows)


def with_settings(stored: NamespaceLabelFacts, **changes: Any) -> NamespaceLabelFacts:
    """`stored` with `changes` over it, each as stored (a list de-duplicated and sorted).
    Raises `ValueError` for a field `NamespaceLabelFacts` does not hold, and for the
    incarnation, which only an erasure writes."""
    unknown = sorted(set(changes) - set(SETTINGS_FIELDS))
    if unknown:
        raise ValueError(f"not a label setting: {', '.join(unknown)}")
    return replace(stored, **_coerced(changes))


async def put_settings(
    org: str, namespace: str, new: NamespaceLabelFacts, *, set_by: str = ""
) -> None:
    """Write `new` as the namespace's label settings, one full row (its incarnation is an
    erasure's, never written here), then move the org's watermark."""
    row = {
        "org": org,
        "namespace": namespace,
        "default_label": list(new.default_label),
        "working_for": list(new.working_for),
        "declassify_role": new.declassify_role,
        "label_person_writes": int(new.label_person_writes),
        "declassify_review": int(new.declassify_review),
        "set_by": set_by,
        "version": time.time_ns(),
    }
    with ch.quorum_writes():
        await ch.get_client().insert("loom.namespace_label_settings", [row])
    await grant_cache.changed(org, kind=KIND)


async def stored_settings(org: str, namespace: str) -> NamespaceLabelFacts:
    """The namespace's label settings as stored now, read past this process's copy with
    sequential consistency (`grant_cache.stored_reads`, whose enclosing block's read it
    shares): what a change of them compares with. Raises `LabelStateUnavailable` when
    unread."""
    with grant_cache.stored_reads():
        return (await _state(org)).settings.get(namespace, _DEFAULT)


# A lapsed removal entry by (target, entry): its removal and why it lapsed.
Lapsed = dict[tuple[str, str], tuple[Removal, LapseReason]]


async def lapsed_of(org: str, removals: Iterable[Removal]) -> Lapsed:
    """The entries of `removals` not cleared that no longer hold (`label_scope.lapsed`),
    each under its own target's facts, with its removal and why it lapsed
    (`label_scope.lapse_reason`): one entry can lapse in one target, where a default label
    was narrowed, and hold in another. Raises `LabelStateUnavailable` when the label state
    cannot be read."""
    by_target: dict[str, list[Removal]] = {}
    for r in removals:
        if not r.cleared:
            by_target.setdefault(r.target, []).append(r)
    if not by_target:
        return {}
    names = {*by_target, *(r.namespace for rs in by_target.values() for r in rs)}
    p = await primitives(org, names)
    out: Lapsed = {}
    for target, rs in by_target.items():
        facts = label_scope.grant_facts(target, {r.namespace for r in rs}, p)
        gone = label_scope.lapsed(rs, facts)
        for r in rs:
            if r.entry in gone:
                out[(target, r.entry)] = (r, label_scope.lapse_reason(r, facts, p))
    return out


async def _whole_summary(org: str) -> tuple[Removal, ...]:
    """The org's removal summary as this process holds it (`_summary`), cleared entries
    included. Raises `LabelStateUnavailable` when it cannot be read or is past
    `label_removals_max`."""
    removals = await _summary(org)
    if removals is None:
        raise LabelStateUnavailable()
    return removals


async def lapsed_targets(org: str) -> frozenset[str]:
    """The targets whose removal summary, as this process holds it, holds an entry that
    no longer holds (`lapsed_of`). Raises `LabelStateUnavailable` when the summary is not
    held (its read failed, or the org has more entries than `label_removals_max`) or the
    label state cannot be read."""
    return frozenset(t for t, _ in await lapsed_of(org, await _whole_summary(org)))


async def lapses(org: str, target: str) -> dict[str, tuple[Removal, LapseReason]]:
    """The removal entries of `target` that no longer hold, by entry, each with its removal
    and why it lapsed (`lapsed_of`), from the summary this process holds. Raises
    `LabelStateUnavailable` when the summary is not held (its read failed, or the org has
    more entries than `label_removals_max`) or the label state cannot be read."""
    held = [r for r in await _whole_summary(org) if r.target == target]
    return {entry: lapse for (_, entry), lapse in (await lapsed_of(org, held)).items()}


def _coerced(changes: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in changes.items():
        if name in ("default_label", "working_for"):
            out[name] = tuple(sorted({str(v) for v in value or ()}))
        elif name in ("label_person_writes", "declassify_review"):
            out[name] = bool(value)
        else:
            out[name] = str(value)
    return out


async def _state(org: str) -> _OrgState:
    state: _OrgState = await grant_cache.org_value(KIND, org, _load)
    return state


_SETTINGS_SQL: Final = """
SELECT namespace, default_label, working_for, declassify_role, label_person_writes,
       declassify_review
FROM loom.namespace_label_settings FINAL
WHERE org = {org:String}
ORDER BY namespace
LIMIT {lim:UInt64}
"""
_INCARNATIONS_SQL: Final = """
SELECT namespace, incarnation
FROM loom.namespace_incarnations FINAL
WHERE org = {org:String} AND namespace IN {names:Array(String)}
LIMIT {lim:UInt64}
"""


async def _load(org: str) -> _OrgState:
    """The org's label settings as stored now: one more row than `ROWS_MAX` is read, so an
    org holding exactly that many is served."""
    rows = await _read(_SETTINGS_SQL, {"org": org, "lim": ROWS_MAX + 1})
    if len(rows) > ROWS_MAX:
        log.info(
            "label state: org %s holds more than %d namespace_label_settings rows; refused",
            log_value(org),
            ROWS_MAX,
        )
        raise LabelStateUnavailable()
    return _state_of(rows)


async def _incarnations(org: str, names: Sequence[str]) -> dict[str, int]:
    """The stored incarnation of each of `names` that an erasure gave one."""
    if not names:
        return {}
    rows = await _read(_INCARNATIONS_SQL, {"org": org, "names": names, "lim": len(names)})
    return {str(r["namespace"]): int(r.get("incarnation") or 0) for r in rows}


async def _read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A read that decides access: every write acknowledged before it is seen, the query
    condition cache is off, and any failure refuses the request."""
    try:
        with ch.sequential_reads(), ch.decision_reads():
            return await ch.get_client().query_all(sql, params)
    except Exception as e:  # any failed read refuses the request (503), never serves it
        raise LabelStateUnavailable() from e


def _state_of(settings_rows: Sequence[Mapping[str, Any]]) -> _OrgState:
    out: dict[str, NamespaceLabelFacts] = {}
    for r in settings_rows:
        out[str(r["namespace"])] = NamespaceLabelFacts(
            default_label=tuple(str(n) for n in r.get("default_label") or ()),
            working_for=tuple(str(n) for n in r.get("working_for") or ()),
            declassify_role=str(r.get("declassify_role") or "admin"),
            label_person_writes=bool(r.get("label_person_writes")),
            declassify_review=bool(r.get("declassify_review")),
        )
    return _OrgState(
        settings=MappingProxyType(out),
        labelled=frozenset(name for name, f in out.items() if f.default_label),
        default_labels=MappingProxyType(
            {n: f.default_label for n, f in out.items() if f.default_label}
        ),
        working=frozenset(name for name, f in out.items() if f.working_for),
    )


# --- The read condition of a labelled table ---------------------------------------------

# The scopes the current request built, beside the principal they were built for: its
# reads of one set of targets share one. A scope is keyed by
# - its org;
# - its targets;
# - the mode its reads render under, which decides the rows it counts
#   (`label_scope.request_mode`);
# - whether the loader checks items to serve their rows and to count them, from the mode,
#   the block's ceiling, the rows the request serves, whether it counts, whether the op's
#   answer carries the count and whether the read is a listing that counts the rows it
#   leaves out itself (`_checks_items`, `_counts_items`, `per_item_scope.lists_rows`);
# - the per-item scope its item checks run under (`item_view`).
# Binding a principal binds a new, empty one (`context.set_current_auth`), which every
# task the request spawns shares; a principal bound another way starts its own on first
# use.
_ScopeKey = tuple[str, tuple[str, ...] | None, Rows, tuple[bool, bool], Hashable]
scope_memo: ContextVar[tuple[object, dict[_ScopeKey, LabelScope]] | None] = ContextVar(
    "loom_label_scopes", default=None
)
# The gate's checks of the label namespaces the current request's scopes asked about, which
# its scopes share (`_admission`). Bound and started again with `scope_memo`.
reach_memo: ContextVar[GateChecks | None] = ContextVar("loom_label_reach", default=None)
# The scopes a write or delete judged at its addresses (`judged_at`), by the principal they
# were built for: each answers the request's reads under the key it was built for ahead of
# `scope_memo`, within the block that judged it (`judged_in_block`).
_address_scopes: ContextVar[tuple[object, Mapping[_ScopeKey, LabelScope]] | None] = ContextVar(
    "loom_label_address_scopes", default=None
)
# The namespaces an assistant answer's audience cut that its asker reads, which a count of
# the answer judges label sets by as its asker's own (`judged_for_asker`); None outside
# such a count.
_asker_cut: ContextVar[frozenset[str] | None] = ContextVar("loom_label_asker_cut", default=None)
# Set inside `item_loads_apart`: each scope the request builds there loads its items in an
# item memo of its own (`_items_memo_apart`), within the request's `ApartLoads`.
_loads_apart: ContextVar[bool] = ContextVar("loom_label_item_loads_apart", default=False)


# The login handle each address a request reads as stands for, by (org, address): the
# directory is read once per request (`_reader_handle`). Binding a principal gives the
# request a fresh one, which the tasks it starts share (`context.set_current_auth`).
reader_memo: ContextVar[dict[tuple[str, str], str] | None] = ContextVar(
    "loom_label_readers", default=None
)


def _no_bot(auth: AuthInfo) -> str:
    return ""


# The run family of a request that follows the bot rules, '' for a person's: the bot a
# person entry's bot form admits (`label_scope.entry_admitted`). The memory plane's writer
# rule, installed at boot; until then no request reads as a bot.
_bot_of: Callable[[AuthInfo], str] = _no_bot


def install(bot_of: Callable[[AuthInfo], str]) -> None:
    """Make `request_scope` the loader of `label_scope.scope` in this process, reading a
    request's bot family with `bot_of`, and `may_hold_labelled_rows` the check of
    `label_scope.may_hold_labelled_rows`."""
    global _bot_of
    _bot_of = bot_of
    label_scope.install(request_scope, may_hold_labelled_rows)


async def request_scope(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """The current request's scope over `targets` (sorted; None for every namespace of
    `org`): the entries of each target whose removal lapsed and which the caller does not
    hold, and the label sets of each target's shadow the request may read (`_with_shadows`).
    A request with no caller (a worker, auth off) has no reader to hide a row from and reads
    the plain filter. For a caller, a derived shadow's own name among `targets` is read as
    the scope of its target, of the shadow's readable rows alone unless the target is named
    too (`label_scope.shadows_alone`): no label state is read for a reserved name, so a
    scope built for one would keep every row the shadow holds. A shadow's shadow, under
    which no row is stored, is read as no target. A read of the removals that fails hides
    every row that carries one (`_removals`); a grant that cannot be read raises, and the
    request fails, as when the org's public grants switch cannot be read (`primitives`).
    Each read that takes the scope notes the shadows it lets in on the running read
    (`request_work.note_admitted`), whose reply names their targets, on the open count the
    labelled rows the audience cut, and for the call the platform grants that admitted the
    checks its build made and the namespaces the audience cut in them
    (`LabelScope.platform_access`, `LabelScope.withheld`, `_note_taken`). A scope taken for
    a check that serves no row (`label_scope.unnoted_scope`) notes none of these; the gate
    checks its build makes still note what they note for the request, the namespaces the
    audience cut among them (`_admission`). Inside `item_loads_apart` a scope it builds
    loads its items within a bound of its own while the request's `ApartLoads` allow it, and
    within the request's bounds after."""
    from server.auth import context

    auth = context.current_auth()
    if auth is None:
        return LabelScope(targets=targets)
    alone: list[str] = []
    if targets is not None and any(naming.is_shadow(t) for t in targets):
        # A shadow's shadow maps to a shadow's own name, under which no row is stored: it
        # is dropped, so it reads no row and no reserved name reaches the build. A target
        # read for its shadow alone is one whose own name was not asked.
        asked = frozenset(targets)
        mapped = {naming.target_of(t) for t in targets}
        targets = tuple(sorted(t for t in mapped if not naming.is_shadow(t)))
        alone = [t for t in targets if t not in asked]
    found = await _loaded(auth, org, targets)
    if alone:
        found = label_scope.shadows_alone(found, alone)
    _note_taken(found)
    return found


async def _loaded(auth: AuthInfo, org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """`request_scope`'s scope over `targets` for the caller `auth`: the one the request's
    memo holds (a write's scope at its addresses first, `judged_at`), or built and kept
    there. It notes nothing; `request_scope` notes what it answers."""
    bound = scope_memo.get()
    if bound is None or bound[0] is not auth:
        bound = (auth, {})
        scope_memo.set(bound)
        reach_memo.set(GateChecks())
    memo = bound[1]
    key = scope_key(org, targets)
    judged = _address_scopes.get()
    found = judged[1].get(key) if judged is not None and judged[0] is auth else None
    if found is None:
        found = memo.get(key)
    if found is not None:
        return found
    # Each gate check below reads the configured code entries: derive them once per scope.
    # The platform grants that admit the build's checks are the scope's, noted with it, and
    # so are the audience's cuts its checks note, which are noted for the request as well;
    # inside `reach.noted_apart` those stay in the block, and the scope keeps none.
    # Inside `item_loads_apart`, its items load in a memo of its own while the request's
    # `ApartLoads` allow it, and the rows they loaded are charged there.
    loads = apart_loads() if _loads_apart.get() else None
    apart = loads is not None and not loads.spent
    with (
        code_entries_once(),
        request_work.platform_access_held() as admitted,
        reach.cuts_seen() as cuts,
        _items_memo_apart() if apart else nullcontext(),
    ):
        found = await _scope(_gate(auth, org), org, targets, await _removals(org))
        if targets is not None:
            found = await _with_shadows(org, found)
        if loads is not None and apart:
            loaded = _memo()
            loads.loaded += loaded.loaded + loaded.counted
        elif loads is not None:
            loads.shared += 1
    if admitted:
        found = replace(found, platform_access=frozenset(admitted))
    if cuts.withheld:
        found = replace(found, withheld=tuple(sorted(cuts.withheld.items())))
    memo[key] = found
    log.debug(
        "label scope: org %s, %s targets, %d with unheld entries, %d readable shadows, "
        "summary unread %s",
        log_value(org),
        "all" if targets is None else len(targets),
        len(found.unheld),
        len(found.shadows),
        found.summary_unread,
    )
    return found


def scope_key(org: str, targets: tuple[str, ...] | None) -> _ScopeKey:
    """The key the request's memo holds its scope of `targets` under here (`scope_memo`)."""
    mode = label_scope.request_mode()
    return (org, targets, mode, (_checks_items(mode), _counts_items(mode)), item_view())


def _note_taken(scope: LabelScope) -> None:
    """Note what `scope` lets in on the running read (`request_work.note_admitted`) and,
    when the request's audience cut labelled rows of it, on the count open around the read:
    rows no read counts (`LabelScope.uncounted`, `reach.note_uncounted`), and the shadows
    whose rows the audience withheld for their label, which that count settles once it
    counts them (`LabelScope.withhold`, `reach.note_label_withheld`). Each read that takes
    the scope notes them, a repeat that the request's memo answers too. The documents of
    the rows the scope leaves out are counted (`LabelScope.left_out`,
    `per_item_scope.note_rows_left_out`), and the limits that refused some of them named
    (`LabelScope.clamped`, `note_clamped`), and the platform grants that admitted its
    build's checks and the namespaces the audience cut in them noted for the call
    (`LabelScope.platform_access`, `LabelScope.withheld`). Decided by the sets
    the scope reads, never by the rows a read finds, so the answer reads the same whether
    or not a row matched. A scope loaded only to check the items of the rows a read reads
    (`PerItemScope.checks_rows`) notes none of its sets that carry items: the read serves
    some of those rows alone and notes each with its own set
    (`request_work.note_served_row`), so a row of the request noted without its set
    (`Served.fallback_shadows`) does not record the items of rows no read served. A
    requested row's set is noted with the shadow's readable sets. A scope loaded for a
    check that serves no row notes none of this (`label_scope.unnoted_scope`); the gate
    checks of its build still note theirs (`_admission`)."""
    if not label_scope.noting():
        return
    _note_admitted(scope)
    if scope.uncounted:
        reach.note_uncounted()
    if scope.withhold:
        reach.note_label_withheld(frozenset(scope.withhold))
    if scope.left_out:
        per_item_scope.note_rows_left_out(scope.left_out)
    for limit in scope.clamped:
        per_item_scope.note_clamped(limit)
    for org, namespace in sorted(scope.platform_access):
        request_work.note_platform_access(org, namespace)
    for namespace, reason in scope.withheld:
        reach.note_withheld(namespace, reason)


def _note_admitted(scope: LabelScope) -> None:
    """Note the shadows `scope` lets in on the running read, with the sets it admits in
    each (`request_work.note_admitted`), as `_note_taken` notes them."""
    sets = dict(scope.readable_sets)
    for shadow, rows in scope.requested.items():
        sets[shadow] = tuple(sorted({*sets.get(shadow, ()), *(r.label_set_id for r in rows)}))
    if per_item_scope.current().checks_rows:
        # The sets that carry no items: `shadows` less `per_item`, as `own_only` is no part
        # of `shadows`. Each shadow stays noted: the reply names its target.
        sets = {
            shadow: tuple(
                i for i in scope.shadows.get(shadow, ()) if i not in scope.per_item.get(shadow, ())
            )
            for shadow in sets
        }
    request_work.note_admitted(sets, label_scope.sql_admitted(scope))


# The orgs whose removals this process last failed to read, each with when (monotonic).
_unread_at: dict[str, float] = {}


def removals_unread(org: str) -> bool:
    """Whether this process's last read of the org's removals failed, so a scope reads
    them as unread (`summary_unread`) for that and not because the org holds more than
    `label_removals_max`."""
    return org in _unread_at


class _Removals(NamedTuple):
    """The org's removal entries as `_removals` read them: `entries` None, which hides
    every row that carries one, past `label_removals_max` or, as `unread` says, when the
    read failed."""

    entries: tuple[Removal, ...] | None
    unread: bool = False


async def _removals(org: str) -> _Removals:
    """The org's removal entries, kept as `grant_cache.org_value` keeps a value; none past
    `label_removals_max` or when the read fails. A failed read is warned of once until a
    read succeeds, and is tried again once a watermark poll interval has passed, not on
    every request: each request until then reads them as unread, with no read."""
    failed = _unread_at.get(org)
    if failed is not None and time.monotonic() - failed < settings.acl_watermark_poll_seconds:
        return _Removals(None, unread=True)
    try:
        removals = await grant_cache.org_value(REMOVALS, org, _load_removals)
    except Exception as e:  # noqa: BLE001 — an unread summary hides every row that carries a removal
        if failed is None:
            log.warning(
                "label removals of org %s unread: every row carrying one is hidden; document"
                " search reads each graph under that condition and scans a namespace whose"
                " page it leaves short, and every clustered one: %s",
                log_value(org),
                error_summary(e),
            )
        _unread_at[org] = time.monotonic()
        return _Removals(None, unread=True)
    if _unread_at.pop(org, None) is not None:
        log.info("label removals of org %s read again", log_value(org))
    return _Removals(removals)


async def principal_scope(
    org: str, target: str, principals: Sequence[AuthorizationClaims]
) -> LabelScope:
    """What a principal that no request carries reads of `target`'s own rows, its grants
    read under each of `principals` (a copy rule's owner in a run with nobody present,
    `copy_rule_standing.owner_scope`): the rows of `target` less each one that carries an
    entry whose rule lapsed and whose namespace the gate admits none of them to now
    (`_gate_reads`), at the incarnation the entry names, and, while the org's removals
    are unread or past their bound, every row that carries one. An answer the gate could
    not verify holds nothing; it and unread removals make the scope
    `removals_unverified`. It holds no shadow's label set, so it reads no shadow row."""
    return await principal_loader(principals)(org, (target,))


def principal_loader(principals: Sequence[AuthorizationClaims]) -> label_scope.Loader:
    """`principal_scope` over any targets: the targets' own rows less each one that carries
    an entry whose rule lapsed and whose namespace the gate admits none of `principals` to
    when the scope loads, every row that carries one while the org's removals are unread
    or past their bound, and no shadow row. With no principal it holds no lapsed entry: it
    reads the rows every reader of the targets reads (`unattended_loader`). Each scope
    loads once a loader, as a request's memo keeps it."""
    memo: dict[tuple[str, tuple[str, ...] | None], LabelScope] = {}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        found = memo.get((org, targets))
        if found is None:

            async def reads(namespace: str) -> bool | None:
                unverified = False
                for principal in principals:
                    verdict = await _gate_reads(principal, org, namespace)
                    if verdict:
                        return True
                    unverified = unverified or verdict is None
                return None if unverified else False

            found = await _scope(reads, org, targets, await _removals(org))
            memo[(org, targets)] = found
        return found

    return load


def unattended_loader() -> label_scope.Loader | None:
    """The loader a write that runs in no request binds (`label_scope.judged_as`): the
    queue's replay of a deferred `memory.set_from_messages`, the observe worker's
    distillation of a session, its facts, events, hint and procedure, the curator's dry
    run of a drafted answer, `reflection_distill`'s contrast reflection and an instance
    transfer's `memory.bulk_set` calls; and, for the reads of their peers alone
    (`label_scope.peers_judged_as`), the writes that rewrite a row they read held to its
    hash: the decision extractor, the decision cascade, re-derivation, a narrowed
    source's split, the code link worker's revisions and the close of a correction the
    curator prepared. It is the scope of no principal (`principal_loader`), whoever
    asked for the write: the rows every reader of the namespace reads, so such a write
    is judged beside, and supersedes, no row whose removal lapsed, and while the
    removals are unread no row that carries one. The weekly reminder counts in it too,
    since the readers of its inbox are not known. No stored identity decides it, so none
    can widen it. None with auth off, where every caller reads every row."""
    if not settings.auth_actually_required():
        return None
    return principal_loader(())


def _gate(auth: AuthInfo, org: str) -> Callable[[str], Awaitable[bool | None]]:
    """`_gate_reads` of the request's principal `auth` in `org`, by namespace."""

    async def reads(namespace: str) -> bool | None:
        return await _gate_reads(auth, org, namespace)

    return reads


async def _scope(
    reads: Callable[[str], Awaitable[bool | None]],
    org: str,
    targets: tuple[str, ...] | None,
    removals: _Removals,
) -> LabelScope:
    """The scope over `targets` under the org's `removals`, every row carrying one hidden
    where they could not be read or the org holds more than `label_removals_max`. An entry
    whose rule lapsed is held only by a reader the gate admits to its namespace now
    (`reads`, asked once a namespace), at the incarnation the entry names; an answer the
    gate could not verify holds nothing. Either failure, and not the bound, makes the scope
    `removals_unverified`. A lapsed entry held is noted too (`LabelScope.lapsed_held`): a
    write is judged beside none of its rows (`label_scope.beside_write`)."""
    from server.auth.fail_closed import note_answered_unverified

    if removals.entries is None:
        return LabelScope(targets=targets, summary_unread=True, removals_unverified=removals.unread)
    wanted = None if targets is None else frozenset(targets)
    of_target: dict[str, list[Removal]] = {}
    for r in removals.entries:
        if wanted is None or r.target in wanted:
            of_target.setdefault(r.target, []).append(r)
    if not of_target:
        return LabelScope(targets=targets)
    p = await primitives(org, {*of_target, *(r.namespace for e in of_target.values() for r in e)})
    readable: dict[str, bool] = {}
    unheld: dict[str, tuple[str, ...]] = {}
    lapsed_held: dict[str, tuple[str, ...]] = {}
    unverified = False
    for target, entries in of_target.items():
        facts = label_scope.grant_facts(target, {r.namespace for r in entries}, p)
        gone = label_scope.lapsed(entries, facts)
        left_out, held = set(), set()
        for r in entries:
            if r.entry not in gone:
                continue
            if r.incarnation == facts.incarnations.get(r.namespace, 0):
                if r.namespace not in readable:
                    verdict = await reads(r.namespace)
                    if verdict is None:
                        # A row hidden because the grant could not be read is the server's.
                        note_answered_unverified()
                        unverified = True
                    readable[r.namespace] = verdict is True
                if readable[r.namespace]:
                    held.add(r.entry)
                    continue
            left_out.add(r.entry)
        if left_out:
            unheld[target] = tuple(sorted(left_out))
        if held:
            lapsed_held[target] = tuple(sorted(held))
    return LabelScope(
        targets=targets, unheld=unheld, lapsed_held=lapsed_held, removals_unverified=unverified
    )


async def _gate_reads(auth: AuthorizationClaims, org: str, namespace: str) -> bool | None:
    """Whether the gate admits `auth`, the request's principal or one a reader names
    (`principal_scope`), to `namespace` at viewer, as `authz.row_reach` admits without the
    working rule: its own check, the request's audience, then the namespace's default
    label. None where the own check refused unverified, or the reach of a label namespace
    could not be verified and the own check refused none; False for any other refusal.
    Nothing is noted withheld: a namespace a read only holds an entry for is no namespace
    the read left out."""
    from server.auth import authz
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    reads = await _caller_reads(auth, org, namespace)
    if not reads:
        return reads
    if await authz.audience_withholds(org, namespace):
        return False
    labels = (await _state(org)).settings.get(namespace, _DEFAULT).default_label
    holding = await _holding(auth, org, labels) if labels else "yes"
    if holding != "yes":
        return None if holding == "unverified" else False
    if isinstance(auth, AuthInfo):
        authz.note_admitted(auth, org, namespace, Role.VIEWER)
    return True


async def removal_holders(org: str, targets: Iterable[str]) -> set[tuple[str, int]]:
    """`(namespace, incarnation)` of every removal entry of `targets` in the org's summary,
    cleared ones included: what a row of them could carry. LabelStateUnavailable when the
    summary cannot be read or is past `label_removals_max`."""
    removals = await _summary(org)
    if removals is None:
        raise LabelStateUnavailable()
    wanted = set(targets)
    return {(r.namespace, r.incarnation) for r in removals if r.target in wanted}


async def live_removals(org: str, target: str) -> frozenset[tuple[str, int, str]] | None:
    """`(namespace, incarnation, rule)` of each removal entry of `target` the org's summary
    holds and no count cleared, as this process holds the summary; None past
    `label_removals_max`. LabelStateUnavailable when the summary cannot be read."""
    removals = await _summary(org)
    if removals is None:
        return None
    return frozenset(
        (r.namespace, r.incarnation, r.rule)
        for r in removals
        if r.target == target and not r.cleared
    )


async def _summary(org: str) -> tuple[Removal, ...] | None:
    """The org's removal entries as this process holds them (`_load_removals`)."""
    try:
        return await grant_cache.org_value(REMOVALS, org, _load_removals)
    except Exception as e:  # an unread summary is never taken as empty: each caller fails closed
        raise LabelStateUnavailable() from e


async def may_hold_labelled_rows(org: str) -> bool:
    """Whether a row of `org` may be one that not every reader of its namespace reads: the
    org holds a removal entry or a label set under a shadow, live or removed, or a set
    stored in it moved its watermark. Each is stored before the first row that carries it
    (`labels.record_write`, or in that row's own transaction under Postgres), and an org
    whose label settings were removed after labelled writes still holds their sets. An
    erasure of a namespace takes its label state with its rows; a user erasure takes the
    sets that hold the user's person entry in every shadow of the org and leaves the rows
    that carry them, so the org's watermark of label sets, which no erasure takes, still
    answers. The removals are the org's summary as reads keep it (`_removals`), and the
    sets are kept as `grant_cache.org_value` keeps a value, until a set stored in the org
    moves its watermark (`_any_set`). True when either cannot be read, or the summary
    holds more entries than it keeps."""
    removals = (await _removals(org)).entries
    return removals is None or bool(removals) or await _any_set(org)


async def may_hold_labelled_rows_now(org: str) -> bool:
    """`may_hold_labelled_rows` as the store answers it now, never as this process keeps
    it, so in any process alike, one with no label scope loader too (the workers child, the
    CLI): the org's removal entries (`_load_removals`), then its label sets and their
    watermark (`_load_any_set`), each a sequential decision read. For an answer recorded
    for other processes to serve. True past `label_removals_max`; raises when either read
    fails."""
    removals = await _load_removals(org)
    return removals is None or bool(removals) or await _load_any_set(org)


# The orgs whose label sets this process last failed to read, each with when (monotonic).
_sets_unread_at: dict[str, float] = {}


async def _any_set(org: str) -> bool:
    """Whether `org` holds a label set (`_load_any_set`), kept per org; True when it cannot
    be read. A failed read is warned of once until a read succeeds, and is tried again
    once a watermark poll interval has passed, as `_removals` tries its own."""
    failed = _sets_unread_at.get(org)
    if failed is not None and time.monotonic() - failed < settings.acl_watermark_poll_seconds:
        return True
    try:
        held = await grant_cache.org_value(SETS, org, _load_any_set)
    except Exception as e:  # noqa: BLE001 — label sets that cannot be read count as held
        if failed is None:
            log.warning(
                "label sets of org %s unread: a keyed call's refusal row keeps no argument"
                " until they are read: %s",
                log_value(org),
                error_summary(e),
            )
        _sets_unread_at[org] = time.monotonic()
        return True
    if _sets_unread_at.pop(org, None) is not None:
        log.info("label sets of org %s read again", log_value(org))
    return bool(held)


_ANY_SET_SQL: Final = """
(SELECT 1 AS held FROM loom.label_sets WHERE org = {org:String} LIMIT 1)
UNION ALL
(SELECT 1 AS held FROM loom.acl_versions
 WHERE org = {org:String} AND kind = {kind:String} LIMIT 1)
"""
_ANY_SET_PG: Final = (
    "SELECT EXISTS (SELECT 1 FROM loom.label_sets WHERE org = $1)"
    " OR EXISTS (SELECT 1 FROM loom.cache_generations WHERE org = $1 AND kind = $2)"
)


async def _load_any_set(org: str) -> bool:
    """Whether `org` holds a label set under any shadow, removed ones included, as stored
    now, or a set stored in it moved the org's watermark of `SETS` (`grant_cache.changed`),
    which outlives a user erasure that takes the org's last sets (from Postgres under its
    authority)."""
    if pg.enabled():
        return bool(await pg.fetchval(_ANY_SET_PG, org, SETS))
    with ch.query_tag("labels.any_set"), ch.sequential_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(_ANY_SET_SQL, {"org": org, "kind": SETS})
    return bool(rows)


# --- The label sets a shadow holds ------------------------------------------------------


class ShadowSet(NamedTuple):
    """One label set of a shadow: its id, its entries, and the item set it carries (0 for
    none) and how many items that set holds."""

    label_set_id: int
    entries: tuple[str, ...]
    item_set_id: int = 0
    item_count: int = 0


@dataclass(frozen=True, slots=True)
class ShadowSets:
    """One shadow's live label sets in id order, as a read loaded them; `capped` when the
    read stopped at `SETS_READ_MAX` before it had them all, so a statement reads the rest in
    SQL (`label_scope.LabelScope.capped`). `ids` holds every loaded set's id and `kept` the
    ids of those whose entries hold a kept entry (`label_scope.holds_kept`), each found once
    as the sets are loaded, so a request's scope reads them from the cached copy
    (`LabelScope.loaded`, `LabelScope.kept`)."""

    sets: tuple[ShadowSet, ...] = ()
    capped: bool = False
    ids: frozenset[int] = field(init=False, repr=False, compare=False)
    kept: frozenset[int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        kept = frozenset(s.label_set_id for s in self.sets if label_scope.holds_kept(s.entries))
        object.__setattr__(self, "ids", frozenset(s.label_set_id for s in self.sets))
        object.__setattr__(self, "kept", kept)


# Set inside `citing`: by shadow, the label sets a citation read by id that the shadow's
# loaded copy lacks, which the scopes it builds read as loaded ones (`_with_cited`).
_cited_sets: ContextVar[Mapping[str, tuple[ShadowSet, ...]]] = ContextVar(
    "loom_label_cited_sets", default=MappingProxyType({})
)


# Each shadow's label sets as `shadow_sets` read them, keyed by the org's mark of `SETS`:
# kept as grants are, until the write that adds a set moves that watermark (and drops this
# process's copy at once, `drop_shadow_sets`) or the TTL passes.
_shadow_sets: TtlCache[tuple[str, str, int], ShadowSets] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.label_sets", maxsize=20_000
)
# The ids of the label sets holding a person's kept entry, by shadow, as `kept_sets` read
# them, keyed by (org, person), the org's mark of `SETS` and how often this process dropped
# the org's copies with a shadow's sets (`drop_shadow_sets`, `_kept_drops`): a drop gives
# every person of the org a new key at once, and a read that ran across it keeps its answer
# under a key no later read asks for.
_kept_sets: TtlCache[tuple[str, str, int, int], Mapping[str, frozenset[int]]] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.kept_sets", maxsize=20_000
)
_kept_drops: dict[str, int] = {}
# not a setting: the label sets one read loads; past it a shadow is capped
SETS_READ_MAX: Final = 50_000
# not a setting: how often the line saying a read stopped short is logged again
_SETS_LOG_EVERY_S: Final = 60.0
_sets_logged = 0.0
_SETS_SQL: Final = """
SELECT namespace, label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets FINAL
WHERE org = {org:String} AND namespace IN {shadows:Array(String)} AND removed = 0
ORDER BY namespace, label_set_id
LIMIT {cap:UInt64}
"""
_SETS_PG: Final = """
SELECT namespace, label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets
WHERE org = $1 AND namespace = ANY($2::text[]) AND NOT removed
ORDER BY namespace, label_set_id
LIMIT $3
"""


_SETS_BY_ID_SQL: Final = """
SELECT label_set_id, input_namespaces
FROM loom.label_sets FINAL
WHERE org = {org:String} AND namespace = {shadow:String} AND label_set_id IN {ids:Array(UInt64)}
"""
_SETS_BY_ID_PG: Final = """
SELECT label_set_id, input_namespaces
FROM loom.label_sets
WHERE org = $1 AND namespace = $2 AND label_set_id = ANY($3::bigint[])
"""
_LIVE_SETS_BY_ID_SQL: Final = """
SELECT label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets FINAL
WHERE org = {org:String} AND namespace = {shadow:String} AND label_set_id IN {ids:Array(UInt64)}
  AND removed = 0
"""
_LIVE_SETS_BY_ID_PG: Final = """
SELECT label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets
WHERE org = $1 AND namespace = $2 AND label_set_id = ANY($3::bigint[]) AND NOT removed
"""
# The live label sets of any shadow whose entries hold one entry, in the org's range.
_SETS_HOLDING_SQL: Final = """
SELECT namespace, label_set_id
FROM loom.label_sets FINAL
WHERE org = {org:String} AND has(input_namespaces, {entry:String}) AND removed = 0
ORDER BY namespace, label_set_id
LIMIT {cap:UInt64}
"""
_SETS_HOLDING_PG: Final = """
SELECT namespace, label_set_id
FROM loom.label_sets
WHERE org = $1 AND $2 = ANY(input_namespaces) AND NOT removed
ORDER BY namespace, label_set_id
LIMIT $3
"""


# The cache kind of `review_names`: no write moves its watermark, so a label set written
# since is seen once the grant cache's TTL passes.
REVIEW: Final = "label_review"
# not a setting: the (shadow, entry) pairs one read of the org's label sets takes
REVIEW_NAMES_MAX: Final = 1_000
# Ordered, so a read past the bound keeps the same pairs on every replica. A shadow's person
# entries are one pair, the prefix alone: they name no label namespace, so however many
# people the sets name they take no other pair's place, and a shadow whose sets hold only
# them still names its target.
_PERSON: Final = label_scope.PERSON_ENTRY_PREFIX
_NAMES_SQL: Final = f"""
SELECT DISTINCT namespace,
       arrayJoin(arrayMap(e -> if(startsWith(e, '{_PERSON}'), '{_PERSON}', e), input_namespaces))
           AS entry
FROM loom.label_sets FINAL
WHERE org = {{org:String}} AND removed = 0
ORDER BY namespace, entry
LIMIT {REVIEW_NAMES_MAX + 1}
"""
_NAMES_PG: Final = f"""
SELECT DISTINCT namespace,
       CASE WHEN starts_with(e.name, '{_PERSON}') THEN '{_PERSON}' ELSE e.name END AS entry
FROM loom.label_sets, unnest(input_namespaces) AS e(name)
WHERE org = $1 AND NOT removed
ORDER BY namespace, entry
LIMIT {REVIEW_NAMES_MAX + 1}
"""


@dataclass(frozen=True, slots=True)
class ReviewNames:
    """Who may have labelled outputs to review in one org: the label namespaces its live
    label sets name (person entries left out), the targets with a shadow that holds a live
    set, and the namespaces whose settings ask for review (`declassify_review`), working
    namespaces left out. `cut`: the read of the sets stopped at its bound, so a label
    namespace or a shadowed target past it is missing."""

    label_namespaces: frozenset[str] = frozenset()
    shadowed: frozenset[str] = frozenset()
    review: frozenset[str] = frozenset()
    cut: bool = False

    @property
    def targets(self) -> frozenset[str]:
        return self.shadowed | self.review


async def review_names(org: str) -> ReviewNames:
    """The org's `ReviewNames`, kept per org until the grant cache's TTL passes. Of sets
    holding more (shadow, entry) pairs than one read takes, the first by name are kept,
    and the cut is logged and answered (`cut`). Raises `LabelStateUnavailable` when the
    label state or the sets cannot be read."""
    return await grant_cache.org_value(REVIEW, org, _load_review)


async def _load_review(org: str) -> ReviewNames:
    state = await _state(org)
    try:
        if pg.enabled():
            rows = list(await pg.fetch_rows(_NAMES_PG, org))
        else:
            with ch.query_tag("labels.review_names"), ch.sequential_reads():
                rows = await ch.get_client().query_all(
                    _NAMES_SQL, {"org": org}, settings=ch.decision_settings()
                )
    except Exception as e:  # unread review targets refuse (503), never read as none
        raise LabelStateUnavailable() from e
    kept = rows[:REVIEW_NAMES_MAX]
    cut = len(rows) > REVIEW_NAMES_MAX
    if cut:
        log.warning(
            "label review names of %s: more than %d label set entries; the first kept",
            log_value(org),
            REVIEW_NAMES_MAX,
        )
    names = {
        label_scope.entry_namespace(str(r["entry"]))
        for r in kept
        if not label_scope.is_person_entry(str(r["entry"]))
    }
    return ReviewNames(
        label_namespaces=frozenset(names),
        shadowed=frozenset(naming.target_of(str(r["namespace"])) for r in kept),
        review=frozenset(
            n for n, f in state.settings.items() if f.declassify_review and not f.working_for
        ),
        cut=cut,
    )


# How a caller reaches a namespace at a role: `authz.row_reach` inside a request,
# `authz.claims_reach` over a token's claims outside one (`whoami`).
ReachAt = Callable[[str, "Role"], Awaitable[bool | None]]


async def holds_declassify_role(
    org: str, namespace: str, role: str, *, subject: str, reach: ReachAt
) -> bool:
    """Whether a caller holds `namespace`'s declassify role `role`: its admin role
    (`admin`), or membership of the group `role` names (`group:<id>`)."""
    from server.auth import authz, sharing

    if role == "admin":
        return await reach(namespace, authz.Role.ADMIN) is True
    return bool(subject) and role in await sharing.groups_of(org, subject)


async def declassifies_namespace(org: str, namespace: str, *, subject: str, reach: ReachAt) -> bool:
    """Whether a caller reads `namespace` and holds its declassify role, with no refusal:
    the one check `whoami`, the labelled lists and `governance.declassify` make. The role
    is a stored setting, read from the org's cached settings (`settings_of`): no
    incarnation is read. Raises `LabelStateUnavailable` when the org's settings cannot be
    read."""
    from server.auth import authz

    if await reach(namespace, authz.Role.VIEWER) is not True:
        return False
    role = (await settings_of(org, [namespace]))[namespace].declassify_role
    return await holds_declassify_role(org, namespace, role, subject=subject, reach=reach)


async def declassifies(auth: AuthInfo) -> bool:
    """Whether `auth` has labelled outputs to review in its org, as `whoami` answers it:
    a person who reads a label namespace a live label set names and holds its declassify
    role, or who administers, or holds the declassify role of, a target with a shadow or
    with `declassify_review`. False under the bot rules, in an org with neither, and while
    a read it needs fails (the label state, the caller's grants or groups), which is
    logged. Stops at the first hit."""
    from server.auth import authz

    org, subject = str(auth.org or ""), str(auth.subject or "")
    if not org or _bot_of(auth):
        return False

    async def reach(namespace: str, role: Role) -> bool | None:
        return await authz.claims_reach(auth, org, namespace, role)

    try:
        names = await review_names(org)
        for name in sorted(names.label_namespaces):
            if await declassifies_namespace(org, name, subject=subject, reach=reach):
                return True
        for target in sorted(names.targets):
            if await reach(target, authz.Role.ADMIN) is True:
                return True
            if await declassifies_namespace(org, target, subject=subject, reach=reach):
                return True
    except Exception as e:  # noqa: BLE001 — whoami's labelled-outputs hint never fails the call
        log.warning("whoami declassifies of %s read as false: %s", log_value(org), error_summary(e))
        return False
    return False


def drop_shadow_sets(org: str, shadow: str) -> None:
    """Forget what this process read of `shadow`'s label sets, and of the org's sets holding
    a person's kept entry (`kept_sets`): a write just added one."""
    _shadow_sets.pop((org, shadow, grant_cache.mark(org, SETS)))
    # Both copies are keyed by the org's mark, which moves only once this process's poll or
    # listener hears the change: until then the write's own process, and one whose read
    # missed a set another process added, would still answer from them.
    _kept_drops[org] = _kept_drops.get(org, 0) + 1


def _shadow_set(row: Mapping[str, Any]) -> ShadowSet:
    """The label set a row of `loom.label_sets` holds, with its item set."""
    return ShadowSet(
        set_ids.u64(int(row["label_set_id"])),
        tuple(str(e) for e in row["input_namespaces"] or ()),
        set_ids.u64(int(row["item_set_id"] or 0)),
        int(row["item_count"] or 0),
    )


async def shadow_sets(org: str, shadows: Iterable[str]) -> dict[str, ShadowSets]:
    """Each of `shadows` with its live label sets, from this process's copy or one read of
    the shadows it lacks (sequentially consistent, or from Postgres under its authority).
    A read past `SETS_READ_MAX` rows keeps the first: the shadow it stopped in is capped
    with the sets it read, and the shadows after it are capped with none. The process
    keeps the shadow it stopped in only when that shadow's own sets filled the read, so a
    copy capped holds more sets than one read loads; a cut shadow whose own sets did not
    fill the read, and every shadow after the cut, is not kept, so the next read loads it.
    Raises what the read raises."""
    out: dict[str, ShadowSets] = {}
    missing = []
    mark = grant_cache.mark(org, SETS)
    for shadow in dict.fromkeys(shadows):
        held = _shadow_sets.get((org, shadow, mark))
        if held is None:
            missing.append(shadow)
        else:
            out[shadow] = held
    if not missing:
        return out
    generation = _shadow_sets.generation
    rows = await _read_sets(org, sorted(missing))
    loaded: dict[str, list[ShadowSet]] = {s: [] for s in missing}
    for r in rows[:SETS_READ_MAX]:
        loaded[str(r["namespace"])].append(_shadow_set(r))
    # The shadow the read stopped in, and every one sorting after it, holds more sets.
    cut = str(rows[SETS_READ_MAX]["namespace"]) if len(rows) > SETS_READ_MAX else None
    if cut is not None:
        _log_sets_cut(org)
    for shadow, sets in loaded.items():
        capped = cut is not None and shadow >= cut
        out[shadow] = ShadowSets(tuple(sets), capped=capped)
        # A cut shadow is kept only when its own sets filled the read: one a read of several
        # stopped in may hold far fewer, and read alone, may not be capped at all.
        if not capped or (shadow == cut and len(sets) == SETS_READ_MAX):
            _shadow_sets.put((org, shadow, mark), out[shadow], generation=generation)
    return out


async def live_set_ids(org: str, shadow: str) -> frozenset[int] | None:
    """The ids of `shadow`'s live label sets, read now past this process's copy
    (sequentially consistent, or from Postgres under its authority), for a reader that
    must know every set stored before a row it read: a set is stored before its rows, and
    the copy `shadow_sets` keeps may predate one stored on another replica. None when the
    shadow holds more than `SETS_READ_MAX`, which one read does not list whole. Raises
    what the read raises."""
    return (await live_set_ids_of(org, [shadow]))[shadow]


async def live_set_ids_of(org: str, shadows: Iterable[str]) -> dict[str, frozenset[int] | None]:
    """`live_set_ids` of each of `shadows`, in one read: None for the shadow the read
    stopped in past `SETS_READ_MAX` rows and for every shadow sorting after it, whose sets
    it did not list whole. Raises what the read raises."""
    asked = sorted(set(shadows))
    if not asked:
        return {}
    rows = await _read_sets(org, asked)
    cut = str(rows[SETS_READ_MAX]["namespace"]) if len(rows) > SETS_READ_MAX else None
    found: dict[str, set[int]] = {shadow: set() for shadow in asked}
    for r in rows[:SETS_READ_MAX]:
        found[str(r["namespace"])].add(set_ids.u64(int(r["label_set_id"])))
    return {
        shadow: None if cut is not None and shadow >= cut else frozenset(ids)
        for shadow, ids in found.items()
    }


async def _read_sets(org: str, shadows: list[str]) -> list[Any]:
    if pg.enabled():
        return list(await pg.fetch_rows(_SETS_PG, org, shadows, SETS_READ_MAX + 1))
    with ch.query_tag("labels.sets"), ch.sequential_reads():
        return await ch.get_client().query_all(
            _SETS_SQL,
            {"org": org, "shadows": shadows, "cap": SETS_READ_MAX + 1},
            settings=ch.decision_settings(),
        )


def _log_sets_cut(org: str) -> None:
    global _sets_logged
    now = time.monotonic()
    if now - _sets_logged >= _SETS_LOG_EVERY_S:
        _sets_logged = now
        log.info(
            "label sets: org %s holds more than %d in one read; statements read the rest",
            log_value(org),
            SETS_READ_MAX,
        )


async def _with_shadows(org: str, scope: LabelScope, *, check_items: bool = False) -> LabelScope:
    """`scope` with each target's shadow label sets the request may read (`shadows`): a set is
    readable when the request's reach holds every entry of it at the namespace's current
    incarnation (`label_scope.set_admitted`) and, for a set that carries items, when
    `_per_item_sets` reads it; such a set is also noted in `per_item`. A set whose items'
    lists admit the request and a collection limit of its clamp refuses it is readable on
    the reader's own rows alone (`own_only`), as is every set whose items' lists admit a
    request that serves its own per-item rows and no per-item document (`_own_rows_alone`),
    and the limits that refuse its items are `clamped`. A scope with either kind binds the
    request's writer (`per_item_scope.PerItemScope.own_actor`), whose own rows a read under
    `own` and the reads of `own_only` sets serve. The documents of the rows it leaves out
    are `left_out`: the items a limit refuses; under `own` (`label_scope.request_mode`)
    for a request that serves items, the items of the `per_item` sets, whose other writers'
    rows it leaves out; and under `own` and `none` for a request that serves no item and
    counts what it leaves out (`_counts_items`), outside a listing that counts those rows
    themselves, the items of every set that carries items whose lists admit it, checked as
    a count checks them, whose other writers' rows, or every row, it leaves out: that
    check lets no set in, and skips the shadows of namespaces the request's audience cut
    (`_audience_read`). Under a `none` mode, a ceiling's or the request's rows, and under
    the request's `none` items, where the check admits no item (`source_access.prepare`
    serves no copy), unless it serves its own rows, no item is checked to serve a row and no
    such set is read; a `none` ceiling, and a request that serves no item and counts
    nothing, check no item at all, so no bound or failure of a check marks a count
    incomplete. A shadow whose sets one read could not load whole is `capped`, and a
    statement judges its sets in SQL by what the request holds of the namespaces the loaded
    sets name (`admit`); under the Postgres authority no statement can read the sets, so a
    scope holds no `admit` and a term binds the readable ids it holds. Either way it keeps
    what the request holds in `held`, which no statement reads. A person entry is held by
    whom the request reads as. A set of no items whose every entry the caller holds
    and the audience does not (a namespace the caller reads and the audience does not,
    `_admission`, or a person entry the audience hides, `_caller_admit`) is one the audience
    withheld (`withhold`), whose rows a search counts; such a set that carries items, or a
    capped shadow, costs rows no read counts (`uncounted`, `_audience_withheld`). Inside a
    count of an assistant answer (`judged_for_asker`), `withhold` holds instead the sets its
    asker holds and the request's caller does not: the asker holds the request's entries and
    those of the answer's cut, which the request's gate refused (`_admission`). Label
    state that cannot be read serves no shadow row, and a namespace a set names whose grant
    the gate could not verify holds no set naming it; either way the scope says so
    (`shadows_unread`), and the removal part of `scope` is kept. Where the scope checks
    items, to serve or to count them, the request's count then names no number: the label
    state left unread, a capped shadow, or a set that carries items left out while any grant
    went unverified, may hold rows no check judged. A shadow of a namespace the audience cut
    marks no count so: no `include_per_item` serves its rows (`_audience_read`). The kept
    person entries the readable sets carry, those read on the reader's own rows alone
    included, are noted in `kept_person_entries`. Under the `admitted` mode, with the
    request's items admitted, a shadow's rows that an open publication request naming the
    caller lets it read are `requested` (`_requested`). A set that carries items and was
    refused without a check of every item makes the scope `items_unchecked`, or
    `items_past_bound` where a bound on the sets or the item rows the request checks refused
    it; those whose every item was checked, read or refused, are `items_judged`.
    `check_items` checks the sets that carry items whatever the mode, for a caller that
    reads only `per_item` (`scope_with_items`): a scope whose shadows hold none is returned
    with no shadow read. A scope with a capped shadow is always built whole, even with no
    set of it loaded, so it keeps the flag and, on ClickHouse, the shadow's term over the
    sets past the cut (`capped`, `admit`). With no set loaded `admit` holds no namespace, so
    that term admits only the sets every entry of which is a person entry the request
    holds."""
    targets = [t for t in scope.targets or () if not naming.is_reserved_name(t)]
    if not targets:
        return scope
    mode = label_scope.request_mode()
    checks = check_items or _checks_items(mode)
    counts = not check_items and _counts_items(mode)
    try:
        sets = _with_cited(await shadow_sets(org, [naming.shadow_of(t) for t in targets]))
        loaded = {shadow: held.ids for shadow, held in sets.items()}
        capped = frozenset(s for s, held in sets.items() if held.capped)
        to_read = [s for held in sets.values() for s in held.sets]
        if check_items:
            to_read = [s for s in to_read if s.item_set_id]
        if not to_read and not capped:
            return replace(scope, loaded=loaded)
        entries = {e for held in sets.values() for s in held.sets for e in s.entries}
        named = {
            label_scope.entry_namespace(e) for e in entries if not label_scope.is_person_entry(e)
        }
        # A capped shadow's statement judges sets the loader did not read, which may name
        # a person too.
        needs_persons = bool(capped) or any(label_scope.is_person_entry(e) for e in entries)
        if named or needs_persons:
            admit, unverified, cut, asker = await _admission(
                org, named, needs_persons=needs_persons
            )
        else:
            # Sets of items alone name nothing the gate decides: their items are checked
            # below, and an asker holds no entry of them beyond the request.
            admit, unverified, cut = AdmitContext(), False, frozenset()
            asker = None if _asker_cut.get() is None else frozenset()
    except Exception as e:  # noqa: BLE001 — unreadable label state serves no shadow row
        log.warning("label sets of org %s unread: %s", log_value(org), error_summary(e))
        if (checks or counts) and not reach.withheld_namespaces().issuperset(targets):
            # Sets no one read may carry items: their rows are left out and counted by no one.
            per_item_scope.note_uncounted()
        return replace(scope, shadows_unread=True)
    entered = {
        shadow: [s for s in held.sets if label_scope.set_admitted(s.entries, admit)]
        for shadow, held in sets.items()
    }
    uncut = _audience_read(sets)
    if unverified and (checks or counts) and _left_out_items(uncut, entered):
        # Any set that carries items left out may be one a grant the gate could not verify
        # refused, which no one checked: `_admission` answers for every grant at once.
        per_item_scope.note_uncounted()
    per_item, own_only, checked = (
        await _per_item_sets(org, entered, with_items=mode is Rows.OWN)
        if checks
        else ({}, {}, ItemSetsRead())
    )
    # Only counted: the count answers items alone, so no set it admits is read, `per_item`
    # or `own_only`.
    counted = await _counted_items(org, _audience_read(entered)) if counts else frozenset()
    if (checks or counts) and not capped.isdisjoint(uncut):
        # A set past the read is checked by no one: the rows of one that carries items
        # are left out and counted by no one either.
        per_item_scope.note_uncounted()
    left_out = checked.clamped.keys() | checked.items | counted
    shadows, kept_person_entries = _readable_sets(entered, per_item, own_only)
    # Only a render under `admitted` reads a requested row (`label_scope.reads_requested`).
    requested = await _requested(org, sets) if checks and mode is Rows.ADMITTED else {}
    caller = _caller_admit(admit, cut)
    withhold: dict[str, tuple[int, ...]] = {}
    uncounted = False
    if asker is None:
        withhold, uncounted = _audience_withheld(sets, admit, caller)
    elif asker:
        # A count of the answer: what its asker holds beyond the request's caller.
        withhold, uncounted = _audience_withheld(sets, caller, _caller_admit(admit, cut | asker))
    return replace(
        scope,
        shadows=shadows,
        kept_person_entries=kept_person_entries,
        capped=capped,
        loaded=loaded,
        kept={shadow: held.kept for shadow, held in sets.items() if held.kept},
        allowed=scope.allowed | admit.allowed,
        org=org,
        admit=None if pg.enabled() else admit,
        held=admit,
        shadows_unread=unverified,
        per_item=per_item,
        items_unchecked=bool(checked.unchecked),
        items_past_bound=bool(checked.past_bound),
        items_judged=checked.judged,
        withhold=withhold,
        uncounted=uncounted,
        own_only=own_only,
        own_actor=per_item_scope.current().own_actor if per_item or own_only else "",
        left_out=frozenset(per_item_scope.left_out_key(i.mirror, i.source_uri) for i in left_out),
        clamped=frozenset(checked.clamped.values()),
        requested=requested,
    )


def _readable_sets(
    entered: Mapping[str, Sequence[ShadowSet]], per_item: _SetsByShadow, own_only: _SetsByShadow
) -> tuple[dict[str, tuple[int, ...]], dict[str, frozenset[str]]]:
    """Each shadow's readable sets of the `entered` ones (a set of no items, or one
    `per_item` holds) and the kept person entries they carry, with those of the sets read on
    the reader's own rows alone (`own_only`)."""
    shadows: dict[str, tuple[int, ...]] = {}
    kept_person_entries: dict[str, frozenset[str]] = {}
    for shadow, held in entered.items():
        any_row = per_item.get(shadow, frozenset())
        own = own_only.get(shadow, frozenset())
        readable = [s for s in held if not s.item_set_id or s.label_set_id in any_row]
        if readable:
            shadows[shadow] = tuple(s.label_set_id for s in readable)
        # A set read on the reader's own rows alone serves the reader's kept rows too: the
        # kept term binds the request's writer, as that set's own-row term does.
        kept_sets = [*readable, *(s for s in held if s.label_set_id in own)]
        if held_kept := {e for s in kept_sets for e in s.entries if label_scope.is_kept_entry(e)}:
            kept_person_entries[shadow] = frozenset(held_kept)
    return shadows, kept_person_entries


async def _requested(
    org: str, sets: Mapping[str, ShadowSets]
) -> dict[str, tuple[label_scope.RequestedRow, ...]]:
    """The rows of `sets`' shadows that open publication requests naming the caller let
    it read (`requested_rows`), each of a label set the shadow holds live: read only for a
    shadow holding a set that carries items, or one read short, where alone such a row
    can be."""
    wanted = {
        shadow: held
        for shadow, held in sets.items()
        if held.capped or any(s.item_set_id for s in held.sets)
    }
    if not wanted:
        return {}
    rows = await requested_rows(org)
    out: dict[str, tuple[label_scope.RequestedRow, ...]] = {}
    for shadow, held in wanted.items():
        if kept := tuple(
            r for r in rows.get(shadow, ()) if held.capped or r.label_set_id in held.ids
        ):
            out[shadow] = kept
    return out


# Each shadow's label sets, by id.
_SetsByShadow = dict[str, frozenset[int]]


async def sets_by_id(org: str, shadow: str, ids: Collection[int]) -> dict[int, tuple[str, ...]]:
    """The entries of each label set of `ids` that `shadow` holds, removed or not
    (`_by_id`): the few sets of one key's heads a capped shadow's loaded sets lack
    (`labels.with_capped_kept`), or the gone sets a worklist lists that the shadow's loaded
    sets lack. An id no set holds is absent. Raises what a read raises."""
    rows = await _by_id(org, shadow, ids, _SETS_BY_ID_SQL, _SETS_BY_ID_PG, "labels.sets_by_id")
    return {
        set_ids.u64(int(r["label_set_id"])): tuple(str(e) for e in r["input_namespaces"] or ())
        for r in rows
    }


async def live_sets_by_id(org: str, shadow: str, ids: Collection[int]) -> tuple[ShadowSet, ...]:
    """The live label sets of `ids` that `shadow` holds, in id order, each with its item set
    (`_by_id`): the cited sets a citation's shadow's loaded copy lacks (`citing`), or the
    set of a chunk stored apart that the shadow's loaded copy lacks, checked right before
    the chunk's insert (`labels.set_erased_since`). A removed set, as one no set holds, is
    absent. Raises what a read raises."""
    rows = await _by_id(
        org, shadow, ids, _LIVE_SETS_BY_ID_SQL, _LIVE_SETS_BY_ID_PG, "labels.live_sets_by_id"
    )
    return tuple(sorted(_shadow_set(r) for r in rows))


async def _by_id(
    org: str, shadow: str, ids: Collection[int], sql: str, pg_sql: str, tag: str
) -> Sequence[Mapping[str, Any]]:
    """The rows `sql` reads of the label sets of `ids` in `shadow`, on the primary key
    (`FINAL`, sequentially consistent, one statement per part of the ids that fits a form
    field, under the query tag `tag`), or the rows `pg_sql` reads in one Postgres statement
    under its authority, the ids sent as the bigints of the same 64 bits. Raises what a
    read raises."""
    wanted = sorted({set_ids.u64(i) for i in ids if i})
    if not wanted:
        return []
    if pg.enabled():
        return await pg.fetch_rows(pg_sql, org, shadow, [set_ids.pg_int64(i) for i in wanted])
    rows: list[Mapping[str, Any]] = []
    with ch.query_tag(tag), ch.sequential_reads():
        for part in ch_params.chunks(wanted):
            rows += await ch.get_client().query_all(
                sql,
                {"org": org, "shadow": shadow, "ids": part},
                settings=ch.decision_settings(),
            )
    return rows


async def sets_with_items(org: str, targets: Iterable[str]) -> dict[str, frozenset[int]]:
    """Each derived shadow of `targets` with its loaded label sets that carry items
    (`shadow_sets`, this process's copy), whatever the request holds; a shadow with none is
    absent. What a count picks its left-out rows by, key-only, before `scope_with_items`
    checks the items of the sets those rows carry; none for a request with no caller,
    which `scope_with_items` admits to none. Raises what the read raises."""
    from server.auth.context import current_auth

    shadows = [naming.shadow_of(t) for t in targets if not naming.is_reserved_name(t)]
    if current_auth() is None or not shadows:
        return {}
    held = await shadow_sets(org, shadows)
    return {
        shadow: ids
        for shadow, loaded in held.items()
        if (ids := frozenset(s.label_set_id for s in loaded.sets if s.item_set_id))
    }


async def scope_with_items(
    org: str, targets: Iterable[str], *, sets: frozenset[tuple[str, int]] | None = None
) -> LabelScope:
    """The request's scope over `targets` as a read that lets in rows whose label carries
    items would take it, whatever `per_item_ceiling` the caller runs under: the removal
    part (`unheld`, `summary_unread`) and, in `per_item`, each shadow's label sets that
    carry items whose every entry the request holds and whose every item's list admits it
    (`_with_shadows`); with `sets`, the `(shadow, label set id)` pairs a count's rows
    carry, only those (`PerItemScope.checked_sets`), so no other set's items are loaded or
    checked. For a surface that reads under a `none` ceiling and counts, for its caller
    alone, the rows it left out, judged by those sets and the removal part
    (`label_scope.removals_admit`). The items' lists are checked for the caller even where
    the op serves no per-item content (an instructions plan), as a count that serves none
    checks them (`label_scope.counting_items`): the request is not marked as one that read
    a mirror, and nothing is noted on the running read, so the count records no read of an
    item. `per_item` is empty for a request with no caller, and when the label state or a
    grant cannot be read."""
    from server.auth.context import current_auth

    names = tuple(sorted({t for t in targets if not naming.is_reserved_name(t)}))
    auth = current_auth()
    if auth is None or not names:
        return LabelScope(targets=names)
    narrowed = (
        nullcontext()
        if sets is None
        else per_item_scope.bound(replace(per_item_scope.current(), checked_sets=sets))
    )
    try:
        with code_entries_once(), label_scope.counting_items(), narrowed:
            removals = await _scope(_gate(auth, org), org, names, await _removals(org))
            return await _with_shadows(org, removals, check_items=True)
    except Exception as e:  # noqa: BLE001 — an unread grant counts no row
        log.warning("label scope of org %s unread: %s", log_value(org), error_summary(e))
        return LabelScope(targets=names)


def scopes_read_requested() -> bool:
    """Whether a label scope `request_scope` builds here may read the rows open publication
    requests naming the caller let it read, as `_with_shadows` decides: one that checks
    items to serve rows, its reads rendering under the `admitted` mode. The request's
    per-item scope alone decides it, whatever namespaces or label sets the scope covers."""
    mode = label_scope.request_mode()
    return mode is Rows.ADMITTED and _checks_items(mode)


def _checks_items(mode: Rows) -> bool:
    """Whether a scope built here, its reads rendering under `mode`
    (`label_scope.request_mode`), checks the items of its label sets to serve their rows:
    not under a `none` mode; for a request that serves items, and for one that serves its
    own per-item rows and no per-item document (`_own_rows_alone`)."""
    return mode is not Rows.NONE and (
        per_item_scope.current().items is Items.ADMITTED or _own_rows_alone()
    )


def _counts_items(mode: Rows) -> bool:
    """Whether a scope built here, its reads rendering under `mode`, checks the items of
    every label set only to count the documents of the rows `mode` leaves out: for a
    request that serves no item and counts what it leaves out, under `own` or `none`, of
    an op whose answer carries the count (`per_item_scope.answers_entry`), and not under a
    `none` ceiling (`label_scope.lets_in_per_item`), where no read counts, nor in a listing
    that counts those rows themselves (`per_item_scope.lists_rows`)."""
    request = per_item_scope.current()
    return (
        request.items is Items.NONE
        and request.counts
        and mode is not Rows.ADMITTED
        and per_item_scope.answers_entry()
        and label_scope.lets_in_per_item()
        and not per_item_scope.lists_rows()
    )


async def kept_sets(org: str, person: str) -> Mapping[str, frozenset[int]]:
    """The ids of the org's live label sets whose entries hold `person`'s kept entry
    (`label_scope.kept_entry`), by shadow: this process's copy, or one read of the org's
    sets (from Postgres under its authority). Whether the request still reads any of them
    is its scope's to say. Raises `LabelSetsPastBound` when the person's sets are more
    than one read loads (`SETS_READ_MAX`), and what the read raises."""
    key = (org, person, grant_cache.mark(org, SETS), _kept_drops.get(org, 0))
    if (held := _kept_sets.get(key)) is not None:
        return held
    entry = label_scope.kept_entry(person)
    if pg.enabled():
        rows = await pg.fetch_rows(_SETS_HOLDING_PG, org, entry, SETS_READ_MAX + 1)
    else:
        # Read as a shadow's sets are (`_read_sets`): a set a write just added is found.
        with ch.query_tag("labels.kept_sets"), ch.sequential_reads():
            rows = await ch.get_client().query_all(
                _SETS_HOLDING_SQL,
                {"org": org, "entry": entry, "cap": SETS_READ_MAX + 1},
                settings=ch.decision_settings(),
            )
    if len(rows) > SETS_READ_MAX:
        raise LabelSetsPastBound("More label sets hold the kept entry than one read loads.")
    out: dict[str, set[int]] = {}
    for r in rows:
        out.setdefault(str(r["namespace"]), set()).add(set_ids.u64(int(r["label_set_id"])))
    found = MappingProxyType({shadow: frozenset(ids) for shadow, ids in out.items()})
    _kept_sets.put(key, found)
    return found


async def _per_item_sets(
    org: str, entered: Mapping[str, Sequence[ShadowSet]], *, with_items: bool
) -> tuple[_SetsByShadow, _SetsByShadow, ItemSetsRead]:
    """Each shadow's label sets of `entered` that carry items and that the request reads,
    those it reads on the reader's own rows alone, and what `_readable_item_sets` read of
    their items, `with_items` as it takes it: of the first `SHADOW_IDS_BOUND_MAX` of a
    shadow's (`_within_bound`), those whose item set `_readable_item_sets` reads, and those
    it reads only for the reader's own rows, with each shadow's sets whose every item was
    checked, read or refused (`ItemSetsRead.judged`). A read that names the sets its rows
    may carry (`PerItemScope.checked_sets`) checks those alone, and reads no other set that
    carries items. A request that serves its own per-item rows alone checks only the sets that
    hold one (`_holding_own_rows`), and the bound counts those alone. The item sets of the
    sets past that bound are `ItemSetsRead.past_bound` too."""
    carried: Mapping[str, Sequence[ShadowSet]] = _carrying_items(entered)
    if _own_rows_alone():
        carried = await _holding_own_rows(org, carried)
    kept = _within_bound(carried, serves=True)
    checked = await _readable_item_sets(
        org, [s for sets in kept.values() for s in sets], with_items=with_items
    )

    def by_shadow(item_sets: frozenset[int]) -> _SetsByShadow:
        return {
            shadow: ids
            for shadow, sets in kept.items()
            if (ids := frozenset(s.label_set_id for s in sets if s.item_set_id in item_sets))
        }

    bound = label_scope.SHADOW_IDS_BOUND_MAX
    past = frozenset(s.item_set_id for sets in carried.values() for s in sets[bound:])
    whole = {s.item_set_id for sets in kept.values() for s in sets}
    whole -= checked.unchecked | checked.past_bound
    return (
        by_shadow(checked.read),
        by_shadow(checked.own),
        checked._replace(past_bound=checked.past_bound | past, judged=by_shadow(frozenset(whole))),
    )


async def _counted_items(
    org: str, entered: Mapping[str, Sequence[ShadowSet]]
) -> frozenset[ItemRef]:
    """The items the request's rows leave out of the label sets of `entered` that carry
    items, checked for a count alone (`_counts_items`): those of each set, of the first
    `SHADOW_IDS_BOUND_MAX` of a shadow's (`_within_bound`), whose every item's list admits
    the request (`_readable_item_sets`'s `counting`). Items alone, so no set the count
    admits is read."""
    kept = _within_bound(_carrying_items(entered), serves=False)
    checked = await _readable_item_sets(
        org, [s for sets in kept.values() for s in sets], with_items=True, counting=True
    )
    return checked.items


def _audience_read[V](by_shadow: Mapping[str, V]) -> Mapping[str, V]:
    """`by_shadow` less the shadows of the namespaces the request's audience cut
    (`reach.withheld_namespaces`), such as those a search's count of what the audience
    withheld reads: no `include_per_item` serves their rows, so no count holds them and
    none of them marks a count incomplete."""
    cut = {naming.shadow_of(n) for n in reach.withheld_namespaces()}
    if not cut:
        return by_shadow
    return {shadow: held for shadow, held in by_shadow.items() if shadow not in cut}


def _left_out_items(
    sets: Mapping[str, ShadowSets], entered: Mapping[str, Sequence[ShadowSet]]
) -> bool:
    """Whether a label set of `sets` that carries items is not among `entered`."""
    kept = {(shadow, s.label_set_id) for shadow, held in entered.items() for s in held}
    return any(
        s.item_set_id and (shadow, s.label_set_id) not in kept
        for shadow, held in sets.items()
        for s in held.sets
    )


def _carrying_items(entered: Mapping[str, Sequence[ShadowSet]]) -> dict[str, list[ShadowSet]]:
    """Each shadow's label sets of `entered` that carry items, only those a read names
    when it names the sets its rows may carry (`PerItemScope.checked_sets`)."""
    wanted = per_item_scope.current().checked_sets
    return {
        shadow: [
            s
            for s in held
            if s.item_set_id and (wanted is None or (shadow, s.label_set_id) in wanted)
        ]
        for shadow, held in entered.items()
    }


def _within_bound(
    carried: Mapping[str, Sequence[ShadowSet]], *, serves: bool
) -> dict[str, Sequence[ShadowSet]]:
    """The first `SHADOW_IDS_BOUND_MAX` label sets of each shadow of `carried`, in id
    order. A shadow's read binds its ids even past that bound, where its subquery cannot
    run an item's check, so the rest are checked by no one and the request's count then
    names no number. A check that `serves` rows counts them in the metric of the sets a
    read refused unchecked; a count's check, which refuses no set, does not."""
    bound = label_scope.SHADOW_IDS_BOUND_MAX
    if over := sum(max(len(sets) - bound, 0) for sets in carried.values()):
        if serves:
            metrics.count_label_per_item_check_capped(over)
        per_item_scope.note_uncounted()
    return {shadow: sets[:bound] for shadow, sets in carried.items()}


def _own_rows_alone() -> bool:
    """Whether the request serves its own per-item rows and no per-item document
    (`include_per_item: "own"`): items `none`, rows `own`."""
    scope = per_item_scope.current()
    return scope.items is Items.NONE and scope.rows is Rows.OWN


# Which of a shadow's label sets hold a row a writer wrote, in any version: the sets whose
# items a request that serves its own per-item rows alone checks.
_OWN_SETS_SQL: Final = """
SELECT DISTINCT namespace, label_set_id
FROM loom.memory
WHERE org = {org:String} AND namespace IN {shadows:Array(String)}
  AND label_set_id IN {ids:Array(UInt64)} AND actor = {actor:String}
"""


async def _holding_own_rows(
    org: str, kept: Mapping[str, Sequence[ShadowSet]]
) -> Mapping[str, Sequence[ShadowSet]]:
    """The sets of `kept` that hold a memory row the request's writer wrote: its own
    per-item rows are its memory rows, their history and their search documents
    (`label_scope.OWN_ACTOR_COLUMNS`, `OWN_ACTOR_KEYS`), so no other set serves such a
    request a row, the items of no other are loaded and checked (`_per_item_sets`), and its
    scope reads no other. Read from `loom.memory` without `FINAL`, so a set a row has since
    left counts while the table still holds the older version; a set that only versions a
    merge has since replaced held is not loaded, and the history's versions under it are
    not served to their writer. The ids go in parts that each fit a form field
    (`ch_params.chunks`). Nothing (an empty map) with no writer bound, whose own rows no
    read finds. Under the Postgres authority, whose newest rows ClickHouse may not hold
    yet, and when a statement fails, every set of `kept`: the check still decides. A set
    the request already asked of for the writer is answered from its memo
    (`ItemMemo.own_sets`), read and filled under the memo's lock, so its scopes of other
    targets that share a shadow, built at once or not, ask once."""
    actor = per_item_scope.current().own_actor
    if not actor:
        return {}
    if pg.enabled():
        return kept
    memo = _memo()
    async with memo.lock:
        known = memo.own_sets.setdefault((org, actor), {})
        asked = {(shadow, s.label_set_id) for shadow, sets in kept.items() for s in sets}
        if missing := asked - known.keys():
            try:
                held = await _read_own_sets(org, actor, missing)
            except Exception as e:  # noqa: BLE001 — an unread lookup leaves every set to the check
                log.warning("own label sets of org %s unread: %s", log_value(org), error_summary(e))
                return kept
            known.update((pair, pair in held) for pair in missing)
        return {
            shadow: [s for s in sets if known[(shadow, s.label_set_id)]]
            for shadow, sets in kept.items()
        }


async def _read_own_sets(
    org: str, actor: str, pairs: Collection[tuple[str, int]]
) -> set[tuple[str, int]]:
    """The (shadow, label set id) pairs over the shadows and ids of `pairs` that hold a
    memory row `actor` wrote: one statement per part of the ids that fits a form field.
    Raises what the read raises."""
    params = {"org": org, "shadows": sorted({shadow for shadow, _ in pairs}), "actor": actor}
    held: set[tuple[str, int]] = set()
    with ch.query_tag("labels.own_sets"), ch.sequential_reads():
        for part in ch_params.chunks(sorted({i for _, i in pairs})):
            rows = await ch.get_client().query_all(
                _OWN_SETS_SQL, {**params, "ids": part}, settings=ch.decision_settings()
            )
            held.update((str(r["namespace"]), int(r["label_set_id"])) for r in rows)
    return held


# --- The items a label set carries ---------------------------------------------------


@dataclass
class ApartLoads:
    """The item rows the label scopes built apart for a request (`item_loads_apart`) loaded,
    those for a count included (`loaded`), and the scopes built there once those reached
    `LABEL_ITEM_ROWS_APART_MAX`, in the request's own item memo (`shared`)."""

    loaded: int = 0
    shared: int = 0

    @property
    def spent(self) -> bool:
        """Whether the next scope built apart would be built in the request's item memo."""
        return self.loaded >= label_scope.LABEL_ITEM_ROWS_APART_MAX


@dataclass(slots=True)
class ItemMemo:
    """What the current request loaded of item sets, by (org, item set id), and learned of
    items, by org and the per-item scope the check ran under (`item_view`, which keeps a
    check for a count apart): whether each item's list admits it, and the items a
    collection limit refuses it though their lists admit it, each with the limit's name
    (`clamped`), and the items whose check could not verify, which admit none
    (`unverified`). `listed` holds, by org, whether each item's list admits the request, a
    limit aside, as a check of a scope that serves items verified it, which the check of a
    label set's items for a count (`_checked`'s `counting`) takes instead of reading the
    list again. `platform` holds, by org, the collection of each item checked that a
    platform grant admitted the caller on (`ItemsChecked.platform`), noted again by each
    check that asks about the item. `own_sets` holds, by org and writer, whether each
    (shadow, label set id) the request asked of holds a row the writer wrote
    (`_holding_own_rows`). `loaded` counts the item rows the request's loads charged to
    `LABEL_ITEM_ROWS_LOADED_MAX`, and `counted` those its loads for a count alone
    (`_counted_items`) charged to a bound of their own of that size, so a count never
    takes what a read that serves rows may load; a set either loaded costs neither again.
    `charged` holds what each set a load took charged, and whether to `counted`, so a set
    is charged once whichever memo loaded it first (`take_newer`).
    `lock` is held across one scope's bound, load and check, so tasks of the request that
    build scopes at once load and check each item once, within those bounds. `apart` is the
    request's `ApartLoads` (`apart_loads`), which every memo its reads load in apart shares
    (`_items_memo_apart`)."""

    sets: dict[tuple[str, int], tuple[ItemRef, ...]] = field(default_factory=dict)
    items: dict[tuple[str, Hashable], dict[ItemRef, bool]] = field(default_factory=dict)
    clamped: dict[tuple[str, Hashable], dict[ItemRef, str]] = field(default_factory=dict)
    listed: dict[str, dict[ItemRef, bool]] = field(default_factory=dict)
    own_sets: dict[tuple[str, str], dict[tuple[str, int], bool]] = field(default_factory=dict)
    unverified: dict[tuple[str, Hashable], set[ItemRef]] = field(default_factory=dict)
    platform: dict[str, dict[ItemRef, str]] = field(default_factory=dict)
    loaded: int = 0
    counted: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    apart: ApartLoads = field(default_factory=ApartLoads)
    charged: dict[tuple[str, int], tuple[int, bool]] = field(default_factory=dict)
    # Other answers that depend on the principal, by name (`principal_memo`).
    facts: dict[str, dict[Any, Any]] = field(default_factory=dict)

    def seeded(self) -> ItemMemo:
        """A memo of its own that starts from a copy of what this one loaded and learned,
        with a lock of its own and the same `ApartLoads` (`take_newer`): a read apart from
        the request loads and checks nothing the request judged, and what it learns stays
        in it (`context.request_memos_apart`)."""
        return ItemMemo(apart=self.apart).take_newer(self)

    def take_newer(self, other: ItemMemo) -> ItemMemo:
        """This memo, with a copy of each entry of `other` it does not hold: the sets
        `other` loaded, each charged to this memo's bounds as `other` charged it, and the
        verdicts, limits and unverified marks of the items it checked, and its other
        answers. An entry this memo holds stays as it is, and nothing goes to `other`."""
        for key, items in other.sets.items():
            if key not in self.sets:
                self.sets[key] = items
                if (charged := other.charged.get(key)) is not None:
                    self.charged[key] = charged
                    if charged[1]:
                        self.counted += charged[0]
                    else:
                        self.loaded += charged[0]
        # A check notes each item's verdict, limit and unverified mark together (`_checked`).
        for view, verdicts in other.items.items():
            known = self.items.setdefault(view, {})
            taken = verdicts.keys() - known.keys()
            known.update((i, verdicts[i]) for i in taken)
            limits = other.clamped.get(view, {})
            self.clamped.setdefault(view, {}).update((i, limits[i]) for i in taken & limits.keys())
            if unverified := taken & other.unverified.get(view, set()):
                self.unverified.setdefault(view, set()).update(unverified)
        _absent_nested(self.listed, other.listed)
        _absent_nested(self.own_sets, other.own_sets)
        _absent_nested(self.platform, other.platform)
        for name, held in other.facts.items():
            facts = self.facts.setdefault(name, {})
            for key, value in held.items():
                if key not in facts:
                    facts[key] = dict(value) if isinstance(value, dict) else value
                elif isinstance(value, dict) and isinstance(facts[key], dict):
                    take_absent(facts[key], value)
        return self


def take_absent[K, V](mine: dict[K, V], theirs: Mapping[K, V]) -> None:
    """Add to `mine` each entry of `theirs` it does not hold."""
    for key, value in theirs.items():
        mine.setdefault(key, value)


def _absent_nested[K, J, V](mine: dict[K, dict[J, V]], theirs: Mapping[K, Mapping[J, V]]) -> None:
    """Add to each dict of `mine` each entry of `theirs`'s dict under its key it does not
    hold, the dicts it lacks as copies."""
    for key, held in theirs.items():
        take_absent(mine.setdefault(key, {}), held)


# The memo beside the principal it was built for. Binding a principal binds a new one
# (`context.set_current_auth`), before any task of the request starts, so the tasks a read
# fans out to share it; a request that reads again over a long life starts one per read
# (`renew_items_memo`).
items_memo: ContextVar[tuple[object, ItemMemo] | None] = ContextVar(
    "loom_label_items", default=None
)
_ITEM_SETS_SQL: Final = """
SELECT item_set_id, groupUniqArray((mirror, source_uri)) AS items
FROM loom.label_item_sets
WHERE org = {org:String} AND item_set_id IN {ids:Array(UInt64)}
GROUP BY item_set_id
"""
_ITEM_SETS_PG: Final = """
SELECT item_set_id, mirror, source_uri
FROM loom.label_item_sets
WHERE org = $1 AND item_set_id = ANY($2::bigint[])
"""


def renew_items_memo() -> None:
    """Start the request's item memo again, so its next read checks each item's list as it
    is then: for a request that reads again over a long life (a `task.watch` stream, a
    `task.updates` long poll), which must not serve a line on what an earlier read found
    of a list since changed. A request with no memo (no principal bound) keeps none."""
    if (bound := items_memo.get()) is not None:
        items_memo.set((bound[0], ItemMemo()))


@contextmanager
def _items_memo_apart() -> Iterator[None]:
    """Inside the block, the request's reads load and check items in a memo of their own,
    with the whole of `LABEL_ITEM_ROWS_LOADED_MAX`, so they neither spend the item rows the
    request's other reads load nor depend on how many those loaded first. The memo shares
    the request's `ApartLoads` alone. A request with no memo keeps none."""
    bound = items_memo.get()
    memo = None if bound is None else (bound[0], ItemMemo(apart=bound[1].apart))
    token = items_memo.set(memo)
    try:
        yield
    finally:
        items_memo.reset(token)


def apart_loads() -> ApartLoads:
    """The request's `ApartLoads`, kept on its item memo, which binding its principal binds
    (`context.set_current_auth`): so a request that binds no work bag, as an evidence pack's
    stream, keeps one for its whole life too. A principal bound another way gets a new one
    on each call, as it gets a new memo (`_memo`)."""
    return _memo().apart


@contextmanager
def item_loads_apart() -> Iterator[None]:
    """Inside the block, each label scope the request builds loads and checks its items in
    an item memo of its own (`_items_memo_apart`), with the whole of
    `LABEL_ITEM_ROWS_LOADED_MAX`, while the item rows the request's scopes built so loaded
    stay below `LABEL_ITEM_ROWS_APART_MAX` (`apart_loads`); a scope built after that loads
    its items in the request's memo, within its bounds, as any other read's. For a step
    that takes the scopes of rows it may leave out to decide which rows it serves
    (`audit_pages.decided`), so a scope of a row it serves loads its items whatever the
    scopes of the rows it leaves out loaded first; an audit page ends before the read
    whose scopes were built past the bound, or after the first (`audit_pages.fill`). Its
    scopes are the request's (`scope_memo`), and a scope the request built before is taken
    as it was."""
    token = _loads_apart.set(True)
    try:
        yield
    finally:
        _loads_apart.reset(token)


@contextmanager
def scopes_apart() -> Iterator[None]:
    """Inside the block, the request's label scopes are built in memos of their own: the
    scopes (`scope_memo`), the gate checks of their label namespaces (`reach_memo`) and the
    items they load (`_items_memo_apart`). For a count that serves no row: it neither
    spends nor waits on what the request's reads load, and the request's reads never take
    a scope or a check it made, whose notes stayed with it. The tasks the block starts
    share its memos. Under `counts_share_scopes` the scopes and checks are those every
    other such block of it shares. A request with no principal keeps no scope."""
    shared = _shared_scopes.get()
    memo = _Shared() if shared is None else shared.setdefault(None, _Shared())
    with _scopes_in(memo.scopes, memo.gates):
        yield


@contextmanager
def _scopes_in(scopes: dict[_ScopeKey, LabelScope], gates: GateChecks) -> Iterator[None]:
    """Inside the block, the request's label scopes are built in `scopes` and their gate
    checks share `gates`, and their items load in a memo of their own
    (`_items_memo_apart`). A request with no principal keeps no scope."""
    from server.auth import context

    auth = context.current_auth()
    memo = scope_memo.set(None if auth is None else (auth, scopes))
    checks = reach_memo.set(gates)
    judged = _address_scopes.set(None)
    try:
        with _items_memo_apart():
            yield
    finally:
        _address_scopes.reset(judged)
        reach_memo.reset(checks)
        scope_memo.reset(memo)


# The label scopes the counts of an assistant answer build apart from the request under
# `counts_share_scopes`: under the answer's cut those judged for its asker
# (`judged_for_asker`), under None the token's own (`scopes_apart`). None elsewhere, where
# each count builds its own.
_shared_scopes: ContextVar[dict[frozenset[str] | None, _Shared] | None] = ContextVar(
    "loom_label_shared", default=None
)


@contextmanager
def counts_share_scopes() -> Iterator[None]:
    """Inside the block, the label scopes the counts of an assistant answer build apart
    from the request are built once and shared by every count the block's tasks run: the
    token's own (`scopes_apart`), and those judged for the answer's asker, once for each
    cut (`judged_for_asker`). The counts beside the legs of one search, which run at once,
    ask the gate and read the incarnations of a scope's label namespaces once between them
    (`shared_scope`). No read of the request takes them."""
    token = _shared_scopes.set({})
    try:
        yield
    finally:
        _shared_scopes.reset(token)


@contextmanager
def judged_for_asker(cut: Iterable[str]) -> Iterator[None]:
    """Inside the block, the request's label scopes, built in memos of their own
    (`scopes_apart`), or under `counts_share_scopes` in those the block's other counts of
    the same cut share, judge each label set also by an assistant answer's asker: `cut`,
    the namespaces the answer's audience cut that the whole gate admitted for its asker
    when the answer opened, count as entries the asker holds beside the request's, where
    the request's gate refused them. A set the asker holds that way and the request does
    not is one the audience withheld (`LabelScope.withhold`), in place of those the
    request's own caller holds, which its own reads count. For a count of the answer that
    serves no row: no scope built inside reaches the request's reads."""
    names = frozenset(cut)
    shared = _shared_scopes.get()
    token = _asker_cut.set(names)
    try:
        if shared is None:
            with scopes_apart():
                yield
        else:
            judged = shared.setdefault(names, _Shared())
            with _scopes_in(judged.scopes, judged.gates):
                yield
    finally:
        _asker_cut.reset(token)


async def shared_scope(org: str, targets: Iterable[str]) -> LabelScope:
    """Inside a count of an assistant answer (`scopes_apart`, `judged_for_asker`), the
    request's scope over `targets` (`label_scope.scope`). Under `counts_share_scopes` the
    counts that share its memo take it in turn, so the first builds it and each later one
    takes it from that memo; a count cancelled while it builds leaves the next to build it.
    A scope whose label state went unread or one of whose gate checks could not verify
    (`LabelScope.shadows_unread`), or whose build heard any other check it could not
    verify, is noted unverified for each count that takes it, those that took it from the
    memo too, so none of them counts (`coverage_tally.apart`)."""
    shared = _shared_scopes.get()
    memo = None if shared is None else shared.get(_asker_cut.get())
    unverified = False
    if memo is None:
        scope = await label_scope.scope(org, targets)
    else:
        async with memo.lock:
            scope, heard = await fail_closed.noting_unverified(label_scope.scope(org, targets))
            memo.unverified = memo.unverified or heard
        unverified = memo.unverified
    if unverified or scope.shadows_unread:
        fail_closed.note_answered_unverified()
    return scope


async def each_scope_apart(org: str, targets: Iterable[str]) -> dict[str, LabelScope]:
    """The request's scope over each of `targets` alone (`label_scope.scope`), for a check
    that keeps the rows each one admits and serves none of them, which rows the caller may
    not read can bring into the request: the documents that declare the replaces edges
    naming a write's documents (`link_targets.replacing`). The builds run in one
    `judged_apart` block, so what they and their takes note stays there, a read of a
    mirror their item checks make included. A target whose build raised
    `LabelStateUnavailable`, heard a check it could not verify
    (`fail_closed.noting_unverified`) or left label state unread (`shadows_unread`) has
    no scope here, so its rows count as hidden, and the request is marked unverified once
    the builds end, as it fails closed. That mark, and the time a cold build spends on
    its label state and item checks, can depend on a target only a row the caller may not
    read brought in. A request with no principal reads each target's plain filter."""
    scopes: dict[str, LabelScope] = {}
    unverified = False
    with judged_apart():
        for target in sorted(set(targets)):
            try:
                scope, heard = await fail_closed.noting_unverified(label_scope.scope(org, [target]))
            except LabelStateUnavailable:
                unverified = True
                continue
            if heard or scope.shadows_unread:
                unverified = True
                continue
            scopes[target] = scope
    if unverified:
        fail_closed.note_answered_unverified()
    return scopes


@asynccontextmanager
async def citing(
    org: str, namespace: str, cited: Sequence[Mapping[str, Any]]
) -> AsyncIterator[LabelScope]:
    """The request's scope over `namespace` as a write's label reads the rows it cites
    there, which each read inside the block takes (`label_scope.scope`). `cited` holds the
    label columns (`namespace`, `label_set_id`, `input_namespaces`, `reach_removed`) of the
    heads the write cites in the namespace's derived shadow, read under any label. A head
    that carries a lapsed removal the writer does not hold (`_carries_unheld`) is left out
    first, by a scope that reads no cited set by its id and checks no item. Of the sets that
    carry items, the scope checks those the other cited heads carry alone, as a read that
    serves rows checks them under no collection limit (`per_item_scope.checking_rows`): no
    bound on the shadow's other sets, and no item rows the request's other reads loaded,
    decide whether a cited row is read. A cited set the shadow's loaded copy lacks, one
    stored since the copy was cached or past a capped shadow's read, is read by its id
    (`live_sets_by_id`) and judged as a loaded one (`_with_shadows`): one whose entries the
    writer lacks is not read, one of no items whose entries it holds is, and the items of
    one that carries them are loaded and checked. The scopes are built in memos of their own
    for the scopes, the gate checks and the item loads (`_scopes_in`) and apart from the
    request (`apart_from_request`): their statements, which the sets of rows the writer may
    not read decide, count in nothing the writer is served; they note nothing as served, no
    audience cut and no check a repeat of the call must pass, since their checks decide
    which cited rows the write reads, as a label set's checks do; and they read copies of
    the request's memos and of those binding its principal binds, so no later read of the
    request takes an answer they read. The scope is built again over the sets of the cited
    heads the last build admits (`label_scope.admits`) until those are the sets it was built
    over: under removals past `label_removals_max` a head is judged by the namespaces, named
    by the shadow's loaded sets or the cited sets read by id, that the gate admits, so a
    build over fewer sets admits no more heads. That is at most one build more while the
    removals are read, and at most one more for each cited set under removals past
    `label_removals_max`. Each build over cited sets keeps the platform grants that admitted
    its checks in a set it drops (`request_work.platform_access_held`), and the scope the
    block yields is the last, taken again from the memo: its grants leave their
    `namespace.platform_access` rows, with those of the first build, whose checks of the
    loaded sets and the removals every build makes. It holds what a citation without a
    hidden head holds: no set read by id, and no set with items, that only a hidden head
    carries, so a cited head the writer may not read leaves nothing a missing one does not.
    The block notes on the request what a read under that scope notes as let in
    (`_note_admitted`). Raises `LabelStateUnavailable` when the scope may leave out a cited
    row another read of the writer serves: the label sets, a grant one names, an item's
    check or load, the removals or the gate check that holds a lapsed removal went unread or
    unverified (`shadows_unread`, `items_unchecked`, `removals_unverified`, or a check
    `fail_closed` heard), or a cited set the loaded copy lacks could not be read by its id.
    Raises `LabelSetsPastBound` when a cited set whose entries the writer holds was left out
    past a bound, which the same write meets again: the cited sets carry more item rows than
    one read loads, or more sets that carry items than one shadow's check takes
    (`items_past_bound`). A cited set the writer lacks refuses nothing, and removals past
    `label_removals_max` hide their rows from every read, so they refuse nothing either. A
    refusal can still depend on a cited head the writer may not read: the read by id of its
    set when the loaded copy lacks it; a gate check of a namespace its set names, or the
    read of whom the writer reads as (`_person_context`, `_reader_handle`), that cannot
    verify, which leaves the scope `shadows_unread` even where another namespace already
    hides the head; for a set whose entries the writer holds that carries items, the set's
    item load and check and the bounds they count toward, which decide whether the head is
    hidden; and a read the build over a hidden head's set repeats, which a citation without
    that head does not run, such as the incarnation reads each build makes."""
    shadow = naming.shadow_of(namespace) if cited else ""
    scopes: dict[_ScopeKey, LabelScope] = {}
    gates = GateChecks()
    with apart_from_request(), _scopes_in(scopes, gates):
        if cited:
            # A lapsed removal the writer does not hold hides a head whatever sets a scope
            # reads: such a head is left out before a cited set is read by its id or checked.
            with _citing_sets(shadow, frozenset(), ()):
                removals = await _cited_scope(org, namespace)
            cited = [row for row in cited if not _carries_unheld(removals, namespace, row)]
        ids = frozenset(i for row in cited if (i := _set_of(row)))
        unloaded = await _unloaded_sets(org, shadow, ids)
        read = ids
        with request_work.platform_access_held(), _citing_sets(shadow, read, unloaded):
            scope = await _cited_scope(org, namespace)
        # Built again over the sets of the cited heads the scope admits until those hold.
        while (admitted := _admitted_sets(cited, scope)) != read:
            read = admitted
            with request_work.platform_access_held(), _citing_sets(shadow, read, unloaded):
                scope = await _cited_scope(org, namespace)
        # The last build again, from the memo: the grants that admitted its checks are
        # noted for the call.
        with _citing_sets(shadow, read, unloaded):
            scope = await _cited_scope(org, namespace)
    # A read inside the block takes the scope from the memo the block built it in.
    with _scopes_in(scopes, gates), _citing_sets(shadow, read, unloaded):
        _note_admitted(scope)
        yield scope


def _admitted_sets(cited: Sequence[Mapping[str, Any]], scope: LabelScope) -> frozenset[int]:
    """The label sets of the cited heads `scope` admits (`label_scope.admits`)."""
    return frozenset(i for row in cited if (i := _set_of(row)) and label_scope.admits(row, scope))


def _set_of(row: Mapping[str, Any]) -> int:
    """The label set a cited head carries, 0 for none."""
    return set_ids.u64(int(row.get("label_set_id") or 0))


def _carries_unheld(scope: LabelScope, namespace: str, row: Mapping[str, Any]) -> bool:
    """Whether a cited head of `namespace`'s shadow carries a removal entry `scope` holds
    unheld (`LabelScope.unheld`): a lapsed removal the writer does not hold, which hides the
    head whatever sets a scope reads. Removals past `label_removals_max` hide a head whose
    entries name a namespace the writer does not hold (`LabelScope.allowed`), which the
    sets a scope read decide, so `label_scope.admits` judges those under the cited sets."""
    unheld = scope.unheld.get(namespace, ())
    return any(str(e) in unheld for e in row.get("reach_removed") or ())


@contextmanager
def apart_from_request(*, seeded: bool = False, logs_after: bool = False) -> Iterator[None]:
    """Inside the block, a label scope's build keeps nothing on the request that the sets
    it reads decide: its statements are private work, it notes nothing as served
    (`request_work.uncollected`), no check a repeat of the call must pass
    (`request_work.handler_checks_unnoted`) and no namespace its audience cut
    (`reach.noted_apart`), and it reads and fills memos of its own: copies of the
    request's memos (`request_work.memos_apart`), of those binding its principal binds
    (`context.request_memos_apart`), of the login handles its reach reads
    (`reach.login_handle`) and of the collection limits its item checks read
    (`per_item_scope.limits_apart`), so no later read of the request takes an answer the
    block read. With `seeded`, the block's gate checks and item loads start from copies of
    what the request judged, so a scope it builds judges as the request did, within the
    item bound the request spent; else they start empty. With `logs_after`, the records it
    logs are logged once it ends (`private_work`)."""
    from server.auth import context

    with (
        private_work(logs_after=logs_after),
        request_work.uncollected(),
        request_work.handler_checks_unnoted(),
        request_work.memos_apart(),
        context.request_memos_apart(seeded=seeded),
        reach.noted_apart(reads_apart=True),
        per_item_scope.limits_apart(),
    ):
        yield


@contextmanager
def judged_apart(*, seeded: bool = False, logs_after: bool = False) -> Iterator[None]:
    """Inside the block, the label scopes a read builds and takes keep nothing on the
    request: they are built in memos of their own (`_scopes_in`) and apart from it
    (`apart_from_request`), and what a read under them notes stays in the block: the
    platform grants that admitted their checks (`request_work.platform_access_held`), the
    rows they leave out, the counts of them a bound or a failed read left incomplete, the
    limits they name and the reads of limits their item checks make
    (`per_item_scope.deciding`), the marks their audience cut leaves on an open count
    (`reach.counting_uncounted`), the mark of a read of a mirror their item checks make
    (`request_work.mirror_marks_unnoted`) and a `degraded` entry they note
    (`degradations.scoped`). For a read of rows that only rows the caller may not read
    bring into the request and of which nothing but what decides that is served, such as
    the label check of a document's replacers (`links_read._replacers`): a later read of
    the request that serves a row of such a namespace builds its scope again and notes
    what it notes, and the answer's count covers none of the block's rows. A check that
    could not verify still marks the answer the server's once the block ends
    (`fail_closed.keeping_unverified`), as it fails closed. With `seeded`, the scopes are
    built in the copies `apart_from_request` binds, whose gate checks and item loads start
    from what the request judged, so a read under them judges as the request did, within
    the item bound it spent: for a read that chooses, among rows the request's own scopes
    admitted, those an answer serves (`pg_validation._read_apart`). With `logs_after`, the
    records it logs are logged once it ends (`private_work`)."""
    with fail_closed.keeping_unverified(
        apart_from_request(seeded=seeded, logs_after=logs_after),
        nullcontext() if seeded else _scopes_in({}, GateChecks()),
        request_work.platform_access_held(),
        per_item_scope.deciding(serves_nothing=True),
        reach.counting_uncounted(_unmarked, _unnoted),
        request_work.mirror_marks_unnoted(),
        degradations.scoped(),
    ):
        yield


def _unmarked() -> None:
    """An open count's mark, kept by no count (`judged_apart`)."""


def _unnoted(shadows: frozenset[str]) -> None:
    """An open count's withheld shadows, kept by no count (`judged_apart`)."""


async def _unloaded_sets(org: str, shadow: str, ids: frozenset[int]) -> tuple[ShadowSet, ...]:
    """The live label sets of `ids` that `shadow`'s loaded copy lacks (`shadow_sets`), read
    by id (`live_sets_by_id`) as private work: one stored since the copy was cached, which
    the label set watermark has not dropped yet, or one past a capped shadow's read. Raises
    `LabelStateUnavailable` when either read fails."""
    if not ids:
        return ()
    try:
        with private_work():
            missing = ids - (await shadow_sets(org, [shadow]))[shadow].ids
            return await live_sets_by_id(org, shadow, missing) if missing else ()
    except Exception as e:  # any failure refuses: a set left unread may hide a cited row
        raise LabelStateUnavailable("The label sets the cited items carry went unread.") from e


@contextmanager
def _citing_sets(shadow: str, ids: frozenset[int], unloaded: Sequence[ShadowSet]) -> Iterator[None]:
    """Inside the block, a scope checks the items of the sets `ids` of `shadow` alone, as a
    read that serves rows checks them, carrying nothing to the request's answer, and reads
    those of `unloaded` among them as sets of the shadow's loaded copy (`_cited_sets`)."""
    cited = {shadow: tuple(s for s in unloaded if s.label_set_id in ids)} if shadow else {}
    token = _cited_sets.set(cited)
    try:
        with per_item_scope.checking_rows(frozenset((shadow, i) for i in ids), serves=False):
            yield
    finally:
        _cited_sets.reset(token)


def _with_cited(sets: dict[str, ShadowSets]) -> dict[str, ShadowSets]:
    """`sets` with the label sets a citation read by id that a shadow's loaded copy lacks
    (`citing`), in id order, so a scope reads them as loaded ones."""
    for shadow, more in _cited_sets.get().items():
        held = sets.get(shadow)
        if held is not None and (new := [s for s in more if s.label_set_id not in held.ids]):
            merged = ShadowSets(tuple(sorted((*held.sets, *new))), capped=held.capped)
            sets = {**sets, shadow: merged}
    return sets


async def _cited_scope(org: str, namespace: str) -> LabelScope:
    """The scope over `namespace` under the running `_citing_sets`, refused as `citing`
    says."""
    scope, heard = await fail_closed.noting_unverified(
        label_scope.scope(org, [namespace]), apart=True
    )
    unvouched = label_scope.sets_unvouched(scope)
    if heard or scope.removals_unverified or unvouched == "unread":
        raise LabelStateUnavailable("The label sets the cited items carry went unread.")
    if unvouched == "past_bound":
        raise LabelSetsPastBound(
            "The cited items carry more label sets or item rows than one read checks."
        )
    return scope


def past_removals(done: str) -> str:
    """The refusal's text for a scope past `label_removals_max` (`short_scope`)."""
    return (
        "The organization holds more label removal entries than LOOM_LABEL_REMOVALS_MAX, so"
        f" rows the caller may read can be hidden; {done} It is refused again until the"
        " organization holds fewer entries, or an operator raises LOOM_LABEL_REMOVALS_MAX"
        " above them."
    )


def past_items(done: str) -> str:
    """The refusal's text for a scope past the bounds on the items it checks."""
    return (
        "The namespace's derived shadow holds more label sets that carry items than one"
        f" request checks ({label_scope.SHADOW_IDS_BOUND_MAX:,}), or they hold more item rows"
        f" ({label_scope.LABEL_ITEM_ROWS_LOADED_MAX:,}), so rows the caller may read can be"
        f" hidden; {done} It is refused again until the shadow holds fewer; no setting raises"
        " this bound."
    )


def past_sets(done: str) -> str:
    """The refusal's text for a scope whose shadow holds more sets than one read loads."""
    return (
        "The namespace's derived shadow holds more label sets than one read loads"
        f" ({SETS_READ_MAX:,}), so rows the caller may read can be hidden; {done} It is"
        " refused again until the shadow holds fewer; no setting raises this bound."
    )


def short_scope(
    scope: LabelScope, done: str, *, by_id: bool = False
) -> LabelStateUnavailable | None:
    """The refusal of an op that decides over rows under `scope`, the caller's label scope,
    while it may hide rows the caller reads, or None; `done` says what the op left undone
    ("nothing was changed."). Every refusal is raised before the op ran, so it is
    `retryable`. A failure a read again may clear left the scope short
    (`LabelStateUnavailable`): `removals_unverified` (the removals could not be read, or
    the gate check that holds a lapsed entry could not verify), `shadows_unread` (the
    shadow's label sets, or the grant of a namespace one names, could not be read) or
    `items_unchecked` (a set that carries items was refused unchecked). Or a bound left it
    short, which refuses again until the org holds less (`LabelSetsPastBound`, whose text
    names the bound and what lifts it): `summary_unread` (more removals than
    `label_removals_max`, the one bound a setting raises), `items_past_bound` (more sets
    that carry items, of those whose entries the caller holds, than one check takes,
    `label_scope.SHADOW_IDS_BOUND_MAX`, or more item rows than it loads,
    `label_scope.LABEL_ITEM_ROWS_LOADED_MAX`) and `capped` (more label sets in a shadow
    than one read loads, `SETS_READ_MAX`). With `by_id` the last two refuse nothing: the
    caller judges the sets of the rows it decides over by their ids (`judged_at`). The
    flags of a short read come first, so a scope also past a bound is refused as a resend
    may pass."""
    if scope.removals_unverified or scope.shadows_unread or scope.items_unchecked:
        return LabelStateUnavailable(
            f"The label state of the namespace could not be read whole; {done}", retryable=True
        )
    # With the removals read, an unread summary is past `label_removals_max`.
    if scope.summary_unread:
        return LabelSetsPastBound(past_removals(done), retryable=True)
    if by_id:
        return None
    if scope.items_past_bound:
        return LabelSetsPastBound(past_items(done), retryable=True)
    if scope.capped:
        return LabelSetsPastBound(past_sets(done), retryable=True)
    return None


async def judged_at(
    org: str, target: str, heads: Sequence[Mapping[str, Any]], done: str
) -> LabelScope:
    """The request's scope of `target` as a write or delete decides over the rows at its
    addresses, `heads` the label columns of the live heads there in the target's derived
    shadow, read whatever their label: each set of theirs is judged as a citation judges
    it (`citing`), by its id where the shadow's loaded copy lacks it, its items checked
    alone, so a shadow read short (`capped`) or a bound on the items the request checks
    (`items_past_bound`) leaves none of them out of what the caller reads. The scope, which
    holds what a citation without a hidden head holds, answers the request's later reads
    of the target under the key the request reads it by (`_address_scopes`, ahead of
    `scope_memo`), within the running `judged_in_block`, so each judges those rows alike;
    a read under another key builds its own, whose split of a row there the write refuses
    where it may hide a row the caller reads (`write_labels.unjudged`). Raises
    `LabelStateUnavailable` (`retryable`: a read again may clear it) when a set of theirs
    could not be read, and `LabelSetsPastBound` (not `retryable`: the same write is refused
    again) when their own sets carry more than one check takes (`past_address_items`);
    `done` says what the op left undone."""
    from server.auth import context

    try:
        async with citing(org, target, heads) as scope:
            pass
    except LabelSetsPastBound as e:
        raise LabelSetsPastBound(past_address_items(done), retryable=False) from e
    except LabelStateUnavailable as e:
        raise LabelStateUnavailable(
            f"The label sets of the documents at the address could not be read; {done}",
            retryable=True,
        ) from e
    auth = context.current_auth()
    if auth is not None:
        held = _address_scopes.get()
        scopes = held[1] if held is not None and held[0] is auth else {}
        _address_scopes.set((auth, {**scopes, scope_key(org, (target,)): scope}))
    return scope


@contextmanager
def judged_in_block() -> Iterator[None]:
    """Inside the block, a scope a write or delete judges at its addresses (`judged_at`)
    answers the request's reads there alone: a call that reaches one address after another
    (`draft_doc`) reads each other one under its own scope."""
    token = _address_scopes.set(_address_scopes.get())
    try:
        yield
    finally:
        _address_scopes.reset(token)


def past_address_items(done: str) -> str:
    """The refusal's text for the sets at a write's addresses past the item bounds."""
    return (
        "The label sets of the documents at the address carry more label sets that carry"
        f" items than one request checks ({label_scope.SHADOW_IDS_BOUND_MAX:,}), or more item"
        f" rows ({label_scope.LABEL_ITEM_ROWS_LOADED_MAX:,}); {done} It is refused again"
        " until they carry fewer; no setting raises this bound."
    )


async def scope_apart(org: str, sets: Mapping[str, Collection[int]]) -> tuple[LabelScope, bool]:
    """The request's scope over the targets of the shadows `sets` names, read apart from the
    request, for a count that serves no row: it checks the items of those label sets alone,
    in an item memo of its own (`_items_memo_apart`); it notes nothing as served, so the
    run's record of the request's reads takes none of it; its checks mark no mirrored read
    and carry nothing to the request's per-item count (`per_item_scope.checking_rows`); and
    a check it could not verify leaves the request's answer verified. Returns the scope and
    whether a check in it could not verify, which the caller refuses for itself
    (`fail_closed.noting_unverified`)."""
    checked = frozenset((shadow, i) for shadow, ids in sets.items() for i in ids)
    targets = sorted({naming.target_of(shadow) for shadow in sets})
    with (
        request_work.uncollected(),
        per_item_scope.checking_rows(checked, serves=False),
        _items_memo_apart(),
    ):
        return await fail_closed.noting_unverified(label_scope.scope(org, targets), apart=True)


def item_view() -> Hashable:
    """What of the request's per-item scope a scope's item checks depend on: the items it
    serves, the limits that clamp them, whether it checks rows' items alone, which marks
    nothing, and the label sets it checks (`per_item_scope.current`), and whether it checks
    for a count that serves no item (`label_scope.counts_items`). A read that checks items
    under another scope than its request's (a snapshot reading its caller's own rows, a
    profile render, a count) is answered neither by nor into what the request's scope
    learned."""
    scope = per_item_scope.current()
    return (
        scope.items,
        scope.clamp,
        scope.checks_rows,
        scope.checked_sets,
        label_scope.counts_items(),
    )


def _memo() -> ItemMemo:
    # A principal bound without `set_current_auth` (a probe that runs as a viewer) has no
    # memo of its own: each call gets a new one, kept nowhere, so nothing outlives the call.
    from server.auth import context

    bound = items_memo.get()
    if bound is None or bound[0] is not context.current_auth():
        return ItemMemo()
    return bound[1]


def principal_memo(name: str) -> dict[Any, Any]:
    """The memo `name` of the request's current principal: one dict its reads share while
    the request reads as that principal, and a new one once it binds another
    (`context.set_current_auth`), so an answer that depends on the caller never serves
    another caller. Without a bound principal, a fresh dict kept nowhere. Each value is
    immutable or a dict of immutable values: a copy of the memo kept apart from the request
    (`ItemMemo.take_newer`) copies no deeper, so anything deeper a read changes in place
    would reach the request."""
    return _memo().facts.setdefault(name, {})


class ItemSetsRead(NamedTuple):
    """The item sets a request reads on any row (`read`), those it reads on the reader's
    own rows alone (`own`), the items of the second a collection limit refuses, each with
    the limit's name (`clamped`), and the items of the first, when asked for (`items`).
    `unchecked` names the item sets refused unread or holding an item whose check could not
    verify, and `past_bound` those not loaded within the request's bound: both without a
    check of every item, the second refused again by the same read. `judged` maps each
    shadow to its label sets whose every item was checked, read or refused
    (`_per_item_sets`)."""

    read: frozenset[int] = frozenset()
    own: frozenset[int] = frozenset()
    clamped: Mapping[ItemRef, str] = MappingProxyType({})
    items: frozenset[ItemRef] = frozenset()
    unchecked: frozenset[int] = frozenset()
    past_bound: frozenset[int] = frozenset()
    judged: Mapping[str, frozenset[int]] = MappingProxyType({})


async def _readable_item_sets(
    org: str, sets: Sequence[ShadowSet], *, with_items: bool, counting: bool = False
) -> ItemSetsRead:
    """The item sets of `sets` the request reads: one that loads whole within the
    request's bound (`_load_item_sets`) and whose every item's list admits the request;
    of those, one an item of which a collection limit of the request's clamp refuses is
    read on the reader's own rows alone. Only the items of whole sets are checked. The
    items of the sets read are answered only `with_items`: a read under `own` or `none`
    leaves the other writers' rows of them, or every row, out and counts them. A request
    that serves its own per-item rows alone (`Rows.OWN`), whether or not it serves per-item
    documents (an earlier client's read does), checks each item as for a request that
    serves items and checks rows' items alone (`PerItemScope.checks_rows`), which marks no
    mirror read, as the rows it serves are its writer's own, and counts what the check
    counts for the request (`per_item_scope.bound`); a document it serves marks the read
    that serves it. One that serves no per-item document as well (`Items.NONE`) reads every
    set the check admits on the reader's own rows alone: its own rows carry what it may
    read, and no other row of those sets is served. With `counting`, for a request that
    serves no item and counts what it leaves out, each item is checked for a count
    (`_checked`) under the request's own scope, whose answer only counts the sets it admits
    and reads none on the reader's own rows. A set that could not be read, or that holds an
    item the check could not verify, is `unchecked`, and one past the request's bound is
    `past_bound`; one that lost an item (`as_counted`) is refused by its lists."""
    if not any(s.item_count > 0 for s in sets):
        return ItemSetsRead()
    memo = _memo()
    scope = per_item_scope.current()
    own_rows = scope.rows is Rows.OWN and not counting
    async with memo.lock:
        loaded, past = await _load_item_sets(org, memo, sets, counting=counting)
        whole = {i: items for i, items in loaded.items() if label_scope.RETIRED_ITEM not in items}
        wanted = {i for items in whole.values() for i in items}
        with (
            per_item_scope.bound(replace(scope, items=Items.ADMITTED, checks_rows=True))
            if own_rows
            else nullcontext()
        ):
            admitted, clamped = await _checked(org, wanted, counting=counting)
            # A count's check keeps its answers under a view of its own (`item_view`).
            with label_scope.counting_items() if counting else nullcontext():
                unverified = memo.unverified.get((org, item_view()), set())
        listed = admitted.union(clamped)
        read = frozenset(i for i, items in whole.items() if admitted.issuperset(items))
        own = frozenset(
            i
            for i, items in whole.items()
            if listed.issuperset(items) and not clamped.keys().isdisjoint(items)
        )
        refused = {item: clamped[item] for i in own for item in whole[i] if item in clamped}
        unread = {s.item_set_id for s in sets if s.item_count > 0} - loaded.keys() - past
        unchecked = frozenset(unread).union(
            i for i, items in whole.items() if not unverified.isdisjoint(items)
        )
        if own_rows and scope.items is Items.NONE:
            return ItemSetsRead(
                own=read | own, clamped=refused, unchecked=unchecked, past_bound=past
            )
        return ItemSetsRead(
            read,
            own,
            refused,
            frozenset(item for i in read for item in whole[i]) if with_items else frozenset(),
            unchecked,
            past,
        )


async def load_item_sets(org: str, sets: Sequence[ShadowSet]) -> dict[int, tuple[ItemRef, ...]]:
    """The item sets of `sets` the request loads within its bound, each with its items,
    as a read loads them (`_load_item_sets`), for a caller that runs the check itself."""
    if not any(s.item_count > 0 for s in sets):
        return {}
    memo = _memo()
    async with memo.lock:
        loaded, _ = await _load_item_sets(org, memo, sets)
        return loaded


async def _load_item_sets(
    org: str, memo: ItemMemo, sets: Sequence[ShadowSet], *, counting: bool = False
) -> tuple[dict[int, tuple[ItemRef, ...]], frozenset[int]]:
    """Each item set of `sets` the request loads, with its items, under `memo`'s lock, and
    the item sets that did not fit its bound. In the order given, a set the request has not
    loaded is taken when its `item_count` fits the item rows the request has left of
    `LABEL_ITEM_ROWS_LOADED_MAX`, which a load charges once it succeeds, and one it loaded,
    for either kind of load, costs nothing more. A count's load (`counting`) charges a
    bound of its own of that size (`ItemMemo.counted`), so it never refuses a later load of
    a read that serves rows, the caller's own among them. A set that does not fit is not
    loaded, and the request's per-item count then names no number; its label sets are
    counted in the metric of the sets a read refused unchecked, unless the load is a
    count's, which refuses no set. A set that loads fewer items than its label set counts
    carries the retired marker too, so no list admits it. An item set that cannot be read
    loads none, and names no count either."""
    taken: dict[int, int] = {}
    charged: dict[int, int] = {}
    refused: set[int] = set()
    used = memo.counted if counting else memo.loaded
    for set_id, count in {s.item_set_id: s.item_count for s in sets if s.item_count > 0}.items():
        if (org, set_id) in memo.sets:
            taken[set_id] = count
        elif used + sum(charged.values()) + count <= label_scope.LABEL_ITEM_ROWS_LOADED_MAX:
            charged[set_id] = taken[set_id] = count
        else:
            refused.add(set_id)
    if refused:
        if not counting:
            metrics.count_label_per_item_check_capped(sum(s.item_set_id in refused for s in sets))
        # The rows it leaves out are of items no check judged: no count holds them.
        per_item_scope.note_uncounted()
    past = frozenset(refused)
    if not taken:
        return {}, past
    try:
        loaded = await item_sets(org, taken)
    except Exception as e:  # noqa: BLE001 — an unread item set serves no row that carries it
        log.warning("item sets of org %s unread: %s", log_value(org), error_summary(e))
        # The rows it leaves out are of items no check judged: no count holds them.
        per_item_scope.note_uncounted()
        return {}, past
    # A set the memo took from the request's while this load ran is charged already
    # (`ItemMemo.take_newer`).
    charged = {i: count for i, count in charged.items() if (org, i) not in memo.charged}
    if counting:
        memo.counted += sum(charged.values())
    else:
        memo.loaded += sum(charged.values())
    memo.charged.update(((org, i), (count, counting)) for i, count in charged.items())
    return {i: as_counted(loaded[i], count) for i, count in taken.items()}, past


def as_counted(items: tuple[ItemRef, ...], count: int) -> tuple[ItemRef, ...]:
    """An item set's items as its label set counts them (`item_count`): a set that loads
    short lost an item to an erasure of its mirror, and carries the retired marker too, so
    no list admits it; one holding the marker already lost one to a whole purge of its
    document. Neither is read again."""
    return items if len(items) == count else (*items, label_scope.RETIRED_ITEM)


async def item_sets(org: str, ids: Iterable[int]) -> Mapping[int, tuple[ItemRef, ...]]:
    """Each of `ids` with the items its set holds, sorted: from what the request already
    loaded, else from the store that keeps the label sets: one sequentially consistent
    statement per part of the ids that fits a form field, or one Postgres statement under
    its authority. An id no row holds answers none. Raises what the read raises."""
    memo = _memo().sets
    wanted = sorted({i for i in ids if i})
    if missing := [i for i in wanted if (org, i) not in memo]:
        loaded: dict[int, list[ItemRef]] = {i: [] for i in missing}
        for set_id, mirror, source_uri in await _read_item_sets(org, missing):
            loaded[set_id].append(ItemRef(mirror, source_uri))
        memo.update(((org, i), tuple(sorted(items))) for i, items in loaded.items())
    return {i: memo[(org, i)] for i in wanted}


async def _read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
    if pg.enabled():
        rows = await pg.fetch_rows(_ITEM_SETS_PG, org, [set_ids.pg_int64(i) for i in ids])
        return [
            (set_ids.u64(int(r["item_set_id"])), str(r["mirror"]), str(r["source_uri"]))
            for r in rows
        ]
    grouped: list[dict[str, Any]] = []
    with ch.query_tag("labels.item_sets"), ch.sequential_reads():
        for part in ch_params.chunks(ids):
            grouped += await ch.get_client().query_all(
                _ITEM_SETS_SQL, {"org": org, "ids": part}, settings=ch.decision_settings()
            )
    return [
        (int(r["item_set_id"]), str(mirror), str(source_uri))
        for r in grouped
        for mirror, source_uri in r["items"]
    ]


async def items_admitted(
    org: str, items: Iterable[ItemRef], *, read: bool = True
) -> frozenset[ItemRef]:
    """The items of `items` whose current list admits the current request, and no
    collection limit of its clamp refuses it (`_checked`). A write's check of the items it
    draws on (`read` false) serves nothing: it counts no per-item check, marks no answer
    unverified, and keeps no answer it could not verify, so a read of those items later in
    the request checks them again."""
    admitted, _ = await _checked(org, items, read=read)
    return admitted


async def _checked(
    org: str, items: Iterable[ItemRef], *, read: bool = True, counting: bool = False
) -> tuple[frozenset[ItemRef], dict[ItemRef, str]]:
    """The items of `items` whose current list admits the current request, and those
    whose list admits it but a collection limit refuses it, each with the limit's name
    (`label_scope.ItemsChecked`). The check the knowledge plane installs
    (`label_scope.install_item_check`) runs once for the items the request has not checked
    yet, and its answer holds for the rest of the request; a check for a count
    (`label_scope.counts_items`) keeps its answers apart (`item_view`), so no read serves a
    row by one. No installed check, a check that could not verify and one that fails (a
    failed read of the limits among them) admit none, and the request's per-item count then
    names no number (`per_item_scope.note_uncounted`). `read` as `items_admitted` takes
    it. `counting` checks them for a count (`label_scope.counting_items`): the check of a
    label set's items for a request that serves no item and counts what it leaves out
    (`_counts_items`). Such a check takes the answer a check of a scope that serves items
    verified of an item this request (`ItemMemo.listed`), a read under
    `per_item_scope.checking_rows` or the check of the caller's own rows' items: that check
    read the same list, and admitted a copy past its source's recheck age only on a live
    recheck. Each call notes the collections of `items` a platform grant admitted the
    caller on (`ItemsChecked.platform`), of those the request checked earlier too."""
    from server.auth.fail_closed import note_answered_unverified

    if counting and not label_scope.counts_items():
        with label_scope.counting_items():
            return await _checked(org, items, read=read, counting=True)
    wanted = set(items)
    serves = per_item_scope.current().items is Items.ADMITTED and not label_scope.counts_items()
    memo, view = _memo(), (org, item_view())
    known = memo.items.setdefault(view, {})
    clamped = memo.clamped.setdefault(view, {})
    listed = memo.listed.setdefault(org, {})
    platform = memo.platform.setdefault(org, {})
    if counting:
        known.update((i, listed[i]) for i in wanted - known.keys() if i in listed)
    if new := sorted(wanted - known.keys()):
        found = None
        if (check := label_scope.item_check()) is not None:
            try:
                # No read the check makes loads items again: it would wait on the lock
                # `_readable_item_sets` holds around this call. Its platform admissions
                # are noted by item below, by each check that asks about the item.
                with label_scope.per_item_ceiling(Rows.NONE), request_work.platform_access_held():
                    found = await check(org, new)
            except Exception as e:  # noqa: BLE001 — an item no check verified is read by no one
                log.warning("item check of org %s failed: %s", log_value(org), error_summary(e))
        if found is not None:
            platform.update(found.platform)
        if found is None and not read:
            return frozenset(i for i in wanted if known.get(i)), _clamped_of(clamped, wanted)
        # An item a take from the request's memo judged while the check ran keeps the
        # verdict, limit and mark it took together (`ItemMemo.take_newer`).
        new = [i for i in new if i not in known]
        checked = found or label_scope.ItemsChecked(frozenset())
        known.update((i, i in checked.admitted) for i in new)
        clamped.update(_clamped_of(checked.clamped, new))
        if found is None:
            memo.unverified.setdefault(view, set()).update(new)
            # A row hidden because its items could not be checked is the server's answer,
            # and no count holds it.
            note_answered_unverified()
            per_item_scope.note_uncounted()
            metrics.count_label_per_item_checks("unverified", len(new))
        else:
            if serves:
                listed.update((i, i in checked.admitted or i in checked.clamped) for i in new)
            if read:
                admitted = sum(i in checked.admitted for i in new)
                metrics.count_label_per_item_checks("admitted", admitted)
                metrics.count_label_per_item_checks("refused", len(new) - admitted)
    for collection in sorted({platform[i] for i in wanted if i in platform}):
        request_work.note_platform_access(org, collection)
    return frozenset(i for i in wanted if known.get(i)), _clamped_of(clamped, wanted)


def _clamped_of(clamped: Mapping[ItemRef, str], items: Iterable[ItemRef]) -> dict[ItemRef, str]:
    """The items of `items` that `clamped` holds, each with its limit."""
    return {i: clamped[i] for i in items if i in clamped}


def _caller_admit(admit: AdmitContext, cut: frozenset[str]) -> AdmitContext:
    """What the request's caller holds of the namespaces label sets name without its
    audience: `admit`, with `cut`, the entries of those the gate noted as the audience's
    cut, every one the caller reads, at its current incarnation (`_admission`), and the
    person entries its reader holds under no audience. `admit` itself when the caller
    holds no entry the request does not."""
    if not cut and not admit.audience:
        return admit
    caller = AdmitContext(
        admit.allowed | cut,
        reader=admit.reader,
        bot=admit.bot,
        writer=admit.writer,
    )
    (exact, prefix), held = caller.persons, admit.persons
    if cut or not exact <= held.exact or prefix not in ("", held.prefix):
        return caller
    return admit


def _audience_withheld(
    sets: Mapping[str, ShadowSets], admit: AdmitContext, caller: AdmitContext
) -> tuple[dict[str, tuple[int, ...]], bool]:
    """The label sets of each shadow of `sets` the request's caller holds (`caller`) and
    the request does not (`admit`), those its audience withheld (`LabelScope.withhold`),
    and whether the audience withheld rows no count reads (`LabelScope.uncounted`): those
    of such a set that carries items, whose lists were checked for no one, of a shadow with
    more such sets than one term binds, and of a capped shadow, where a set the loader did
    not read may be one."""
    if caller is admit:
        return {}, False
    withhold: dict[str, tuple[int, ...]] = {}
    uncounted = False
    for shadow, held in sets.items():
        cut = [
            s
            for s in held.sets
            if label_scope.set_admitted(s.entries, caller)
            and not label_scope.set_admitted(s.entries, admit)
        ]
        ids = tuple(s.label_set_id for s in cut if not s.item_set_id)
        bound = len(ids) <= label_scope.SHADOW_IDS_BOUND_MAX
        uncounted = uncounted or held.capped or len(ids) < len(cut) or not bound
        if ids and bound:
            withhold[shadow] = ids
    return withhold, uncounted


# Gate checks run at once for one request's label scopes, or for one dry run's targets.
# not a setting: one request's fan-out; the client pools bound the total
_GATE_CHECKS_AT_ONCE: Final = 16


async def _admission(
    org: str, names: set[str], *, needs_persons: bool = False
) -> tuple[AdmitContext, bool, frozenset[str], frozenset[str] | None]:
    """What the request holds of `names` (the namespaces label sets name), each at its
    current incarnation: those the gate admits the request to now (`authz.row_reach`, its
    caller's own reach, its audience and the label settings, as for a namespace it names).
    A namespace the gate answers as missing, a reach it could not verify (counted as such)
    and an erased namespace's old incarnation are held by no request; one the caller reads
    and the audience does not is noted as the audience's cut (`reach.withheld_namespaces`),
    and the sets naming it are ones the audience withheld (`_caller_admit`,
    `LabelScope.withhold`). The checks decide which rows a read may show, not a namespace
    the call acts on, so none is kept for a repeat of the call
    (`request_work.handler_checks_unnoted`). Within a request the gate is asked once per
    namespace (`reach_memo`), whatever scope asks: scopes built at the same time share the
    check in flight, which runs while any of them awaits it (`_awaited`). A check that
    raised or was cancelled fails the scopes awaiting it, and the next scope that needs it
    asks again. Each call notes the namespaces among those held that a platform grant
    admitted the caller on (`request_work.note_platform_access`), and the namespaces the
    audience cut in the checks (`reach.note_withheld`), whichever scope started them.
    With `needs_persons` (a set may name a person), the context also says whom the request
    reads as, its bot, its audience (`_person_context`) and its writer identity
    (`reader_identity.writer_identity`). Beside it, whether the gate could not verify one
    of `names`, in this call or earlier in the request; the entries of those of `names`
    the audience cut (`_caller_admit`); and inside a count of an assistant answer
    (`judged_for_asker`), the entries of those of `names` in the answer's cut, which its
    asker reads, that the request neither holds nor noted as its audience's cut: the
    request's gate refused them (None outside such a count). Each entry is at its
    namespace's current incarnation, all of them read in one statement."""
    from server.auth import reader_identity
    from server.auth.context import current_auth
    from server.auth.fail_closed import note_answered_unverified

    memo = reach_memo.get()
    bound = reach.current()
    gate = GateChecks() if memo is None else memo
    checks: dict[str, _GateCheck] = {}
    for name in sorted(names):
        key = (org, name, bound)
        check = gate.started.get(key)
        if check is None or _failed(check.task):
            # shared: another leg's scope may await the check, so it runs outside the asking
            # scope's best-effort claim, cut and read budget
            task = asyncio.create_task(
                _gate_check(org, name, gate.slots), context=ch.shared_context()
            )
            task.add_done_callback(retrieve_task)
            check = gate.started[key] = _GateCheck(task)
        checks[name] = check
    answers = await _awaited(list(checks.values()))
    verdicts = {name: answer.reach for name, answer in zip(checks, answers, strict=True)}
    unverified = None in verdicts.values()
    if unverified:
        note_answered_unverified()
    held = [name for name, verdict in verdicts.items() if verdict]
    for name, answer in zip(checks, answers, strict=True):
        if answer.reach and answer.platform:
            request_work.note_platform_access(org, name)
        for withheld, reason in answer.withheld:
            reach.note_withheld(withheld, reason)
    cut = sorted(reach.withheld_namespaces().intersection(names))
    judged = _asker_cut.get()
    asker = [] if judged is None else sorted(judged.intersection(names).difference(held, cut))
    found = await facts(org, [*held, *cut, *asker])
    entries = {n: f"{n}#{f.incarnation}" for n, f in found.items()}
    auth = current_auth()
    reader, bot, audience = (
        await _person_context(org, auth, bound)
        if needs_persons and auth is not None
        else ("", "", "")
    )
    admit = AdmitContext(
        frozenset(entries[n] for n in held),
        reader=reader,
        bot=bot,
        audience=audience,
        writer=reader_identity.writer_identity(auth, bot_family=bot) if needs_persons else "",
    )
    asker_entries = None if judged is None else frozenset(entries[n] for n in asker)
    return admit, unverified, frozenset(entries[n] for n in cut), asker_entries


class _Verdict(NamedTuple):
    """The gate's answer on one label namespace (`authz.row_reach`), whether a platform
    grant admitted the caller there, and the namespaces the audience cut in the check, by
    the reason each is noted under (`reach.note_withheld`)."""

    reach: bool | None
    platform: bool
    withheld: tuple[tuple[str, WithheldReason], ...] = ()


@dataclass
class _GateCheck:
    """The gate's check of one label namespace for a request, and how many of its scopes
    await it now."""

    task: asyncio.Task[_Verdict]
    waiting: int = 0


@dataclass
class GateChecks:
    """The gate's checks a request's label scopes share, by (org, namespace, the request's
    reach), and the slots they take turns on, whichever scope started them."""

    started: dict[tuple[str, str, Any], _GateCheck] = field(default_factory=dict)
    slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_GATE_CHECKS_AT_ONCE)
    )

    def seeded(self) -> GateChecks:
        """Checks of their own that start from those of these that answered
        (`take_answered`): a scope built apart from the request asks the gate nothing the
        request had its answer to, and a check it starts stays in it
        (`context.request_memos_apart`)."""
        return GateChecks().take_answered(self)

    def take_answered(self, other: GateChecks) -> GateChecks:
        """These checks, with each check of `other` that answered and that these do not
        hold. One that raised or still runs is left to `other`: a scope here that stopped
        waiting on it would cancel it under `other`'s scopes (`_awaited`)."""
        for key, check in other.started.items():
            if key not in self.started and _answered(check.task):
                self.started[key] = _GateCheck(check.task)
        return self


@dataclass
class _Shared:
    """What the label scopes of one kind the counts of an answer build apart share under
    `counts_share_scopes`: the scopes, keyed as a request's are, the gate checks of their
    label namespaces, the lock a count holds while it takes a scope (`shared_scope`), and
    whether a scope's build heard a check it could not verify."""

    scopes: dict[_ScopeKey, LabelScope] = field(default_factory=dict)
    gates: GateChecks = field(default_factory=GateChecks)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    unverified: bool = False


async def _awaited(checks: list[_GateCheck]) -> list[_Verdict]:
    """The answers of `checks`. A scope that stops waiting (its leg cut at a deadline, or
    another of its checks raised) leaves each check to the scopes still awaiting it, and
    cancels those no scope awaits any longer."""
    for check in checks:
        check.waiting += 1
    try:
        return await asyncio.gather(*(asyncio.shield(check.task) for check in checks))
    finally:
        for check in checks:
            check.waiting -= 1
            if not check.waiting:
                check.task.cancel()


async def _gate_check(org: str, namespace: str, slots: asyncio.Semaphore) -> _Verdict:
    """`authz.row_reach` on (org, namespace), holding one of `slots`, and whether a
    platform grant admitted the caller there. Unnoted (`handler_checks_unnoted`): a repeat
    of the call need not still reach the namespace. The admission and the audience's cuts
    are kept off the call (`request_work.platform_access_held`, `reach.withheld_held`):
    the check is shared by every scope of the request that asks it, so each one notes them
    (`_admission`). Inside a `reach.noted_apart` block the cuts are noted there, which
    keeps them, and none is kept for a scope that takes the check outside it
    (`citing`)."""
    from server.auth import authz

    apart = reach.in_noted_apart()
    async with slots:
        with (
            request_work.handler_checks_unnoted(),
            request_work.platform_access_held() as held,
            nullcontext(dict[str, WithheldReason]()) if apart else reach.withheld_held() as cuts,
        ):
            verdict = await authz.row_reach(org, namespace)
    return _Verdict(verdict, (org, namespace) in held, tuple(sorted(cuts.items())))


def _answered(task: asyncio.Task[_Verdict]) -> bool:
    """Whether `task` is done with an answer: it neither raised nor was cancelled."""
    return task.done() and not _failed(task)


def _failed(task: asyncio.Task[_Verdict]) -> bool:
    """Whether `task` raised, was cancelled or is being cancelled: no scope joins it."""
    return task.cancelling() > 0 or (
        task.done() and (task.cancelled() or task.exception() is not None)
    )


async def _person_context(
    org: str, auth: AuthInfo, bound: reach.Reach | None
) -> tuple[str, str, str]:
    """Whom a request reads as for a person entry (its person's login handle,
    lower-cased: a person's own or personal token, a delegation's person, the person a
    strict caller acts for; `platform:<subject>` for an operator in another org
    (`person_behind`); '' for a bot's own token and an attribution caller), its run family
    when it follows the bot rules (`_bot_of`), and its audience, lower-cased."""
    from server.auth.own_namespace import person_behind

    if auth.impersonated_by:
        reader = auth.subject if auth.bot_flags.acting_for == "strict" else ""
    else:
        reader = person_behind(auth, org)
    if "@" in reader and not is_platform(reader):
        reader = await _reader_handle(org, reader)
    audience = bound.audience.wire() if bound is not None else ""
    return reader.lower(), _bot_of(auth), audience.lower()


async def _reader_handle(org: str, address: str) -> str:
    """The login handle the address a request reads as stands for
    (`aliases.canonical_subject`, uncached as it is on the audience path), read once per
    request; a failed read raises and is kept by no request."""
    from server.auth import aliases

    memo = reader_memo.get()
    if memo is None:  # no principal bound: nothing to share the read with
        return await aliases.canonical_subject(org, address)
    key = (org, address)
    if key not in memo:
        memo[key] = await aliases.canonical_subject(org, address)
    return memo[key]


async def target_grants(org: str, target: str, names: Iterable[str]) -> TargetGrants:
    """What the grants and label settings hold now for `target` over `names`
    (`label_scope.target_grants`), which a write's label removes under `public`,
    `everyone` and `org_readable`. No incarnation is read: a write's label takes them from
    its evidence. Raises `LabelStateUnavailable` when the label state, the collection tree,
    a grant or the org's public grants switch cannot be read."""
    wanted = set(names)
    try:
        p = await _grant_primitives(org, {target, *wanted})
    except LabelStateUnavailable:
        raise
    except Exception as e:  # an unread grant refuses the write (503), never decides a removal
        raise LabelStateUnavailable(
            "A grant of a namespace the write read could not be read."
        ) from e
    return label_scope.target_grants(target, wanted, p)


async def primitives(org: str, names: Iterable[str]) -> Primitives:
    """The org facts the lapse rule reads for `names`: what the grants and label settings
    hold (`_grant_primitives`), and the incarnation of each of `names`, read by key beside
    them. Raises as `_grant_primitives` does, and `LabelStateUnavailable` when the
    incarnations cannot be read."""
    wanted = sorted(set(names))
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        _grant_primitives(org, wanted),
        _incarnations(org, wanted),
    )
    p: Primitives
    incarnations: dict[str, int]
    p, incarnations = await gather_or_cancel(*reads)
    return replace(p, incarnations=MappingProxyType(incarnations))


async def _grant_primitives(org: str, names: Iterable[str]) -> Primitives:
    """The org facts a removal rule reads for `names` but the incarnations, from values
    cached until a change moves their watermark: the label state (default labels, working
    namespaces), the collection tree, the grants to everyone and to the public and, when
    a name is code, the repositories' audience grants. A collection's grant counts once it
    is in the tree. Raises `LabelStateUnavailable` when the label state or the audience
    grants cannot be read, or a read noted a failure, as the org's public grants switch
    does (`public_grants.serves`): taken as off, it would lapse every removal entry under
    `public` while the stored grants may still serve, and keep an `everyone` or
    `org_readable` entry on a place they reach. Raises the grant cache's error when a grant
    cannot be read."""
    found, unread = await fail_closed.noting_failures(_read_primitives(org, names))
    if unread:
        raise LabelStateUnavailable("Whether the org's public grants are on could not be read.")
    return found


async def _read_primitives(org: str, names: Iterable[str]) -> Primitives:
    """`_grant_primitives`, with each failure its reads note kept for it."""
    from server.auth import authz, sharing
    from server.auth.directory import directory

    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        _state(org),
        sharing.tree(org),
        grant_cache.grant_map(org, EVERYONE),
        grant_cache.grant_map(org, PUBLIC),
    )
    state: _OrgState
    tree: sharing.Tree
    everyone: grant_cache.GrantMap
    public: grant_cache.GrantMap
    state, tree, everyone, public = await fail_closed.gather_noted(len(reads), reads)
    wanted = set(names)
    # The public reaches a working namespace through its default label's namespaces.
    wanted.update(n for w in wanted & state.working for n in state.default_labels.get(w, ()))
    code = frozenset(n for n in wanted if directory().code_entry(org, n) is not None)
    return Primitives(
        everyone_direct=live_collections(everyone, tree.parent),
        public_direct=live_collections(public, tree.parent),
        parent=MappingProxyType(tree.parent),
        code=code,
        org_readable=frozenset(
            [n for n in code if await authz.is_org_readable_code_namespace(org, n)]
        ),
        audience_public=code & await _public_repositories(org) if code else frozenset(),
        default_label=state.default_labels,
        working_for=state.working,
    )


def live_collections(
    grants: grant_cache.GrantMap, collections: Mapping[str, str]
) -> frozenset[str]:
    """The collections of the tree (`collections`, by name) `grants` holds a live grant on."""
    return frozenset(ns for ns, rank in grants.ranks.items() if rank and ns in collections)


async def _public_repositories(org: str) -> frozenset[str]:
    """The repository namespaces the public reads by their audience grants, with every
    branch that takes the readers of one of them, as an audience read reaches them. Raises
    `LabelStateUnavailable` when the grants cannot be read: unread grants decide no
    removal."""
    from server.auth.directory import ClassificationUnavailable, directory

    try:
        granted = await directory().audience_granted(org, [PUBLIC])
    except ClassificationUnavailable as e:
        raise LabelStateUnavailable("The repositories' audience grants could not be read.") from e
    return granted.union(*directory().inheriting_branches(org, granted).values())


# The least bound of one read of `entries_of` or `entries_naming`, which reads one entry
# past `label_removals_max` when that is higher; a read that meets its bound refuses
# rather than count too few.
# not a setting: a statement bound, far above the default `label_removals_max`
ENTRIES_READ_MAX: Final = 100_000
# The statements that read the entries, every column, whose target or whose removed
# namespace is one of the names asked.
_ENTRY_COLUMNS: Final = ", ".join(label_scope.SUMMARY_COLUMNS)
_ENTRIES_SQL: Final = {
    column: f"""
SELECT {_ENTRY_COLUMNS}
FROM loom.label_removals FINAL
WHERE org = {{org:String}} AND {column} IN {{names:Array(String)}}
LIMIT {{cap:UInt32}}
"""
    for column in ("namespace", "removed_namespace")
}
_ENTRIES_PG: Final = {
    column: f"""
SELECT {_ENTRY_COLUMNS}
FROM loom.label_removals
WHERE org = $1 AND {column} = ANY($2::text[])
LIMIT $3
"""
    for column in ("namespace", "removed_namespace")
}


async def entries_of(org: str, targets: Iterable[str]) -> tuple[SummaryEntry, ...]:
    """The removal entries of `targets`, every column, read past this process's copy:
    what a dry run counts, and what the label upkeep worker recounts and writes back
    whole."""
    return await _entries(org, "namespace", targets)


async def entries_naming(org: str, names: Iterable[str]) -> tuple[SummaryEntry, ...]:
    """The removal entries, of any target, that drop one of `names`, read past this
    process's copy."""
    return await _entries(org, "removed_namespace", names)


async def _entries(
    org: str, column: Literal["namespace", "removed_namespace"], names: Iterable[str]
) -> tuple[SummaryEntry, ...]:
    """Raises `LabelStateUnavailable` when the read fails or meets its bound: one entry
    past what `label_removals_max` lets the org hold, `ENTRIES_READ_MAX` at least, so a
    read refuses only where the request scope already hides every row of the org that
    carries an entry."""
    wanted = sorted(set(names))
    if not wanted:
        return ()
    cap = max(ENTRIES_READ_MAX, settings.label_removals_max + 1)
    try:
        if pg.enabled():
            rows = await pg.fetch_rows(_ENTRIES_PG[column], org, wanted, cap)
        else:
            with ch.query_tag("labels.entries"), ch.sequential_reads(), ch.decision_reads():
                rows = await ch.get_client().query_all(
                    _ENTRIES_SQL[column], {"org": org, "names": wanted, "cap": cap}
                )
    except Exception as e:  # an unread summary is never taken as empty: the caller refuses
        raise LabelStateUnavailable() from e
    if len(rows) >= cap:
        log.warning(
            "label removals: a read of org %s's summary met its bound of %d entries; refused",
            log_value(org),
            cap,
        )
        raise LabelStateUnavailable()
    return tuple(label_scope.summary_entry(r) for r in rows)


async def newly_lapsing(org: str, change: GrantChange) -> dict[str, list[Removal]]:
    """The removal entries `change` would lapse, by target, cleared ones included: those
    that drop a namespace the change reaches (with every collection below it for a change
    of `everyone` or a move, and every branch that takes a repository's readers for a
    change of its audience grants), and those of a target the change lets the public reach
    or whose default label it sets. Raises `LabelStateUnavailable` when the label state
    cannot be read."""
    from server.auth import sharing
    from server.auth.directory import directory

    n = change.namespace
    spans = {n}
    if change.kind == "audience":
        spans.update(*directory().inheriting_branches(org, [n]).values())
    names: set[str] = set()
    targets: set[str] = set()
    if change.kind == "default_label":
        targets = {n}
    elif (change.kind, change.subject) == ("grant", PUBLIC) or (
        change.kind == "audience" and change.audience_public
    ):
        # The public reaching a namespace reaches each working namespace labelled with it.
        state = await _state(org)
        labelled = (
            w for w in state.working if not spans.isdisjoint(state.default_labels.get(w, ()))
        )
        targets = {*spans, *labelled}
    if change.kind == "move" or (change.kind, change.subject) == ("revoke", EVERYONE):
        names = (await sharing.tree(org)).with_descendants({n})
    elif change.kind in ("revoke", "audience", "org_readable"):
        names = spans
    found = {*(await entries_naming(org, names)), *(await entries_of(org, targets))}
    if not found:
        return {}
    # A new default label's namespaces decide whether the public reaches a working target.
    asked = {*(r.namespace for r in found), *(r.target for r in found), *change.default_label}
    before = await primitives(org, asked)
    after = before
    for span in sorted(spans):
        after = label_scope.with_change(after, replace(change, namespace=span))
    return label_scope.newly_lapsed(found, before, after)


# The targets one dry run lists, at most.
# not a setting: a reply page bound
LAPSE_PREVIEW_TARGETS_MAX: Final = 200


async def lapse_preview(org: str, change: GrantChange) -> tuple[list[Withheld], bool]:
    """The rows `change` would hide, estimated per target from the summary, sorted by
    target, and whether the list was cut at `LAPSE_PREVIEW_TARGETS_MAX`. A target is
    listed only when it holds rows, or entries no count has estimated yet, and the caller
    reads it: one the gate refuses or cannot verify leaves no trace, its name, its count
    or its absence, and one it cannot verify marks the request the server's."""
    return _withheld(
        await _readable_lapsing(org, change, cleared=False, limit=LAPSE_PREVIEW_TARGETS_MAX + 1)
    )


async def lapse_entries(org: str, change: GrantChange) -> list[tuple[str, str]]:
    """Every entry `change` would lapse in a target the caller reads, uncut and cleared
    ones included, as (`<target>:<namespace>#<incarnation>`, rule): what the hash of a
    confirmed change covers, so an entry that starts to lapse between a dry run and its
    confirm refuses the confirm, and a count that clears an entry, or a write that
    stores it again, does not."""
    return _hashed_entries(await _readable_lapsing(org, change, cleared=True))


async def lapse_decision(
    org: str, change: GrantChange
) -> tuple[list[tuple[str, str]], tuple[list[Withheld], bool]]:
    """`lapse_entries` and `lapse_preview` of `change` from one read of what it lapses: a
    dry run's hash and the places it lists rest on the same entries."""
    lapsing = await _readable_lapsing(org, change, cleared=True)
    return _hashed_entries(lapsing), _withheld(lapsing)


def _hashed_entries(lapsing: list[tuple[str, list[Removal]]]) -> list[tuple[str, str]]:
    return [(f"{target}:{r.holder}", r.rule) for target, entries in lapsing for r in entries]


def _withheld(lapsing: list[tuple[str, list[Removal]]]) -> tuple[list[Withheld], bool]:
    """`lapse_preview` of `lapsing`: each target that holds an entry no count cleared,
    at most `LAPSE_PREVIEW_TARGETS_MAX`, and whether more did."""
    out = []
    for target, entries in lapsing:
        # A cleared entry lists no place: a count found it on no row.
        if live := [r for r in entries if not r.cleared]:
            rows = sum(r.est_rows for r in live)
            out.append(Withheld(target, rows, all(r.est_rows for r in live), _rows_by_rule(live)))
    return out[:LAPSE_PREVIEW_TARGETS_MAX], len(out) > LAPSE_PREVIEW_TARGETS_MAX


async def _readable_lapsing(
    org: str, change: GrantChange, *, cleared: bool, limit: int | None = None
) -> list[tuple[str, list[Removal]]]:
    """Each target whose removals `change` would lapse and the caller reads, sorted, with
    those entries (the ones a count cleared only with `cleared`), at most `limit`
    targets; a target left with no entry is not listed. The gate is asked about
    `_GATE_CHECKS_AT_ONCE` targets at a time, in order, until `limit` are listed, and
    keeps none of its checks for a repeat of the call: they decide what the reply lists,
    not a namespace the call acts on."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified
    from server.operations.base import Role

    newly = await newly_lapsing(org, change)
    # A cleared entry still lapses, and a count found it on no row, an earlier version of a
    # head included.
    held = {t: rs if cleared else [r for r in rs if not r.cleared] for t, rs in newly.items()}
    targets = sorted(t for t, rs in held.items() if rs)
    out: list[tuple[str, list[Removal]]] = []
    with request_work.handler_checks_unnoted():
        for chunk in batched(targets, _GATE_CHECKS_AT_ONCE):
            verdicts = await gather_or_cancel(
                *(authz.row_reach(org, t, Role.VIEWER) for t in chunk)
            )
            if None in verdicts:
                # A target hidden because its grant could not be read is the server's answer.
                note_answered_unverified()
            out.extend(
                (t, held[t]) for t, verdict in zip(chunk, verdicts, strict=True) if verdict is True
            )
            if limit is not None and len(out) >= limit:
                break
    return out[:limit]


def _rows_by_rule(entries: Iterable[Removal]) -> dict[str, int]:
    by_rule: dict[str, int] = {}
    for r in entries:
        by_rule[r.rule] = by_rule.get(r.rule, 0) + r.est_rows
    return by_rule


_REMOVALS_SQL: Final = """
SELECT namespace, removed_namespace, incarnation, rule, est_rows, cleared
FROM loom.label_removals FINAL
WHERE org = {org:String}
ORDER BY namespace, removed_namespace, incarnation, rule
LIMIT {cap:UInt64}
"""
_REMOVALS_PG: Final = """
SELECT namespace, removed_namespace, incarnation, rule, est_rows, cleared
FROM loom.label_removals
WHERE org = $1
ORDER BY namespace, removed_namespace, incarnation, rule
LIMIT $2
"""


async def _load_removals(org: str) -> tuple[Removal, ...] | None:
    """The org's removal entries as stored now, cleared ones included (a cleared entry
    still names rows that carry it); None past `label_removals_max`, which hides every
    row that carries one."""
    cap = settings.label_removals_max + 1
    if pg.enabled():
        rows = await pg.fetch_rows(_REMOVALS_PG, org, cap)
    else:
        with ch.query_tag("labels.removals"), ch.sequential_reads(), ch.decision_reads():
            rows = await ch.get_client().query_all(_REMOVALS_SQL, {"org": org, "cap": cap})
    if len(rows) >= cap:
        log.info(
            "label removals: org %s holds more than %d; every row carrying one is hidden;"
            " document search reads each graph under that condition and scans a namespace"
            " whose page it leaves short, and every clustered one",
            log_value(org),
            settings.label_removals_max,
        )
        return None
    return tuple(label_scope.summary_entry(r) for r in rows)


# --- Publication requests --------------------------------------------------------------

# The grant cache kind of the org's open publication requests by holder: its own, so opening
# a request drops that value at once in the opening process (`grant_cache.invalidate` drops
# the org value of every kind but `GRANTS`) and moves that kind's watermark alone, which
# reloads no grant map.
PUBLICATION_REQUESTS: Final = grant_cache.PUBLICATION_REQUESTS
# The open requests one holder is counted and read for; past it the oldest wait for the next.
# not a setting: a bound on one person's place in the dashboard and on one request's checks
REQUESTS_PER_HOLDER_MAX: Final = 100
# The holders one read of an org's open requests keeps; past it the read is logged and the
# rest count none until a request of theirs closes.
# not a setting: a bound on the value each process keeps per org
REQUEST_HOLDERS_MAX: Final = 100_000
# The open requests naming the caller one read checks at once, and the shadows a list of them
# reads the rows and label scopes of at once; their per-request memos let them share the
# facts they read.
# not a setting: one request's fan-out; the client pools bound the total
REQUEST_CHECKS_AT_ONCE: Final = 16


class OpenRequest(NamedTuple):
    """One open publication request as its holders read it: the version of the row
    `memory_id` stored in the shadow `namespace` under `label_set_id` with the content
    `content_sha256`, which `requester` asked on `opened_at` to publish to `target`."""

    request_id: str
    namespace: str
    memory_id: str
    label_set_id: int
    content_sha256: str
    target: str
    requester: str
    opened_at: Any

    @property
    def row(self) -> label_scope.RequestedRow:
        """The version this request lets its holders read."""
        return label_scope.RequestedRow(
            self.memory_id, self.label_set_id, self.content_sha256, self.target
        )


class Requested(NamedTuple):
    """The open publication requests naming a request's caller that it still passes the
    test of, the newest first (`requests`), the versions they let it read by shadow
    (`rows`), and whether the read of the requests naming it reached
    `REQUESTS_PER_HOLDER_MAX`, so older ones were left for a later read (`capped`)."""

    requests: tuple[OpenRequest, ...] = ()
    rows: Mapping[str, tuple[label_scope.RequestedRow, ...]] = MappingProxyType({})
    capped: bool = False


NONE_REQUESTED: Final = Requested()


# Whether the current request still passes the test that named it a holder of an open
# request (the memory plane's `publish_requests.still_holds`, installed at boot); without
# one no request admits anyone.
RequestCheck = Callable[[str, OpenRequest], Awaitable[bool]]
_request_check: RequestCheck | None = None


def install_request_check(fn: RequestCheck) -> None:
    """Set the check every open request's holder is read through in this process."""
    global _request_check
    _request_check = fn


# A request's `holders` are the same in every version of its row and its `state` is not, so a
# read by holder puts the holders in PREWHERE under FINAL and filters the state after it.
# Closed requests stay, so the org's counts merge under FINAL only the requests a stored
# version shows open: once its parts merge, a closed request keeps no open version.
_OPEN_COUNTS_SQL: Final = f"""
SELECT holder, groupArray({REQUESTS_PER_HOLDER_MAX})(request_id) AS ids
FROM (
    SELECT request_id, holders
    FROM loom.publication_requests FINAL
    PREWHERE org = {{org:String}} AND request_id IN (
        SELECT request_id FROM loom.publication_requests
        WHERE org = {{org:String}} AND state = 'open'
    )
    WHERE state = 'open'
)
ARRAY JOIN holders AS holder
GROUP BY holder
LIMIT {{cap:UInt32}}
"""
_OPEN_COUNTS_PG: Final = """
SELECT h AS holder, (array_agg(request_id ORDER BY opened_at DESC))[1:$2] AS ids
FROM loom.publication_requests, unnest(holders) AS h
WHERE org = $1 AND state = 'open'
GROUP BY h
LIMIT $3
"""
_OPEN_FOR_SQL: Final = """
SELECT request_id, namespace, toString(memory_id) AS memory_id, label_set_id,
       content_sha256, target, requester, opened_at
FROM loom.publication_requests FINAL
PREWHERE org = {org:String} AND hasAny(holders, {spellings:Array(String)})
WHERE state = 'open'
ORDER BY opened_at DESC, request_id
LIMIT {cap:UInt32}
"""
_OPEN_FOR_PG: Final = """
SELECT request_id, namespace, memory_id::text AS memory_id, label_set_id, content_sha256,
       target, requester, opened_at
FROM loom.publication_requests
WHERE org = $1 AND holders && $2::text[] AND state = 'open'
ORDER BY opened_at DESC, request_id
LIMIT $3
"""


async def _load_open_requests(org: str) -> Mapping[str, frozenset[str]]:
    """Each holder of an open request of `org`, lower-cased, with the ids of the requests
    naming it, at most `REQUESTS_PER_HOLDER_MAX` each: one grouped statement."""
    per, cap = REQUESTS_PER_HOLDER_MAX, REQUEST_HOLDERS_MAX
    if pg.enabled():
        rows = await pg.fetch_rows(_OPEN_COUNTS_PG, org, per, cap + 1)
    else:
        with ch.query_tag("labels.open_requests"), ch.sequential_reads():
            rows = await ch.get_client().query_all(
                _OPEN_COUNTS_SQL,
                {"org": org, "cap": cap + 1},
                settings=ch.decision_settings(),
            )
    if len(rows) > cap:
        log.info("publication requests: org %s names more than %d holders", log_value(org), cap)
    held: dict[str, set[str]] = {}
    for r in rows[:cap]:
        held.setdefault(str(r["holder"]).lower(), set()).update(str(i) for i in r["ids"] or ())
    return MappingProxyType({holder: frozenset(ids) for holder, ids in held.items()})


async def _spellings(org: str, subject: str) -> list[str]:
    """The spellings a holder may be named by: `subject` and those of its grants, the
    handles and verified addresses it holds (`grant_cache.GrantMap.held`), lower-cased."""
    held = (await grant_cache.grant_map(org, subject)).held
    return sorted({subject.lower(), *(s.lower() for s in held)} - {""})


async def open_request_count(org: str, subject: str) -> int:
    """How many open publication requests name `subject` as a holder, at most
    `REQUESTS_PER_HOLDER_MAX`: from the org's value of `PUBLICATION_REQUESTS`, which a
    request's opening drops in its process at once and moves the watermark of for every
    other. Raises what a read raises."""
    if not org or not subject:
        return 0
    held = await grant_cache.org_value(PUBLICATION_REQUESTS, org, _load_open_requests)
    ids = set().union(*(held.get(s, frozenset()) for s in await _spellings(org, subject)))
    return min(len(ids), REQUESTS_PER_HOLDER_MAX)


async def open_requests_for(org: str, subject: str) -> list[OpenRequest]:
    """The open publication requests naming `subject` (any of its spellings) as a holder,
    the newest first, at most `REQUESTS_PER_HOLDER_MAX`: one statement on the store that
    keeps them, read with sequential consistency, none while `open_request_count` reads
    0. A holder's place in them is checked by its reader (`requested`). Raises what a
    read raises."""
    if await open_request_count(org, subject) == 0:
        return []
    spellings = await _spellings(org, subject)
    cap = REQUESTS_PER_HOLDER_MAX
    if pg.enabled():
        rows = await pg.fetch_rows(_OPEN_FOR_PG, org, spellings, cap)
    else:
        with ch.query_tag("labels.requests_for"), ch.sequential_reads():
            rows = await ch.get_client().query_all(
                _OPEN_FOR_SQL,
                {"org": org, "spellings": spellings, "cap": cap},
                settings=ch.decision_settings(),
            )
    return [
        OpenRequest(
            str(r["request_id"]),
            str(r["namespace"]),
            str(r["memory_id"]),
            set_ids.u64(int(r["label_set_id"])),
            str(r["content_sha256"]),
            str(r["target"]),
            str(r["requester"]),
            r["opened_at"],
        )
        for r in rows
    ]


async def publication_requests(auth: AuthInfo) -> int:
    """How many open publication requests name `auth`'s subject as a holder, as `whoami`
    answers it (`open_request_count`): 0 under the bot rules, and while a read it needs
    fails, which is logged."""
    org, subject = str(auth.org or ""), str(auth.subject or "")
    if not org or not subject or _bot_of(auth):
        return 0
    try:
        return await open_request_count(org, subject)
    except Exception as e:  # noqa: BLE001 — whoami's publication-request count never fails the call
        log.warning(
            "whoami publication requests of %s read as 0: %s", log_value(org), error_summary(e)
        )
        return 0


async def requested(org: str) -> Requested:
    """The open publication requests naming the current request's caller that the caller
    still passes the test of (`install_request_check`), with the versions they let it read
    by shadow: read once per request, and only while the caller's open-request count is
    above 0, so a caller named in none issues no statement. The checks run side by side,
    `REQUEST_CHECKS_AT_ONCE` at a time, each as no per-item read (`label_scope.
    per_item_ceiling`), so a scope it builds holds no request. A read or a check that fails
    admits none, and marks the reply the server's. It is not kept, so the request's next
    caller reads again and marks the reply itself: a read that failed in private work,
    whose mark the request does not hear (an id's holder lookup), leaves the reads after
    it as they are without it."""
    from server.auth import context

    auth = context.current_auth()
    check = _request_check
    if auth is None or check is None or _bot_of(auth):
        return NONE_REQUESTED
    memo: dict[str, Requested] = principal_memo("labels.requested")
    if org in memo:
        return memo[org]
    try:
        with label_scope.per_item_ceiling(Rows.NONE):
            found = await open_requests_for(org, subject_in(auth, org))
            held = await bounded_gather(REQUEST_CHECKS_AT_ONCE, (check(org, r) for r in found))
        kept = tuple(r for r, ok in zip(found, held, strict=True) if ok)
    except Exception as e:  # noqa: BLE001 — a request that cannot be read or checked admits nobody
        log.warning("publication requests of %s unread: %s", log_value(org), error_summary(e))
        # A row hidden because its request could not be read is the server's answer.
        fail_closed.note_answered_unverified()
        return NONE_REQUESTED
    rows: dict[str, list[label_scope.RequestedRow]] = {}
    for r in kept:
        rows.setdefault(r.namespace, []).append(r.row)
    memo[org] = Requested(
        kept,
        MappingProxyType({shadow: tuple(rs) for shadow, rs in rows.items()}),
        len(found) >= REQUESTS_PER_HOLDER_MAX,
    )
    return memo[org]


async def requested_rows(org: str) -> Mapping[str, tuple[label_scope.RequestedRow, ...]]:
    """Each shadow with the versions the open publication requests naming the caller let it
    read (`requested`)."""
    return (await requested(org)).rows


async def requested_targets(org: str, shadow: str, version: label_scope.Version) -> list[str]:
    """The targets of the open publication requests naming the caller that let it read
    `version` of a row of `shadow` (`requested_rows`), the newest first."""
    rows = (await requested_rows(org)).get(shadow, ())
    return [r.target for r in rows if r.version == version]


async def entries_admitted(org: str, entries: Iterable[str]) -> bool:
    """Whether the current request holds every one of a label's `entries` now
    (`entries_held`); False when a reach could not be verified."""
    return bool(await entries_held(org, entries))


async def entries_held(org: str, entries: Iterable[str]) -> bool | None:
    """Whether the current request holds every one of a label's `entries` now, as a read
    of a row carrying them holds them (`label_scope.set_admitted`): each namespace entry
    at its current incarnation through the gate, a person entry as the request reads as.
    None when the gate could not verify a reach, in this call or earlier in the request."""
    wanted = list(entries)
    names = {label_scope.entry_namespace(e) for e in wanted if not label_scope.is_person_entry(e)}
    persons = any(label_scope.is_person_entry(e) for e in wanted)
    admit, unverified, _cut, _asker = await _admission(org, names, needs_persons=persons)
    return None if unverified else label_scope.set_admitted(wanted, admit)
