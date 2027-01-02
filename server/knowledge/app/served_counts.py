"""Whether an op that counts every document of a namespace may answer its counts, what its
audit row records, and which counts of a label-counted op's audit row a reader is served
(docs/architecture/labels.md#counts-over-every-document): a source removal's, the previews
of a retention change and of an exclusion rule, the governance counts a source read answers,
and the copies a source's exclusion retired. Each but the exclusion counts every document it
reaches, those its caller is not served included, since that is what it deletes; so do the
turns of a source whose counts every reader sees and the mining worker, which record their
counts once for every reader. So the counts go to a caller whose label scope keeps every row
of the namespace (`counts_whole`) and to no other caller in part, decided by the label state
alone before any count is read; a consolidation's, over several namespaces, to one whose
label scope leaves out no copy of each (`copies_served`), and a figure beside them per
namespace (`copies_served_apart`). A pending change is listed to every reader, so only in an
org where no reader is hidden a row may what a change finds decide whether it waits its hour
(`held_back`, `plan_decides`). The audit row records the counts whole, whoever sent the op
(`answered`, `whole`); an exclusion's row counts the copies its caller's label scope kept, as
its answer does. Each op counts the source's copies in their home alone, never in a derived
shadow, so a counted copy carries no label set and is hidden from a reader only by a removal
entry whose rule lapsed: the row records the keyed hash of each lapsed removal entry of the
namespace the counts were decided or taken under (`labels`, kept by `counts_whole` or
`keep_entries`), and each reader is served them where its labels hide no row they count
(`audit_counts_shown`, `served_counts.audit_subject`). The `knowledge.delete` row of a
retirement page and of a released hold names the lapsed entries of its namespace when it is
written, whoever writes it (`lapsed_labels`), and is judged the same way
(`served_counts.listed_served`)."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from contextvars import ContextVar
from typing import Any, Final

from pydantic import BaseModel

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.auth.fail_closed import note_answered_unverified
from server.core import label_scope, request_work
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.knowledge.app.removal_audit import scoped_hmac
from server.knowledge.domain.served_counts import AuditCounts
from server.observability import degradations

log = logging.getLogger(__name__)

# The label of the keyed hash an audit row names a removal entry by (`label_hmac`): a
# protocol constant, since another label gives every stored row another value and no
# reader then holds what a row names.
LABEL_AUDIT_LABEL: Final = b"counted-label-audit"
# not a setting: the removal entries one audit row names, which bounds the row; past it
# the row names none (null)
LABELS_RECORDED_MAX: Final = 1_000
# The hex characters of a keyed hash a row keeps.
_HMAC_CHARS: Final = 16

# The org, namespace and label scope this request's counts were decided or taken under
# (`counts_whole`, `keep_entries`), whose lapsed removal entries its audit row names
# (`labels`). Unset, or where the label state cannot vouch for them, None.
_labels: ContextVar[tuple[str, str, LabelScope] | None] = ContextVar(
    "loom_served_counts_labels", default=None
)
# This request's answer before a count was cut from it (`answered`).
_whole: ContextVar[Mapping[str, Any] | None] = ContextVar("loom_served_counts_whole", default=None)
# Whether the org holds no row some reader of its namespaces is not served
# (`label_scope.may_hold_labelled_rows`), as `held_back` read it. Unset, it may hold one.
_unlabelled: ContextVar[bool] = ContextVar("loom_served_counts_unlabelled", default=False)


async def counts_whole(org: str, namespace: str, *, op: str, records_entries: bool = False) -> bool:
    """Whether the request's caller is answered counts over every document of `namespace`:
    its label scope keeps every row there and in the derived shadow
    (`label_scope.keeps_every_row`). An op asks once per request, before any count is read.
    The scope is taken inside `request_work.uncollected()`: the decision serves no row, so
    the run's record takes none of the sets the scope lets in. A scope that cannot be read
    answers False, noted in `degraded` (`label_scope_unread`), and the op answers as to a
    caller whose labels may hide a document. Where it answers False the request's store
    figures are held back (`request_work.withhold_store_parts`): the rows the op reads are
    the same for every caller, but their size moves with what they count. A request with no
    caller (auth off) has no reader to hide a row from, and is answered them. Keeps, for
    the audit row, the label state the scope was built from (`labels`), none where the
    scope could not be read; it hashes nothing. `records_entries` is passed by the ops
    whose audit row names the lapsed entries (a source removal, a retention change, an
    exclusion rule): a request with no caller has a scope that reads no removal, so for
    them it reads the scope of a principal that holds no entry (`_entries_scope`), and the
    row names the lapsed entries a caller's row names. Any other op with no caller keeps
    none and reads nothing more."""
    _whole.set(None)
    scope: LabelScope | None = None
    try:
        with request_work.uncollected():
            scope = await label_scope.scope(org, [namespace])
        whole = label_scope.keeps_every_row(scope, namespace)
    except Exception as e:  # noqa: BLE001 — an unread scope withholds the counts, not the op
        degradations.partial(op, "label_scope_unread", e)
        whole = False
    if auth_context.current_auth() is None:
        scope = await _entries_scope(org, namespace, op=op) if records_entries else None
    _labels.set(_decided(org, namespace, scope))
    if not whole:
        request_work.withhold_store_parts()
    return whole


async def keep_entries(org: str, namespace: str, scope: LabelScope | None, *, op: str) -> None:
    """Keep, for the audit row of an op that counts what its caller's label scope of
    `namespace`, `scope`, let it reach, as a source's exclusion counts the copies it
    retired under the scope it read them with, the label state that scope was built from
    (`labels`). A request with no caller has a scope that reads no removal, so for it the
    scope of a principal that holds no entry is kept (`_entries_scope`), and the row
    names the lapsed entries a caller's row names, as `counts_whole`'s `records_entries`
    does; none where that scope could not be read. Reads nothing for a caller."""
    if auth_context.current_auth() is None:
        scope = await _entries_scope(org, namespace, op=op)
    _labels.set(_decided(org, namespace, scope))


async def counted_namespaces(org: str, namespaces: Iterable[str], *, op: str) -> frozenset[str]:
    """Those of `namespaces` whose counts over every document the request's caller is
    answered, each decided as `counts_whole` decides one (`label_scope.keeps_every_row`),
    the scope taken once over all of them inside `request_work.uncollected()`: for a figure
    a read lists beside what it serves and counts apart from the request (a search's
    coverage `mining_queued`), so it keeps no label state for an audit row and holds back
    no store figure. A scope that cannot be read keeps none, noted in `degraded`
    (`label_scope_unread`). A request with no caller keeps every one."""
    names = sorted(set(namespaces))
    if not names:
        return frozenset()
    try:
        with request_work.uncollected():
            scope = await label_scope.scope(org, names)
    except Exception as e:  # noqa: BLE001 — an unread scope withholds the figure, not the read
        degradations.partial(op, "label_scope_unread", e)
        return frozenset()
    return frozenset(n for n in names if label_scope.keeps_every_row(scope, n))


async def copies_served(
    org: str, namespaces: Iterable[str], *, op: str, refuse_unread: bool = False
) -> frozenset[str]:
    """Those of `namespaces` whose every stored copy of a source the request's caller is
    served, for an op that counts the collection-wide copies of several namespaces and
    whose audit row records no count (`knowledge.source.consolidate`, which answers a
    caller no count over copies read per item before it asks). A source read
    collection-wide keeps its copies in their home namespace, never in a derived shadow, so
    a copy carries no label set and is hidden from a reader only by a removal entry whose
    rule lapsed: a namespace is kept where the caller's label scope leaves out no row of
    the namespace itself (`LabelScope.leaves_out`:
    no lapsed entry of it the caller does not hold). The shadow's label sets decide nothing
    here. Decided from the label state alone, before any count is read, the scope taken
    inside `request_work.uncollected()`. Where the removals cannot be judged, none is
    kept, as `namespace_labels.short_scope` refuses: a scope that cannot be read, or whose
    removals went unread or whose gate check that holds a lapsed entry could not verify
    (`removals_unverified`), noted in `degraded` (`label_scope_unread`); removals read but
    more than `label_removals_max` (`summary_unread`), which hide those rows from every
    caller, noted as `label_removals_past_bound`. With `refuse_unread`, for a write that
    runs only for a caller served every copy, either raises instead, 503 and `retryable`
    as raised before the write ran: `LabelStateUnavailable`, and past the bound
    `LabelSetsPastBound`, whose text names the setting that lifts it. Where it leaves one
    out, the request's store figures are held back (`request_work.withhold_store_parts`).
    A request with no caller keeps every one."""
    names = sorted(set(namespaces))
    if not names:
        return frozenset()
    try:
        scope = await _copies_scope(org, names)
    except Exception as e:  # an unread scope withholds the counts, or refuses a write
        if refuse_unread:
            raise namespace_labels.LabelStateUnavailable(retryable=True) from e
        degradations.partial(op, "label_scope_unread", e)
        return _withholding(frozenset(), names)
    return _withholding(_copies_kept(scope, names, op, refuse_unread), names)


async def copies_served_apart(org: str, namespaces: Iterable[str], *, op: str) -> frozenset[str]:
    """Those of `namespaces` whose every stored copy of a source the request's caller is
    served, each judged apart (`LabelScope.leaves_out`), for a figure an op shows beside
    the counts `copies_served` decides and decides nothing by: the item counts of the
    sources a consolidation's offered grant opens. A namespace whose own lapsed entry the
    caller does not hold, or whose gate check could not verify, is left out alone, and
    removals unread or past `label_removals_max` leave out every one. None of that is
    noted: the op's counts note the removals (`copies_served`), and a null figure says
    the rest. A scope that cannot be read keeps none, noted in `degraded` under an effect
    of the figure's own (`opens_label_scope_unread`). The scope is taken as
    `copies_served` takes it, and where it leaves one out the request's store figures are
    held back. A request with no caller keeps every one."""
    names = sorted(set(namespaces))
    if not names:
        return frozenset()
    try:
        scope = await _copies_scope(org, names)
    except Exception as e:  # noqa: BLE001 — an unread scope withholds the figure, not the op
        degradations.partial(op, "opens_label_scope_unread", e)
        return _withholding(frozenset(), names)
    return _withholding(frozenset(n for n in names if not scope.leaves_out(n)), names)


async def _copies_scope(org: str, names: list[str]) -> LabelScope:
    """The request's label scope over `names`, taken inside `request_work.uncollected()`:
    the decision serves no row, so the run's record takes none of the sets it lets in."""
    with request_work.uncollected():
        return await label_scope.scope(org, names)


