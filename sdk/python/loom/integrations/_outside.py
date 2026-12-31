"""A framework's write of text it hands in, declared as from outside Loom once the server
refuses it for declaring nothing.

A bot's `memory.set` is refused 422 `derivation_required` when its token's run read
nothing in Loom and the write declares nothing. An adapter cannot tell where the
framework's text came from, but a run that read nothing in Loom took none of it from
Loom, so the write goes once more with `labels=[]`. A server that never refuses it is
never sent the field: one that predates labels would not apply them, and the SDK would
raise `NotAppliedError`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from loom.errors import ValidationError

T = TypeVar("T")


def _undeclared(error: ValidationError) -> bool:
    """A refusal for declaring nothing after reading nothing: it names no namespace the
    run read and no setting of the target, such as `label_person_writes`, whose refusal a
    declaration of outside content does not answer."""
    d = error.detail
    return (
        d.get("reason") == "derivation_required"
        and not d.get("namespaces")
        and not d.get("setting")
    )


def write_from_outside(send: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """`send(*args, **kwargs)`, sent once more with `labels=[]` when it is refused for
    declaring nothing after reading nothing."""
    try:
        return send(*args, **kwargs)
    except ValidationError as error:
        if not _undeclared(error):
            raise
    return send(*args, labels=[], **kwargs)


async def awrite_from_outside(send: Callable[..., Awaitable[T]], /, *args: Any, **kwargs: Any) -> T:
    """`write_from_outside` for an async `send`."""
    try:
        return await send(*args, **kwargs)
    except ValidationError as error:
        if not _undeclared(error):
            raise
    return await send(*args, labels=[], **kwargs)
