"""Whether an op that counts every document of a namespace may answer and record its
counts (docs/architecture/labels.md#counts-over-every-document): a legal hold's, a source
removal's, the previews of a retention change and of an exclusion rule, and the governance
counts a source read answers. Each counts every document it reaches, those its caller is
not served included, since that is what it keeps or deletes. So the counts go to a caller
whose label scope keeps every row of the namespace (`counts_whole`) and to no other caller
in part, and an audit row, which every reader of the namespace lists, records them only in
an org where no reader is hidden a row (`held_back`, `recorded`). A pending change is
listed to every reader too, so only there may what a change finds decide whether it waits
its hour (`plan_decides`). Each is decided by the label state alone, before any count is
read."""

from __future__ import annotations

from contextvars import ContextVar

from server.core import label_scope, request_work
from server.observability import degradations

# Whether the org holds no row some reader of its namespaces is not served
# (`label_scope.may_hold_labelled_rows`), as `held_back` read it. Unset, it may hold one.
_unlabelled: ContextVar[bool] = ContextVar("loom_served_counts_unlabelled", default=False)


async def counts_whole(org: str, namespace: str, *, op: str) -> bool:
    """Whether the request's caller is answered counts over every document of `namespace`:
    its label scope keeps every row there and in the derived shadow
    (`label_scope.keeps_every_row`). An op asks once per request, before any count is read.
    The scope is taken inside `request_work.uncollected()`: the decision serves no row, so
    the run's record takes none of the sets the scope lets in. A scope that cannot be read
    answers False, noted in `degraded` (`label_scope_unread`), and the op answers as to a
    caller whose labels may hide a document. Where it answers False the request's store
    figures are held back (`request_work.withhold_store_parts`): the rows the op reads are
    the same for every caller, but their size moves with what they count. A request with no
    caller (auth off) has no reader to hide a row from, and is answered them."""
    try:
        with request_work.uncollected():
            scope = await label_scope.scope(org, [namespace])
        whole = label_scope.keeps_every_row(scope, namespace)
    except Exception as e:  # noqa: BLE001 — an unread scope withholds the counts, not the op
        degradations.partial(op, "label_scope_unread", e)
        whole = False
    if not whole:
        request_work.withhold_store_parts()
    return whole


async def held_back(org: str) -> None:
    """Before an op's first statement: where the org may hold a labelled row
    (`label_scope.may_hold_labelled_rows`, a yes when its label state cannot be read),
    hold the request's store figures back (`request_work.withhold_store_parts`), since its
    reads take every row of the namespace whatever the caller reads, and record no count
    in its audit row (`recorded`), nor let what a change finds decide whether it waits its
    hour (`plan_decides`)."""
    labelled = await label_scope.may_hold_labelled_rows(org)
    if labelled:
        request_work.withhold_store_parts()
    _unlabelled.set(not labelled)


def records() -> bool:
    """Whether this request's audit row may record its counts (`held_back`); False in a
    request that never asked."""
    return _unlabelled.get()


def plan_decides() -> bool:
    """Whether what a retention change, follow-the-store or a rule finds may decide whether
    it waits its hour as a pending change or is in force at once (`held_back`): only in an
    org with no row some reader is not served. Every reader of the namespace lists a
    pending change, so elsewhere one that waited only because its plan found a document
    would tell a reader whose labels hide that document that it exists, and the change's
    values decide, for a caller who reads every row too. False in a request that never
    asked."""
    return _unlabelled.get()


def recorded[T](value: T) -> T | None:
    """`value`, a count an audit row would record, where it may (`records`); None
    otherwise."""
    return value if records() else None
