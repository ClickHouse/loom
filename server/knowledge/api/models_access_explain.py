"""Wire models of `knowledge.access.explain`: whether a person can read one item of a
namespace, and why, as reason codes only. The answer holds no title, text, name or count,
and an input error repeats neither address."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from server.knowledge.domain.access_explain import AccessCode

__all__ = ["AccessCode", "KnowledgeAccessExplainInput", "KnowledgeAccessExplainOutput"]


def _stripped(*, max_length: int, min_length: int | None = 1) -> StringConstraints:
    """Text that is stripped of surrounding whitespace, then holds at most `max_length`
    characters and at least `min_length` (None: it may be empty)."""
    return StringConstraints(strip_whitespace=True, min_length=min_length, max_length=max_length)


class KnowledgeAccessExplainInput(BaseModel):
    """Say why a person can or cannot read one item of the namespace, as reason codes.

    The codes name what gives the person viewer on the namespace, judge each copy's access
    list (on an observed source, the person's own presenter row and listing), and say when
    reads withhold a copy or search and listing leave an admitted one out. With `audience`
    they say whether a bot's read under that group audience reads the item, as the
    source's audience admission decides it, never naming a member. A namespace admin
    explains the items of the namespace's shared sources, a platform admin any item; a
    missing item and one the caller may not explain both answer `item_not_found`."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: str = Field(..., description="The org.")
    namespace: str = Field(
        ..., min_length=1, max_length=256, description="The namespace whose source holds the item."
    )
    item: Annotated[str, _stripped(max_length=2048)] = Field(
        ..., description="The item's address as its source names it."
    )
    principal: Annotated[str, _stripped(max_length=320)] = Field(
        ...,
        description=(
            "The person: an email or a sign-in subject. With `audience`, the bot as its "
            "subject names it: `sa:<bot>`."
        ),
    )
    audience: Annotated[str, _stripped(max_length=256, min_length=None)] = Field(
        "",
        description=(
            "A group audience, `group:<id>`: explain the read of the bot `principal` names "
            "under it, as the bindings of each copy's source admit it. Empty for a person."
        ),
    )


class KnowledgeAccessExplainOutput(BaseModel):
    reads: bool = Field(..., description="Whether the person can read the item now.")
    codes: list[AccessCode] = Field(
        ..., description="Why, each code once, in the order the reference lists them."
    )
