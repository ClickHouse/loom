"""What the knowledge plane lists in a namespace's worklist: the open problem reports,
the regression suites whose draft cases wait, the Slack channels waiting for their
notice (the one that names decision mining among them), the ones a propose item offered,
the source extractor versions whose links serve as leads, the observed sources where
people wait to be listed and the sources due an acknowledgement or a declaration, to its
admins, the
corrections that stopped or whose change plan waits for review and the agents' document
drafts waiting for a person, to its writers, and the document sections that may be stale,
to every reader, each with the open drafts of its document to a writer."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from server.core.ch import own_write_reads
from server.core.datetimes import parse_iso_aware, to_naive_utc, utc_now
from server.core.error_summary import error_summary
from server.core.field_classes import MASKED, Cut
from server.knowledge.app import (
    collection_wide_ack,
    copy_freshness,
    drafts,
    field_masking,
    mining_view,
    observed_cadence,
    slack_sources,
    suite_stores,
)
from server.knowledge.app.report_counts import open_report_counts
from server.knowledge.domain import exposure, slack_follow
from server.knowledge.domain.correction_plan import PARTLY_APPLIED
from server.knowledge.domain.drafts import OpenRow
from server.knowledge.domain.marks import section_address
from server.knowledge.domain.mining import mines
from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.domain.sections import SectionLookup, from_record
from server.knowledge.domain.slack import MINING_PENDING_NOTICE
from server.knowledge.domain.sources import (
    KnowledgeSource,
    follow_item,
    is_observed,
    propose_item,
    served,
    slack_mirrored,
)
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import document_drafts, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import reports as reports_store
from server.knowledge.store import sources as sources_store
from server.memory.app.provenance import acting_actor
from server.memory.domain.provenance import copied_of, is_pipeline_actor
from server.memory.domain.worklist import (
    ACCOUNTABLE_PERSON_NEEDED,
    ACKNOWLEDGEMENT_DUE,
    CHANNEL_PENDING_NOTICE,
    CHANNEL_PROPOSED,
    DECLARATION_DUE,
    DOCUMENT_DRAFT,
    EXTRACTOR_AUDIT_DUE,
    LISTING_ROLES,
    OBSERVED_WAITING,
    STALE_SECTION,
    Caller,
    Entry,
)
from server.observability import degradations


def _target(row: dict[str, Any], known: set[str]) -> tuple[str, str]:
    """What the entry of a report names as its target: a memory's key, the address of the
    namespace's own document in `known`, and no address for any other document or for a
    report with no target."""
    if not row["target_kind"]:
        return "report", ""
    if row["target_kind"] == "memory":
        return "memory", str(row["target_key"])
    own = not row["target_copy"] and row["target_key"] in known
    return "document", str(row["target_key"]) if own else ""


async def open_reports(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's reports that are open, taken or wait for evidence: the whole
    count, which is the knowledge plane's one open-report count, and at most `limit` of
    them, the oldest filed first. The kind's listing role already asked the caller for
    admin, the role of the report queue. An entry holds the report's id, kind, state and
    filing time, and no word of the report, its reporter or its assignee.

    A document's address is named only for a document of the namespace itself that the
    namespace still holds, deleted ones included, and that a read of the namespace
    serves: not for an assigned source's copy nobody verified within the bound, nor for
    a document of a native source withheld past its deletion bound. A
    mirrored copy's address belongs to the readers its source admits and is served with
    a proof of that access; this answer carries none, so it names no mirrored copy, and
    the read prepares no mirror plan."""
    total = (await open_report_counts(org, namespace)).total
    if limit == 0:
        return total, False, []
    # The page's `capped` is not passed on: `total` comes from open_counts, which counts
    # every open report, so it is exact even when the page stopped at the scan cap.
    page = await reports_store.list_reports(
        org,
        namespace,
        states=list(OPEN_STATES),
        kinds=[],
        target_kind="",
        target_key="",
        assignee="",
        reporter="",
        limit=limit,
        oldest_first=True,
    )
    rows = page.rows
    own = [
        str(r["target_key"])
        for r in rows
        if r["target_kind"] == "document" and not r["target_copy"]
    ]
    # A withheld document is not looked up: its report lists with no address.
    own = await copy_freshness.served(org, namespace, own)
    known = await documents_repo.known_uris(org, namespace, own) if own else set()
    entries = []
    for row in rows:
        target_kind, target_key = _target(row, known)
        entries.append(
            Entry(
                kind="report",
                target_kind=target_kind,
                target_key=target_key,
                agent="-",
                # The id the settling op takes.
                ref=str(row["report_id"]),
                revision=None,
                state=str(row["state"]),
                label=str(row["kind"]),
                waiting_since=row["created_at"],
            )
        )
    return total, False, entries


