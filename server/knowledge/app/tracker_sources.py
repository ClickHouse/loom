"""What `knowledge.source.list` and `knowledge.source.inspect` answer of a tracker source's
teams (`linear` with team or workspace items), from the state its sync turns left
(`source_sync_linear_teams`): a source in the mirror's own state row there, any other's
namespace row.

Each team, and the team item that names it, is shown as `source_items_view` judges it:
a team whose copies admit the caller, or which the source reads for every reader of its
namespace, in full; a platform admin every team in full; a namespace admin a private
team the caller is not admitted to by its name and state alone; anyone else nothing of
it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.knowledge.api.models_sources import KnowledgeSourceTeam
from server.knowledge.app import source_items_view
from server.knowledge.domain.kinds.linear import TEAM_PRIVATE, TEAMS_STATE
from server.knowledge.domain.sources import (
    KnowledgeSource,
    json_object,
    linear_mirrored,
    reads_issues,
)

MAX_TEAMS_SHOWN = 500  # not a setting: wire contract


async def listed(
    src: KnowledgeSource, state: Mapping[str, str] | None, seen: source_items_view.Seen
) -> dict[str, Any]:
    """`items`, `teams` and `teams_total` of a tracker source of team or workspace items,
    as far as `seen` shows them to the caller; {} for any other source. `state` is the
    source's namespace row; a source in the mirror's own row there is `seen`'s."""
    if not reads_issues(src):
        return {}
    if linear_mirrored(src):
        state = seen.team_states.get(src.source_id)
    raw = json_object((state or {}).get("detail", "")).get(TEAMS_STATE)
    entries = raw if isinstance(raw, dict) else {}
    teams = [_team(str(k), v) for k, v in entries.items() if isinstance(v, dict)]
    view = seen.team_view(src, teams)
    shown = source_items_view.apply_teams(teams, view)
    shown.sort(key=lambda t: (t.name.lower(), t.id))
    return {
        "items": source_items_view.apply_team_items(src.items, view),
        "teams": shown[:MAX_TEAMS_SHOWN],
        "teams_total": len(shown),
    }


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
        acl_state=str(entry.get("acl_state") or ""),
    )


def _count(value: Any) -> int | None:
    text = str(value or "")
    return int(text) if text.isdigit() else None


__all__ = ["MAX_TEAMS_SHOWN", "listed"]
