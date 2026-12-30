"""Which source namespaces a reader of a copy's audit and ledger rows may be told, and
which of the other namespaces a label settings change's, a document move's or a
declassification's audit row names.

The audit row of `memory.copy_rule.run` is written in the destination namespace and
counts memories of the rule's source namespace, and it, the rows of
`memory.copy_rule.set`, `memory.copy_to` and `memory.cross_promote`, and the ledger
rows of those calls (`loom.agent_events.args`, which keeps a run's answer as
`out_from_namespace`) name that source, as a `skill.fork` and a `procedure.fork` ledger
row name the original's namespace. A reader gets the counts and the name only with the
viewer role on the source (`caller_audit_subject`, `scoped_ledger_row`, which take this
module's answer). The audit row of a label settings change names the namespaces of the
default label it changed, and a reader gets each name by the same check
(`server/identity/domain/label_settings_audit.py`), as it gets the namespace at the
other end of a document move, the label namespaces a declassification dropped, the
namespace a restored snapshot was taken from and the namespace of a forked procedure's
original (`server/memory/domain/audit_naming.py`). The check is made in the org of the
rows: a namespace of another org is answered to no reader and costs no check. The
namespaces an account or a token holds, which the row of a sign-in, an account link, a
password link or a token mint lists, and those a bot's consent covers, are answered by
the caller's read of the whole org in place of a check of each: one row can list every
namespace of the org.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.auth.context import admitted, resolve_org_scope
from server.core import audit_label, label_scope, naming
from server.core.errors import LoomServerError
from server.identity.app.restricted_access import named_namespaces
from server.identity.domain.label_settings_audit import label_namespaces
from server.memory.domain.audit_naming import held_namespaces, other_namespaces
from server.memory.domain.copy_rules import (
    LEDGER_SOURCE_EVENTS,
    LEDGER_SOURCE_FIELDS,
    LEDGER_SOURCE_ORG,
    RUN_EVENT,
    SOURCE_NAMING_EVENTS,
    unnamed_source,
)
from server.observability.event_args import DIGEST_KEY, stored_identifier

log = logging.getLogger(__name__)


def _audit_source(event_type: str, subject: str) -> str:
    """The source namespace a copy's audit row names, "" for any other row."""
    if event_type not in SOURCE_NAMING_EVENTS:
        return ""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return ""
    source = parsed.get("from_namespace") if isinstance(parsed, dict) else None
    return source if isinstance(source, str) else ""


def audit_names(event_type: str, subject: str, org: str) -> set[str]:
    """The namespaces of `org` an audit row of it names that its reader is told only when
    it reads them: a copy's source, the namespaces of the default label a label settings
    change holds before and after (`label_namespaces`), and the namespace at the other
    end of a document move, the label namespaces a declassification dropped, the
    namespace a restored snapshot was taken from or the namespace of a forked
    procedure's original (`other_namespaces`); none for any other row."""
    return {
        _audit_source(event_type, subject),
        *label_namespaces(event_type, subject),
        *other_namespaces(event_type, subject, org),
    } - {""}


def _source_elsewhere(row: Mapping[str, Any], org: str) -> bool:
    """Whether the ledger row of `org` names a source of another org: a copy's or a
    fork's whose arguments hold one in `LEDGER_SOURCE_ORG` that is not `org`. The row
    keeps an identifier up to a bound (`stored_identifier`), so `org` is looked for in
    the form the row keeps it."""
    args = row.get("args")
    if row.get("operation") not in LEDGER_SOURCE_EVENTS or not isinstance(args, Mapping):
        return False
    return args.get(LEDGER_SOURCE_ORG) not in ("", None, stored_identifier(org))


def _ledger_sources(row: Mapping[str, Any], org: str) -> list[str]:
    """The sources of `org` the ledger row names; none for a source of another org."""
    args = row.get("args")
    if row.get("operation") not in LEDGER_SOURCE_EVENTS or not isinstance(args, Mapping):
        return []
    if _source_elsewhere(row, org):
        return []
    named = (args.get(name) for name in LEDGER_SOURCE_FIELDS)
    return [source for source in named if isinstance(source, str) and source]


async def readable_names(
    org: str,
    rows: Iterable[tuple[str, str]],
    *,
    op: str,
    ledger_rows: Iterable[Mapping[str, Any]] = (),
    filed_under: Sequence[str] | None = None,
    notes: bool = True,
) -> frozenset[str]:
    """The namespaces of `org` the caller reads among those the audit rows of `rows`
    name (`audit_names`: a copy's source, a label settings change's label namespaces, a
    document move's other end, a declassification's dropped namespaces, a restored
    snapshot's source, a forked procedure's original) and the sources the copy and fork
    ledger rows of `ledger_rows` name. `rows` are `(event_type, subject)` pairs and
    `ledger_rows` agent_events rows of one read that `op` answers from, all of `org`.

    Each distinct name takes one viewer check (`named_namespaces`), and a namespace the
    caller reads leaves the restricted-access audit row such a read leaves, unless `notes`
    is false: for a check that only decides which rows an answer serves. A check
    that cannot be made leaves its namespace out, so its name and counts are withheld.
    Rows of other events, and a name of another org, cost no check. The namespaces an
    account's, a token's or a consent's row lists as held are answered by the caller's
    read of the whole org instead (`held_names_shown`, which takes `filed_under`),
    resolved once for the rows given."""
    rows = list(rows)
    named = [
        *(name for event, subject in rows for name in audit_names(event, subject, org)),
        *(source for row in ledger_rows for source in _ledger_sources(row, org)),
    ]
    readable = await named_namespaces(org, named, op=op, transport="op", notes=notes)
    return readable | await held_names_shown(org, rows, op=op, filed_under=filed_under)


