"""The audience label of a namespace: who the namespace that stores an item declares may
read it, which every search hit and document fetch names (`audience_label`).

The label is read from the reach settings the namespace already holds, the narrowest rule
first:

- `labelled`: a derived shadow, or a namespace whose settings carry a default label. Its
  rows are served only to readers of every namespace of their label, which is narrower
  than any namespace's audience.
- `item_access`: a mirror, each of whose items is read through its own access list. A
  mirror's name is never served, so a restricted mirror reads `item_access` too.
- `restricted:<namespace>`: a namespace classified restricted, by its directory row or
  its repository's configuration.
- `personal`: a person's own collection.
- `public`: a namespace granted to the public principal.
- `internal`: one every member of the org reads.
- `members`: any other, read by the members its grants name.

Read with no audience, the label is the namespace's, never the reader's: two readers of
one namespace in its org see the same label, and namespaces a reader cannot see never
change it. A lookup that fails labels every namespace it looks up `unknown`, never a
wider audience, and the read is served. Every input is read from a cache (the directory's
restricted set and repository snapshot, the grant maps, the collection tree, the org's
label settings), so a label makes no statement of its own; a cache that lapsed is renewed
as for any read. The reply's namespaces are tested against each audience's collection
reach (`reach.audience_reads`), which skips the walk over every repository branch the
org-wide set makes. Within one request a namespace keeps its first label, under private
work too: every task of the request shares its lookups
(`request_work.audience_label_lookups`), and one in flight is awaited, not made again,
unless the block that started it (`looking_up`) ended first.

Under a named audience the gate serves a namespace only when the audience reads it, but
for a bot's working namespace (below), so a label the namespace's grants decide
(`members`, `labelled`, `restricted:<namespace>`) reads as that audience (`refine`):
`group:<id>` or `user:<person>` as the request spelled it, `internal` for everyone,
`public` for the public. That names only the audience the answer already echoes, and only
for a namespace of the request's org the gate read for the audience: every one under an
audience that narrows nothing (`Reach.narrowed`: the person the caller reads as by the
person's own token, a delegation or a strict trusted caller, never by attribution), and
under one that narrows, one the audience reads (a shadow by its target). A bot's runs for
a person, and its own reads, read its working namespace under an audience that does not
read it, which only the namespace's label admits (docs/architecture/labels.md, "Working
for"), so it keeps `labelled` there. `public` and `internal` already say who reads;
`personal`, `item_access` and `unknown` stay as they are, since a narrowed read leaves
such items out and one that arrives must stay refusable. The one exception is a bot's read
under a group its bindings name, which serves the per-item copies every member may read:
they keep `item_access`, and a caller that checks the served labels again watches which
items were served from a copy the read admitted (`watch_admitted_items`).

A namespace another org holds, such as a tracker a code scope names, never reads as the
audience, which was resolved in the request's org, and with an audience or without one
its `internal` reads `members`: the members of that org are no audience of the
request's org, inside which a client posts `internal` to any audience.

A refined `labelled` reads as the audience the gate read its target for, not as every
namespace of its rows' label, which only the read checked. A caller that checks the
served labels again watches which namespaces read so (`watch_refined_labelled`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Collection, Iterable, Iterator
from contextvars import ContextVar
from typing import Final, NamedTuple

from server.auth import namespace_labels, reach, sharing
from server.auth.directory import code_entries_once, directory
from server.core import naming, request_work
from server.core.background import gather_or_cancel
from server.core.error_summary import error_summary
from server.core.ifc import (
    DEFAULT_LABEL,
    INTERNAL,
    ITEM_ACCESS,
    LABELLED,
    PERSONAL,
    PUBLIC,
    RESTRICTED_PREFIX,
    UNKNOWN,
)
from server.core.logging_config import log_value
from server.observability import degradations

log = logging.getLogger(__name__)

_PUBLIC: Final = reach.Audience("public")
_EVERYONE: Final = reach.Audience("everyone")
# The labels whose readers grants decide, which a narrowed read checks against the
# audience before it serves the item; `restricted:<namespace>` is one too.
_GRANT_DECIDED: Final = frozenset({DEFAULT_LABEL, LABELLED})
# The label an item served for an audience of a kind that names no one carries.
_KIND_TARGETS: Final[dict[str, str | None]] = {
    "self": None,
    "everyone": INTERNAL,
    "public": PUBLIC,
}


class _AdmittedItems(NamedTuple):
    """The per-item copies a watched request admitted for its group audience, each by the
    mirror row that stores it, and the items of its reply served from them and from any
    other row, each by the namespace and the ref the reply's label names it by."""

    copies: set[tuple[str, str]]
    served: set[tuple[str, str]]
    others: set[tuple[str, str]]


# The namespaces whose `labelled` label a request made inside `watch_refined_labelled`
# refined for its audience; None outside a watch.
_refined_labelled: ContextVar[set[str] | None] = ContextVar("loom_refined_labelled", default=None)
# What a request made inside `watch_admitted_items` admitted and served for its audience;
# None outside a watch.
_admitted_items: ContextVar[_AdmittedItems | None] = ContextVar("loom_admitted_items", default=None)


