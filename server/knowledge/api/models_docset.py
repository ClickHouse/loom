"""The document-set filter's request fields, one type per field, so every op that takes
one validates and describes it alike."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

# A literal string the text must hold, in any case (1-200 characters).
LiteralText = Annotated[str | None, Field(min_length=1, max_length=200)]
# Whether the literal matches only as a whole identifier; off by default. The
# description is the one a tool schema shows.
WholeIdentifier = Annotated[
    bool,
    Field(
        description=(
            "With contains: match the literal only where it does not continue into a "
            "letter, digit, '_', '-', or a '.' or ':' before a letter or digit, on either "
            "side. Default false: anywhere in the text."
        )
    ),
]
