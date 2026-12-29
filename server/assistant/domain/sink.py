"""Which tool results an answer going beyond its asker may hand its model: a result is
withheld whole when it serves an item the answer's destination may not read, or when it
answers content without echoing the destination it was read for.

An item's audience label (`server.core.ifc`, the tool result's `_meta.ifc`) decides by a
closed order. `public` reaches anyone and `internal` any member of the org. A label a read
for the destination gives a namespace the destination reads (its target: `group:<id>` or
`user:<person>` as the answer's token spells it) reaches it, but for a namespace the read
refined from `labelled`, which reads `labelled` here. `members` and
`restricted:<namespace>` reach a group or a person only when the destination reads the
namespace, which the app layer asks. An `item_access` item reaches a group only when the
read served it from a per-item copy it admitted for the group. `personal`, `labelled` and
`unknown` never reach a shared destination, nor does a label this build does not know: a
labelled row's label set is not in `_meta.ifc`, so nothing here can show the destination
reads it. An item a content result serves with no label is admitted: the read was answered
under the token's audience, as the echo shows. Pure
(docs/architecture/security.md#sinks-for-shared-destinations).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Final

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

# The labels no shared destination reads: one person's, a label set's, or one Loom could not
# read.
NARROWER_ALWAYS: Final = frozenset({PERSONAL, LABELLED, UNKNOWN})
# The metric label of a content result withheld whole for its missing echo.
NO_ECHO: Final = "no_echo"
# The metric labels of a label that names a namespace or a principal, by its prefix; any
# other label this build does not know counts as `other`.
_NAMED_KINDS: Final = frozenset({RESTRICTED_PREFIX.rstrip(":"), "group", "user"})
_KNOWN: Final = frozenset({PUBLIC, INTERNAL, DEFAULT_LABEL, ITEM_ACCESS, *NARROWER_ALWAYS})


@dataclass(frozen=True, slots=True)
class Destination:
    """Who an answer goes to beyond its asker: the audience's `kind` (`group`, `user`,
    `everyone` or `public`), the `echo` each content result read for it carries, and the
    `target` label such a read gives a namespace the audience reads."""

    kind: str
    echo: str
    target: str


@dataclass(frozen=True, slots=True)
class SinkCheck:
    """What one tool result holds that its destination may not read: how many items, and
    the metric label of each (`metric_label`). `withheld` above zero replaces the result."""

    withheld: int = 0
    labels: tuple[str, ...] = ()


ADMITTED: Final = SinkCheck()


def label_admits(label: str, destination: Destination) -> bool | None:
    """Whether `destination` reads an item labelled `label`: True or False from the label
    alone, None when the item's namespace decides (`members`, `restricted:<namespace>`
    under a group or a person). `check` decides an `item_access` item before it asks."""
    if not label or label in NARROWER_ALWAYS:
        return False
    if label in (PUBLIC, destination.target):
        return True
    if destination.kind == "public":
        return False
    if label == INTERNAL:
        return True
    if destination.kind == "everyone":
        return False
    if label == DEFAULT_LABEL or label.startswith(RESTRICTED_PREFIX):
        return None
    return False


def pending(ifc: Mapping[str, Any] | None, destination: Destination) -> list[str]:
    """The namespaces of `ifc`'s items whose label leaves the decision to the namespace
    (`label_admits` None), sorted, each once."""
    return sorted(
        {
            str(item.get("namespace") or "")
            for item in _items(ifc)
            if label_admits(str(item.get("audience_label") or ""), destination) is None
        }
    )


def unechoed(echoed: Any, destination: Destination, *, content_op: bool) -> bool:
    """Whether a result that echoed `echoed` was not read for `destination`: a content
    result whose echo is not the destination's, which `check` withholds whole."""
    return content_op and echoed != destination.echo


def check(
    ifc: Mapping[str, Any] | None,
    echoed: Any,
    destination: Destination,
    *,
    content_op: bool,
    allowed: AbstractSet[str] = frozenset(),
    refined: AbstractSet[str] = frozenset(),
    admitted: AbstractSet[tuple[str, str]] = frozenset(),
) -> SinkCheck:
    """What a tool result labelled `ifc` (None for no `_meta.ifc`) that echoed `echoed`
    holds that `destination` may not read. A result not read for the destination
    (`unechoed`) has every item withheld, at least one. Otherwise each labelled item is
    decided by `label_admits`, and an item whose namespace decides is admitted when
    `allowed`, the namespaces of `pending` the destination reads, holds it. An item
    labelled the destination's target in one of `refined`, the namespaces whose `labelled`
    label the read refined for the destination, reads `labelled`; one that names no
    namespace reads so whenever the read refined any. An `item_access` item is admitted to a
    group when `admitted`, the (namespace, ref) of each item the read served from a copy it
    admitted for the group, holds it."""
    items = _items(ifc)
    if unechoed(echoed, destination, content_op=content_op):
        unlabelled = _count(ifc.get("unlabelled")) if isinstance(ifc, Mapping) else 0
        return SinkCheck(max(1, len(items) + unlabelled), (NO_ECHO,))
    labels = []
    for item in items:
        label = str(item.get("audience_label") or "")
        namespace = str(item.get("namespace") or "")
        if label == destination.target and refined and (not namespace or namespace in refined):
            label = LABELLED
        if label == ITEM_ACCESS:
            admits: bool | None = destination.kind == "group" and (
                (namespace, str(item.get("ref") or "")) in admitted
            )
        else:
            admits = label_admits(label, destination)
        if admits is None:
            admits = namespace in allowed
        if not admits:
            labels.append(metric_label(label))
    return SinkCheck(len(labels), tuple(labels)) if labels else ADMITTED


def metric_label(label: str) -> str:
    """`label` as a bounded metric label that names no namespace or principal: a label
    with a prefix as its prefix (`restricted`, `group`, `user`), one this build does not
    know as `other`."""
    if label in _KNOWN:
        return label
    head, colon, _ = label.partition(":")
    return head if colon and head in _NAMED_KINDS else "other"


def _items(ifc: Mapping[str, Any] | None) -> Sequence[Mapping[str, Any]]:
    """The labelled items of a result label; none for no label or a malformed one."""
    items = ifc.get("items") if isinstance(ifc, Mapping) else None
    return [i for i in items if isinstance(i, Mapping)] if isinstance(items, list) else []


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


__all__ = [
    "ADMITTED",
    "NARROWER_ALWAYS",
    "NO_ECHO",
    "Destination",
    "SinkCheck",
    "check",
    "label_admits",
    "metric_label",
    "pending",
    "unechoed",
]
