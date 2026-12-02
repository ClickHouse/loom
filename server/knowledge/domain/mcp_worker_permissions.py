"""The reader connection a worker read is bound to."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, repr=False)
class ReaderConnection:
    owner: str
    worker_id: UUID
    connection_id: UUID
    connection_generation: int
    profile_digest: str
