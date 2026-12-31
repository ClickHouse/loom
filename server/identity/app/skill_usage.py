"""`skill.usage`: which revisions of a namespace's skills were fetched, and which
skills are stale.

Loom holds one record of a skill being loaded: the request ledger's row of a
`skill.get` that answered its text. The op reads the acts of the namespace's skills
(`repo.usage_acts`, without text) and one statement over the ledger
(`skill_fetches.fetch_groups`), and answers what `server.identity.domain.skill_usage`
makes of them: a count a revision, the stale codes, and the sentences that say what
the numbers mean.

The caller is answered the skills `skill.list` lists to it (`skills.listed_row`): a
writer of the namespace every skill, any other reader the ones that serve a revision.
Who fetched what is an administrator's to read. A ledger read that fails fails the op:
it is never answered as no fetch.

A reported skill that is a fork is compared with the skill it was forked from
(`_fork_codes`), where the caller may read that skill's namespace: the code says the
original serves another revision or none, and never names it. The forks not compared
are counted in the report's statement.

A caller who writes the namespace is told which open drafts name evidence that is gone
(`_evidence_gone`): a hint, read without sequential consistency, where the publish is
the judge. For any other caller no draft's row is asked for and no row it names is read.

The `origin` of the rows both checks need is one read by key (`_origins`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError
from server.core.listed_names import quoted_name
from server.identity.api.models_skills import (
    SkillFetches,
    SkillFetchSubject,
    SkillUsage,
    SkillUsageInput,
    SkillUsageOutput,
)
from server.identity.app import skill_evidence, skills
from server.identity.app.registration import namespace_retention_days
from server.identity.domain import skill_usage as usage
from server.identity.domain.skill_decide import evidence_of
from server.identity.domain.skill_drafts import by_skill
from server.identity.domain.skill_format import listing_line
from server.identity.domain.skill_state import (
    NEVER_DECIDE,
    VOIDING,
    SkillState,
    fold,
    forked_from_of,
    nearest_import,
)
from server.identity.store import skill_fetches
from server.identity.store import skills as repo
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.settings import settings


def _served_names(state: SkillState) -> set[str]:
    """The operation names the served revision's save took from its text."""
    served = state.revisions.get(state.served.revision) if state.served else None
    return set(served.row["op_names"]) if served else set()


def _unknown_operations(states: Iterable[SkillState]) -> set[str]:
    """Those of the names the served revisions of `states` hold that this build's
    registry does not serve. One read of the registry a report, whatever the number of
    skills: a name is known or not whichever skill holds it."""
    names = sorted({name for state in states for name in _served_names(state)})
    if not names:
        return set()
    return {op.name for op in skills.stored_operations(names) if not op.known}


def _listed(namespace: str, name: str, state: SkillState) -> bool:
    """Whether a session's listing may carry the skill: it serves a revision that asks
    to be listed."""
    served = state.served
    return served is not None and bool(
        listing_line(
            namespace, name, str(served.row["description"]), listed=bool(served.row["listed"])
        )
    )


def _usage(
    input: SkillUsageInput,
    name: str,
    state: SkillState,
    revisions: list[usage.Published],
    groups: dict[str, list[usage.Group]],
    *,
    writer: bool,
    unknown: set[str],
    fork: str,
    evidence_gone: bool,
    published_changed: tuple[int, list[int]],
    window: int,
    cut: bool,
    now: datetime,
) -> SkillUsage:
    changed_count, changed_positions = published_changed
    fetches = usage.counts(groups, revisions, INSPECTOR_CONSUMERS)
    codes = usage.stale_codes(
        state,
        writer=writer,
        unknown_operation=bool(unknown & _served_names(state)),
        now=now,
        fork=fork,
        evidence_gone=evidence_gone,
        published_evidence_changed=changed_count > 0,
    )
    who = usage.subjects(groups, revisions) if input.by_subject else []
    return SkillUsage(
        namespace=input.namespace,
        name=name,
        published_revision=state.served.revision if state.served else 0,
        published_at=state.served.row["at"] if state.served else None,
        fetches=[SkillFetches(**f._asdict()) for f in fetches],
        stale=codes,
        published_evidence_changed_count=changed_count,
        published_evidence_changed_positions=changed_positions,
        # A cut read hides no fetch of a skill that never published: it asked for none.
        statement=usage.skill_statement(
            fetches,
            codes,
            window,
            cut=cut and bool(revisions),
            published_changed_count=changed_count,
            published_changed_positions=changed_positions,
        ),
        subjects=[SkillFetchSubject(**s._asdict()) for s in who],
    )


class _ForkCodes(NamedTuple):
    """The `fork_code` of each reported fork that has one, by the fork's name, and how
    many reported forks were not compared: their original is in a namespace the caller
    may not read, or in one past `FORK_NAMESPACES_MAX`."""

    codes: dict[str, str]
    unreadable: int
    over_cap: int


def _compared(state: SkillState) -> int:
    """The revision of a reported skill that is compared with the skill it was forked
    from: the one it serves. A skill that serves nothing is reported to a writer alone,
    and is compared at its latest revision."""
    return state.served.revision if state.served else state.latest_revision