async def corrections_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The corrections that wait for a person: the ones that stopped before they ended,
    and the ones whose change plan waits for review or is applied in part. The whole
    count, and at most `limit` of them, the oldest change first. An admin of the
    namespace is answered the namespace's; anyone else the ones the request's principal
    opened, as the correction list answers them, and none, with no statement sent, when
    no principal names the caller or the principal is spelled as a pipeline's actor. The
    read has no scan cap, so the count is exact. An
    entry holds the correction's id, its state and its plan's two counts, and no input,
    reason, plan text or opener."""
    opener = None
    if caller.role != LISTING_ROLES[-1]:
        opener = acting_actor()
        if not opener or is_pipeline_actor(opener):
            return 0, False, []
    # A count-only call asks for one row: the first row carries the count.
    rows = await corrections_store.waiting_corrections(
        org, namespace, opened_by=opener, limit=max(limit, 1)
    )
    entries = [
        Entry(
            kind="correction",
            target_kind="correction",
            target_key=str(row["correction_id"]),
            agent="-",
            # The id the correction ops take, and the address of its record.
            ref=str(row["correction_id"]),
            revision=None,
            state="interrupted" if row["interrupted"] else str(row["plan_state"]),
            label=(
                f"{int(row['applied_items'])} of {int(row['plan_items'])} plan items applied"
                if not row["interrupted"] and row["plan_state"] == PARTLY_APPLIED
                else ""
            ),
            waiting_since=row["updated_at"],
        )
        for row in rows[:limit]
    ]
    return (int(rows[0]["total"]) if rows else 0), False, entries


async def suite_drafts_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's regression suites that hold a pending draft case, one entry a
    suite: the whole count of such suites, and at most `limit` of them, the suite whose
    oldest pending draft was filed first leading. The kind's listing role already asked
    the caller for admin, the role that reads and publishes a suite. The read has no scan
    cap, so the count is exact. An entry holds the suite's name, how many drafts it
    holds and when the oldest was filed, and no case id, prompt, expectation, origin or
    drafter."""
    # A suite leaves the list on the read after a publish or a dismissal, on any replica.
    with own_write_reads():
        # A count-only call asks for one row: the first row carries the count.
        rows = await suite_stores.pending_suites(org, namespace, limit=max(limit, 1))
    entries = [
        Entry(
            kind="suite_draft",
            target_kind="suite",
            target_key=str(row["suite"]),
            agent="-",
            # The name the suite ops take.
            ref=str(row["suite"]),
            revision=None,
            state="pending",
            label=_draft_cases(int(row["pending"])),
            waiting_since=row["oldest_at"],
        )
        for row in rows[:limit]
    ]
    return (int(rows[0]["total"]) if rows else 0), False, entries


def _draft_cases(pending: int) -> str:
    """How many of a suite's drafts are pending, as its entry's label says it."""
    return f"{pending} draft case{'' if pending == 1 else 's'}"


