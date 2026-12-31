"""Whether an op that counts every document of a namespace may answer and record its
counts (docs/architecture/labels.md#counts-over-every-document): a legal hold's, a source
removal's and the previews of a retention change and of an exclusion rule. Each counts
every document it reaches, those its caller is not served included, since that is what it
keeps or deletes. So the counts go to a caller whose label scope keeps every row of the
namespace (`counts_whole`) and to no other caller in part, and an audit row, which every
reader of the namespace lists, records them only in an org where no reader is hidden a
row (`held_back`, `recorded`). Each is decided by the label state alone, before any count
is read."""

from __future__ import annotations

from contextvars import ContextVar

from server.core import label_scope, request_work

# Whether this request's audit row may record its counts: every reader of the namespace
# lists the row, so only in an org that holds no row some reader is not served
# (`label_scope.may_hold_labelled_rows`). Unset, it records none.
_recorded: ContextVar[bool] = ContextVar("loom_served_counts_recorded", default=False)


async def counts_whole(org: str, namespace: str) -> bool:
    """Whether the request's caller is answered counts over every document of `namespace`:
    its label scope keeps every row there and in the derived shadow
    (`label_scope.keeps_every_row`). A request with no caller (auth off) has no reader to
    hide a row from, and is."""
    scope = await label_scope.scope(org, [namespace])
    return label_scope.keeps_every_row(scope, namespace)


async def held_back(org: str) -> None:
    """Before an op's first statement: where the org may hold a labelled row
    (`label_scope.may_hold_labelled_rows`, a yes when its label state cannot be read),
    hold the request's store figures back (`request_work.withhold_store_parts`), since its
    reads take every row of the namespace whatever the caller reads, and record no count
    in its audit row (`recorded`)."""
    labelled = await label_scope.may_hold_labelled_rows(org)
    if labelled:
        request_work.withhold_store_parts()
    _recorded.set(not labelled)


def records() -> bool:
    """Whether this request's audit row may record its counts (`held_back`); False in a
    request that never asked."""
    return _recorded.get()


def recorded[T](value: T) -> T | None:
    """`value`, a count an audit row would record, where it may (`records`); None
    otherwise."""
    return value if records() else None
