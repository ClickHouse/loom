"""An owner whose account SCIM deactivated, on the real schema: a writer's worklist lists one
`decision_owner_inactive` entry for the person's open decisions in the namespace, with the
count, the oldest said time and the owner as the decisions quote them, a viewer lists none,
the alert's gauge counts them once the alert days have passed, and re-recording each
decision with another owner clears the entry.

A defect these fail on: the keys the directory gives a departed person's email differ from
the `decision:owner:<key>` tags `decision.record` stored for that email while the account
was active, so the kind stays empty and the alert silent; a confirmed decision, or one said
long ago, left out of the count; a viewer shown who left; or a reassigned decision still
counted.

The operations are served in this process, with a test entity key; the deactivation is the
call the cell SCIM token's PATCH makes (`scim.update`). Skips without LOOM_CH_HOST and under
the Postgres authority, whose live memory these reads do not cover.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from tests.integration import _in_process
from tests.integration._entity_person import open_entity_writes
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "owners"
WRITER = "claude-code"
KIND = "decision_owner_inactive"
# The three decisions the owner holds: scenario, outcome.
DECISIONS = (
    ("canary length for the export service", "run the canary for two hours"),
    ("retention for raw export logs", "keep raw export logs 30 days"),
    ("export rollout flag", "ship the export behind a flag"),
)


@dataclass
class World:
    org: str
    handle: str  # the owner's account handle; their email is `owner`
    client: httpx.AsyncClient
    tokens: dict[str, str]  # writer, viewer and a person who confirms
    scim_user: str = ""  # the owner's SCIM user once deactivated

    @property
    def owner(self) -> str:
        return f"{self.handle}@example.com"

    async def call(self, op: str, who: str, **body: Any) -> dict[str, Any]:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": NS, **body},
            headers={"Authorization": f"Bearer {self.tokens[who]}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def record(self, scenario: str, outcome: str, **fields: Any) -> dict[str, Any]:
        """WRITER's decision of `scenario`, as memory.get serves it, its key in `key`."""
        body = {"agent": WRITER, "category": "release", "reasoning": "One person owns it."}
        out = await self.call(
            "decision.record", "writer", **body, scenario=scenario, outcome=outcome, **fields
        )
        key = out["memory_key"]
        return {**await self.call("memory.get", "writer", agent=WRITER, memory_key=key), "key": key}

    async def worklist(self, who: str) -> dict[str, Any]:
        return await self.call("namespace.worklist", who, kinds=[KIND], fresh=True)

    async def deactivate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deactivate the owner as the cell SCIM token's PATCH does (`scim.update`)."""
        from server.auth import account_lifecycle, revocation, scim
        from server.knowledge.app.connected_accounts import stop_subjects
        from server.memory.app import decision_owners

        async def no_wait(cutoff: Any) -> None:
            return None

        monkeypatch.setattr(revocation, "wait_out", no_wait)
        # A direct call needs the downstream cleanup the HTTP root binds.
        monkeypatch.setattr(account_lifecycle, "_stopper", stop_subjects)
        user = await scim.create(self.owner, self.owner, active=True, emails=[])
        self.scim_user = str(user["id"])
        await scim.update(self.scim_user, active=False)
        # The directory read is kept for a refresh: this process reads it again now.
        for kept in (decision_owners._departed, decision_owners._inactive, decision_owners._keys):
            kept.clear()

    async def forget(self) -> None:
        """Remove the SCIM user and the revocation of the account its deactivation wrote:
        neither names the org the run purges."""
        from server.auth.revocation import SCIM_PREFIX
        from server.core import governance_journal
        from server.core.ch import get_client

        with governance_journal.ungoverned("the test's own SCIM user removed"):
            for table, column, value in (
                ("scim_users", "id", self.scim_user),
                ("revoked_tokens", "jti", SCIM_PREFIX + self.handle),
            ):
                await get_client().execute(
                    f"ALTER TABLE loom.{table} DELETE WHERE {column} = {{v:String}}"
                    " SETTINGS mutations_sync = 2",
                    params={"v": value},
                )