def _withholding(kept: frozenset[str], names: list[str]) -> frozenset[str]:
    """`kept`, with the request's store figures held back where it leaves one of `names`
    out (`request_work.withhold_store_parts`): the rows the op reads are the same for every
    caller, but their size moves with what they count."""
    if len(kept) < len(names):
        request_work.withhold_store_parts()
    return kept


def _copies_kept(
    scope: LabelScope, names: list[str], op: str, refuse_unread: bool
) -> frozenset[str]:
    """Those of `names` `scope` leaves out no row of, none where its removals cannot be
    judged, in the order `namespace_labels.short_scope` reads the flags (`copies_served`)."""
    if scope.removals_unverified:
        if refuse_unread:
            raise namespace_labels.LabelStateUnavailable(retryable=True)
        degradations.partial(op, "label_scope_unread", "removals_unverified")
        return frozenset()
    # With the removals read, an unread summary is past `label_removals_max`.
    if scope.summary_unread:
        if refuse_unread:
            raise namespace_labels.LabelSetsPastBound(
                namespace_labels.past_removals("nothing was changed."), retryable=True
            )
        degradations.partial(op, "label_removals_past_bound", "LOOM_LABEL_REMOVALS_MAX")
        return frozenset()
    return frozenset(n for n in names if not scope.leaves_out(n))


