"""Wire models for memory.grant and memory.revoke."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

from server.memory.api.models_common import _Identity


class MemoryReadersInput(_Identity):
    """One memory, by key, or every live memory carrying `tag`."""

    memory_key: str | None = Field(default=None, max_length=512)
    tag: str | None = Field(default=None, max_length=128)
    principal: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _one_selector(self) -> MemoryReadersInput:
        named = (self.memory_key is not None) + (self.tag is not None)
        if named != 1:
            raise ValueError("name memory_key or tag, not both")
        return self


class MemoryReadersOutput(BaseModel):
    """How many memories the call changed, and the list a single key now has."""

    updated: int = 0
    readers: list[str] = Field(default_factory=list)
    memory_keys: list[str] = Field(default_factory=list)
