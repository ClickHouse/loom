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


async def _administers(org: str, namespace: str) -> bool:
    """Whether the caller holds ADMIN on the namespace. With sign-in off every
    namespace is the one user's."""
    # Lazy: server.auth.context pulls in authz, which imports the op modules.
    from server.auth.authz import CachedGate
    from server.auth.context import current_auth
    from server.operations.base import Role

    auth = current_auth()
    if auth is None:
        return not settings.auth_actually_required()
    return await CachedGate(auth, org).admits(namespace, Role.ADMIN)


def _names_unknown_operation(state: SkillState) -> bool:
    """Whether the served revision's stored names hold one this build's registry does
    not serve. The names are the ones its save took from the text."""
    served = state.revisions.get(state.served.revision) if state.served else None
    if served is None:
        return False
    return any(not op.known for op in skills.stored_operations(served.row["op_names"]))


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
    window: int,
    now: datetime,
) -> SkillUsage:
    fetches = usage.counts(groups, revisions, INSPECTOR_CONSUMERS)
    codes = usage.stale_codes(
        state, writer=writer, unknown_operation=_names_unknown_operation(state), now=now
    )
    who = usage.subjects(groups, revisions) if input.by_subject else []
    return SkillUsage(
        namespace=input.namespace,
        name=name,
        published_revision=state.served.revision if state.served else 0,
        published_at=state.served.row["at"] if state.served else None,
        fetches=[SkillFetches(**f._asdict()) for f in fetches],
        stale=codes,
        statement=usage.skill_statement(fetches, codes, window),
        subjects=[SkillFetchSubject(**s._asdict()) for s in who],
    )


async def handle_skill_usage(input: SkillUsageInput) -> SkillUsageOutput:
    readable, writable = await skills._reach(input.org, [input.namespace])
    if input.by_subject and not await _administers(input.org, input.namespace):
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
    return SkillUsageOutput(
        window_days=window,
        statement=usage.report_statement(
            days=input.days,
            kept_days=kept,
            listed=listed,
            cut=len(found) > usage.FETCH_GROUPS_MAX,
        ),
        skills=[
            _usage(input, name, *reported[name], groups, writer=writer, window=window, now=now)
            for name in sorted(reported)
        ],
    )
