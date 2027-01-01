"""The counts of a source removal's, a retention change's and an exclusion rule's audit row
as a reader is served them (docs/architecture/labels.md#counts-over-every-document).

Each op counts every copy it deletes, those some reader is not served included: a copy
under a removal and one in the namespace's derived shadow. Its audit row records those
counts whole, whoever sent the op, beside the label state it decided them under
(`LABELS_FIELD`): a keyed hash of each label set the shadow held and of each removal entry
of the namespace whose rule had lapsed. A reader is served the counts where `AuditCounts`
says so (`legal_holds.audit_counts_shown`): its label scope keeps every row of the
namespace and of its shadow now, reads every set the row names and holds every entry it
names. A set whose copies went with the op and that the shadow no longer holds, or an
entry the namespace no longer lists as lapsed, serves the counts to no reader with a
caller.

Pure and I/O-free.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.knowledge.domain.legal_holds import AuditCounts

REMOVE_EVENT: Final = "knowledge.source.remove"
RETENTION_EVENT: Final = "knowledge.source.set_retention"
RULES_EVENT: Final = "knowledge.source.set_rules"
# The subject keys each event records its counts under.
COUNT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    REMOVE_EVENT: ("documents_pending", "documents_on_hold"),
    RETENTION_EVENT: ("documents", "by_type"),
    RULES_EVENT: ("matches", "documents"),
}
AUDIT_EVENTS: Final = frozenset(COUNT_FIELDS)
# The subject key that holds, sorted, the keyed hash of each label set of the namespace's
# shadow and of each lapsed removal entry of the namespace the op's counts were decided
# under; null where the label state could not vouch for them, which serves the counts to
# no reader with a caller.
LABELS_FIELD: Final = "label_hmacs"


def audit_subject(
    event_type: str, subject: Mapping[str, Any], shown: AuditCounts
) -> dict[str, Any]:
    """A source op's stored audit `subject` as a reader `shown` its counts reads it: as
    stored where it is served the counts (`served`), else each count null beside
    `counts_withheld` true and without `LABELS_FIELD`. A subject that records no count (a
    removal that keeps its documents) is as stored."""
    out = dict(subject)
    fields = [key for key in COUNT_FIELDS[event_type] if key in out]
    if not fields or served(out, shown):
        return out
    out.update(dict.fromkeys(fields, None))
    out.pop(LABELS_FIELD, None)
    out["counts_withheld"] = True
    return out


def served(subject: Mapping[str, Any], shown: AuditCounts) -> bool:
    """Whether a reader `shown` its counts is served those of `subject`: where it is served
    the counts over the namespace's documents and `labels`, the label sets it reads and
    the lapsed entries it holds, holds every one the row names; a request with no caller
    reads every one. A row with no `LABELS_FIELD`, written by a build that did not record
    it, goes where a count over the shadow's documents goes (`AuditCounts.erasures`). A
    field that is no list of strings names nothing a reader with a caller can be judged
    on."""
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
