"""Wire models of presenting to an observed source: `knowledge.source.presenter_set`, and
the rows `knowledge.source.list` answers with `presentable`."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, Field

# Most upstream spaces one present opts in for, and the longest id of one.
OPT_IN_SPACES_MAX: Final = 200  # not a setting: a person picks spaces one by one
SPACE_ID_MAX: Final = 200  # not a setting: an upstream's space id

# A caller's presenter state on a source: '' when they hold no presenter row on it.
PresenterStateName = Literal["presenting", "waiting", "stopped", ""]


class KnowledgeSourcePresenterSetInput(BaseModel):
    """Present your own connected account to an observed source, or stop presenting.
    Only a person, from their own sign-in session over HTTP: never over MCP, nor by a bot,
    a service token, a minted token or a call acting for someone else."""

    org: str = Field(..., description="The org.")
    source_id: UUID = Field(
        ...,
        description="The observed source's id, as knowledge.source.list with presentable "
        "answers it.",
    )
    present: bool = Field(
        ...,
        description="true presents your connected account of the source's kind to it; "
        "false stops presenting.",
    )
    notice_version: int | None = Field(
        None,
        ge=0,
        le=65_535,
        description="With present true, required: the version of the notice you were shown, "
        "as knowledge.source.list with presentable names it; another version is refused "
        "with preview_changed. Not read with present false.",
    )
    single_presenter_opt_in: bool = Field(
        False,
        description="With present true: store the items no other presenter can open in "
        "this source, readable by you only; default false. Not read with present false.",
    )
    opt_in_spaces: list[Annotated[str, Field(min_length=1, max_length=SPACE_ID_MAX)]] = Field(
        default_factory=list,
        max_length=OPT_IN_SPACES_MAX,
        description="With present true: the upstream spaces whose items no other presenter "
        "can open are stored, readable by you only, when single_presenter_opt_in is false; "
        "default none. Not read with present false.",
    )


class KnowledgeSourcePresenterSetOutput(BaseModel):
    source_id: str = Field(description="The observed source's id.")
    namespace: str = Field(description="The collection the source is registered in.")
    presenter_state: PresenterStateName = Field(
        description="Your presenter state on the source now: `presenting` after a present, "
        "`stopped` after a stop."
    )
    notice_version: int = Field(
        description="The notice version your row records: the one you presented under."
    )
    consented_at: datetime = Field(description="When you presented (UTC).")
    changed: bool = Field(
        description="Whether this call wrote a row: false for a stop of a row already stopped."
    )


class KnowledgeSourcePresentable(BaseModel):
    """An observed source on a collection you read, which you may present to."""

    id: str = Field(description="The source's id, which knowledge.source.presenter_set takes.")
    name: str = Field(description="The source's name.")
    kind: str = Field(description="The source's kind, whose connected account presents it.")
    namespace: str = Field(description="The collection the source is registered in.")
    presenter_state: PresenterStateName = Field(
        description="Your presenter state on it: `presenting`, `waiting` (presented, while "
        "the source cannot yet list you at its cadence), `stopped`, or '' when you never "
        "presented to it."
    )
    notice_version: int = Field(description="The current notice's version, which a present echoes.")


__all__ = [
    "OPT_IN_SPACES_MAX",
    "SPACE_ID_MAX",
    "KnowledgeSourcePresentable",
    "KnowledgeSourcePresenterSetInput",
    "KnowledgeSourcePresenterSetOutput",
    "PresenterStateName",
]
