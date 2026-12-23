"""Wire model of a memory that names something a replaced decision was about
(`server.memory.app.names_replaced`)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel

from server.core.content_tag import CONTENT


class NamesReplaced(BaseModel):
    """One name the memory uses that a decision was about, and that decision was replaced or
    set aside after the memory was last written or confirmed. It says what happened, not
    that the memory is wrong."""

    # The name as the memory writes it, such as `REDIS_URL`.
    name: Annotated[str, CONTENT]
    # The same name as the decision wrote it, such as `Redis`.
    about: Annotated[str, CONTENT]
    # replaced: another text took its place, under its key or another; set_aside: it was
    # set aside. A later version may add another.
    change: str
    changed_at: datetime
    # The memory to open: the one that took the decision's place, or the decision itself
    # when its own text changed or it was set aside.
    namespace: str
    memory_key: str
    memory_id: str
    # The writer identity of that memory.
    agent: str
    user_id: str
    session_id: str
    # The mark as one line in Loom's own words, naming the key to open.
    text: Annotated[str, CONTENT]


def without_names_replaced(data: dict[str, Any]) -> None:
    """Drop both fields from an answer about a memory that names nothing replaced."""
    if not data.get("names_replaced"):
        data.pop("names_replaced", None)
        data.pop("names_replaced_more", None)
