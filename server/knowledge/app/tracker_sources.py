"""What `knowledge.source.list` and `knowledge.source.inspect` answer of a tracker source's
teams (`linear` with team or workspace items), from the state its sync turns left
(`source_sync_linear_teams`).

A public team is shown to every caller shown the source's items. A private team, whose
issues the source withholds, is shown in full to a platform admin, by its name and the
count of what it withholds to a namespace admin, and to no one else, whose `items` leave
out its team item too.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.knowledge.api.models_sources import KnowledgeSourceTeam
from server.knowledge.app import source_controls
from server.knowledge.domain.kinds.linear import TEAM_PRIVATE, TEAMS_STATE
from server.knowledge.domain.sources import KnowledgeSource, json_object, reads_issues

MAX_TEAMS_SHOWN = 500  # not a setting: wire contract


async def listed(src: KnowledgeSource, state: Mapping[str, str] | None) -> dict[str, Any]:
    """`items`, `teams` and `teams_total` of a tracker source of team or workspace items,
    as far as the caller is shown them; {} for any other source."""
    if not reads_issues(src):
        return {}
    raw = json_object((state or {}).get("detail", "")).get(TEAMS_STATE)
    entries = raw if isinstance(raw, dict) else {}
    teams = [_team(str(k), v) for k, v in entries.items() if isinstance(v, dict)]
    items = src.items
    if private := {t.id for t in teams if t.private}:
        view = await source_controls.private_view(src)
        teams = [s for t in teams if (s := _shown(t, view)) is not None]
        if view == "none":
            items = [i for i in items if i.get("type") != "team" or i.get("id") not in private]
    teams.sort(key=lambda t: (t.name.lower(), t.id))
    return {"items": items, "teams": teams[:MAX_TEAMS_SHOWN], "teams_total": len(teams)}


def _team(team_id: str, entry: Mapping[str, Any]) -> KnowledgeSourceTeam:
    private = bool(entry.get("private"))
    return KnowledgeSourceTeam(
        id=team_id,
        key=str(entry.get("key") or ""),
        name=str(entry.get("name") or ""),
        status=str(entry.get("status") or "ok"),
        private=private,
        withheld=_count(entry.get("withheld")) if entry.get("status") == TEAM_PRIVATE else None,
        documents=_count(entry.get("documents")),
    )


def _count(value: Any) -> int | None:
    text = str(value or "")
    return int(text) if text.isdigit() else None


def _shown(
    team: KnowledgeSourceTeam, view: source_controls.PrivateView
) -> KnowledgeSourceTeam | None:
    if not team.private or view == "full":
        return team
    if view == "none":
        return None
    return team.model_copy(update={"documents": None})


__all__ = ["MAX_TEAMS_SHOWN", "listed"]
