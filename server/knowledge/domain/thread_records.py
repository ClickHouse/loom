"""What the thread records a source worker sends as one JSON document share
(`issue_thread`, `email_thread`): the refusal of a record the format refuses, which names
the first field that breaks it and never a value. Pure: no I/O."""

from __future__ import annotations

from typing import Final

from pydantic import ValidationError as PydanticValidationError

# The characters of each key a refusal's path keeps: a key may be an upstream's own name,
# such as a header's.
_PATH_KEY_CHARS: Final = 64


class RecordInvalid(ValueError):
    """A record the format refuses. `location` names the first field that breaks it, as a
    dotted path of keys each cut to `_PATH_KEY_CHARS`, never a value."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def refusal(error: PydanticValidationError) -> RecordInvalid:
    """The refusal of a record whose validation raised `error`, at its first field."""
    first = error.errors(include_input=False, include_url=False)[0]
    path = ".".join(str(key)[:_PATH_KEY_CHARS] for key in first["loc"])
    return RecordInvalid(path or "record")


__all__ = ["RecordInvalid", "refusal"]
