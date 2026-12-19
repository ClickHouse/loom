"""The document-set filter's request fields, one type per field, so every op that takes
one validates it alike. `WholeIdentifier` also carries the field's description, the one
the tool schemas and the reference show; each op describes its `LiteralText` field in
the comment above it."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

# A literal string the text must hold, in any case (1-200 characters).
LiteralText = Annotated[str | None, Field(min_length=1, max_length=200)]
WholeIdentifier = Annotated[
    bool,
    Field(
        description=(
            "With contains: match the literal only where no ASCII letter, digit, '_', '-', "
            "or '.' or ':' before a letter or digit continues it on either side; default false."
        )
    ),
]
