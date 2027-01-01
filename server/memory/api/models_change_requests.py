"""What agents ask a person to change on a pinned or protected memory: the request
(`memory.suggest_change`), the cards a person reads (`memory.change_requests`) and their
decision (`memory.change_request_decide`)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.content_tag import CONTENT
from server.core.naming import SENTINEL
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.memory.api.models_common import IdentityName, version_number
from server.memory.domain.change_requests import MAX_REASON, encodes
from server.memory.domain.protection import Action
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.reply_shape import ReplyResume

_Value = dict[str, Any] | list[Any] | str | int | float | bool
_FINGERPRINT = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class SuggestChangeInput(BaseModel):
    """Ask a person to change a memory that is pinned or protected, after a write to it was
    refused. The memory stays as it is: the request waits in Review until a person accepts
    or rejects it. A refusal's `next` is this call, ready to send.

    Name the memory by `memory_id` or `memory_key`."""

    org: str
    namespace: str
    # The memory's id, as the refusal names it; "" (the default) to name it by key.
    memory_id: str = Field(default="", max_length=64)
    # The memory's key; "" (the default) to name it by id.
    memory_key: str = Field(default="", max_length=512)
    # What to change: `text` replaces the text with `value`; the others are `delete`,
    # `retire`, `move`, `unpin`, `unverify` (remove a person's verification), `lower` (its
    # confidence), `reject` and `expire` (sooner than it does).
    action: Action = "text"
    # The new text, whole, with action `text` alone.
    value: Annotated[_Value | None, LEDGER_WITHHELD] = None
    # Why, for the person who decides; "" (the default) for none.
    reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=MAX_REASON)
    # The version you read, from the refusal or a read, as an integer or decimal text; None
    # (the default) for the current one. The person is told when the memory changed since.
    if_version: int | str | None = None
    # The agent that asks. The card names it.
    agent: str = Field(default="", json_schema_extra=MCP_HIDDEN)
    # The session that asks: one that asks again adds no ask. An empty one is none, as `-`.
    session_id: IdentityName = Field(default=SENTINEL, json_schema_extra=MCP_HIDDEN)
    # The run that asks, where no session is named.
    run_id: str = Field(default="", json_schema_extra=MCP_HIDDEN)

    @field_validator("if_version")
    @classmethod
    def _decimal_version(cls, v: int | str | None) -> int | None:
        return None if v is None else version_number(v)

    @model_validator(mode="after")
    def _one_memory_and_its_text(self) -> Self:
        if bool(self.memory_id) == bool(self.memory_key):
            raise ValueError("name the memory by `memory_id` or by `memory_key`")
        if self.action == "text" and (self.value is None or self.value == ""):
            raise ValueError("action `text` needs the new text as `value`")
        if self.action != "text" and self.value is not None:
            raise ValueError("`value` goes with action `text` alone")
        if not encodes(self.value):
            raise ValueError("`value` holds half of a surrogate pair, which UTF-8 cannot encode")
        return self


class SuggestChangeOutput(BaseModel):
    # True when the request waits for a person. False when it holds already or a person
    # rejected it (`rejected_on`): do not send it again.
    recorded: bool
    # How many sessions asked for this change, this one included; 0 when not recorded.
    asked: int = 0
    # How many agents did.
    agents: int = 0
    # The day (UTC) a person rejected this change; None when nobody did.
    rejected_on: date | None = None


class ChangeRequestsInput(ReplyResume, PerItemInput, AudienceInput):
    """What agents ask a person to change on the namespace's pinned and protected memories:
    one card a memory, the one asked about last first."""

    org: str
    namespace: str
    # Read with sequential consistency, so a list asked right after a decision shows it
    # on whichever replica answers (the dashboard sends it then); default false.
    fresh: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # At most this many cards returned; default 20.
    limit: int = Field(default=20, ge=1, le=100)
    # The `next_cursor` of the answer before; "" (the default) reads the first page.
    cursor: str = Field(default="", max_length=512)


class CurrentMemory(BaseModel):
    """The memory as it is now, which a decision sends back as its `if_version`."""

    # Its text; None when `withheld`.
    value: Annotated[_Value | None, CONTENT] = None
    # True for a high-sensitivity memory: open it to read its text.
    withheld: bool = False
    # Its version, and as decimal text, since a JavaScript number rounds one this large.
    version: int
    version_text: str
    # Who wrote that version, and when (UTC).
    changed_by: str = ""
    changed_at: datetime | None = None
    # `imported` or `external` when that version's text was copied from outside Loom,
    # `imported` for a row that names no class (`provenance.fenced_class`); "" for Loom's
    # own text.
    source_class: str = ""


class ChangeSuggestion(BaseModel):
    # The change's own id, which a decision names.
    fingerprint: str
    # What the agent asks: as `memory.suggest_change` takes it.
    action: str
    # The suggested text, for action `text`; None for any other, and where the memory's own
    # is `withheld`.
    value: Annotated[_Value | None, CONTENT] = None
    # Why, in the words of the last agent that asked; "" for none, and where the memory's
    # text is `withheld`.
    reason: Annotated[str, CONTENT] = ""
    # How many sessions asked for it, and how many agents did.
    asked: int
    agents: int
    # The last agent that asked; "" when it named itself nowhere.
    asked_agent: str = ""
    # When it was last asked (UTC).
    asked_at: datetime
    # Who changed the memory's text after that agent read it, and when; "" and None while
    # the text is the one it read.
    changed_by: str = ""
    changed_at: datetime | None = None


class ChangeRequestCard(BaseModel):
    memory_id: str
    memory_key: str
    current: CurrentMemory
    # The changes asked for, newest first, at most 20.
    suggestions: list[ChangeSuggestion]
    # How many more there are.
    more_suggestions: int = 0
    # Whether this caller may accept or reject them: a person, on their own call, who may
    # write to the namespace.
    may_decide: bool = False


class ChangeRequestsOutput(AudienceEcho):
    cards: list[ChangeRequestCard] = Field(default_factory=list)
    # The cards waiting whose memory the caller may read, up to 1,000.
    total: int = 0
    # True when more than 1,000 cards wait: the list holds the newest 1,000.
    truncated: bool = False
    # Send it as `cursor` to read the next page; "" when the list ended.
    next_cursor: str = ""


class ChangeRequestDecideInput(BaseModel):
    """Accept or reject what an agent asked for. Accepting writes the suggested text as
    your own change and keeps the pin and the protection; rejecting closes the request, and
    the same change is not filed again. Only a person decides, over the dashboard, the CLI
    or an SDK."""

    org: str
    namespace: str
    memory_id: str = Field(min_length=1, max_length=64)
    # The suggestion's `fingerprint`.
    fingerprint: Annotated[str, _FINGERPRINT]
    # `accept`, for a new text that is not `withheld`, or `reject`.
    decision: Literal["accept", "reject"]
    # The memory's version on the card you read (`current.version_text`), as an integer or
    # decimal text. Nothing is written when the memory changed since (409 `MEMORY_MOVED`).
    if_version: int | str

    @field_validator("if_version")
    @classmethod
    def _decimal_version(cls, v: int | str) -> int:
        return version_number(v)


class ChangeRequestDecideOutput(BaseModel):
    # False when no such request waits: it was decided, or the memory settled it.
    decided: bool
    # The request's state now: `accepted`, `rejected` or `closed`; "" for one never asked.
    state: str = ""
