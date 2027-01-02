"""An erasure's `failure_reason` as a requester reads it.

The saga writes `<step>: <Kind>`, `<step>: <CODE>: <message>`, a bare `<Kind>` or
`<CODE>: <message>` outside a step, a residue failure with its counts, or
NONCURRENT_UNEXPIRED_REASON when the only residue is noncurrent versions; recovery
writes `max_attempts (N) exceeded`, then `; last: <reason>`; `loom reconcile` writes
REPLAY_PENDING_REASON while it replays an erasure after a restore, and over the row of
one it holds back for a legal hold. A build from before the error kind rule stored the
driver's text after the kind, and that text can carry a statement or a server address,
so a reason is cut to these shapes wherever it is read.

Pure and I/O-free.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Final

from server.code.domain.audit_names import NAMING_OPS, scoped_audit_subject
from server.core.audit_label import without_items, without_labels
from server.core.errors import stored_caller_text
from server.identity.domain.label_settings_audit import CHANGED_EVENT as LABEL_SETTINGS_EVENT
from server.identity.domain.label_settings_audit import scoped_label_subject
from server.knowledge.domain import removals
from server.knowledge.domain.legal_holds import AUDIT_EVENTS as HOLD_EVENTS
from server.knowledge.domain.legal_holds import audit_subject as hold_audit_subject
from server.knowledge.domain.served_counts import AUDIT_EVENTS as SOURCE_COUNT_EVENTS
from server.knowledge.domain.served_counts import (
    LABELS_FIELD,
    NO_COUNTS,
    AuditCounts,
    listed_served,
)
from server.knowledge.domain.served_counts import audit_subject as source_audit_subject
from server.memory.domain.audit_naming import NAMING_EVENTS, scoped_naming_subject
from server.memory.domain.copy_rules import (
    RUN_EVENT,
    SOURCE_NAMING_EVENTS,
    scoped_run_subject,
    unnamed_source,
)

# The failure_reason prefix of the recovery worker's terminal row: a saga at
# its attempts budget whose row does not start with it was never abandoned.
ABANDONED_REASON_PREFIX = "max_attempts ("
# The failure_reason of a ClickHouse row `loom reconcile` writes before it replays a
# completed erasure (`server.erasure.app.replay`): the recovery worker never resumes it,
# since the reconcile owns it and a resumed saga's census would count the user's writes
# made after the erasure. A completed run replaces it; one that failed leaves it. The
# reconcile also writes it over the restored row of an erasure it holds back for a legal
# hold its journal replay did not make again (`ledger.leave_to_reconcile`), and on the
# row it writes for a user or namespace erasure held back that the ledger holds no row
# of (`replay.leave_waiting`), which a run after the hold is placed again replays or
# requeues, or a later erasure of the same scope ends when it completes
# (`ledger.end_waits`).
REPLAY_PENDING_REASON = "replay after a restore pending: run loom reconcile again"
# The failure_reason of a namespace erasure whose only residue is the erased originals'
# noncurrent versions in a versioned document bucket that no lifecycle rule expires: no
# step can delete them, so the saga fails until an operator adds the rule.
NONCURRENT_UNEXPIRED_REASON = (
    "Erased originals stay as earlier versions in the document bucket, which has no "
    "noncurrent-version expiry. An operator adds one (loom doctor names it on its "
    "document_bucket_lifecycle line); the next recovery pass then completes this erasure, "
    "or `loom erasure-re-verify --id <this erasure's id> --resume` does once recovery has "
    "stopped retrying it."
)
# The reasons kept whole wherever they are read, alone or as an abandoned saga's last.
_WHOLE_REASONS = frozenset({REPLAY_PENDING_REASON, NONCURRENT_UNEXPIRED_REASON})
# A speaker saga's run that stopped before its budget ran out: the recovery worker
# resumes the row at its next pass, whatever its age.
SPEAKER_HANDED_OFF = "speaker run handed off; the next erasure_recovery pass resumes it"
# What separates an abandoned saga's head from the last reason it failed with.
LAST_REASON_SEP = "; last: "

_RESIDUE_KIND = "ErasureResidueError"
# What a reader gets for a stored reason in none of the shapes: its text is not shown.
UNSHOWN_REASON = "the saga failed; the error is in the server log"


def caller_reason(reason: str) -> str:
    """`reason` cut to the shapes the module docstring names; a reason in none of
    them reads as empty, and an abandoned saga's head is kept whole."""
    if reason in _WHOLE_REASONS:
        return reason
    if reason.startswith(ABANDONED_REASON_PREFIX):
        head, _, last = reason.partition(LAST_REASON_SEP)
        last = _one_reason(last)
        return f"{head}{LAST_REASON_SEP}{last}" if last else head
    return _one_reason(reason)


