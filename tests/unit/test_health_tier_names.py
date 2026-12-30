"""`/v1/health` answers anyone, so its `code_tier_failing` problem names each failing
entry that is not restricted (repository@branch, org and namespace) and its error
only to a platform admin's token without per-namespace roles; any other caller, or a
token that does not verify, reads the reasons and fixes without the entries. Its
`code_tier_far_behind` warning counts tiers and names no entry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import boot
from server.auth.jwt import mint_token
from server.code.app.index import tier_health as recorder
from server.code.domain.index import tier_health

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
LOCKED = (
    "ToolOutputError: git checkout failed: fatal: Unable to create "
    "'/srv/repos/checkout-a/.git/index.lock': File exists."
)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Any:
    import server.main as main_module
    from server.observability import provider_health

    class _StubCH:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"one": 1}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _StubCH())
    provider_health.reset()
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    health = None
    for i in range(4):
        health = tier_health.failed(health, "clang_full", LOCKED, T0 + timedelta(minutes=30 * i))
    assert health is not None
    recorder._FAILING = (recorder.FailingTier("o", "code-a", health, 0, "o/a", "main", False),)
    yield TestClient(main_module.app)
    recorder.reset_for_tests()


def _tier_message(client: TestClient, headers: dict[str, str]) -> tuple[str, str | None]:
    r = client.get("/v1/health", headers=headers)
    assert r.status_code == 200
    (p,) = [p for p in r.json()["problems"] if p["code"] == "code_tier_failing"]
    return str(p["message"]), r.headers.get("Cache-Control")


def _bearer(roles: list[str]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {mint_token(subject='ops', org='o', namespaces=['*'], roles=roles)}"
    }


def test_a_platform_admin_reads_each_entry_and_its_error(client: TestClient) -> None:
    message, cache = _tier_message(client, _bearer(["platform_admin"]))
    assert "o/a@main (o/code-a) clang_full: git lock held, 4 failed passes" in message
    assert '"ToolOutputError: git checkout failed' in message
    assert cache == "no-store"  # the answer names entries: no shared cache keeps it


def test_a_scoped_token_is_no_platform_admin(client: TestClient) -> None:
    token = mint_token(
        subject="ops",
        org="o",
        namespaces=["*"],
        roles=["platform_admin"],
        ns_roles={"code-a": "admin"},
    )
    message, _ = _tier_message(client, {"Authorization": f"Bearer {token}"})
    assert "code-a" not in message


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-a-token"},
        {"Authorization": "Bearer a.b"},
        {"Authorization": "Basic b3BzOng="},
        "writer",
    ],
    ids=["anonymous", "bad-token", "two-part-token", "other-scheme", "writer"],
)
def test_any_other_caller_reads_the_reason_without_the_entry(
    client: TestClient, headers: Any
) -> None:
    message, cache = _tier_message(client, _bearer(["writer"]) if headers == "writer" else headers)
    assert "clang_full: git lock held, 4 failed passes" in message
    assert cache != "no-store"
    assert not any(s in message for s in ("o/a", "code-a", "/srv", "ToolOutputError"))


def test_an_admin_token_that_cannot_be_checked_reads_no_entry(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the revocation list is not loaded: the token may be revoked, so it names nothing
    monkeypatch.setattr("server.auth.revocation.loaded", lambda: False)
    message, cache = _tier_message(client, _bearer(["platform_admin"]))
    assert "code-a" not in message and cache != "no-store"


def test_a_platform_admin_reads_a_restricted_entry_by_its_reason_alone(
    client: TestClient,
) -> None:
    (entry,) = recorder._FAILING or ()
    recorder._FAILING = (
        entry,
        recorder.FailingTier("o", "code-s", entry.health, 0, "o/s", "main", True),
    )
    message, _ = _tier_message(client, _bearer(["platform_admin"]))
    assert "o/a@main (o/code-a)" in message
    assert "a restricted entry's clang_full: git lock held" in message
    assert "o/s" not in message and "code-s" not in message


def test_any_caller_reads_the_tiers_far_behind_as_a_count(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The far-behind snapshot reaches `/v1/health` as one warning that counts the tiers by
    tier and names no entry."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_tier_far_behind_commits", 100)
    recorder._BEHIND = {"ingest": (150,)}
    r = client.get("/v1/health")
    assert r.status_code == 200
    (p,) = [p for p in r.json()["problems"] if p["code"] == "code_tier_far_behind"]
    assert p["severity"] == "warn"
    assert p["message"].startswith(
        "1 code-index tier trails the fetched branch tip by more than 100 commits without "
        "failing (ingest 1)"
    )
    assert "code-a" not in p["message"]
