"""Wire models of the user-correction ops (`ops_user_corrections`): the turns where a user
corrected the coding agent, which session captures record as private events."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class UserCorrectionEvent(BaseModel):
    """One user correction a session capture recorded."""

    # The event's id, stable across replays of its capture.
    event_id: str
    # When the correcting turn was said (else the capture's observation date).
    observed_at: datetime
    # The session the turn is in, which is also its Conversations thread.
    session_id: str
    # Who corrected the agent: the person behind the capture's credential (`kind:subject`).
    author: str
    # The snake_case name of what was wrong, as a memory key names it.
    subject: str
    # What was wrong, one line of at most 80 characters.
    claim: str
    # What to do instead, one line of at most 80 characters.
    instruction: str
    # The correcting turn's text, at most 400 characters; '' when the namespace was not
    # recording conversations at capture time.
    excerpt: str = ""
    # The memory the user said is wrong; '' when the correction names none.
    memory_key: str = ""
    # True when the session was served that memory (its plugin's served keys, or a read
    # under its session or run).
    served: bool = False
    # The memory that already states the instruction.
    stated_key: str = ""
    # The turn's id in its Conversations thread.
    msg_id: str = ""
    # True once the author or an admin dismissed the event.
    dismissed: bool = False
    # The offer the event counts toward: corrections in one repository that name the same
    # stated memory, else the same contradicted memory, else the same subject, share it.
    offer_id: str


class UserCorrectionsListInput(BaseModel):
    """List the user corrections session captures recorded in a namespace, with the
    namespace's totals. A reader sees their own; an admin may ask for every author's; a
    token narrowed below the namespace reads the totals only."""

    org: str
    namespace: str
    # "mine" lists the caller's own corrections; "all" lists every author's for an admin of
    # the namespace and answers totals only to anyone else; default "mine".
    scope: Literal["mine", "all"] = "mine"
    # How many ISO weeks back, this one included, the totals and events reach (1-12);
    # default 12.
    weeks: int = Field(default=12, ge=1, le=12)
    # True also lists dismissed corrections; default false.
    include_dismissed: bool = False
    # The most events returned, newest first (1-200); default 50.
    limit: int = Field(default=50, ge=1, le=200)


class UserCorrectionsListOutput(BaseModel):
    """A namespace's correction totals and the events the caller may read."""

    # Whether a session capture here that declares it counts user corrections now: the
    # server settings allow it, the namespace's switch is not off and every replica is ready.
    counting: bool
    # "own" (the caller's events), "all" (every author's) or "totals" (no event).
    shown: Literal["own", "all", "totals"]
    # The namespace's corrections over `weeks`, dismissed ones left out.
    corrections: int
    # The namespace's user turns captures examined over `weeks`.
    turns: int
    # The events `shown` names, newest first; empty for totals.
    events: list[UserCorrectionEvent] = Field(default_factory=list)
