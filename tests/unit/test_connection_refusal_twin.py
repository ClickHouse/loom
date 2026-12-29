"""The dashboard's copies of how the connect callback hands a provider's refusal to the
Connected accounts page, held equal to the server's: the cookie's name and path in
frontend/src/lib/connectionRefusal.ts are the callback's (`connection_routes`), so the
page reads and clears the cookie the callback set, and its description bound and
outside-the-registry code are `connected_accounts`'s, so the page neither drops a reason
the server kept nor shows the server's `other` as if the provider named it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.knowledge.app import connection_routes
from server.knowledge.domain import connected_accounts

CONNECTION_REFUSAL = Path(__file__).resolve().parents[2] / "frontend/src/lib/connectionRefusal.ts"


@pytest.mark.parametrize(
    ("name", "server"),
    [
        ("COOKIE", connection_routes.REFUSAL_COOKIE),
        ("PAGE", connection_routes._PAGE),
        ("MAX_DESCRIPTION_CHARS", connected_accounts.REFUSAL_DESCRIPTION_MAX),
        ("OTHER", connected_accounts.OTHER_CONSENT_ERROR),
    ],
)
def test_the_dashboard_refusal_constants_are_the_servers(name: str, server: str | int) -> None:
    m = re.search(rf'^const {name} = (\d+|"[^"]*");$', CONNECTION_REFUSAL.read_text(), re.M)
    assert m, f"{name} not found in frontend/src/lib/connectionRefusal.ts"
    value = m.group(1)
    assert (int(value) if value.isdigit() else value[1:-1]) == server
