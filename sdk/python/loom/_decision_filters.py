"""The decision filters `memory.list` and `decision.precedents` take: who owns or made a
decision, where it came from and when it was said."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

# The origin a decision filter keeps.
DecisionOrigin = Literal["meeting", "chat", "email", "issue", "document", "recorded"]


def add_decision_filters(
    payload: dict[str, Any],
    *,
    owner: str | None,
    decision_maker: str | None,
    origin: DecisionOrigin | None,
    since: datetime | None,
    until: datetime | None,
) -> None:
    """Add the decision filters a caller set to `payload`."""
    for name, value in (("owner", owner), ("decision_maker", decision_maker), ("origin", origin)):
        if value is not None:
            payload[name] = value
    if since is not None:
        payload["since"] = since.isoformat()
    if until is not None:
        payload["until"] = until.isoformat()
