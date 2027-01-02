"""Wire models for memory.grant and memory.revoke."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from server.memory.api.models_common import _Identity


class MemoryReadersInput(_Identity):
    """One memory, by key, or every live memory carrying `tag`."""

    memory_key: str | None = Field(default=None, max_length=512)
    tag: str | None = Field(default=None, max_length=128)
    principal: str = Field(min_length=1, max_length=128)
    narrow: bool = Field(
        default=False,
        description=(
            "Grant by tag starts a reader list on each open row when true "
            "(default false); a grant by memory_key always starts that list."
        ),
    )

    @model_validator(mode="after")
    def _one_selector(self) -> MemoryReadersInput:
        named = (self.memory_key is not None) + (self.tag is not None)
        if named != 1:
            raise ValueError("name memory_key or tag, not both")
        return self


class MemoryReadersOutput(BaseModel):
    """How many memories the call changed, and the list a single key now has."""

    updated: int = 0
    skipped: int = Field(
        default=0,
        description=(
            "Open rows a grant by tag left unchanged, because the principal can already read them."
        ),
    )
    denied: int = Field(
        default=0,
        description="Open rows this call added the principal to the deny list of.",
    )
    readers: list[str] = Field(default_factory=list)
    memory_keys: list[str] = Field(default_factory=list)
