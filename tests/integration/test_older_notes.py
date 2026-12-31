"""`memory.set` over MCP lists the earlier memories near a new one as `older`, and the two
calls its `next` names end one of them: search then serves the new memory alone, the old key
answers `duplicate` and names it, the history keeps the old text, and an update with that
text brings the memory back. A fact that changes twice leaves the orphan repair nothing to
do.

Runs under either storage authority. The case that reads the Postgres head is skipped under
ClickHouse, and runs in the `integration-postgres` job."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core import pg
from tests.integration._eventually import wait_until
from tests.integration._older_notes import make_older
from tests.integration._op_calls import ok, post
from tests.integration._resources import in_postgres, unique_org

# Near one another for any embedder, none a restatement of another.
TICKET = (
    "Read access to the production database needs a ticket to the platform team, which takes "
    "a day to approve it"
)
GRANT = (
    "Production database read access is self-service now: `access grant prod-ro` gives four "
    "hours at once"
)
NOTEBOOK = (
    "Since the audit nobody gets read access to the production database from a laptop: "
    "queries run in the review notebook"
)
LOGGED = (
    "Read access to the production database is logged, and the platform team reads the log "
    "each week"
)
QUERY = "read access to the production database"


@dataclass
class Space:
    """One namespace of its own, called over MCP as an agent calls it. `memory.search` is
    not on MCP, so it goes over HTTP."""

    base: str
    org: str
    token: str
    ch: Any
    namespace: str = "team"

    def call(self, op: str, **arguments: Any) -> dict[str, Any]:
        tool = "loom_" + op.replace(".", "_")
        ident = {"org": self.org, "namespace": self.namespace}
        r = httpx.post(
            f"{self.base}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": ident | arguments},
            },
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            timeout=60.0,
        )
        assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
        result = r.json()["result"]
        assert result["isError"] is False, str(result)[:500]
        return dict(result["structuredContent"])

    def save(self, key: str, value: str) -> list[str]:
        """The keys `older` lists beside the write of `value` under `key`."""
        out = self.call("memory.set", agent="a", memory_key=key, value=value)
        assert (out["status"], out["conflict_verdict"]) == ("active", "clear"), out
        listed = [note["memory_key"] for note in out.get("older", [])]
        assert bool(listed) == ("`older`" in out.get("next", "")), out
        return listed

    def get(self, key: str) -> dict[str, Any]:
        return self.call("memory.get", agent="a", memory_key=key)

    def update(self, key: str, value: str) -> dict[str, Any]:
        """The two calls `next` names: read the memory, then update it if it is unchanged."""
        sha = self.get(key)["content_sha256"]
        out = self.call(
            "memory.update", agent="a", memory_key=key, value=value, if_match_sha256=sha
        )
        assert out["updated"] is True, out
        return out

    def age(self, *keys: str) -> None:
        make_older(self.ch, self.org, self.namespace, *keys)

    def serves(self, *keys: str) -> None:
        """Wait until a search serves the memories of `keys` and no other."""

        body = {"org": self.org, "namespace": self.namespace, "query": QUERY, "top_k": 10}

        def found() -> bool:
            hits = ok(post(self.base, self.token, "memory.search", body))["results"]
            return sorted(h["memory_key"] for h in hits) == sorted(keys)

        wait_until(found, max_wait=30, interval=0.5, description=f"a search to serve {keys}")


@pytest.fixture
def space(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> Space:
    org = unique_org("older-notes")
    token = mint_test_token(org=org, namespaces=["team"], roles=["writer"])
    return Space(control_plane_url, org, token, ch_client)


def test_a_listed_memory_is_ended_by_the_two_calls_named_and_brought_back(space: Space) -> None:
    """Fails when the new memory does not list the older one, when the update leaves the old
    text served or loses it from the history, when an ended memory is listed again, or when
    the old text written back is not."""
    assert space.save("access/ticket", TICKET) == []
    space.age("access/ticket")
    assert space.save("access/grant", GRANT) == ["access/ticket"]
    space.serves("access/ticket", "access/grant")

    assert space.update("access/ticket", GRANT)["conflict_verdict"] == "merge"
    space.serves("access/grant")
    ended = space.get("access/ticket")
    assert (ended["status"], ended["canonical_key"], ended["value"]) == (
        "duplicate",
        "access/grant",
        GRANT,
    )
    history = space.call("memory.history", agent="a", memory_key="access/ticket")["rows"]
    assert TICKET in {row["value"] for row in history}

    space.age("access/ticket", "access/grant")
    assert space.save("access/log", LOGGED) == ["access/grant"]

    assert space.update("access/ticket", TICKET)["conflict_verdict"] == "clear"
    space.serves("access/ticket", "access/grant", "access/log")
    space.age("access/ticket")
    assert "access/ticket" in space.save("access/notebook", NOTEBOOK)


def test_a_fact_that_changes_twice_leaves_the_orphan_repair_nothing(space: Space) -> None:
    """The first key names a memory that is itself ended: the repair must not take it for an
    orphan and serve the ended text again."""
    space.save("access/ticket", TICKET)
    space.age("access/ticket")
    assert space.save("access/grant", GRANT) == ["access/ticket"]
    space.update("access/ticket", GRANT)
    space.age("access/grant")
    assert space.save("access/notebook", NOTEBOOK) == ["access/grant"]
    space.update("access/grant", NOTEBOOK)
    space.serves("access/notebook")

    repaired = space.call("memory.resolve_orphan_duplicates")
    assert (repaired["candidates"], repaired["reactivated"]) == (0, 0), repaired
    space.serves("access/notebook")
    assert [space.get(k)["status"] for k in ("access/ticket", "access/grant")] == [
        "duplicate",
        "duplicate",
    ]


def test_under_postgres_the_ended_memorys_head_is_a_duplicate_of_the_new_one(
    space: Space,
) -> None:
    """The head the update commits, not only the row its projection serves."""
    if not pg.enabled():
        pytest.skip("reads the head the Postgres authority keeps")
    space.save("access/ticket", TICKET)
    space.age("access/ticket")
    assert space.save("access/grant", GRANT) == ["access/ticket"]
    space.update("access/ticket", GRANT)

    async def head(conn: Any) -> Any:
        return await conn.fetchrow(
            "SELECT row->>'status' AS status, row->>'duplicate_of' AS duplicate_of"
            " FROM loom.memory_current WHERE org = $1 AND memory_key = 'access/ticket'",
            space.org,
        )

    stored = in_postgres(head)
    canonical = uuid.UUID(space.get("access/grant")["memory_id"])
    assert (stored["status"], uuid.UUID(stored["duplicate_of"])) == ("duplicate", canonical)
