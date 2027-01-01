"""A label condition whose gate read could not verify: the real `namespace_labels._scope`
over a target whose default label left a namespace, with the gate's read of that namespace
answering None. It notes the request's mark itself (`fail_closed.note_answered_unverified`)
and keeps none, so plain private work around it drops the mark where `private_answer`
keeps it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core.label_scope import Primitives, Removal

# `t`'s default label left `s`: a reader holds the entry only where the gate admits it to `s`.
_LAPSED = Removal("t", "s", 0, "default_label")


def unverified_label_condition(monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[None]]:
    """The build of the label condition over `t`, whose gate read of `s` answers None."""

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={"t": ("q",)})

    async def unverified(namespace: str) -> bool | None:
        return None

    async def build() -> None:
        removals = namespace_labels._Removals((_LAPSED,))
        scope = await namespace_labels._scope(unverified, "acme", ("t",), removals)
        assert scope.removals_unverified

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    return build