async def channels_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's Slack channels a follow item matched that wait for their notice,
    and the read channels of a source that mines that wait for a notice that names mining
    (state `mining_pending_notice`, `slack_sources.mining_waiting`), one entry a channel
    (`_channels`), the longest waiting first. One confirmed for a notice that changed
    since still waits, as the source's details show it. A source of private channels
    whose copies live in the namespace's mirror keeps its channels' state there, where
    they are read (`slack_sources.follow_states`); its admins confirm them, so they are
    named here."""
    return await _channels(org, namespace, limit, _FOLLOWED, mining=True)


async def channels_proposed(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The public Slack channels a propose item offered that wait for an admin's
    confirmation (`slack_follow.awaits_confirmation`), one entry a channel (`_channels`),
    the longest offered first; an offer goes to admins alone. A source of private
    channels offers none."""
    return await _channels(org, namespace, limit, _PROPOSED)


@dataclass(frozen=True, slots=True)
class _Waiting:
    """One kind of Slack channel waiting for an admin: the item that finds it, whether a
    confirmation since it began to wait makes the current notice decide (`confirmed`),
    the channels that wait (`listed`, each (since, id, name)), and the entry's kind and
    state."""

    item: Callable[[Iterable[Mapping[str, Any]]], dict[str, Any] | None]
    confirmed: Callable[[Mapping[str, Any]], bool]
    listed: Callable[[Mapping[str, Any], slack_follow.FollowItem, str], list[tuple[str, str, str]]]
    kind: str
    state: str


_FOLLOWED = _Waiting(
    follow_item,
    slack_follow.confirmed_waiting,
    slack_follow.waiting,
    CHANNEL_PENDING_NOTICE,
    "pending_notice",
)
_PROPOSED = _Waiting(
    propose_item,
    slack_follow.confirmed_offer,
    slack_follow.awaiting_confirmation,
    CHANNEL_PROPOSED,
    "proposed",
)


# The class a channel entry's label is read by: the channel's name, or its id while no
# name was read, as its workspace gave them. The sync stores every copy it writes of the
# channel, the name in its metadata, as `imported`.
CHANNEL_LABEL_CLASS = "imported"


async def _channels(
    org: str, namespace: str, limit: int, waiting: _Waiting, *, mining: bool = False
) -> tuple[int, bool, list[Entry]]:
    """The namespace's Slack channels of one `waiting` kind, with `mining` the channels
    waiting for a notice that names mining too: the whole count, and at most `limit` of
    them, the longest waiting first. The kind's listing role already asked the
    caller for admin, the role that confirms one. A channel a confirmation settled is left
    out at once, before the next sync turn writes its entry, while the confirmed notice
    still reads as it did: the notice is built, from the namespace title and the source's
    controls, only for a source with a confirmation the notice still decides (`confirmed`
    of the kind): one no sync turn has taken yet, or a confirmed offer's. The count
    is exact: a namespace holds few Slack sources, each with a bounded set of channels. An
    entry names the source, the channel's id and name and when it began to wait; never a
    message. Its label is the workspace's text, so it names `CHANNEL_LABEL_CLASS`, by which
    a reader fences the label."""
    # A confirmation another replica just wrote leaves the list on the next read.
    with own_write_reads():
        slack = [
            s
            for s in await sources_store.list_sources(org, namespace)
            if s.kind == "slack" and (served(s) or slack_mirrored(s))
        ]
        found = [
            (s, slack_follow.FollowItem.of(item))
            for s in slack
            if (item := waiting.item(s.items)) is not None
        ]
        mined = await _mining(org, namespace, slack) if mining else []
        if not found and not mined:
            return 0, False, []
        read = {s.source_id: s for s in [*(s for s, _ in found), *mined]}
        states = await slack_sources.follow_states(org, namespace, list(read.values()))
        rows = []
        for s, rules in found:
            detail = states.get(s.source_id, {})
            digest = (
                await slack_sources.follow_notice_sha256(s, detail)
                if waiting.confirmed(detail)
                else ""
            )
            rows += [
                (at, s.name, cid, name, waiting.state)
                for since, cid, name in waiting.listed(detail, rules, digest)
                if (at := parse_iso_aware(since)) is not None
            ]
        for s in mined:
            unmined = slack_sources.mining_waiting(s, states.get(s.source_id, {}), mines=True)
            rows += [
                (at, s.name, cid, w.name, MINING_PENDING_NOTICE)
                for cid, w in unmined.items()
                if (at := parse_iso_aware(w.since)) is not None
            ]
    rows.sort()
    entries = [
        Entry(
            kind=waiting.kind,
            target_kind="channel",
            # The source whose confirmation the channel waits for.
            target_key=source,
            agent="-",
            # The channel id the confirmation takes.
            ref=cid,
            revision=None,
            state=state,
            label=f"#{name or cid}"[:LABEL_CHARS],
            waiting_since=to_naive_utc(at),
            source_class=CHANNEL_LABEL_CLASS,
        )
        for at, source, cid, name, state in rows[:limit]
    ]
    return len(rows), False, entries


