"""The audience label of a namespace: who the namespace that stores an item declares may
read it, which every document hit and fetch names (`audience_label`).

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

The label is the namespace's, never the reader's: two readers of one namespace see the
same label, and namespaces a reader cannot see never change it. A lookup that fails labels
every namespace of the call `unknown`, never a wider audience, and the read is served.
Every input is read from a cache (the directory's restricted set and repository snapshot,
the grant maps, the collection tree, the org's label settings), so a label makes no
statement of its own; a cache that lapsed is renewed as for any read. The reply's
namespaces are tested against each audience's collection reach (`reach.audience_reads`),
which skips the walk over every repository branch the org-wide set makes. Within one
request a namespace keeps its first label, under private work too: every task of the
request shares its lookups (`request_work.audience_label_lookups`), and one in flight is
awaited, not made again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable
from typing import Final, NamedTuple

from server.auth import namespace_labels, reach, sharing
from server.auth.directory import directory
from server.core import naming, request_work
from server.core.error_summary import error_summary
from server.core.ifc import DEFAULT_LABEL, RESTRICTED_PREFIX, UNKNOWN
from server.core.logging_config import log_value
from server.observability import degradations

log = logging.getLogger(__name__)

_PUBLIC: Final = reach.Audience("public")
_EVERYONE: Final = reach.Audience("everyone")


class _Lookup(NamedTuple):
    """What one lookup gave: the label of each namespace it was asked about, and why it
    failed ('' when it did not)."""

    labels: dict[str, str]
    failure: str = ""


async def audience_labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
    """The audience label of each of `namespaces` in `org`: one restricted set, one
    lookup per audience kind and the org's label settings for all of them, each cached. A
    namespace the request labelled keeps that label, and one a task of the request is
    labelling waits for that lookup."""
    out, failures = await _looked_up(org, set(namespaces))
    # Each answer that serves an `unknown` label notes it, a later one served from the
    # request's lookups too: an answer discarded with its notes takes none of them along.
    for failure in failures:
        degradations.partial("audience_label", "labels_unknown", failure)
    return out


async def audience_label(org: str, namespace: str) -> str:
    """The audience label of `namespace` in `org` (`audience_labels`)."""
    return (await audience_labels(org, (namespace,)))[namespace]


async def look_up(org: str, namespaces: Iterable[str]) -> None:
    """Look up the labels of `namespaces` in one lookup, ahead of reads that each label
    one of them and are answered from it. It notes nothing: only an answer that serves an
    `unknown` label notes it."""
    await _looked_up(org, set(namespaces))


async def _looked_up(org: str, asked: set[str]) -> tuple[dict[str, str], set[str]]:
    """The label of each of `asked` and why a lookup failed, from the request's lookups;
    one lookup for those it holds none of."""
    lookups: dict[tuple[str, str], asyncio.Future[_Lookup]] = request_work.audience_label_lookups()
    if missing := [ns for ns in asked if (org, ns) not in lookups]:
        # A task of its own: a caller cancelled while it runs leaves it to the others.
        lookup = asyncio.ensure_future(_labels(org, missing))
        lookups.update(dict.fromkeys([(org, ns) for ns in missing], lookup))
    # Each lookup awaited once, however many of `asked` it labels.
    done = {f: await asyncio.shield(f) for f in {lookups[(org, ns)] for ns in asked}}
    out = {ns: done[lookups[(org, ns)]].labels[ns] for ns in asked}
    return out, {found.failure for found in done.values() if found.failure}


async def _labels(org: str, namespaces: Collection[str]) -> _Lookup:
    try:
        places = directory()
        restricted = await places.restricted_set(org)
        public = await reach.audience_reads(org, namespaces, _PUBLIC)
        everyone = await reach.audience_reads(org, namespaces, _EVERYONE)
        # Those whose settings carry a default label, from the org's cached settings
        # alone: no incarnation is read.
        held = set(await namespace_labels.hidden_names(org))
    except Exception as e:  # noqa: BLE001 — an unread label is unknown, never a wider audience, and never fails the read
        log.warning("audience labels in %s not read: %s", log_value(org), error_summary(e))
        return _Lookup(dict.fromkeys(namespaces, UNKNOWN), error_summary(e))
    labels: dict[str, str] = {}
    for ns in namespaces:
        if naming.is_shadow(ns) or ns in held:
            labels[ns] = "labelled"
        elif naming.is_mirror_name(ns):
            labels[ns] = "item_access"
        elif ns in restricted or places.config_classification(org, ns) == "restricted":
            labels[ns] = RESTRICTED_PREFIX + ns
        elif sharing.is_personal(ns):
            labels[ns] = "personal"
        elif ns in public:
            labels[ns] = "public"
        elif ns in everyone:
            labels[ns] = "internal"
        else:
            labels[ns] = DEFAULT_LABEL
    return _Lookup(labels)


__all__ = ["audience_label", "audience_labels", "look_up"]
