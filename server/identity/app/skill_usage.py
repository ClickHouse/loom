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
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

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
from server.identity.domain.skill_state import SkillState, fold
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
    window: int,
    cut: bool,
    now: datetime,
) -> SkillUsage:
    fetches = usage.counts(groups, revisions, INSPECTOR_CONSUMERS)
    codes = usage.stale_codes(
        state, writer=writer, unknown_operation=bool(unknown & _served_names(state)), now=now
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
        statement=usage.report_statement(days=input.days, kept_days=kept, listed=listed, cut=cut),
        skills=[
            _usage(
                input,
                name,
                *reported[name],
                groups,
                writer=writer,
                unknown=unknown,
                window=window,
                cut=cut,
                now=now,
            )
            for name in sorted(reported)
        ],
    )
