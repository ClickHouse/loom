"""The wire models of a source's audience admission: the bots a collection admin enrols on
a source read per item, each bound to group audiences, and the dry run that precedes a
binding (`audience_admission` on knowledge.source.update)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AUDIENCE_MAX_CHARS
from server.knowledge.domain.audience_admission import (
    CONVERSATION_RE,
    MAX_BINDINGS,
)

# not a setting: the longest login handle or address a binding's accountable person is sent as
ACCOUNTABLE_MAX_CHARS = 320
# not a setting: the longest bot name a binding names
BOT_MAX_CHARS = 128


# Closed: an unknown key is refused by name, since a misspelt `accountable` would make the
# caller the accountable person.
class KnowledgeSourceAudienceBinding(ClosedModel):
    """One group audience an enrolled bot answers under on the source."""

    group: str = Field(
        max_length=AUDIENCE_MAX_CHARS,
        description="The audience, `group:<id>`, as the bot's requests name it; the id is a "
        "group entry of the source's access lists, whose members its group evidence holds.",
    )
    conversation: str = Field(
        "",
        pattern=CONVERSATION_RE,
        description="The private conversation the bot answers the group's members in, by "
        "the id a chat source of the same collection holds it under; '' with host_enforced.",
    )
    host_enforced: bool = Field(
        False,
        description="The bot's host keeps its answers to the group's members, so the binding "
        "names no conversation.",
    )
    accountable: str | None = Field(
        None,
        max_length=ACCOUNTABLE_MAX_CHARS,
        description="The active person accountable for the binding, by login handle or "
        "verified address; null for the caller. Every item the bot reads under the "
        "audience must admit them too.",
    )


class KnowledgeSourceAudienceEnrolment(ClosedModel):
    """A bot enrolled on the source and the audiences it is bound to."""

    bot: str = Field(min_length=1, max_length=BOT_MAX_CHARS, description="The bot, by name.")
    bindings: list[KnowledgeSourceAudienceBinding] = Field(
        min_length=1, max_length=MAX_BINDINGS, fail_fast=True, description="Its audiences."
    )


class KnowledgeSourceAudienceBindingStored(BaseModel):
    """A binding as the source stores it."""

    group: str
    # '' with host_enforced.
    conversation: str
    host_enforced: bool
    # The accountable person's login handle.
    accountable: str


class KnowledgeSourceAudienceEnrolmentStored(BaseModel):
    """A bot enrolled on the source, as stored."""

    bot: str
    bindings: list[KnowledgeSourceAudienceBindingStored]


ConversationState = Literal[
    "", "private", "not_read_yet", "members_unread", "members_over_limit", "not_readable"
]
BindingWarning = Literal[
    "group_unresolved",
    "group_too_small",
    "group_too_large",
    "accountable_reads_fewer",
    "accountable_erased",
    "accountable_not_presenting",
    "members_not_presenting",
    "conversation_not_read_yet",
    "conversation_unreadable",
    "items_uncounted",
]


class KnowledgeSourceAudienceBindingPreview(BaseModel):
    """What one binding admits now: how many of the source's copies the bot would read
    under the audience. Counts read the lists the source holds; the read checks each item
    again, so a count is an estimate of what a read serves."""

    bot: str
    group: str
    conversation: str
    host_enforced: bool
    accountable: str
    # The conversation's state in the chat source that holds it: `private` (its members
    # were read), `not_read_yet` (no sync read it yet), `members_unread` or
    # `members_over_limit` (its member list did not read), `not_readable` (the source
    # stopped reading it); '' with host_enforced.
    conversation_state: ConversationState = ""
    # The members the group resolves to through the source's group evidence within the
    # source's bound; null when it does not resolve, or past the most the group may have.
    members: int | None = None
    # Whether `members` lies within knowledge_audience_admission_min_members and _max_members:
    # outside them the bot reads no per-item item under the audience.
    members_within_bounds: bool = False
    # An observed source's: the members, and whether the accountable person, present their
    # own account with a fresh listing; null for another source.
    members_presenting: int | None = None
    accountable_presenting: bool | None = None
    # The source's copies counted; null when there are more lists than one dry run reads.
    items: int | None = None
    # Of those, the copies whose list admits every member and the accountable person: what
    # the bot reads under the audience.
    items_admitted: int | None = None
    # The copies whose list admits every member, and those that admit the accountable person.
    items_members: int | None = None
    items_accountable: int | None = None
    # Why the binding admits less than it might: the group's size or evidence, the
    # accountable person admitted to fewer copies than the members together or erased (a
    # user erasure wrote `<erased>` in their place: the binding admits nothing), an observed
    # source's members or accountable person not presenting, a conversation not read yet
    # or whose member list does not read (`conversation_unreadable`: its state is
    # `members_unread`, `members_over_limit` or `not_readable`), or copies too many to
    # count.
    warnings: list[BindingWarning] = Field(default_factory=list)


class KnowledgeSourceAudienceBotPreview(BaseModel):
    """What an enrolled bot's writes cost once it reads an admitted item."""

    bot: str
    # Whether its host keeps the people and audiences it reads for apart.
    isolates_contexts: bool
    # The write cost, in words: a write after an admitted read is labelled or kept.
    write_cost: str
    # What lowers it ('' when nothing does): a platform admin's registration of the bot
    # with isolates_contexts.
    remedy: str = ""


class KnowledgeSourceAudienceAdmission(BaseModel):
    """A source's audience admission after a call that sent it, or as its dry run would
    store it."""

    # The bots enrolled, each with its bindings, as stored after the call or as the dry run
    # would store them; [] for none.
    enrolments: list[KnowledgeSourceAudienceEnrolmentStored] = Field(default_factory=list)
    # The group sizes a binding's group must lie within.
    min_members: int
    max_members: int
    # A dry run: each binding with what it admits, and each bot's write cost; [] otherwise.
    bindings: list[KnowledgeSourceAudienceBindingPreview] = Field(default_factory=list)
    bots: list[KnowledgeSourceAudienceBotPreview] = Field(default_factory=list)
    # A dry run: what the confirm sends as preview_sha256; '' otherwise.
    preview_sha256: str = ""


__all__ = [
    "ACCOUNTABLE_MAX_CHARS",
    "BOT_MAX_CHARS",
    "BindingWarning",
    "ConversationState",
    "KnowledgeSourceAudienceAdmission",
    "KnowledgeSourceAudienceBinding",
    "KnowledgeSourceAudienceBindingPreview",
    "KnowledgeSourceAudienceBindingStored",
    "KnowledgeSourceAudienceBotPreview",
    "KnowledgeSourceAudienceEnrolment",
    "KnowledgeSourceAudienceEnrolmentStored",
]