class _Lookup(NamedTuple):
    """What one lookup gave: the label of each namespace it was asked about, and why it
    failed ('' when it did not)."""

    labels: dict[str, str]
    failure: str = ""


def audience_target(audience: reach.Audience) -> str | None:
    """The label of an item served for `audience`: `public`, `internal` for everyone, and
    for a group or a person the spelling the request sent (`Audience.echo`), which the
    client compares with the audience it sent; None for the caller alone. Never the login
    handle a person audience resolves to, which no answer names."""
    return _KIND_TARGETS.get(audience.kind, audience.echo())


def refine(label: str, audience: reach.Audience) -> str:
    """`label` under the request's `audience`: a label the namespace's grants decide reads
    as the audience; every other label, and every label for the caller alone, as it is."""
    target = audience_target(audience)
    if target is not None and (label in _GRANT_DECIDED or label.startswith(RESTRICTED_PREFIX)):
        return target
    return label


def row_label(label: str, user_id: str) -> str:
    """The label of a row stored under `label`'s namespace: `personal` for a row kept for
    one user, whatever the namespace declares or the audience it was served for."""
    return label if user_id in naming.ANONYMOUS_IDS else PERSONAL


@contextlib.contextmanager
def watch_refined_labelled() -> Iterator[set[str]]:
    """The namespaces whose `labelled` label the requests made inside read as their
    audience (`refine`): a derived shadow's target, as a reply names its rows, or a
    namespace whose settings carry a default label. For a caller that checks the served
    labels again, as an assistant answer's tool results are: such a label names the
    audience, not every namespace of the rows' label."""
    seen: set[str] = set()
    token = _refined_labelled.set(seen)
    try:
        yield seen
    finally:
        _refined_labelled.reset(token)


def note_refined_labelled(targets: Iterable[str]) -> None:
    """Note `targets`, namespaces whose `labelled` label a read refined for its audience,
    for the caller watching (`watch_refined_labelled`); nothing outside a watch."""
    if (seen := _refined_labelled.get()) is not None:
        seen.update(targets)


@contextlib.contextmanager
def watch_admitted_items() -> Iterator[set[tuple[str, str]]]:
    """The items the requests made inside served from a per-item copy they admitted for
    their group audience, by the copy's own list for every member
    (`source_access.ReadPlan`): each as (namespace, ref), as the reply's label names it
    (`ifc.ResultItemLabel`). For the same caller as `watch_refined_labelled`: any other
    `item_access` item was not read for the audience."""
    seen = _AdmittedItems(set(), set(), set())
    token = _admitted_items.set(seen)
    try:
        yield seen.served
    finally:
        _admitted_items.reset(token)


def note_admitted_copy(stored: tuple[str, str]) -> None:
    """Note a per-item copy a read admitted for its group audience, by the namespace and
    address that store it, for the caller watching (`watch_admitted_items`); nothing outside
    a watch. A copy the reply leaves out is no item of it (`note_labelled_item`)."""
    if (seen := _admitted_items.get()) is not None:
        seen.copies.add(stored)


def note_labelled_item(stored: tuple[str, str], namespace: str, ref: str) -> None:
    """Note the item a reply serves from the row `stored`, under the `namespace` and `ref`
    it names, when that row is a copy the request admitted (`note_admitted_copy`). Two
    copies of one address in a namespace share a name: one served from any other row takes
    the name off."""
    if (seen := _admitted_items.get()) is None:
        return
    named = (namespace, ref)
    if stored not in seen.copies:
        seen.others.add(named)
        seen.served.discard(named)
    elif named not in seen.others:
        seen.served.add(named)


def _noted(labels: dict[str, str], refined: dict[str, str]) -> dict[str, str]:
    """`refined`, the refinement of `labels`, once the target of each namespace it read
    `labelled` as the audience is noted (`note_refined_labelled`)."""
    note_refined_labelled(
        naming.target_of(ns)
        for ns, label in labels.items()
        if label == LABELLED and refined[ns] != LABELLED
    )
    return refined


async def audience_labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
    """The audience label of each of `namespaces` in `org` as the bound request reads
    them (`_refined`): one restricted set, one lookup per audience kind and the org's
    label settings for all of them, each cached. A namespace the request labelled keeps
    that label, as one request reads for one audience, and one a task of the request is
    labelling waits for that lookup."""
    out, failures = await _looked_up(org, set(namespaces))
    # Each answer that serves an `unknown` label notes it, a later one served from the
    # request's lookups too: an answer discarded with its notes takes none of them along.
    for failure in failures:
        degradations.partial("audience_label", "labels_unknown", failure)
    return await _refined(org, out)