@pytest.fixture
async def world(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> AsyncIterator[World]:
    """A fresh org served in this process, with every replica current, an SSO account
    whose email is the owner's, and tokens for a writer, a viewer and a person. The
    owner's handle and email are the run's own: a SCIM user and its revocations are the
    cell's, not the org's."""
    from server.core.ch import get_client
    from server.memory.app import entity_read
    from tests.integration.test_person_aliases import _account

    if pg.enabled():
        pytest.skip("the owners count reads ClickHouse's memory rows")

    async def opened(*_: Any) -> bool:
        return True

    open_entity_writes(monkeypatch)
    monkeypatch.setattr(entity_read, "fleet_at_cached", opened)
    org = unique_org("owner-inactive")
    handle = f"owner-{uuid.uuid4().hex[:10]}"
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[NS], roles=["writer"]),
        "viewer": mint_test_token(org=org, namespaces=[NS], roles=["viewer"], subject="reader"),
        "person": mint_test_token(
            org=org,
            namespaces=[NS],
            roles=["writer"],
            subject=f"lead-{handle}@example.com",
            is_service_account=False,
        ),
    }
    async with _in_process.served(monkeypatch) as client:
        w = World(org, handle, client, tokens)
        await _account(get_client(), org, handle, w.owner)
        try:
            yield w
        finally:
            if w.scim_user:
                await w.forget()


async def test_an_owner_who_left_waits_on_the_worklist_until_reassigned(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import decision_owners
    from server.settings import settings

    w = world
    said = (datetime.now(UTC) - timedelta(days=90)).replace(microsecond=0)
    rows = [
        await w.record(*DECISIONS[0], owner=w.owner),
        await w.record(*DECISIONS[1], owner=w.owner, valid_at=said.isoformat()),
        await w.record(*DECISIONS[2], owner=w.owner),
    ]
    confirmed = await w.call(
        "decision.review",
        "person",
        memory_id=rows[2]["memory_id"],
        action="confirm",
        if_match_sha256=rows[2]["content_sha256"],
    )
    assert confirmed["confirmation"]["state"] == "confirmed", confirmed
    await w.deactivate(monkeypatch)

    out = await w.worklist("writer")
    (kind,) = [k for k in out["kinds"] if k["kind"] == KIND]
    assert kind["total"] == 1, kind
    (entry,) = [e for e in out["entries"] if e["kind"] == KIND]
    oldest = rows[1]
    assert (entry["label"], entry["open_count"]) == (w.owner, 3), entry
    # The writer gave the owner on a decision written in Loom: the entry names no class.
    assert "source_class" not in entry, entry
    assert (entry["target_key"], entry["ref"], entry["agent"]) == (
        oldest["key"],
        oldest["memory_id"],
        WRITER,
    ), entry
    waiting = datetime.fromisoformat(entry["waiting_since"])
    assert waiting.replace(tzinfo=None) == said.replace(tzinfo=None), entry

    # A viewer is listed the kind, for the private decisions they review, and shown none
    # of the namespace's own decisions: no one who left.
    seen = await w.worklist("viewer")
    assert all(e["kind"] != KIND for e in seen["entries"]), seen["entries"]
    assert KIND not in [n["kind"] for n in seen["not_listed"]], seen
    assert [k["total"] for k in seen["kinds"] if k["kind"] == KIND] == [0], seen["kinds"]

    # The alert's gauge counts them once the owner has been gone the alert days.
    later = datetime.now(UTC) + timedelta(
        days=settings.memory_decision_owner_inactive_alert_days, minutes=1
    )
    counts, _ = await decision_owners.aged_open(w.org, later)
    assert counts == {NS: 3}, counts

    for scenario, outcome in DECISIONS:
        await w.record(scenario, outcome, owner="Cy Park")
    out = await w.worklist("writer")
    (kind,) = [k for k in out["kinds"] if k["kind"] == KIND]
    assert kind["total"] == 0, kind
    assert all(e["kind"] != KIND for e in out["entries"]), out["entries"]