# A row of `loom.skills` in one namespace, by its skill's name and its `seq`.
_Pair = tuple[str, int]


def _import_pairs(reported: Mapping[str, SkillState]) -> dict[str, _Pair]:
    """The row that decides the lineage of each reported skill that holds an imported
    save (`nearest_import`), by the skill's name."""
    return {
        name: (name, int(nearest.row["seq"]))
        for name, state in reported.items()
        if (nearest := nearest_import(state, _compared(state)))
    }


def _draft_pairs(reported: Mapping[str, SkillState]) -> dict[str, _Pair]:
    """The `save` row of each reported skill's open draft, by the skill's name."""
    return {
        name: (name, int(state.revisions[state.open_draft].row["seq"]))
        for name, state in reported.items()
        if state.open_draft
    }


def _served_pairs(reported: Mapping[str, SkillState]) -> dict[str, _Pair]:
    """The `save` row of each reported skill's served revision, by the skill's name."""
    pairs: dict[str, _Pair] = {}
    for name, state in reported.items():
        if state.served is None:
            continue
        saved = state.revisions.get(state.served.revision)
        if saved is not None:
            pairs[name] = (name, int(saved.row["seq"]))
    return pairs


async def _origins(org: str, namespace: str, pairs: Iterable[_Pair]) -> dict[_Pair, str]:
    """The `origin` of the rows `pairs` names. A fold holds no `origin`, so one read by
    key answers it for every row a report asks about, and none runs for a report that
    asks about no row. A row the read does not answer has no `origin`. A read that
    fails raises: a report is never answered as if no row named anything."""
    wanted = sorted(set(pairs))
    if not wanted:
        return {}
    # A fork or a save another replica wrote a moment ago is seen, as the acts are.
    with own_write_reads():
        rows = await repo.origins(org, namespace, wanted)
    return {(str(row["name"]), int(row["seq"])): str(row["origin"]) for row in rows}


class _EvidenceChecks(NamedTuple):
    draft_gone: set[str]
    draft_unchecked: int
    published_changed: dict[str, tuple[int, list[int]]]
    published_unchecked: int


async def _evidence_checks(
    org: str,
    drafts: Mapping[str, _Pair],
    served: Mapping[str, _Pair],
    origins: Mapping[_Pair, str],
) -> _EvidenceChecks:
    """Evaluate open-draft (`draft_evidence_gone`) and published-revision
    (`published_evidence_changed`) evidence under the shared `EVIDENCE_CHECKS_MAX` cap.

    Drafts keep their existing liveness check (`skill_evidence.available`); published
    revisions check full per-entry states (`skill_evidence.states`). For published skills
    with changed evidence, caller reach gates which 1-based positions are reported; the
    total count is always reported and no namespace or id ever appears in the answer.
    """
    draft_cited = {name: evidence_of(origins.get(pair, "")) for name, pair in drafts.items()}
    pub_cited = {name: evidence_of(origins.get(pair, "")) for name, pair in served.items()}
    taken_pub, unchecked_pub, taken_drafts, unchecked_drafts = usage.evidence_checked(
        draft_cited, pub_cited
    )
    pub_entries = list(dict.fromkeys(e for name in taken_pub for e in pub_cited[name]))
    draft_entries = list(dict.fromkeys(e for name in taken_drafts for e in draft_cited[name]))

    pub_states = await skill_evidence.states(org, pub_entries, strong=False) if pub_entries else {}
    remaining_draft = [e for e in draft_entries if e not in pub_states]
    draft_avail = (
        await skill_evidence.available(org, remaining_draft, strong=False)
        if remaining_draft
        else {}
    )
    exists = {
        **{e: st != skill_evidence.GONE for e, st in pub_states.items()},
        **draft_avail,
    }
    draft_gone = {name for name in taken_drafts if not all(exists[e] for e in draft_cited[name])}

    changed_by_skill: dict[str, list[tuple[int, tuple[str, str, str]]]] = {}
    for name in taken_pub:
        changed = [
            (pos, entry)
            for pos, entry in enumerate(pub_cited[name], 1)
            if pub_states[entry] != skill_evidence.AVAILABLE
        ]
        if changed:
            changed_by_skill[name] = changed
    if not changed_by_skill:
        return _EvidenceChecks(draft_gone, unchecked_drafts, {}, unchecked_pub)

    cited_namespaces = list(
        dict.fromkeys(entry[1] for items in changed_by_skill.values() for _, entry in items)
    )
    readable_ns, _, _ = await skills.reach(org, cited_namespaces, hides_answer=False)
    readable_set = set(readable_ns)
    published_changed = {
        name: (len(items), [pos for pos, entry in items if entry[1] in readable_set])
        for name, items in changed_by_skill.items()
    }
    return _EvidenceChecks(draft_gone, unchecked_drafts, published_changed, unchecked_pub)


