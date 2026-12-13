"""Wire models of `code.agent_use`, how coding agents used the code index per
repository, client and week, and of `code.agent_sessions`, the sessions behind it that
the caller may see. The report's rows, notes and closed sets are domain values
(`server.code.domain.agent_use`), which the fold builds; this module is their import
surface for the ops' readers."""

from __future__ import annotations

from datetime import date, datetime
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
    "CodeAgentSessionsInput",
    "CodeAgentSessionsOutput",
    "CodeAgentUseInput",
    "CodeAgentUseOutput",
    "Ratio",
    "SessionRow",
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


class CodeAgentSessionsInput(_KeepsNamedNamespace):
    """The coding-agent sessions of a scope the caller may see, latest activity first.

    The caller sees everyone's sessions on the namespaces it maintains, its own elsewhere.

    The scope is one repository (namespace, and branch for one of its branches), a
    repository group (repo_group), or every repository the caller reads (neither)."""

    org: str = ""
    namespace: str = Field(
        "",
        description=(
            "Any branch namespace of the repository; lists sessions on every indexed branch of it."
        ),
    )
    branch: str = Field(
        "", description="One branch namespace of that repository, to list its sessions alone."
    )
    repo_group: str = Field(
        "",
        description=(
            "A repository group, exclusive with namespace; with neither, every repository "
            "you can read."
        ),
    )
    since_days: int = Field(28, ge=1, le=180, description="Days back from now the list covers.")
    client: str = Field("", description="List one client id's sessions only.")
    limit: int = Field(50, ge=1, le=200, description="Sessions per page.")
    cursor: str = Field(
        "", description="next_cursor of the previous page, sent with the same filters."
    )

    _client = field_validator("client")(client_filter)


class SessionRow(BaseModel):
    session_id: str = Field(description="The coding agent's session id.")
    client: str = Field(description="The client of the session's latest event or call.")
    actor: str = Field(description="Who ran the session: the principal of its latest row.")
    own: bool = Field(description="The session is the caller's own.")
    first_ts: datetime = Field(description="The session's first activity in the window.")
    last_ts: datetime = Field(description="The session's latest activity in the window.")
    namespaces: list[str] = Field(description="The session's namespaces, the first 16 by name.")
    checked: int = Field(description="Local reads and searches a code hook checked.")
    answered: int = Field(description="Local reads and searches the index answered.")
    re_ran: int = Field(description="Calls the agent ran again after an answer.")
    worked_around: int = Field(description="Answered paths the agent read another way.")
    mcp_calls: int = Field(description="Code ops the agent called itself.")


class CodeAgentSessionsOutput(BaseModel):
    sessions: list[SessionRow] = Field(description="One page of sessions, latest activity first.")
    next_cursor: str = Field("", description="Pass as cursor for the next page; '' at the end.")
    visible: Literal["all", "own"] = Field(
        description=(
            "Whose sessions the list holds: everyone's to a maintainer of every repository "
            "in the scope, else the caller's own and everyone's on the namespaces it "
            "maintains."
        )
    )
    empty_reason: str = Field("", description="Why page 1 is empty; '' when it is not.")