async def _refined(org: str, labels: dict[str, str]) -> dict[str, str]:
    """`labels`, of namespaces in `org`, as the bound request reads them: another org's
    `internal` as `members`, and in the request's org a grant-decided label as the
    audience where the gate admitted its namespace (module docstring)."""
    bound = reach.current()
    if not labels or bound is None:
        return labels
    if bound.org != org:
        return {ns: DEFAULT_LABEL if label == INTERNAL else label for ns, label in labels.items()}
    audience = bound.audience
    if audience_target(audience) is None:
        return labels
    if not bound.narrowed:
        return _noted(labels, {ns: refine(label, audience) for ns, label in labels.items()})
    targets = {ns: naming.target_of(ns) for ns in labels}
    admitted = await reach.audience_allows(org, frozenset(targets.values()), audience)
    return _noted(
        labels,
        {
            ns: refine(label, audience) if targets[ns] in admitted else label
            for ns, label in labels.items()
        },
    )


async def audience_label(org: str, namespace: str) -> str:
    """The audience label of `namespace` in `org` (`audience_labels`)."""
    return (await audience_labels(org, (namespace,)))[namespace]


async def look_up(org: str, namespaces: Iterable[str]) -> None:
    """Look up the labels of `namespaces` in one lookup, ahead of reads that each label
    one of them and are answered from it. It notes nothing: only an answer that serves an
    `unknown` label notes it."""
    await _looked_up(org, set(namespaces))


@contextlib.contextmanager
def looking_up(org: str, namespaces: Iterable[str]) -> Iterator[None]:
    """Start a lookup of those of `namespaces` the request holds no lookup of, for the
    block, so its reads overlap the block's; a label served from it can be older by the
    block's length. If the lookup it started still runs when the block ends, it is cancelled
    and dropped, and a task of the request still awaiting it is cancelled with it. Outside a
    request nothing starts."""
    lookups = request_work.audience_label_lookups()
    lookup = _start(lookups, org, set(namespaces)) if request_work.bound() else None
    try:
        yield
    finally:
        if lookup is not None and not lookup.done():
            lookup.cancel()
            for key in [key for key, held in lookups.items() if held is lookup]:
                del lookups[key]


def _start(
    lookups: dict[tuple[str, str], asyncio.Future[_Lookup]], org: str, asked: Iterable[str]
) -> asyncio.Future[_Lookup] | None:
    """One lookup for those of `asked` the request's `lookups` hold none of, kept there;
    None when they hold every one. Only `looking_up` cancels one."""
    missing = [ns for ns in asked if (org, ns) not in lookups]
    if not missing:
        return None
    lookup = asyncio.ensure_future(_labels(org, missing))
    lookups.update(dict.fromkeys([(org, ns) for ns in missing], lookup))
    return lookup


async def _looked_up(org: str, asked: set[str]) -> tuple[dict[str, str], set[str]]:
    """The label of each of `asked` and why a lookup failed, from the request's lookups;
    one lookup for those it holds none of."""
    lookups: dict[tuple[str, str], asyncio.Future[_Lookup]] = request_work.audience_label_lookups()
    _start(lookups, org, asked)
    # Each lookup awaited once, however many of `asked` it labels, and shielded: a caller
    # cancelled while awaiting one leaves it running for the request's other reads.
    done = {f: await asyncio.shield(f) for f in {lookups[(org, ns)] for ns in asked}}
    out = {ns: done[lookups[(org, ns)]].labels[ns] for ns in asked}
    return out, {found.failure for found in done.values() if found.failure}


async def _labels(org: str, namespaces: Collection[str]) -> _Lookup:
    try:
        places = directory()
        restricted = await places.restricted_set(org)
        # Read together: both share one load of the tree, the public principal's map and the
        # repositories' grants; everyone's also reads the everyone principal's map.
        public, everyone = await gather_or_cancel(
            reach.audience_reads(org, namespaces, _PUBLIC),
            reach.audience_reads(org, namespaces, _EVERYONE),
        )
        # Those whose settings carry a default label, from the org's cached settings
        # alone: no incarnation is read.
        held = await namespace_labels.labelled_names(org)
    except Exception as e:  # noqa: BLE001 — an unread label is unknown, never a wider audience, and never fails the read
        log.warning("audience labels in %s not read: %s", log_value(org), error_summary(e))
        return _Lookup(dict.fromkeys(namespaces, UNKNOWN), error_summary(e))
    labels: dict[str, str] = {}
    # Each namespace's classification reads the configured code entries: derive them once.
    with code_entries_once():
        for ns in namespaces:
            if naming.is_shadow(ns) or ns in held:
                labels[ns] = LABELLED
            elif naming.is_mirror_name(ns):
                labels[ns] = ITEM_ACCESS
            elif ns in restricted or places.config_classification(org, ns) == "restricted":
                labels[ns] = RESTRICTED_PREFIX + ns
            elif sharing.is_personal(ns):
                labels[ns] = PERSONAL
            elif ns in public:
                labels[ns] = PUBLIC
            elif ns in everyone:
                labels[ns] = INTERNAL
            else:
                labels[ns] = DEFAULT_LABEL
    return _Lookup(labels)


__all__ = [
    "audience_label",
    "audience_labels",
    "audience_target",
    "look_up",
    "looking_up",
    "note_admitted_copy",
    "note_labelled_item",
    "note_refined_labelled",
    "refine",
    "row_label",
    "watch_admitted_items",
    "watch_refined_labelled",
]
