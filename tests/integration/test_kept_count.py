"""`kept_count` on context.pack, in this process over HTTP (`per_item_writes`): x read the
copy `P`, whose list names x and l, and wrote into `eng`, which r reads too, so the write is
kept in x's own scope.

A pack that sends `kept_count` answers `kept`, the live rows kept in its person's own scope
that it still reads, with the dashboard's Memories page in the namespace that holds them;
one that does not send it answers none. l, whom `P`'s list names, counts none of x's kept
rows, and a kept row x deletes is counted no more. A row a bot wrote for x under x's
consent, kept for x, is counted for x, and a kept row x disclosed is still counted: the
disclosure leaves it as it was and publishes a copy (`disclosure_world`).
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from server.auth import machines
from server.auth.jwt import mint_token
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM
from server.settings import settings
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    Disclosing,
    disclosing,
)
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    Writes,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

TEXT = "The list price rises four percent next quarter."


async def _kept(writes: Writes, who: str, **fields: Any) -> Any:  # noqa: F811
    body = {"namespace": ENG, "agent": AGENT, "query": "list price", **fields}
    return (await writes.w.ok(who, "context.pack", body)).get("kept")


async def _count(writes: Writes) -> int:  # noqa: F811
    return int((await _kept(writes, "xw", kept_count=True))["count"])


async def test_a_pack_counts_the_rows_kept_in_its_persons_own_scope(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    before = await _kept(writes, "xw", kept_count=True)
    assert before is not None and before["capped"] is False, before
    await writes.read(w.item_p)
    out = await writes.ok("kept-note", TEXT)
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out

    counted = await _kept(writes, "xw", kept_count=True)
    assert counted["count"] == before["count"] + 1, counted
    assert counted["link"].endswith(f"/memories?namespace={ENG}"), counted
    # Asked for nothing, the pack counts nothing.
    assert await _kept(writes, "xw") is None
    # l reads the copy, but the row is kept for x alone.
    assert (await _kept(writes, "l", kept_count=True))["count"] == 0

    key = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-note"}
    assert (await w.ok("xw", "memory.delete", key))["tombstoned"]
    assert (await _kept(writes, "xw", kept_count=True))["count"] == before["count"]


async def test_a_bots_row_kept_for_its_person_is_counted_for_the_person(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bot writing for x under x's consent, as the token exchange mints its token, after
    its run read `P` for x: the row is kept in x's own scope and counted in x's pack."""
    w = writes.w
    before = await _count(writes)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    bot, consent, now = f"kc{uuid.uuid4().hex[:6]}", uuid.uuid4().hex, int(time.time())
    trust = {
        "name": bot,
        "org": w.org,
        "ns_roles": [(ENG, "writer")],
        "public_keys": "",
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1,
        "max_access_token_s": machines.TOKEN_TTL,
        "platform_admin": False,
        "declares_derivation": False,
    }
    await machines.save(trust, by="it", active=True)  # type: ignore[arg-type]
    w.tokens["bx"] = mint_token(
        "x",
        w.org,
        [ENG],
        [],
        ns_roles={ENG: "writer"},
        ttl_seconds=300,
        is_service_account=False,
        issued_at=now,
        parents=[consent],
        parent_subjects=[f"sa:{bot}"],
        parent_iats=[now],
        creator="x",
        reads_as_creator=True,
        ceiling_bound=True,
        act=f"sa:{bot}",
        delegation_id=consent,
        jti="jti-bx",
    )
    run = f"kept-count-{uuid.uuid4().hex[:8]}"
    acting = principal_of(Claims("x", token_id="jti-bx", act=f"sa:{bot}"))
    assert acting is not None
    await run_reads.begin(w.org, run, acting)
    read = run_reads._row(
        w.org,
        f"run:{run}",
        ITEM,
        w.item_p.mirror,
        0,
        "",
        acting,
        run_reads.Ident(actor="x"),
        item=w.item_p.source_uri,
        reader_person="x",
        delegator="x",
    )
    await run_reads.store.insert([read])

    body = {"namespace": ENG, "agent": AGENT, "memory_key": "bot-kept", "value": TEXT}
    out = await w.ok("bx", "memory.set", body, **{"X-Loom-Run-Id": run})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    assert await _count(writes) == before + 1


async def test_a_disclosed_kept_row_is_still_counted(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d = disclosing
    before = await _count(d.writes)
    memory_id = await d.kept("disclosed-note", d.w.item_p)
    assert await _count(d.writes) == before + 1
    await d.disclose(memory_id)
    # The copy in `eng` carries no item; the kept row stays as it was.
    assert await _count(d.writes) == before + 1
