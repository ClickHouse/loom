"""Whether an audit row is served to a reader of its namespace that holds a removal entry,
then to one the entry hides, the row stored as `audit.emit` stores it and judged as the
audit readers judge it (`audit_label.served`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import audit_label, label_scope, naming
from server.core.label_scope import LabelScope
from server.observability.audit import audit_row


async def served_with_and_without(
    mp: pytest.MonkeyPatch,
    event: str,
    org: str,
    namespace: str,
    subject: dict[str, Any],
    removal: str,
) -> list[bool]:
    """[served to a reader that holds `removal`, served to one it hides] for the audit row
    of `event` that `subject` is stored as under `namespace`."""
    stored = audit_row(event, org, namespace, "a", subject)["subject"]
    target = naming.target_of(namespace)
    answers: list[bool] = []
    for scope in (
        LabelScope(targets=(target,)),
        LabelScope(targets=(target,), unheld={target: (removal,)}),
    ):

        async def load(org: str, targets: Any, scope: LabelScope = scope) -> LabelScope:
            return scope

        mp.setattr(label_scope, "_loader", load)
        answers.extend(await audit_label.served(org, [stored]))
    return answers


async def served_plain(
    mp: pytest.MonkeyPatch, event: str, org: str, namespace: str, subject: dict[str, Any]
) -> bool:
    """Whether the audit row of `event` that `subject` is stored as under `namespace` is
    served to a reader of that namespace that reads none of its shadow's label sets."""
    stored = audit_row(event, org, namespace, "a", subject)["subject"]
    plain = LabelScope(targets=(naming.target_of(namespace),))

    async def load(org: str, targets: Any, scope: LabelScope = plain) -> LabelScope:
        return scope

    mp.setattr(label_scope, "_loader", load)
    (served,) = await audit_label.served(org, [stored])
    return served
