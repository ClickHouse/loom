"""The sign-in state section of docs/operations/sso.md states the key limit the
migration sets, its half, the count to read and the 30 days a session's key
lasts, so a change to any of them fails here until the others follow."""

from __future__ import annotations

import re
from pathlib import Path

from server.auth import oauth

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "schemas" / "migrations" / "040_oauth_signin_state.sql"
SSO = ROOT / "docs" / "operations" / "sso.md"
HEADING = "## Sign-in state in ClickHouse Keeper"


def _section() -> str:
    text = SSO.read_text()
    assert HEADING in text, f"{SSO.name} has no section {HEADING!r}"
    body = text.split(HEADING, 1)[1]
    return body.split("\n## ", 1)[0]


def _key_limit() -> int:
    found = re.search(r"KeeperMap\('/loom/oauth_signin_state', (\d+)\)", MIGRATION.read_text())
    assert found, "the migration no longer sets the KeeperMap key limit"
    return int(found.group(1))


def test_the_section_states_the_limit_and_when_to_act() -> None:
    section = " ".join(_section().split())
    limit = _key_limit()
    assert f"{limit:,} keys" in section
    assert f"{limit // 2:,}" in section
    assert "per cell" in section
    assert "SELECT count() FROM loom.oauth_signin_state" in section
    assert "`oauth_signin_state_full`" in section


def test_the_section_states_how_long_a_session_holds_its_key() -> None:
    days = oauth._REFRESH_TTL // 86400
    assert oauth._REFRESH_TTL == days * 86400
    assert f"{days} days after its last refresh or its end" in " ".join(_section().split())
