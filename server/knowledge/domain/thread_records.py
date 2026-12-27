"""What the thread records a source worker sends as one JSON document share
(`issue_thread`, `email_thread`): the refusal of a record the format refuses, which names
the first field that breaks it and never a value, and the fitting of a value the upstream
holds, which never refuses a record: a text or a list past its bound is cut (`cut`), and
an email that is no address is left out (`Address`). A time is read in UTC (`UtcTime`).
Pure: no I/O."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from pydantic import AfterValidator, AwareDatetime, BeforeValidator
from pydantic import ValidationError as PydanticValidationError

# The characters of each key a refusal's path keeps: a key may be an upstream's own name,
# such as a header's.
_PATH_KEY_CHARS: Final = 64
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_EMAIL_CHARS: Final = 320


def cut(most: int, *, last: bool = False) -> BeforeValidator:
    """A string past `most` characters, or a list past `most` items, cut to its first
    `most`, or to its last `most` with `last`: a value the upstream holds too long to show
    never refuses the record."""

    def fit(value: Any) -> Any:
        if not isinstance(value, str | list) or len(value) <= most:
            return value
        return value[-most:] if last else value[:most]

    return BeforeValidator(fit)


def _address(email: str) -> str:
    """`email` when it is an address, else '': the person is then keyed by name."""
    return email if len(email) <= _EMAIL_CHARS and _EMAIL.fullmatch(email) else ""


# A person's email, '' for one that is no address.
Address = Annotated[str, AfterValidator(_address)]


def _in_utc(at: datetime) -> datetime:
    """`at` in UTC, as the composers read every time; refused when its UTC form is past
    the years a time holds, as midnight of year 1 at a positive offset is."""
    try:
        return at.astimezone(UTC)
    except OverflowError:
        raise ValueError("a time within years 1 to 9999 in UTC") from None


# A time with an offset, read in UTC.
UtcTime = Annotated[AwareDatetime, AfterValidator(_in_utc)]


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


__all__ = ["Address", "RecordInvalid", "UtcTime", "cut", "refusal"]