def _decided(
    org: str, namespace: str, scope: LabelScope | None
) -> tuple[str, str, LabelScope] | None:
    """What `labels` names the lapsed removal entries of: None where the label state could
    not be read, and where its removals went unread or past `label_removals_max`
    (`summary_unread`)."""
    if scope is None or scope.summary_unread:
        return None
    return org, namespace, scope


def read_labels(org: str, namespace: str, scope: LabelScope) -> frozenset[str]:
    """The keyed hash of each lapsed removal entry of `namespace` `scope` holds
    (`label_hmac`). None of them where it holds more than `LABELS_RECORDED_MAX`, which
    bounds the hashes one read computes: such a reader is served no row that names an
    entry."""
    held = scope.lapsed_held.get(namespace, ())
    if len(held) > LABELS_RECORDED_MAX:
        return frozenset()
    return frozenset(label_hmac(org, namespace, entry) for entry in held)


def label_hmac(org: str, namespace: str, entry: str) -> str:
    """The keyed hash an audit row filed under `namespace` names the removal entry `entry`
    of it by: the first `_HMAC_CHARS` hex characters of `removal_audit.scoped_hmac` under
    `LABEL_AUDIT_LABEL`. An entry names a namespace, which a reader could confirm a guess
    against; this they cannot, and a hash copied under another namespace or org matches no
    entry there."""
    return scoped_hmac(LABEL_AUDIT_LABEL, org, namespace, entry)[:_HMAC_CHARS]