async def held_names_shown(
    org: str,
    rows: Iterable[tuple[str, str]],
    *,
    op: str,
    filed_under: Sequence[str] | None = None,
) -> frozenset[str]:
    """The namespaces the audit rows of `rows` list as held by an account, a token or a
    consent (`held_namespaces`) that the caller's read of the whole org shows: the scope
    of an `audit.list` that names no namespace (`resolve_org_scope`), which lists each of
    those namespaces' rows to the caller under its name. A caller who reads the org whole
    is shown all but the restricted namespaces and the repositories it does not read, the
    namespaces whose default label the request does not hold and the collections it
    cannot read; any other caller the namespaces its token or grants reach. `rows` are
    `(event_type, subject)` pairs of one read that `op` answers from, all of `org`.

    Each reader of the rows also tells a row the namespace it is filed under: a caller
    is served the row as a reader of that namespace, which the gate admits it on and its
    read of the whole org can leave out, and a token minted on one namespace is filed
    under it and lists it. `filed_under` names that namespace for each row, in the rows'
    order, and the scope is not asked about it for that row; without `filed_under` it is
    asked about every namespace a row lists.

    The scope is resolved once per call, beside any read of it that scoped the rows, and
    the names take one statement that reads no table for each parameter's worth of them
    (`context.admitted`); rows that list no namespace but the one they are filed under
    cost neither. A scope that cannot be read shows none and marks the request, so the
    names are withheld and the answer still goes out."""
    from server.auth.fail_closed import note_answered_unverified

    rows = list(rows)
    filed = [""] * len(rows) if filed_under is None else filed_under
    held = {
        name
        for (event, subject), own in zip(rows, filed, strict=True)
        for name in held_namespaces(event, subject, org)
        if name != own
    }
    if not held:
        return frozenset()
    try:
        return frozenset(await admitted(await resolve_org_scope(org), sorted(held)))
    except LoomServerError as e:
        note_answered_unverified()
        log.warning(
            "%s: the caller's read of the org could not be resolved (%s); the namespaces "
            "an account, a token or a consent holds are withheld",
            op,
            type(e).__name__,
        )
        return frozenset()


async def source_counts_served(
    org: str, rows: Sequence[tuple[str, str]], readable: frozenset[str], *, op: str
) -> list[bool]:
    """For each audit row of `rows`, `(event_type, subject)` pairs of `org` that `op`
    answers, whether the caller is served the counts a copy rule run's row holds over its
    source (`caller_audit_subject`): the source is in `readable` (`readable_names`) and
    the caller's label scope of it admits the entry of every source row the run counted
    that carries a removal (`audit_label.SOURCE_FIELD`). False for any other row, and for
    entries that cannot be read.

    The scope is taken once for each source in `readable` that a run row names, whatever
    the row carries, so the statements the check makes, and what the scope notes on the
    request (`namespace_labels._note_taken`), follow the rows answered and the names the
    caller reads, never whether a run counted a row that carries a removal. No scope is
    taken for a source the caller does not read, which is served none of the counts. A
    scope that cannot be read serves none of its source's counts and marks the request,
    and the rows still go out."""
    from server.auth.fail_closed import note_answered_unverified

    sources = [
        _audit_source(event, subject) if event == RUN_EVENT else "" for event, subject in rows
    ]
    scopes: dict[str, label_scope.LabelScope] = {}
    for source in sorted({s for s in sources if s} & readable):
        try:
            scopes[source] = await label_scope.scope(org, [source])
        except LoomServerError as e:
            note_answered_unverified()
            log.warning(
                "%s: the label scope of a copy rule's source could not be read (%s); its "
                "runs' counts are withheld",
                op,
                type(e).__name__,
            )
    served: list[bool] = []
    for (_, subject), source in zip(rows, sources, strict=True):
        scope = scopes.get(source)
        entries = audit_label.source_entries(subject) if scope is not None else None
        served.append(
            scope is not None
            and entries is not None
            and all(
                naming.target_of(str(entry["namespace"])) == source
                and label_scope.admits(entry, scope)
                for entry in entries
            )
        )
    return served


def scoped_ledger_row(row: dict[str, Any], readable: frozenset[str], org: str) -> dict[str, Any]:
    """An agent_events row of `org` as a caller reads it: a copy's or a fork's names its
    source in its arguments and its answer only when the source is in `readable`
    (`readable_names`), and a source of another org, with that org, to no caller. The
    digest of the call's arguments (`DIGEST_KEY`) covers the source the call named, so it
    is blank beside a blank `from_namespace`, as `audit.list` blanks a row's hash beside
    a subject it cut; an answer's `out_from_namespace` is in no digest."""
    elsewhere = _source_elsewhere(row, org)
    if not elsewhere and set(_ledger_sources(row, org)) <= readable:
        return row
    names = (*LEDGER_SOURCE_FIELDS, LEDGER_SOURCE_ORG) if elsewhere else LEDGER_SOURCE_FIELDS
    args = unnamed_source(row["args"], names)
    if (elsewhere or row["args"].get("from_namespace")) and DIGEST_KEY in args:
        args[DIGEST_KEY] = ""
    return {**row, "args": args}