def shown_reason(reason: str) -> str:
    """`caller_reason` for a reader: a reason it cuts to nothing reads as
    UNSHOWN_REASON, so a failed saga never shows an empty reason."""
    return caller_reason(reason) or (UNSHOWN_REASON if reason else "")


def uncounted_reason(reason: str) -> str:
    """`reason` without the counts a residue failure writes after its kind, alone or as an
    abandoned saga's last reason: `<step>: ErasureResidueError`. Any other reason is
    returned as it is."""
    if reason.startswith(ABANDONED_REASON_PREFIX):
        head, sep, last = reason.partition(LAST_REASON_SEP)
        return f"{head}{sep}{_uncounted_one(last)}"
    return _uncounted_one(reason)


def _uncounted_one(reason: str) -> str:
    step, _, rest = reason.partition(": ")
    return f"{step}: {_RESIDUE_KIND}" if rest.startswith(f"{_RESIDUE_KIND}: ") else reason


# The subject field of each audit event that carries an erasure's failure reason. A
# build before the error-kind rule wrote the driver's text there.
_REASON_FIELDS = {"erasure.failed": "error", "erasure.abandoned": "last_error"}
# The audit events whose subject carries counts of rows not every reader is served: a
# completed saga's steps' rows, census and stores reached, a failed or abandoned one's
# residue, and a source purge's receipt, which counts the source's copies at every home.
# The recovery worker's row of a completed speaker erasure whose decisions in the derived
# shadow it judged again (`speaker_saga.judge_shadow`), filed under `-` with the erasure's
# id: how many it purged, kept and recorded outside the reach, counts of rows not every
# reader is served, and nothing else of them.
SHADOW_JUDGED_EVENT: Final = "erasure.shadow_judged"
SHADOW_JUDGED_COUNTS: Final = ("decisions_purged", "decisions_kept", "decisions_outside")
_COUNTED_EVENTS = frozenset(
    {"erasure.completed", *_REASON_FIELDS, removals.COPIES_PURGED, SHADOW_JUDGED_EVENT}
)
# The audit events whose subject `caller_audit_subject` may answer otherwise than as
# stored, beside the labels and cited documents it takes off any subject: every other
# event's subject is served byte for byte, so its stored length is what a reader is served
# (`compliance.audit_estimate`).
CUT_EVENTS: Final = frozenset(
    {
        *NAMING_OPS,
        *SOURCE_NAMING_EVENTS,
        LABEL_SETTINGS_EVENT,
        *NAMING_EVENTS,
        *HOLD_EVENTS,
        *SOURCE_COUNT_EVENTS,
        removals.DELETE_EVENT,
        *_COUNTED_EVENTS,
    }
)
# The audit events whose counts `caller_audit_subject` serves as `hold_counts` says, judged
# for the namespace the row is filed under (`served_counts.audit_counts_shown`), a delete's
# only where it lists its addresses (`label_counted`).
LABEL_COUNTED_EVENTS: Final = frozenset({*HOLD_EVENTS, *SOURCE_COUNT_EVENTS, removals.DELETE_EVENT})
# Those whose rows name the lapsed removal entries their counts were decided under
# (`served_counts.LABELS_FIELD`), so the decision also gives the reader the entries it holds
# (`audit_counts_shown`'s `labels_for`).
LABELS_NAMED_EVENTS: Final = frozenset({*SOURCE_COUNT_EVENTS, removals.DELETE_EVENT})


def label_counted(event_type: str, subject: str) -> bool:
    """Whether the counts of a row of `event_type` holding `subject` are served by its
    reader's label scope (LABEL_COUNTED_EVENTS): a delete's only where it lists its
    addresses (`removals.lists_addresses`). A person's delete names one address and counts
    nothing, so it is served as stored whatever the scope, and a page that holds no other
    such row asks the label state nothing."""
    if event_type != removals.DELETE_EVENT:
        return event_type in LABEL_COUNTED_EVENTS
    try:
        parsed = json.loads(subject)
    except ValueError:
        return False
    return isinstance(parsed, dict) and removals.lists_addresses(parsed)


