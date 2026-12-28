"""A `live.query` request's own reach (`broker.request_reach`) for a caller who holds every
role on every namespace but `closed`, with the audience `group:g` reading `team` alone.
Bind `GROUP` to read for that audience, or `ALONE` to read for the caller alone. The gate
(`authz.row_reach`) decides the caller first and the audience after, noting a namespace
the caller reads and the audience does not as withheld, as the real gate does."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, reach
from server.live.app import broker, query
from server.operations.base import Role
from tests.unit.principals import principal

# The caller alone, and the audience `group:g`, which reads `team` and no other namespace.
ALONE = reach.Reach(org="acme")
GROUP = reach.Reach(org="acme", audience=reach.Audience("group", name="g", sent="group:g"))
_GROUP_READS = frozenset({"team"})
# The one namespace the caller cannot read.
CLOSED = "closed"
_REQUEST_REACH = broker.request_reach


def real_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the request under its own reach, in place of a scripted one."""

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        if namespace == CLOSED:
            return False
        if await authz.audience_withholds(org, namespace):
            reach.note_withheld(namespace)
            return False
        return True

    async def reads(org: str, audience: Any) -> frozenset[str]:
        return _GROUP_READS

    monkeypatch.setattr("server.auth.authz.row_reach", row_reach)
    monkeypatch.setattr(reach, "_namespaces", reads)
    monkeypatch.setattr(query, "current_auth", lambda: principal("admin", subject="sa:reader"))
    monkeypatch.setattr(broker, "request_reach", _REQUEST_REACH)
