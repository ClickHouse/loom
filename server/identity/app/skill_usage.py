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
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError
from server.identity.api.models_skills import (
    SkillFetches,
    SkillFetchSubject,
    SkillUsage,
    SkillUsageInput,
    SkillUsageOutput,
)
from server.identity.app import skills
from server.identity.app.registration import namespace_retention_days
from server.identity.domain import skill_usage as usage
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
    window: int,
    cut: bool,
    now: datetime,
) -> SkillUsage:
    fetches = usage.counts(groups, revisions, INSPECTOR_CONSUMERS)
    codes = usage.stale_codes(
        state,
        writer=writer,
        unknown_operation=bool(unknown & _served_names(state)),
        now=now,
        fork=fork,
    )
    who = usage.subjects(groups, revisions) if input.by_subject else []
    return SkillUsage(
        namespace=input.namespace,
        name=name,
        published_revision=state.served.revision if state.served else 0,
        published_at=state.served.row["at"] if state.served else None,
        fetches=[SkillFetches(**f._asdict()) for f in fetches],
        stale=codes,
        # A cut read hides no fetch of a skill that never published: it asked for none.
        statement=usage.skill_statement(fetches, codes, window, cut=cut and bool(revisions)),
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


async def _fork_codes(org: str, namespace: str, reported: Mapping[str, SkillState]) -> _ForkCodes:
    """What the originals of the reported forks say of them.

    A fold names the row that decides a skill's lineage (`nearest_import`) and holds no
    `origin`, so one read by key answers the `origin` of those rows, and a row it does
    not answer is no lineage. One more read answers what the originals serve, in the
    namespaces the caller may read and at most `FORK_NAMESPACES_MAX` of them, as a
    session's listing reads it. Both run only when a reported skill holds an imported
    save, and a read that fails raises: a report is never answered as if no original
    had moved on."""
    imports = {
        name: nearest
        for name in sorted(reported)
        if (nearest := nearest_import(reported[name], _compared(reported[name])))
    }
    if not imports:
        return _ForkCodes({}, 0, 0)
    pairs = [(name, int(nearest.row["seq"])) for name, nearest in imports.items()]
    # A fork or an archive another replica wrote a moment ago is seen, as the acts are.
    with own_write_reads():
        rows = await repo.origins(org, namespace, pairs)
    recorded = {
        (str(row["name"]), int(row["seq"])): lineage
        for row in rows
        if (lineage := forked_from_of(str(row["origin"])))
    }
    # In the order of the forks' names, which the cap below follows.
    forks = {pair[0]: recorded[pair] for pair in pairs if pair in recorded}
    readable, _, _ = await skills.reach(
        org, list(dict.fromkeys(original["namespace"] for original in forks.values()))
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
            f"`by_subject` names who fetched a skill: it needs admin on {input.namespace!r}"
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
    forks = await _fork_codes(
        input.org, input.namespace, {name: state for name, (state, _) in reported.items()}
    )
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
                window=window,
                cut=cut,
                now=now,
            )
            for name in sorted(reported)
        ],
    )