def caller_audit_subject(
    event_type: str,
    subject: str,
    *,
    org: str,
    readable_names: frozenset[str] = frozenset(),
    listed_namespaces: frozenset[str] = frozenset(),
    names_admins: bool = False,
    counted_sources: frozenset[str] = frozenset(),
    withhold_items: bool = False,
    reads_counts: bool = False,
    hold_counts: AuditCounts = NO_COUNTS,
) -> str:
    """An audit row's subject as `audit.list`, `erasure.export` and a snapshot's audit
    tail return it: without the labels of the rows it names (`audit_label.without_labels`;
    each reader serves only the rows whose labels the caller's scope admits), with
    `withhold_items` without the documents a write cited (`audit_label.without_items`),
    for a subject that leaves the server in a file no per-item check reads, an erasure's
    failure reason cut by `shown_reason`, a copy's subject by who reads its source, a
    label settings change's by which namespaces of its default label the caller reads, a
    document move's, a declassification's, a restore's and a procedure fork's by which of
    the namespaces it names the caller reads, a repository group edit's and a trunk
    access change's by which of the namespaces it names `code.repos` lists to the caller,
    any other subject as stored. `org` is the org of the row.

    `names_admins` says the caller administers the namespace the row is filed under
    (`restricted_access.administered_namespaces`): a label settings change's subject
    names the admins who lose the namespace only then, and counts them for any other
    caller (`scoped_label_subject`).

    A copy rule run's subject counts the memories of the rule's source namespace, and
    it, a rule save's and a copy's (`memory.copy_to`, `memory.cross_promote`) name that
    namespace in `from_namespace` (`SOURCE_NAMING_EVENTS`). A save's or a copy's is
    answered as stored, byte for byte, when its source is in `readable_names`, the
    namespaces the caller reads among those the answer's rows name, or when it names
    none; a run's when its source is in `counted_sources` too, the sources whose counts
    the caller is served (`copy_rule_audit.counted_sources`). Otherwise the fields that
    name the source are blank (`unnamed_source`) and a run's counts are withheld
    (`scoped_run_subject`); a run subject that is not a JSON object is withheld whole,
    since its source cannot be read from it. A label settings change's subject names in
    its default label, before and after, only the namespaces in `readable_names` and
    counts the others beside each list, and with a name left out carries the hash that
    confirmed the change as its length alone (`scoped_label_subject`). A document move's
    subject names the namespace at the move's other end, and a declassification's the
    label namespaces it dropped, only when they are in `readable_names`: the one name is
    blank otherwise, and the list keeps the names the caller reads and counts the
    others, as a label settings change's does (`scoped_naming_subject`). A restore's
    subject names the namespace its snapshot was taken from, and a procedure fork's the
    namespace of the original, by the same rule when that namespace is of `org`; one of
    another org is blank, with the org, for every caller. The subject of a sign-in, an
    account link, a password link or a token mint lists the namespaces the account or
    the token holds, and a bot's consent's the namespaces it covers: it keeps those in
    `readable_names`, which for these rows are the ones the caller's read of the whole
    org shows, and counts the others (`audit_naming.Naming.org_read`). A group edit's
    subject, and a trunk access change's, names only the namespaces in
    `listed_namespaces` and counts the others (`scoped_audit_subject`).

    An erasure's `erasure.completed`, `erasure.failed` and `erasure.abandoned` subjects
    keep its counts only for a caller who `reads_counts`, one with no principal (auth off,
    a host command) whose read is not narrowed to an audience, from whom no row is hidden
    (`context.reads_every_copy`), and a completed saga's also for a caller with one where
    its scope keeps them (`receipts.counts_withheld`). For any other the subject is cut as
    its receipt is (`receipts.uncounted`): no step's rows, census, rows or residue of a
    store reached, residue count or residue failure counts. A failed or an abandoned
    saga's subject names no scope, so a caller with a principal reads it without them
    whatever the scope. A source purge's receipt (`knowledge.source.copies_purged`) keeps
    its counts and the holds that defer its copies only for a caller who `reads_counts`
    too, and is cut for any other (`removals.uncounted_receipt`), and so does the recovery
    worker's `erasure.shadow_judged` row (`SHADOW_JUDGED_COUNTS`).

    A hold op's `knowledge.legal_hold.place`, `update` and `release` subjects record their
    counts whole, over every document they cover, whoever sent the op. They keep the
    counts `hold_counts` serves the caller, judged for the namespace the row is filed under
    (`served_counts.audit_counts_shown`), and say `counts_withheld` beside the others,
    which read null (`legal_holds.audit_subject`). A source removal's, a retention change's
    and an exclusion rule's subjects (`served_counts.AUDIT_EVENTS`) record their counts
    whole too, with the lapsed removal entries they were decided under, and keep them where
    `hold_counts` serves the counts over the namespace's documents and holds every entry
    the row names; otherwise each reads null beside `counts_withheld`, without those
    entries (`served_counts.audit_subject`). A delete's `knowledge.delete` subject that
    lists its addresses, a retirement page's or a released hold's, counts and names every
    copy retired, one stored under a removal entry the caller does not hold included. It
    keeps its count and keyed hashes where `hold_counts` serves the counts over the
    namespace's documents and, where it names the lapsed removal entries of its namespace
    when it was written, holds every one (`served_counts.listed_served`); otherwise it
    reads `documents` null with neither list nor the entries (`removals.uncounted_delete`).
    Each default withholds."""
    subject = without_labels(subject)
    if withhold_items:
        subject = without_items(subject)
    if event_type not in CUT_EVENTS:
        return subject
    if event_type in NAMING_OPS:
        return scoped_audit_subject(event_type, subject, listed_namespaces)
    if event_type in SOURCE_NAMING_EVENTS:
        return _copy_subject(event_type, subject, readable_names, counted_sources)
    if event_type == LABEL_SETTINGS_EVENT:
        return scoped_label_subject(subject, readable_names, admins=names_admins)
    if event_type in NAMING_EVENTS:
        return scoped_naming_subject(event_type, subject, readable_names, org)
    if event_type in HOLD_EVENTS:
        return _label_counted_subject(event_type, subject, hold_counts, hold_audit_subject)
    if event_type in SOURCE_COUNT_EVENTS:
        return _label_counted_subject(event_type, subject, hold_counts, source_audit_subject)
    if event_type == removals.DELETE_EVENT:
        return _delete_subject(subject, hold_counts)
    try:
        parsed = json.loads(subject)
    except ValueError:
        return subject
    if not isinstance(parsed, dict):
        return subject
    cut = _counted_subject(event_type, parsed, reads_counts=reads_counts)
    field = _REASON_FIELDS.get(event_type)
    if field is not None and isinstance(cut.get(field), str):
        cut = {**cut, field: shown_reason(cut[field])}
    return subject if cut == parsed else json.dumps(cut, sort_keys=True)