async def _fork_codes(
    org: str,
    reported: Mapping[str, SkillState],
    imports: Mapping[str, _Pair],
    origins: Mapping[_Pair, str],
) -> _ForkCodes:
    """What the originals of the reported forks say of them.

    `imports` names the row that decides each skill's lineage and `origins` holds the
    `origin` of those rows; a row without one is no lineage. One read answers what the
    originals serve, in the namespaces the caller may read and at most
    `FORK_NAMESPACES_MAX` of them, as a session's listing reads it. It runs only when a
    reported skill is a fork, and a read that fails raises: a report is never answered
    as if no original had moved on."""
    # In the order of the forks' names, which the cap below follows.
    forks = {
        name: lineage
        for name in sorted(imports)
        if (lineage := forked_from_of(origins.get(imports[name], "")))
    }
    if not forks:
        return _ForkCodes({}, 0, 0)
    # The report is served either way, an unread original counted in `unreadable`.
    readable, _, _ = await skills.reach(
        org,
        list(dict.fromkeys(original["namespace"] for original in forks.values())),
        hides_answer=False,
    )
    read = readable[: usage.FORK_NAMESPACES_MAX]
    compared = {name: original for name, original in forks.items() if original["namespace"] in read}
    unreadable = sum(original["namespace"] not in readable for original in forks.values())
    if not compared:
        return _ForkCodes({}, unreadable, len(forks) - unreadable)
    with own_write_reads():
        acts = await repo.last_acts_but(
            org,
            read,
            NEVER_DECIDE,
            every=VOIDING,
            names=sorted({original["name"] for original in compared.values()}),
        )
    serves = {skill: fold(held).served for skill, held in by_skill(acts).items()}
    codes = {}
    for name, original in compared.items():
        served = serves.get((original["namespace"], original["name"]))
        state = reported[name]
        if code := usage.fork_code(
            original["content_sha256"],
            state.revisions[_compared(state)].content_sha256,
            served.content_sha256 if served else "",
        ):
            codes[name] = code
    return _ForkCodes(codes, unreadable, len(forks) - unreadable - len(compared))


async def handle_skill_usage(input: SkillUsageInput) -> SkillUsageOutput:
    readable, writable, administered = await skills.reach(
        input.org, [input.namespace], admin=input.by_subject
    )
    if input.by_subject and not administered:
        raise AuthInsufficientError(
            "`by_subject` names who fetched a skill: it needs admin on "
            f"{quoted_name(input.namespace)}"
        )
    kept = await namespace_retention_days(input.org, input.namespace) or int(
        settings.retention_agent_events_days
    )
    window = usage.window_days(input.days, kept)
    now = naive_utc_now()
    # No reader is reported a skill an archive stopped, on any replica.
    with own_write_reads():
        acts = await repo.usage_acts(input.org, input.namespace) if readable else []
    writer = bool(writable)
    listed = 0
    reported: dict[str, tuple[SkillState, list[usage.Published]]] = {}
    since: dict[str, datetime] = {}
    for (_, name), rows in by_skill(acts).items():
        state = fold(rows)
        listed += _listed(input.namespace, name, state)
        # After the fold and the caller's reach, as a listing filters: never in the
        # statement that feeds them.
        if input.name and name != input.name:
            continue
        if skills.listed_row(input.namespace, name, rows, writer=writer) is None:
            continue
        revisions = usage.published(rows, state)
        reported[name] = (state, revisions)
        since |= usage.hash_times(revisions)
    states = {name: state for name, (state, _) in reported.items()}
    imports = _import_pairs(states)
    # A draft is its writers' to read: for any other caller no draft's row is asked for.
    drafts = _draft_pairs(states) if writer else {}
    served = _served_pairs(states)
    origins = await _origins(
        input.org, input.namespace, [*imports.values(), *drafts.values(), *served.values()]
    )
    forks = await _fork_codes(input.org, states, imports, origins)
    ev = await _evidence_checks(input.org, drafts, served, origins)
    # One more than a report folds, so a read the limit cut is told from a whole one.
    found = await skill_fetches.fetch_groups(
        input.org,
        input.namespace,
        now - timedelta(days=window),
        since,
        usage.FETCH_GROUPS_MAX + 1,
    )
    groups = usage.by_hash(found[: usage.FETCH_GROUPS_MAX])
    cut = len(found) > usage.FETCH_GROUPS_MAX
    unknown = _unknown_operations(state for state, _ in reported.values())
    return SkillUsageOutput(
        window_days=window,
        statement=usage.report_statement(
            days=input.days,
            kept_days=kept,
            listed=listed,
            cut=cut,
            forks_unreadable=forks.unreadable,
            forks_over_cap=forks.over_cap,
            evidence_unchecked=ev.draft_unchecked,
            published_evidence_unchecked=ev.published_unchecked,
        ),
        skills=[
            _usage(
                input,
                name,
                *reported[name],
                groups,
                writer=writer,
                unknown=unknown,
                fork=forks.codes.get(name, ""),
                evidence_gone=name in ev.draft_gone,
                published_changed=ev.published_changed.get(name, (0, [])),
                window=window,
                cut=cut,
                now=now,
            )
            for name in sorted(reported)
        ],
    )
