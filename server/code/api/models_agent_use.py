"""Wire models of `code.agent_use`: how coding agents used the code index, per
repository, client and week. The report's rows, notes and closed sets are domain values
(`server.code.domain.agent_use`), which the fold builds; this module is their import
surface for the op's readers."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from server.code.api.models_common import _KeepsNamedNamespace
from server.code.domain.agent_use import (
    EMPTY_REASONS,
    NEW_OP_KEYS,
    NOTE_CODES,
    AgentUseNote,
    AgentUseRow,
    Ratio,
    TopPath,
)
from server.code.domain.clients import CLIENT_IDS

__all__ = [
    "EMPTY_REASONS",
    "NEW_OP_KEYS",
    "NOTE_CODES",
    "AgentUseNote",
    "AgentUseRow",
    "CodeAgentUseInput",
    "CodeAgentUseOutput",
    "Ratio",
    "TopPath",
    "client_filter",
]


def client_filter(v: str) -> str:
    """'' (every client) or one of CLIENT_IDS."""
    if v and v not in CLIENT_IDS:
        raise ValueError(f"client must be one of {', '.join(CLIENT_IDS)}")
    return v


class CodeAgentUseInput(_KeepsNamedNamespace):
    """How coding agents used the code index, per repository, client and week.

    The scope is one repository (namespace, and branch for one of its branches), a
    repository group (repo_group), or every repository the caller reads (neither)."""

    org: str = ""
    namespace: str = Field(
        "",
        description=(
            "Any branch namespace of the repository; the report covers every indexed branch of it."
        ),
    )
    branch: str = Field(
        "", description="One branch namespace of that repository, to report it alone."
    )
    repo_group: str = Field(
        "",
        description=(
            "A repository group to report, exclusive with namespace; with neither, every "
            "repository you can read."
        ),
    )
    since_days: int = Field(28, ge=1, le=180, description="Days back from now the report covers.")
    client: str = Field("", description="Report one client id only.")

    _client = field_validator("client")(client_filter)


class CodeAgentUseOutput(BaseModel):
    summary: str = Field(description="One sentence on the report, or why it is empty.")
    scope: Literal["repository", "repo_group", "readable"] = Field(
        description="The form of the request's scope: one repository, a group, or all."
    )
    since: date = Field(description="The first day the report covers, UTC.")
    first_event: date | None = Field(
        description="The day of the scope's first hook event in the window; null with none."
    )
    rows: list[AgentUseRow] = Field(
        description="One per repository, client and week with any activity."
    )
    totals: list[AgentUseRow] = Field(
        description=(
            "One per client: its rows' counts summed, and its sessions counted once across "
            "repositories and weeks."
        )
    )
    top_paths: list[TopPath] = Field(
        description="Up to 20 answered paths agents re-ran or worked around most."
    )
    sessions_visible: Literal["all", "own"] = Field(
        description=(
            "Whose sessions the scope shows the caller: everyone's to a maintainer of "
            "every repository in it, else the caller's own."
        )
    )
    empty_reason: str = Field("", description="Why rows is empty; '' when it is not.")
    notes: list[AgentUseNote] = Field(
        default_factory=list, description="What the counts leave out, and the next step."
    )
    method: str = Field(description="How the token estimate is computed.")
