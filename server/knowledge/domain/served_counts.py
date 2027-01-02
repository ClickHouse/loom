"""The counts of a label-counted op's audit row as a reader is served them: a legal hold
op's (docs/architecture/legal-holds.md) and a source removal's, a retention change's and an
exclusion rule's (docs/architecture/labels.md#counts-over-every-document), and the copies a
source's exclusion retired.

Each op counts every document it reaches, those some reader is not served included, and
its audit row records those counts whole, whoever sent the op; an exclusion counts the
copies it retired, which are those its caller's label scope keeps, and some reader may not
be served one of them. A reader is served them where `AuditCounts` says so
(`served_counts.audit_counts_shown`): its label scope keeps every row of the namespace and
of its derived shadow now. A source op counts the source's copies in their home alone,
never in a derived shadow, so a counted copy carries no label set, and one is hidden from
a reader only by a removal entry whose rule lapsed. Its row records a keyed hash of each
removal entry of the namespace whose rule had lapsed when its counts were decided
(`LABELS_FIELD`), and a reader is served them only where it holds every entry the row
names. An entry the namespace no longer lists as lapsed, and a null list, which names an
unknown set of entries, serve the counts to no reader with a caller. The
`knowledge.delete` row of a retirement page and of a released hold names the lapsed
entries of its namespace when it was written the same way, and is judged so
(`listed_served`).

Pure and I/O-free.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final


@dataclass(frozen=True, slots=True)
class AuditCounts:
    """Which counts of a label-counted op's audit row a reader is served: `documents`, the
    counts over the namespace's own documents (a hold placement's `documents`, a hold
    change's `would_run.documents`, a source op's counts), and `erasures`, a hold change's
    `would_run.erasures`, which also counts the derived shadow's waiting documents. A
    source op's row is judged with `labels` too: the keyed hashes of the lapsed removal
    entries of the namespace the reader holds, None for a request with no caller, which
    holds every one (`served`). Each default withholds."""

    documents: bool = False
    erasures: bool = False
    labels: frozenset[str] | None = frozenset()


# A reader served no count of a label-counted op's audit row.
NO_COUNTS: Final = AuditCounts()

REMOVE_EVENT: Final = "knowledge.source.remove"
RETENTION_EVENT: Final = "knowledge.source.set_retention"
RULES_EVENT: Final = "knowledge.source.set_rules"
EXCLUDE_EVENT: Final = "knowledge.source.exclude"
# The subject keys each source event records its counts under. An exclusion's other fields
# name its list's entries, which every reader of the namespace is shown
# (`knowledge.source.inspect`), and what its caller sent; a mirrored source's row, whose
# list no reader is shown, records neither those entries nor `retired`, and an earlier
# build's such row is read without them (`mirrored_exclusion`).
COUNT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    REMOVE_EVENT: ("documents_pending", "documents_on_hold"),
    RETENTION_EVENT: ("documents", "by_type"),
    RULES_EVENT: ("matches", "documents"),
    EXCLUDE_EVENT: ("retired",),
}
AUDIT_EVENTS: Final = frozenset(COUNT_FIELDS)
# The subject key that holds, sorted, the keyed hash of each lapsed removal entry of the
# namespace the op's counts were decided under; null where the label state could not vouch
# for them, which serves the row's counts to no reader with a caller (`served`).
LABELS_FIELD: Final = "label_hmacs"
# The fields of an exclusion row that name its list: the counts of what the call sent and
# retired, and the hashes of the addresses it named, as this build and an earlier one
# write them. A mirrored source's row holds none of them (`mirrored_exclusion`).
EXCLUSION_LIST_FIELDS: Final = (
    "add",
    "remove",
    "retired",
    "address_hmacs",
    "released_hmacs",
    "address_sha256s",
    "released_sha256s",
)


def mirrored_exclusion(subject: Mapping[str, Any]) -> bool:
    """Whether the exclusion row `subject` is one an earlier build wrote for a mirrored
    source, whose list is shown to no reader: it names no `LABELS_FIELD`, which this build
    writes on every row of a source whose list is shown, lists an address (`add` 1 or
    more) and answers a list of no entry (`excluded` 0). Such a build's row of a source
    whose copies live in the namespace answers every entry the list holds, each address
    the call listed among them, so it never has that shape. A row that only let entries
    back in is not told apart: it reads like such a source's row whose list it emptied.
    The document check leaves the same rows out (`insights.store.audit.MIRRORED_EXCLUSION`)."""
    add = subject.get("add")
    return (
        LABELS_FIELD not in subject
        and isinstance(add, int)
        and add >= 1
        and subject.get("excluded") == 0
    )


def audit_subject(
    event_type: str, subject: Mapping[str, Any], shown: AuditCounts
) -> dict[str, Any]:
    """A source op's stored audit `subject` as a reader `shown` its counts reads it: as
    stored where it is served the counts (`served`), else each count null beside
    `counts_withheld` true and without `LABELS_FIELD`. A subject that records no count (a
    removal that keeps its documents) is as stored. An earlier build's exclusion row of a
    mirrored source (`mirrored_exclusion`) is read without its list's fields, by every
    reader, as this build writes such a row."""
    out = dict(subject)
    if event_type == EXCLUDE_EVENT and mirrored_exclusion(out):
        for key in EXCLUSION_LIST_FIELDS:
            out.pop(key, None)
    fields = [key for key in COUNT_FIELDS[event_type] if key in out]
    if not fields or served(out, shown):
        return out
    out.update(dict.fromkeys(fields, None))
    out.pop(LABELS_FIELD, None)
    out["counts_withheld"] = True
    return out


def served(subject: Mapping[str, Any], shown: AuditCounts) -> bool:
    """Whether a reader `shown` its counts is served those of `subject`: where it is served
    the counts over the namespace's documents and `labels`, the lapsed entries it holds,
    holds every one the row names; a request with no caller holds every one. A row with no
    `LABELS_FIELD`, which a build that did not record it wrote, goes where a count over the
    shadow's documents goes (`AuditCounts.erasures`): to no reader with a caller in an org
    that may hold a labelled row. A null field, written where the label state could not
    vouch for the entries (unread or past `LABELS_RECORDED_MAX`, and by an earlier build
    for a request with no caller), names an unknown set of them, and a field that is not a
    list of strings, which no builder writes, names nothing to judge: neither serves a
    reader with a caller, whatever the label state holds now."""
    if not shown.documents:
        return False
    if LABELS_FIELD not in subject:
        return shown.erasures
    if shown.labels is None:
        return True
    recorded = subject[LABELS_FIELD]
    if not (isinstance(recorded, list) and all(isinstance(h, str) for h in recorded)):
        return False
    return shown.labels.issuperset(recorded)


def listed_served(subject: Mapping[str, Any], shown: AuditCounts) -> bool:
    """Whether a reader `shown` its counts is served the count and keyed hashes of a
    `knowledge.delete` subject that lists its addresses, a retirement page's or a released
    hold's: one that holds `LABELS_FIELD` as `served` judges a source op's row, so a reader
    with a caller must hold every entry named and is served no null list, and one an
    earlier build wrote, which holds no such key, where the reader is served the counts
    over the namespace's documents now."""
    if LABELS_FIELD not in subject:
        return shown.documents
    return served(subject, shown)