def _counted_subject(
    event_type: str, parsed: dict[str, Any], *, reads_counts: bool
) -> dict[str, Any]:
    """An erasure audit row's or a source purge receipt's subject with its counts for a
    caller who `reads_counts`, or where a completed saga's scope keeps them for a caller
    with a principal; without them otherwise (`caller_audit_subject`)."""
    from server.erasure.domain import receipts  # it imports this module

    if event_type == removals.COPIES_PURGED:
        return parsed if reads_counts else removals.uncounted_receipt(parsed)
    if event_type == SHADOW_JUDGED_EVENT:
        if reads_counts:
            return parsed
        kept = {k: v for k, v in parsed.items() if k not in SHADOW_JUDGED_COUNTS}
        return {**kept, "counts_withheld": True}
    if event_type == "erasure.completed":
        scope_type = str(parsed.get("scope_type") or "")
        withheld = receipts.counts_withheld(scope_type, caller=not reads_counts)
    else:
        withheld = not reads_counts
    return receipts.uncounted(parsed) if withheld else parsed


def _label_counted_subject(
    event_type: str,
    subject: str,
    shown: AuditCounts,
    cut: Callable[[str, Mapping[str, Any], AuditCounts], dict[str, Any]],
) -> str:
    """`caller_audit_subject` of a hold op's or a source op's row, as `cut` serves its
    counts to a reader `shown` them. One that is no JSON object, which no builder writes,
    is withheld whole: its counts cannot be told from the rest."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return json.dumps({"counts_withheld": True})
    answered = cut(event_type, parsed, shown)
    return subject if answered == parsed else json.dumps(answered, sort_keys=True)


def _delete_subject(subject: str, shown: AuditCounts) -> str:
    """`caller_audit_subject` of a delete's row: one that lists its addresses as stored to
    a reader `shown` its counts (`served_counts.listed_served`), else without its count,
    hashes and removal entries (`removals.uncounted_delete`); any other as stored. One that
    is no JSON object, which no builder writes, is withheld whole to every reader: its
    count cannot be told from the rest, and it names no entry to judge."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return json.dumps({"documents": None})
    if not removals.lists_addresses(parsed) or listed_served(parsed, shown):
        return subject
    return json.dumps(removals.uncounted_delete(parsed), sort_keys=True)


