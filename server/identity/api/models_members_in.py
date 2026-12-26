"""identity.members_in: wire models.

A bot registered with audience groups asks whether every person in a list is a member of
`group`, one of those groups, before it answers in a conversation under the group's
audience. The answer is one boolean and a count: it names no person and no group.
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import ConfigDict, Field, StringConstraints

from server.core.principals import ID_PATTERN
from server.core.read_envelope import SparseEnvelope
from server.operations.reply_shape import ReplyResume

# A larger conversation splits its list or answers under an open audience.
# not a setting: the op's wire bound, stated in its input schema, the SDKs and the guide
MAX_MEMBERS_PER_CHECK: Final = 1000

_Person = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]


class IdentityMembersInInput(ReplyResume):
    """Whether every person in a list is a member of `group`, one of this bot's audience groups.

    Called by the bot with its own token, registered with the group (`loom bot create
    --audience-groups`). Any other caller, and any group the bot is not registered for, gets
    the same refusal, whether or not the group exists. The answer names no person."""

    # The persons are the conversation's members: an input error repeats none of them.
    model_config = ConfigDict(hide_input_in_errors=True)

    org: str = Field(default="", description="The bot's org; defaults to the token's.")
    group: str = Field(
        pattern=rf"^group:{ID_PATTERN}$",
        max_length=134,
        examples=["group:support"],
        description="The group, as `group:<id>`: one of the bot's registered audience groups.",
    )
    persons: list[_Person] = Field(
        min_length=1,
        max_length=MAX_MEMBERS_PER_CHECK,
        description=(
            "The conversation's members, each an email, a Loom subject, a provisioned "
            "`user:<id>` or a person's verified alias."
        ),
    )


class IdentityMembersInOutput(SparseEnvelope):
    all_members: bool = Field(
        description="True only when every person resolved to a Loom identity in the group."
    )
    unresolved: int = Field(
        ge=0,
        description=(
            "How many persons named no Loom identity, or more than one (an address two "
            "accounts verified); spellings that differ only in case count once."
        ),
    )