async def audit_counts_shown(
    org: str, namespaces: Iterable[str], *, op: str, labels_for: Collection[str] = ()
) -> dict[str, AuditCounts]:
    """Which counts of a label-counted op's audit row filed under each of `namespaces` the
    caller is served (`failure_reason.caller_audit_subject`): a legal hold op's and a
    source op's. A namespace left out is served none. A row records its counts whole, so
    they go where the op's own answer would go whole: the counts over the namespace's
    documents to a caller whose label scope keeps every row of the namespace and of its
    shadow (`label_scope.keeps_every_row`), and a hold change's erasures count, which also
    counts the shadow's waiting documents, to such a caller only in an org that may hold
    no labelled row (`label_scope.may_hold_labelled_rows`): a label state cannot vouch for
    a shadow document under a set it has not loaded or no longer stores, and the row names
    no document to judge again. A source op's row names the lapsed removal entries its
    counts were decided under, so such a caller is also given the entries it holds in each
    namespace of `labels_for`, those that file a source op's row (`read_labels`), and is
    served that row's counts where it holds every one the row names
    (`served_counts.audit_subject`). A request with no caller (auth off, a host command)
    has no reader to hide a row from and is served every count. Decided from the label
    state alone, never from a row; a label state that cannot be read serves no count and
    marks the request."""
    names = sorted(set(namespaces))
    if not names:
        return {}
    if auth_context.current_auth() is None:
        return dict.fromkeys(names, AuditCounts(documents=True, erasures=True, labels=None))
    try:
        scope = await label_scope.scope(org, names)
        labelled = await label_scope.may_hold_labelled_rows(org)
    except LoomServerError as e:
        note_answered_unverified()
        log.warning(
            "%s: the label scope of label-counted audit rows could not be read (%s); their"
            " counts are withheld",
            op,
            type(e).__name__,
        )
        return {}
    return {
        n: AuditCounts(
            documents=True,
            erasures=not labelled,
            labels=read_labels(org, n, scope) if n in labels_for else frozenset(),
        )
        for n in names
        if label_scope.keeps_every_row(scope, n)
    }


def labels() -> list[str] | None:
    """The keyed hash of each removal entry of the namespace whose rule lapsed when this
    request's counts were decided or taken (`counts_whole`, `keep_entries`), whoever holds
    it, sorted (`label_hmac`): what its audit row names them by. None where the label state
    could not be read, where its removals went unread or past `label_removals_max`, and for
    more than `LABELS_RECORDED_MAX` entries; also for a request with no caller whose op
    asked neither `counts_whole` for them (`records_entries`) nor `keep_entries`. Only the
    audit subjects of the ops whose rows record them call it, so a source read that asks
    `counts_whole` hashes nothing."""
    decided = _labels.get()
    if decided is None:
        return None
    return _named(*decided)


