"""The skill drafts and stale published skills of one namespace, as the namespace's
worklist lists them to its writers."""

from __future__ import annotations

from datetime import datetime

from server.core.ch import own_write_reads
from server.core.datetimes import to_naive_utc
from server.core.errors import LoomServerError
from server.identity.app import skill_evidence
from server.identity.app.skills import listed_row
from server.identity.domain import skill_usage as usage
from server.identity.domain.skill_decide import evidence_of
from server.identity.domain.skill_drafts import by_skill
from server.identity.domain.skill_state import fold
from server.identity.store import skills as repo
from server.memory.domain.worklist import SKILL_EVIDENCE_CHANGED, Caller, Entry


async def waiting_drafts(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's skills whose latest revision is a draft, the oldest save first,
    then by name: the whole count, and at most `limit` of them. Each skill is taken as a
    writer of the namespace lists it (`listed_row`), which the kind's listing role
    already asked of the caller. The read has no cap, so the count is exact. A draft
    with no save time fails the kind: the time of the read would be served as a fact."""
    # A draft just saved or just decided is seen, on any replica.
    with own_write_reads():
        acts = await repo.namespace_acts(org, [namespace])
    drafts = []
    for (_, name), rows in by_skill(acts).items():
        row = listed_row(namespace, name, rows, writer=True)
        if row is None or row.open_draft is None:
            continue
        if row.open_draft.saved_at is None:
            raise LoomServerError(f"the draft of skill {name} has no save time")
        drafts.append((to_naive_utc(row.open_draft.saved_at), name, row.open_draft.revision))
    drafts.sort()
    entries = [
        Entry(
            kind="skill_draft",
            target_kind="skill",
            target_key=name,
            agent="-",
            # With the revision, what the settling op takes.
            ref=name,
            revision=revision,
            state="draft",
            label=name,
            waiting_since=saved_at,
        )
        for saved_at, name, revision in drafts[:limit]
    ]
    return len(drafts), False, entries


async def stale_published_skills(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's published skills whose served revision cites evidence that is now
    gone, superseded, expired, set aside, contradicted, upstream changed or out of date:
    oldest publish first, then by name. Checked under `usage.EVIDENCE_CHECKS_MAX`; when
    more entries wait than the cap, the count is a floor (`capped=True`). Entries name
    only the skill and its published revision, never a cited namespace or id."""
    with own_write_reads():
        acts = await repo.namespace_acts(org, [namespace])
    served_info: dict[str, tuple[tuple[str, int], int, datetime]] = {}
    for (_, name), rows in by_skill(acts).items():
        state = fold(rows)
        if state.served is None:
            continue
        saved = state.revisions.get(state.served.revision)
        if saved is None:
            continue
        published_at = state.served.row["at"]
        if published_at is None:
            raise LoomServerError(f"the published revision of skill {name} has no publish time")
        served_info[name] = (
            (name, int(saved.row["seq"])),
            state.served.revision,
            to_naive_utc(published_at),
        )
    if not served_info:
        return 0, False, []
    pairs = sorted({pair for pair, _, _ in served_info.values()})
    with own_write_reads():
        origin_rows = await repo.origins(org, namespace, pairs)
    origins = {(str(r["name"]), int(r["seq"])): str(r["origin"]) for r in origin_rows}
    cited = {name: evidence_of(origins.get(pair, "")) for name, (pair, _, _) in served_info.items()}
    taken, unchecked, _, _ = usage.evidence_checked({}, cited)
    unique_entries = list(dict.fromkeys(e for name in taken for e in cited[name]))
    if not unique_entries:
        return 0, bool(unchecked), []
    entry_states = await skill_evidence.states(org, unique_entries, strong=False)
    flagged: list[tuple[datetime, str, int]] = []
    for name in taken:
        if any(entry_states[e] != skill_evidence.AVAILABLE for e in cited[name]):
            _, revision, published_at = served_info[name]
            flagged.append((published_at, name, revision))
    flagged.sort()
    entries = [
        Entry(
            kind=SKILL_EVIDENCE_CHANGED,
            target_kind="skill",
            target_key=name,
            agent="-",
            ref=name,
            revision=revision,
            state="published",
            label=name,
            waiting_since=published_at,
        )
        for published_at, name, revision in flagged[:limit]
    ]
    return len(flagged), bool(unchecked), entries
