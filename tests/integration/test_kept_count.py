"""`kept_count` on context.pack, in this process over HTTP (`per_item_writes`): x read the
copy `P`, whose list names x and l, and wrote into `eng`, which r reads too, so the write is
kept in x's own scope.

A pack that sends `kept_count` answers `kept`, the live rows kept in its person's own scope
that it still reads, with the dashboard's Memories page on its Kept status in the namespace
that holds them; one that does not send it answers none. That page's list (`memory.list`
with `kept_only`) holds exactly the counted rows. l, whom `P`'s list names, counts none of x's kept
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
from server.core import instances
from server.memory.app import context_pack, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM, READ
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
# What x's bot notes for x: a fact of its own. A write that restates a row of its own label
# set is stored as that row's duplicate, which no list serves and no pack counts.
BOT_TEXT = "The renewal notice goes out sixty days before the term ends."


@pytest.fixture(autouse=True)
def _count_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pack waits `_START_READ_TIMEOUT_S` for its count and answers none past it
    (`tests/unit/test_kept_count.py`). These cases are of the count, so each pack waits for
    it however slowly the host reads."""
    monkeypatch.setattr(context_pack, "_START_READ_TIMEOUT_S", 60.0)


async def _kept(writes: Writes, who: str, **fields: Any) -> Any:  # noqa: F811
    body = {"namespace": ENG, "agent": AGENT, "query": "list price", **fields}
    answer = await writes.w.ok(who, "context.pack", body)
    kept = answer.get("kept")
    # A pack that leaves its count out names why in `degraded`.
    assert kept is not None or not fields.get("kept_count"), answer.get("degraded")
    return kept


async def _count(writes: Writes) -> int:  # noqa: F811
    return int((await _kept(writes, "xw", kept_count=True))["count"])


async def _kept_list(writes: Writes, who: str) -> list[dict[str, Any]]:  # noqa: F811
    """`who`'s list of `eng` on the Memories page's Kept status, as the dashboard reads it."""
    body = {
        "namespace": ENG,
        "agent": "*",
        "user_id": "*",
        "session_id": "*",
        "kept_only": True,
        "include_per_item": True,
        "limit": 1000,
    }
    return list((await writes.w.ok(who, "memory.list", body))["entries"])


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
    assert counted["link"].endswith(f"/memories?namespace={ENG}&status=kept"), counted
    # Asked for nothing, the pack counts nothing.
    assert await _kept(writes, "xw") is None
    # l reads the copy, but the row is kept for x alone.
    assert (await _kept(writes, "l", kept_count=True))["count"] == 0

    key = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-note"}
    assert (await w.ok("xw", "memory.delete", key))["tombstoned"]
    assert (await _kept(writes, "xw", kept_count=True))["count"] == before["count"]


async def _bot_writes_for_x(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    key: str,
) -> None:
    """A bot writes `key` for x under x's consent, as the token exchange mints its token,
    after its run read `P` for x: the row is kept in x's own scope."""
    w = writes.w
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
    # The run's read of `P` as the recorder stores it: the read of `P`'s mirror, by which
    # the run recorded a read, and the item entry, which attributes the write. A write
    # whose run read a mirror waits until every live replica records item entries, which
    # this process learns from a heartbeat read it never makes.
    monkeypatch.setattr(instances, "live_rows", lambda: [instances.row()])
    run_key, mirror, ident = f"run:{run}", w.item_p.mirror, run_reads.Ident(actor="x")
    read = run_reads._row(w.org, run_key, READ, mirror, 0, "", acting, ident)
    item = run_reads._row(
        w.org,
        run_key,
        ITEM,
        mirror,
        0,
        "",
        acting,
        ident,
        item=w.item_p.source_uri,
        reader_person="x",
        delegator="x",
    )
    await run_reads.store.insert([read, item])

    body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": BOT_TEXT}
    out = await w.ok("bx", "memory.set", body, **{"X-Loom-Run-Id": run})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out


async def test_a_bots_row_kept_for_its_person_is_counted_for_the_person(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = await _count(writes)
    await _bot_writes_for_x(writes, monkeypatch, "bot-kept")
    assert await _count(writes) == before + 1


async def test_the_kept_link_lists_exactly_the_counted_rows(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list the link opens holds the rows the pack counts, x's own kept row and the one
    x's bot wrote for x alike, and l, who reads the copy too, lists none of them."""
    await writes.read(writes.w.item_p)
    await writes.ok("listed-note", TEXT)
    await _bot_writes_for_x(writes, monkeypatch, "bot-listed")
    counted = await _kept(writes, "xw", kept_count=True)
    rows = await _kept_list(writes, "xw")
    assert len(rows) == counted["count"], (rows, counted)
    assert {"listed-note", "bot-listed"} <= {row["memory_key"] for row in rows}, rows
    assert await _kept_list(writes, "l") == []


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