async def accountable_people_needed(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The audience bindings of the namespace's active sources whose accountable person
    is no active person of the org (`audience_admission.inactive_people`, each person
    read once however many sources name them), one entry a source, bot and group, by
    source, bot and group: the whole count, and at most `limit` of them. The kind's
    listing role already asked the caller for admin, the role that names a new
    accountable person. An entry names the source, the bot (its ref) and the group
    audience, and waits since the source's registration was last written; never the
    person. The count is exact: a source holds a bounded set of bindings."""
    # Imported here: the bindings' check reads the read plan, which imports this plane.
    from server.knowledge.app import audience_admission

    with own_write_reads():
        bound = [
            s
            for s in await sources_store.list_sources(org, namespace)
            if s.active and s.audience_admission
        ]
    inactive = await audience_admission.inactive_people(
        org, {b.accountable for s in bound for e in s.audience_admission for b in e.bindings}
    )
    rows: list[tuple[str, str, str, Any]] = []
    for s in bound:
        since = s.updated_at or s.created_at or utc_now()
        rows += sorted(
            {
                (s.name, e.bot, b.group, since)
                for e in s.audience_admission
                for b in e.bindings
                if b.accountable in inactive
            }
        )
    entries = [
        Entry(
            kind=ACCOUNTABLE_PERSON_NEEDED,
            target_kind="binding",
            # The source whose bindings `knowledge.source.update` rewrites.
            target_key=source,
            agent="-",
            # The bot the binding enrols.
            ref=bot,
            revision=None,
            state="accountable_person_inactive",
            # Whole: no other field of the entry names the group, and a bot's entries on
            # one source differ in it alone.
            label=group,
            waiting_since=to_naive_utc(since),
        )
        for source, bot, group, since in rows[:limit]
    ]
    return len(rows), False, entries


async def _mining(org: str, namespace: str, slack: list[KnowledgeSource]) -> list[KnowledgeSource]:
    """The sources among `slack` that mine now (`mining.mines`): by their row's switch, or
    by the one in their controls for a source that keeps it there (a per-item one), the
    controls of every such source read in one statement (`mining_view.stored_options`). A
    failed read reads their switch off, as an unreadable row does, and is noted in
    `degraded`."""
    stored = await mining_view.stored_options(org, namespace, slack, op="namespace.worklist")
    return [s for s in slack if mines(s, stored.get(s.name, ""))]


async def extractors_due(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The current extractor versions of the namespace's active sources that serve their
    links as leads, one entry a version, by source and extractor: the whole count, and at
    most `limit` of them. The kind's listing role already asked the caller for admin, the
    role that labels samples; every admin is answered the same, from the labels alone, so
    a version leaves the list at the read after it passes. An entry names the version as
    `<source>/<id>@<version>` and why it waits, its verdict (`below_floor` or
    `undecided`), with no count of its labels (`link_audits.due_label`), and waits since
    its profile was last applied."""
    # Imported here: the audit reads links, whose readers import the source handlers.
    from server.knowledge.app import link_audits

    due = await link_audits.due_versions(org, namespace)
    entries = [
        Entry(
            kind=EXTRACTOR_AUDIT_DUE,
            target_kind="extractor",
            target_key=d.audited.ref,
            agent="-",
            # What the audit op takes as source, extractor and version.
            ref=d.audited.ref,
            revision=d.audited.version,
            state=d.state,
            label=d.label[:LABEL_CHARS],
            waiting_since=d.audited.applied_at
            or to_naive_utc(d.audited.source.created_at or utc_now()),
        )
        for d in due[:limit]
    ]
    return len(due), False, entries


async def observed_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's observed sources where people wait to be listed, one entry a
    source, the longest waiting first: the whole count, and at most `limit` of them. The
    kind's listing role already asked the caller for admin, the role that sets a source's
    cadence. An entry names the source and, in its label, the smallest listing cadence
    that lists every presenter and every waiting person (`observed_cadence.waiting`), or,
    when that is above the largest a source may set (`cadence_ceiling_s`), that no
    cadence a source may set does and what settles it (`_waiting_label`); it waits since
    the first of them presented. Never a person, and no count of them. The count is
    exact: a namespace holds few observed sources."""
    rows: list[tuple[datetime, str, int]] = []
    # A cadence an admin just set, or a present just made, counts on the next read.
    with own_write_reads():
        for src in await sources_store.list_sources(org, namespace):
            if is_observed(src) and (found := await observed_cadence.waiting(src)) is not None:
                rows.append((found.since, src.name, found.smallest_cadence_s))
    rows.sort()
    ceiling = observed_cadence.cadence_ceiling_s()
    bound_helps = observed_cadence.bound_raises_ceiling()
    entries = [
        Entry(
            kind=OBSERVED_WAITING,
            target_kind="source",
            # The source whose cadence knowledge.source.update sets.
            target_key=name,
            agent="-",
            ref="",
            revision=None,
            state="waiting",
            label=_waiting_label(smallest, ceiling, bound_helps=bound_helps)[:LABEL_CHARS],
            waiting_since=to_naive_utc(since),
        )
        for since, name, smallest in rows[:limit]
    ]
    return len(rows), False, entries


async def acknowledgements_due(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's sources due an acknowledgement of what they expose, or withheld
    past its deadline (`_due_sources`)."""
    return await _due_sources(org, namespace, limit, ACKNOWLEDGEMENT_DUE)


async def declarations_due(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's sources assigned to a worker due a declaration of their upstream's
    rights, or withheld past its deadline (`_due_sources`)."""
    return await _due_sources(org, namespace, limit, DECLARATION_DUE)


async def _due_sources(
    org: str, namespace: str, limit: int, kind: str
) -> tuple[int, bool, list[Entry]]:
    """The namespace's sources read by every reader of it that lack what `kind` names, a
    declaration for a source assigned to a worker that has not declared its upstream's
    rights and an acknowledgement for any other, one entry a source, the earliest
    deadline first and those with none yet last: the whole count, and at most `limit` of
    them. The kind's listing role already asked the caller for admin, the role that
    acknowledges or declares. An entry names the source, its state (`ack_due`,
    `declaration_due` or `withheld`) and, in its label, its deadline; never what it
    holds. A source assigned to a worker due only for what its card says (its mail or
    ignored access columns) counts once the stamp pass gave it a deadline. The count is
    exact: one read of the namespace's sources."""
    rows: list[tuple[datetime, str, str, datetime]] = []
    # An acknowledgement a person just stored counts on the next read.
    with own_write_reads():
        for src in await sources_store.list_sources(org, namespace):
            state = collection_wide_ack.state(src)
            if state is None or state == "ok":
                continue
            if exposure.needs_declaration(src) != (kind == DECLARATION_DUE):
                continue
            due = exposure.due_at(src.ack_due_at) if src.ack_due_at else None
            # The row keeps no time it fell due, so the entry waits since the registration,
            # as the kind's reason says.
            since = to_naive_utc(src.created_at or utc_now())
            rows.append((to_naive_utc(due) if due else datetime.max, src.name, state, since))
    rows.sort()
    entries = [
        Entry(
            kind=kind,
            target_kind="source",
            # The source knowledge.source.update acknowledges or declares.
            target_key=name,
            agent="-",
            ref="",
            revision=None,
            state=state,
            label=_due_label(state, None if due == datetime.max else due),
            waiting_since=since,
        )
        for due, name, state, since in rows[:limit]
    ]
    return len(rows), False, entries


def _due_label(state: str, due: datetime | None) -> str:
    """What an entry of a due source says of its deadline: when it was withheld, when it
    will be, or that a later retirement pass sets one: the first after every live process
    keeps acknowledgements, or one that reaches a source the last passed over."""
    if due is not None:
        when = due.strftime("%Y-%m-%d %H:%M UTC")
        return f"withheld since {when}" if state == "withheld" else f"due by {when}, then withheld"
    if state == "withheld":
        return "withheld: its deadline cannot be read"
    return "due; a later retirement pass sets its deadline"


def _waiting_label(smallest: int, ceiling: int, *, bound_helps: bool) -> str:
    """What settles an observed source where people wait: a cadence of `smallest` or
    more, while the largest a source may set (`ceiling`) holds it; else, since no cadence
    an update takes lists everyone, the source's declared rate, and the listing bound
    while raising it raises the ceiling (`bound_helps`,
    `observed_cadence.bound_raises_ceiling`)."""
    if smallest <= ceiling:
        return f"listing_cadence_s {smallest} or more lists everyone waiting"
    if bound_helps:
        return (
            "no cadence within the bound lists everyone: raise "
            "knowledge_source_acl_stale_seconds or the source's declared rate"
        )
    return "no cadence a source may set lists everyone: raise the source's declared rate"


# The stale sections one count reads; past it the count is capped.
# not a setting: like the curator's drafts, a namespace past it shows "1000+"
STALE_COUNT_CAP = 1000
# The longest section address an entry's label holds.
LABEL_CHARS = 120
WHOLE_DOCUMENT = "(whole document)"


async def stale_sections(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's document sections with an open mark that alarms (one whose open
    parts are all back to the text is left out): the count up to `STALE_COUNT_CAP`, and
    at most `limit` of them, the oldest alarm first. Both statements read the marks
    under the namespace's own name of the documents the request's label condition admits
    (`document_marks.open_count`, `open_oldest`), so a document the caller's labels hide
    takes no place of the count or the page, and every reader of the namespace under one
    label scope is answered the same by this read; `masked_for_request` then masks each
    label for the request. An entry holds the document's address, the mark's id and worst
    state, and the section's address; no commit, author, path or name of the code. That
    address spells headings, so an entry that quotes one names the copied class they are
    read by (`_heading_class`), by which a reader fences the label: the live document's
    for a label its section index spelled from the live text, and `imported` for any
    other, which spells the path the mark stored or an index of another text. A withheld
    document's sections are neither counted nor listed: both statements leave them out,
    so they take no place of the count or the page."""
    held = await copy_freshness.withheld(org, [namespace])
    counted = await document_marks.open_count(org, namespace, STALE_COUNT_CAP + 1, exclude=held.sql)
    total, capped = min(counted, STALE_COUNT_CAP), counted > STALE_COUNT_CAP
    if limit == 0:
        return total, capped, []
    rows = await document_marks.open_oldest(org, namespace, limit, exclude=held.sql)
    keys = sorted({(namespace, str(r["source_uri"])) for r in rows})
    indexes = await document_parses.section_index(org, keys)
    lookups = {k[1]: SectionLookup(from_record(r["sections"])) for k, r in indexes.items()}
    labels = [_section_label(lookups.get(str(r["source_uri"])), r) for r in rows]
    # The heads of the documents whose headings a label spells: the marks read above name
    # no withheld copy.
    quoting = sorted(
        {str(r["source_uri"]) for r, (label, _) in zip(rows, labels, strict=True) if label}
    )
    heads = await documents_repo.head_columns(
        org, namespace, quoting, ("source_class", "content_sha256"), deleted=False
    )

    def label_class(uri: str, indexed: bool) -> str | None:
        # A label the index did not spell is read by no index.
        return _heading_class(heads.get(uri), indexes.get((namespace, uri)) if indexed else None)

    entries = [
        Entry(
            kind=STALE_SECTION,
            target_kind="document",
            target_key=str(r["source_uri"]),
            agent="-",
            # The mark the settling confirm names.
            ref=str(r["mark_id"]),
            revision=None,
            state=str(r["worst_state"]),
            label=label or WHOLE_DOCUMENT,
            waiting_since=r["since"],
            source_class=label_class(str(r["source_uri"]), indexed) if label else None,
        )
        for r, (label, indexed) in zip(rows, labels, strict=True)
    ]
    return total, capped, entries


def _section_label(lookup: SectionLookup | None, row: dict[str, Any]) -> tuple[str, bool]:
    """The section's address as an entry's label holds it, '' for the document level, and
    whether `lookup`, the document's section index, spelled it: a section the index does
    not hold is named by the path its mark stored (`section_address`)."""
    key = str(row["section_key"])
    label = section_address(key, row["section_path"], lookup)[:LABEL_CHARS]
    return label, bool(label) and lookup is not None and lookup.section(key) is not None


def _heading_class(
    head: Mapping[str, Any] | None, index: document_parses.SectionIndexRow | None
) -> str | None:
    """The copied class the headings a label spells are read by. A label spelled from
    `index`, the section index of the text the live `head` holds
    (`document_parses.is_current`: the same hash, or the same version for a record stored
    without one), is read by the document's class: `imported` or `external` as the
    document stores it, `imported` for one that stores no class Loom knows
    (`provenance.copied_of`), and None for a document written in Loom. Any other label
    names `imported`: one spelled from the path its mark stored (`index` None), from an
    index of another text than the head's, or of a document with no live row. The class
    the head stores describes the live text only, and those headings may be an earlier
    text's."""
    if head is None or index is None:
        return "imported"
    parsed_from: document_parses.TextStamp = {
        "content_sha256": index["content_sha256"],
        "doc_version": index["doc_version"],
        "tombstoned_at": None,  # `section_index` reads live records only
    }
    if not document_parses.is_current(
        parsed_from,
        content_sha256=str(head.get("content_sha256") or ""),
        version=int(head["version"]),
    ):
        return "imported"
    return copied_of(str(head.get("source_class") or "")) or None


async def document_drafts_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's agent drafts waiting for a person (effective-open): the whole
    count, and at most `limit` of them, the oldest first. Every writer is answered the
    same. An entry holds the document's address, the draft's id and the revision it
    builds on; no author, note or text. A draft at a withheld document is neither
    counted nor listed, as no read serves it: both statements leave it out."""
    held = await copy_freshness.withheld(org, [namespace])
    rows: list[OpenRow] = []
    if limit == 0:
        counted = await drafts.waiting_counts(org, [namespace], held=held)
    else:
        counted, rows = await asyncio.gather(
            drafts.waiting_counts(org, [namespace], held=held),
            document_drafts.open_rows(org, [namespace], limit=limit, exclude=held.sql),
        )
    total = counted[namespace][0]
    entries = [
        Entry(
            kind=DOCUMENT_DRAFT,
            target_kind="document",
            target_key=r.source_uri,
            agent="-",
            ref=r.draft_id,  # the draft knowledge.draft_decide takes
            revision=r.base_revision,
            state="open",
            label=r.source_uri[:LABEL_CHARS],
            waiting_since=r.created_at,
        )
        for r in rows
    ]
    return total, False, entries


async def masked_for_request(org: str, namespace: str, entries: list[Entry]) -> list[Entry]:
    """`entries` with the texts of each stale section masked for the request under its
    document (`field_masking.mask_texts`), as an outline of the document masks a
    heading: the label that spells headings, and of each open draft the change note and
    the section addresses it clears. Each is read as a text that spells cleaned
    headings, the change note with the addresses listed beside it, so a value inside a
    longer word reads MASKED with that word. Each is a whole value but a label that fills
    LABEL_CHARS: that one may end inside a value, so it is masked as a text cut at its
    end, in a values read of its own. It runs in each call, after the kind's read: one
    read of the kind answers the calls of every caller, and the field classes a request
    reads are its own. Where the classes cannot be read each such text reads MASKED
    whole, noted; it never fails the worklist."""
    stale = [e for e in entries if e.kind == STALE_SECTION and (_cut_label(e) or _whole_texts(e))]
    if not stale:
        return entries
    keys = [(namespace, e.target_key) for e in stale]
    labels, whole = [_cut_label(e) for e in stale], [_whole_texts(e) for e in stale]
    try:
        labels = await field_masking.mask_texts(
            org, list(zip(keys, labels, strict=True)), "outline", cut=Cut.END, cleaned=True
        )
        whole = await field_masking.mask_texts(
            org, list(zip(keys, whole, strict=True)), "outline", cleaned=True
        )
    except field_masking.FieldClassesUnavailable as unread:
        degradations.partial("namespace.worklist", "field_classes_unread", unread)
        labels, whole = ([[MASKED] * len(texts) for texts in part] for part in (labels, whole))
    served = {
        id(e): _with_texts(e, [*label, *rest])
        for e, label, rest in zip(stale, labels, whole, strict=True)
    }
    return [served.get(id(e), e) for e in entries]


def _cut_label(entry: Entry) -> list[str]:
    """The label of a stale section's entry when it fills LABEL_CHARS, where
    `_section_label` cuts a longer address; none for a shorter label, which is whole."""
    return [entry.label] if len(entry.label) >= LABEL_CHARS else []


def _whole_texts(entry: Entry) -> list[str]:
    """The texts of a stale section's entry that spell its document whole: the label,
    unless `_cut_label` holds it or it is the fixed words of a mark on the whole
    document, then each open draft's change note and the section addresses it clears,
    in order."""
    texts = [] if entry.label == WHOLE_DOCUMENT or _cut_label(entry) else [entry.label]
    for draft in entry.open_drafts or ():
        texts += [draft.change_note, *(address for _mark_id, address in draft.clears)]
    return texts


def _with_texts(entry: Entry, texts: list[str]) -> Entry:
    """`entry` with `texts` in place of its `_cut_label` and `_whole_texts`, in that
    order."""
    left = iter(texts)
    label = entry.label if entry.label == WHOLE_DOCUMENT else next(left)
    waiting = entry.open_drafts
    if waiting is not None:
        waiting = tuple(
            replace(
                d,
                change_note=next(left),
                clears=tuple((mark_id, next(left)) for mark_id, _address in d.clears),
            )
            for d in waiting
        )
    return replace(entry, label=label, open_drafts=waiting)


async def with_open_drafts(
    org: str, namespace: str, entries: list[Entry], caller: Caller
) -> list[Entry]:
    """`entries` with the open drafts of each stale section's document, for a caller
    who writes the namespace (`entries` unchanged for another). A failed read leaves them
    out, noted; it never fails the worklist."""
    stale = [e for e in entries if e.kind == STALE_SECTION]
    if not stale or LISTING_ROLES.index(caller.role) < LISTING_ROLES.index("writer"):
        return entries
    docs = sorted({(namespace, e.target_key) for e in stale})
    try:
        found = await drafts.open_drafts_for(org, docs, writer_namespaces={namespace})
    except Exception as e:  # noqa: BLE001 — the open drafts must not sink the worklist
        degradations.partial("namespace.worklist", "open_drafts_unread", error_summary(e))
        return entries
    return [
        replace(e, open_drafts=tuple(found.get((namespace, e.target_key), ())))
        if e.kind == STALE_SECTION
        else e
        for e in entries
    ]
