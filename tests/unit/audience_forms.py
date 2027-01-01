"""The reach the op gate binds for each way a request names its audience.

`FORMS` are the four: the body's `audience` field over HTTP, the `X-Loom-Audience`
header, the field over MCP (which reads no header), and a token bound to the audience
with nothing in the request. `gate_reach` runs the real `gates.audience` for one of
them, standing in for the two reads it makes for a group: the groups with a member and
the fleet's migration.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from server.auth import reach, sharing
from server.core import instances
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.principals import principal

if TYPE_CHECKING:
    import pytest

    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

FORMS = ("field", "header", "mcp_argument", "bound_token")


async def gate_reach(
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    form: str,
    *roles: Role | str,
    org: str,
    subject: str = "ci",
    audience: str = "group:g",
) -> tuple[AuthInfo, reach.Reach]:
    """The person `subject` holding `roles` in `org`, and the reach the gate binds for
    that person's call of `op` naming `audience` by `form`."""
    assert form in FORMS, form

    async def groups(_org: str) -> set[str]:
        return {audience}

    async def fleet(_migration: int) -> bool:
        return True

    monkeypatch.setattr(sharing, "groups_with_members", groups)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet)
    claim = {"aud_principal": audience} if form == "bound_token" else {}
    auth = principal(*roles, org=org, subject=subject, service_account=False, **claim)
    payload = SimpleNamespace(
        org=org, audience=audience if form in ("field", "mcp_argument") else None
    )
    bound, _ = await gates.audience(
        OPERATIONS_BY_NAME[op],
        auth,
        payload,
        audience if form == "header" else None,
        transport="mcp" if form == "mcp_argument" else "http",
    )
    return auth, bound
