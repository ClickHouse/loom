"""What `knowledge.source.list` and `knowledge.source.inspect` answer of a tracker source's
teams (`linear` with team or workspace items), from the state its sync turns left
(`source_sync_linear_teams`).

A public team is shown to every caller shown the source's items. A private team, whose
issues the source withholds, is shown in full to a platform admin, by its name and the
count of what it withholds to a namespace admin, and to no one else.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from server.auth import authz
from server.auth.context import current_auth
from server.knowledge.api.models_sources import KnowledgeSourceTeam
from server.knowledge.app import source_controls
from server.knowledge.domain.kinds.linear import TEAM_PRIVATE, TEAMS_STATE
from server.knowledge.domain.sources import KnowledgeSource, json_object, reads_issues

MAX_TEAMS_SHOWN = 500  # not a setting: wire contract

_View = Literal["full", "names", "none"]


async def listed(src: KnowledgeSource, state: Mapping[str, str] | None) -> dict[str, Any]:
    """`teams` and `teams_total` of a tracker source of team or workspace items, as far as
    the caller is shown them; {} for any other source."""
    if not reads_issues(src):
        return {}
    raw = json_object((state or {}).get("detail", "")).get(TEAMS_STATE)
    entries = raw if isinstance(raw, dict) else {}
    teams = [_team(str(k), v) for k, v in entries.items() if isinstance(v, dict)]
    if any(t.private for t in teams):
        view = await _view(src)
        teams = [s for t in teams if (s := _shown(t, view)) is not None]
    teams.sort(key=lambda t: (t.name.lower(), t.id))
    return {"teams": teams[:MAX_TEAMS_SHOWN], "teams_total": len(teams)}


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


async def _view(src: KnowledgeSource) -> _View:
    """How much of a private team the caller is shown: `full` for a platform admin,
    `names` for a namespace admin, `none` for anyone else."""
    if authz.is_platform_admin(current_auth()):
        return "full"
    return "names" if await source_controls.is_admin(src.org, src.namespace) else "none"


def _shown(team: KnowledgeSourceTeam, view: _View) -> KnowledgeSourceTeam | None:
    if not team.private or view == "full":
        return team
    if view == "none":
        return None
    return team.model_copy(update={"documents": None})


__all__ = ["MAX_TEAMS_SHOWN", "listed"]