async def lapsed_labels(org: str, namespace: str) -> list[str] | None:
    """The keyed hash of each removal entry of `namespace` whose rule has lapsed now,
    whoever holds it, sorted (`label_hmac`): what a `knowledge.delete` row that lists the
    copies it retired (a retirement page's, a released hold's) names them by, whether a
    request or a worker writes it. Read as a principal that holds none
    (`namespace_labels.principal_scope`), so every lapsed entry, cleared or not, is among
    its `unheld`, as a reader's scope takes them (`_entries_scope`). None where the label
    state could not be read, where its removals went unread or past `label_removals_max`,
    and for more than `LABELS_RECORDED_MAX` entries, as for a source op's row (`_decided`)."""
    decided = _decided(org, namespace, await _entries_scope(org, namespace, op="knowledge.delete"))
    return None if decided is None else _named(*decided)


async def _entries_scope(org: str, namespace: str, *, op: str) -> LabelScope | None:
    """The scope a principal that holds no entry reads of `namespace`
    (`namespace_labels.principal_scope`): every lapsed removal entry there, cleared or not,
    is among its `unheld` whatever the principal, so the audit row of `op` a request with no
    caller or a worker writes names the entries a caller's row names. Taken inside
    `request_work.uncollected()`, as it serves no row. None where the label state cannot be
    read; a scope whose removals are unread is left to `_decided`."""
    try:
        with request_work.uncollected():
            return await namespace_labels.principal_scope(org, namespace, ())
    except Exception as e:  # noqa: BLE001 — an unread label state names no entry; the write stands
        log.warning(
            "%s: the lapsed removal entries its audit row names could not be read (%s); the"
            " row names none",
            op,
            type(e).__name__,
        )
        return None


def _named(org: str, namespace: str, scope: LabelScope) -> list[str] | None:
    """The keyed hash of each lapsed removal entry of `namespace` in `scope`, held or not,
    sorted; None for more than `LABELS_RECORDED_MAX`."""
    lapsed = {*scope.unheld.get(namespace, ()), *scope.lapsed_held.get(namespace, ())}
    if len(lapsed) > LABELS_RECORDED_MAX:
        return None
    return sorted({label_hmac(org, namespace, entry) for entry in lapsed})


async def held_back(org: str) -> None:
    """Before an op's first statement: where the org may hold a labelled row
    (`label_scope.may_hold_labelled_rows`, a yes when its label state cannot be read),
    hold the request's store figures back (`request_work.withhold_store_parts`), since its
    reads take every row of the namespace whatever the caller reads, and let nothing a
    change finds decide whether it waits its hour (`plan_decides`)."""
    labelled = await label_scope.may_hold_labelled_rows(org)
    if labelled:
        request_work.withhold_store_parts()
    _unlabelled.set(not labelled)


def plan_decides() -> bool:
    """Whether what a retention change, follow-the-store or a rule finds may decide whether
    it waits its hour as a pending change or is in force at once (`held_back`): only in an
    org with no row some reader is not served. Every reader of the namespace lists a
    pending change, so elsewhere one that waited only because its plan found a document
    would tell a reader whose labels hide that document that it exists, and the change's
    values decide, for a caller who reads every row too. False in a request that never
    asked."""
    return _unlabelled.get()


def answered[T: BaseModel](out: T) -> T:
    """Keep `out`, the op's answer before any count is cut from it for its caller, for the
    audit row, which records the counts it holds whoever the caller (`whole`). Returns
    `out`."""
    _whole.set(out.model_dump(mode="json"))
    return out


def whole(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """The answer this request kept before a count was cut from it (`answered`), else
    `response`: what its audit row reads the counts from."""
    kept = _whole.get()
    return response if kept is None else kept
