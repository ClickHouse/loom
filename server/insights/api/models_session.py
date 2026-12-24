"""Wire models of `session.receipt`, what one coding session cost and what memory it was
served, and of `session.list`, the sessions a caller may ask it for. The cost lines and the
reads are domain values (`server.insights.domain.session_receipt`), which its functions
build."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from server.code.domain.clients import ID_RE
from server.code.domain.index.remote import RepoReference
from server.core.naming import named
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.insights.domain.session_receipt import MemoryRead, ReadTotals, SessionCost
from server.operations.arguments import PerItemInput
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyResume

_ID = re.compile(ID_RE)

Part = Literal["cost", "reads"]


class SessionReceiptInput(ReplyResume, PerItemInput, AudienceInput):
    """What one coding session cost and what memory it was served: every session in a
    namespace you administer, your own elsewhere. Name the session (session_id) or a run
    whose session it is (run_id)."""

    org: str
    session_id: str = Field(
        default="",
        max_length=128,
        description="The session to read; give exactly one of session_id and run_id.",
    )
    run_id: str = Field(
        default="",
        max_length=128,
        description="A run whose session to read; give exactly one of session_id and run_id.",
    )
    since_hours: int = Field(
        default=720,
        ge=1,
        le=4320,
        description="Hours back from now to read; a run that began earlier widens it.",
    )
    include: list[Part] = Field(
        default=["cost", "reads"],
        min_length=1,
        max_length=2,
        description="The parts to answer: cost, reads, or both (the default).",
    )
    limit: int = Field(default=200, ge=1, le=1000, description="Reads per page.")
    cursor: str = Field(
        default="", description="next_cursor of the previous page, sent with the same filters."
    )

    @field_validator("session_id", "run_id")
    @classmethod
    def _sentinel_names_none(cls, v: str) -> str:
        """SENTINEL, which an SDK Agent stamps on a field its caller leaves out, is no
        target."""
        return named(v) or ""

    # That exactly one is given is the handler's rule: a model rule would answer a caller
    # before the transport's gates refuse it.
    @model_validator(mode="after")
    def _session_form(self) -> Self:
        if self.session_id and not _ID.fullmatch(self.session_id):
            raise ValueError(
                "session_id must be 1 to 128 ASCII letters, digits, '_', '.', ':' or '-'"
            )
        return self


class Silent(BaseModel):
    """How often the client considered a recall and made none."""

    total: int = Field(description="Over every reason.")
    by_reason: dict[str, int] = Field(description="By the client's reason.")


class ReceiptCoverage(BaseModel):
    receipts_on: bool = Field(description="The server records which memories a read serves.")
    kept_since: datetime | None = Field(
        description="Reads before this are no longer kept; null when the session began later."
    )
    truncated: bool = Field(
        description="The session has more reads, namespaces or runs than were read."
    )
    starts_before: bool = Field(
        description="The session began before what was read, so its start may be missing."
    )


class SessionReceiptOutput(AudienceEcho):
    session_id: str = Field(description="The session read; '' when a run names none you see.")
    client: str = Field(description="The coding client; '' when not known.")
    repo: str = Field(description="The repository its latest run named; '' when not known.")
    branch: str = Field(description="The branch its latest run named; '' when not known.")
    first_ts: datetime | None = Field(description="The first activity read; null when none.")
    last_ts: datetime | None = Field(description="The last activity read; null when none.")
    own: bool = Field(description="Some of the session's calls are the caller's own.")
    running: bool = Field(description="The client has not closed the session yet.")
    empty_reason: str = Field(description="no_such_session when you see nothing of it, else ''.")
    cost: SessionCost | None = Field(
        description="What it cost; null when not asked for or, as `degraded` then says, unread."
    )
    reads: list[MemoryRead] | None = Field(
        description="This page of its memory reads, in order; null as cost is."
    )
    totals: ReadTotals | None = Field(description="Counts over every page; null as reads is.")
    silent: Silent = Field(description="The recalls the client considered and did not make.")
    silent_known: bool = Field(
        description="The client counted them: it does so when the session closes."
    )
    coverage: ReceiptCoverage | None = Field(
        description="What the answer could not read; null when you see nothing."
    )
    next_cursor: str = Field(
        default="", description="Pass as cursor for the next page; '' at the end."
    )


class SessionListInput(ReplyResume):
    """The coding sessions you may see, latest activity first: your own, or with a namespace
    you administer everyone's there. A session is listed for 30 days after its last run."""

    org: str
    namespace: str = Field(
        default="", description="List this namespace's sessions; without it, your own anywhere."
    )
    repo: RepoReference = Field(
        default="",
        max_length=512,
        description="A repository: its remote URL, owner/name or id.",
    )
    branch: str = Field(default="", max_length=256, description="A branch, by its exact name.")
    limit: int = Field(default=20, ge=1, le=100, description="Sessions per page.")
    fields: list[str] | None = Field(
        default=None,
        fail_fast=True,
        description="Session fields to return beside session_id; default all.",
    )
    cursor: str = Field(
        default="", description="next_cursor of the previous page, sent with the same filters."
    )

    @field_validator("namespace")
    @classmethod
    def _sentinel_names_none(cls, v: str) -> str:
        return named(v) or ""


class SessionListRow(ProjectedRow):
    session_id: str = Field(description="Pass to session.receipt.")
    client: str = Field(description="The client of its latest run.")
    own: bool = Field(description="Its latest run is the caller's own.")
    first_ts: datetime = Field(description="When its first listed run began.")
    last_ts: datetime = Field(description="Its last activity.")
    repo: str = Field(description="The repository its latest run named; '' when not known.")
    branch: str = Field(description="The branch its latest run named; '' when not known.")
    memories_served: int = Field(
        description=(
            "Memories served to its calls, once for each answer they were in; a call that "
            "named only a run is not counted."
        )
    )


class SessionListOutput(BaseModel):
    sessions: list[SessionListRow] = Field(description="One page, latest activity first.")
    next_cursor: str = Field(
        default="", description="Pass as cursor for the next page; '' at the end."
    )