def kept_as_stored(stored: str, answered: str, *, event_type: str = "") -> str:
    """The part of an answered subject (`caller_audit_subject`) of a row of `event_type`
    that its stored row holds at the same place, a line each: the name of every field the
    stored object has, the values the answer did not change and, of a list, the items the
    stored list holds. A subject answered as stored is itself; one that is no JSON object
    and is answered otherwise keeps nothing. The keyed hashes of the lapsed removal entries
    a source op's or a delete's row names (`served_counts.LABELS_FIELD`) are never part of
    it.

    A user's `erasure.export` matches a user id against this text, so neither a word only
    the answer holds (`withheld` for a run's counts, a count of the names left out) nor a
    name only the stored row holds matches one, and neither do the hashes of
    `LABELS_FIELD`, up to a thousand keyed hashes a row holds whatever user it names, whose
    hex text a user id of hex characters alone would match. A line is JSON text, which
    holds no raw line break, so no id matches across two of them."""
    hashed = event_type in LABELS_NAMED_EVENTS
    if answered == stored and not hashed:
        return answered
    try:
        was, now = json.loads(stored), json.loads(answered)
    except ValueError:
        return answered if answered == stored else ""
    if not (isinstance(was, dict) and isinstance(now, dict)):
        return answered if answered == stored else ""
    if hashed:
        was.pop(LABELS_FIELD, None)
        now.pop(LABELS_FIELD, None)
    return "\n".join(_kept(was, now))


def _kept(was: Any, now: Any) -> Iterator[str]:
    """`kept_as_stored`'s lines of `now`, an answered value, beside `was`, the stored one."""
    if isinstance(was, dict) and isinstance(now, dict):
        for name, value in now.items():
            if name in was:
                yield json.dumps(name)
                yield from _kept(was[name], value)
    elif isinstance(was, list) and isinstance(now, list):
        yield from (json.dumps(item, sort_keys=True) for item in now if item in was)
    elif now == was:
        yield json.dumps(now, sort_keys=True)


def _copy_subject(
    event_type: str, subject: str, readable_names: frozenset[str], counted: frozenset[str]
) -> str:
    """`caller_audit_subject` of a row of `SOURCE_NAMING_EVENTS`."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return (
            json.dumps(scoped_run_subject({}), sort_keys=True)
            if event_type == RUN_EVENT
            else subject
        )
    source = parsed.get("from_namespace")
    if source in ("", None) and event_type != RUN_EVENT:
        return subject
    shown = readable_names & counted if event_type == RUN_EVENT else readable_names
    if isinstance(source, str) and source in shown:
        return subject
    if event_type == RUN_EVENT:
        parsed = scoped_run_subject(parsed)
    return json.dumps(unnamed_source(parsed), sort_keys=True)


def _one_reason(reason: str) -> str:
    if reason in _WHOLE_REASONS:
        return reason
    step, _, rest = reason.partition(": ")
    if not ("." in step and all(part.isidentifier() for part in step.split("."))):
        step, rest = "", reason
    if step and rest.startswith(f"{_RESIDUE_KIND}: "):
        return reason
    error = stored_caller_text(rest)
    return f"{step}: {error}" if step and error else step or error


__all__ = [
    "ABANDONED_REASON_PREFIX",
    "CUT_EVENTS",
    "LABEL_COUNTED_EVENTS",
    "LABELS_NAMED_EVENTS",
    "LAST_REASON_SEP",
    "NONCURRENT_UNEXPIRED_REASON",
    "REPLAY_PENDING_REASON",
    "SHADOW_JUDGED_COUNTS",
    "SHADOW_JUDGED_EVENT",
    "SPEAKER_HANDED_OFF",
    "UNSHOWN_REASON",
    "caller_audit_subject",
    "caller_reason",
    "kept_as_stored",
    "label_counted",
    "shown_reason",
    "uncounted_reason",
]
