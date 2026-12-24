"""A definition saved for the whole of a namespace reads one dispute on every read that
serves it, through the server: `memory.search`, `memory.for_file`, `memory.stack`, a
`context.pack` with a query, one with none and a pack's stack section. The reads agree
while the definition is unreviewed, verified by a process, verified by a person and
edited, read `unresolved` with the same other claim once a second definition of its
name is written, and `none` once the two are recorded as both applying. A read that
lists rows names the other claim in its receipt, sends no statement for the comparison
while it serves no such definition, and one locate when it does. Under the Postgres
authority the reads that list rows serve an edited claim at its head or say the object
is incomplete, as a search does."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration.test_dispute_mark_search import (  # noqa: E402
    FINANCE_KEY,
    NINETY,
    PLAIN_KEY,
    QUERY,
    THIRTY,
    _agents,
    _call,
    _mark_statements,
    _other_receipts,
)

pytestmark = pytest.mark.asyncio

PATH = "billing/active_users.py"
# The reads that list rows, and every read that serves the definition.
ROW_READS = ("for_file", "stack", "pack_listing", "pack_stack")
READS = ("search", "pack_query", *ROW_READS)
# The mark statements told by their text or table; the claims read is told only by its
# deadline, which other statements of a listing share.
MARK_STAGES = ("located", "names", "exceptions")


async def _define(admin: Any, key: str, value: dict[str, Any]) -> dict[str, Any]:
    """A definition saved for the whole namespace and anchored to `PATH`; the row
    `memory.get` serves."""
    row = {"agent": "-", "memory_key": key}
    await _call(admin, "memory.set", **row, value=value, memory_type="definition", files=[PATH])
    return await _call(admin, "memory.get", **row)


async def _read(bot: Any, read: str, key: str, rid: str = "") -> dict[str, Any] | None:
    """The use guidance `read` serves for the definition under `key`; None when the
    read does not serve it."""
    ns, whole = bot.namespace, {"agent": "-"}
    listing = {"query": "", "mode": "startup"}
    if read == "search":
        # Every agent's rows: a search under the caller's agent leaves the row out.
        search = {"agent": "*", "query": QUERY, "top_k": 5, "namespace_scope": "this"}
        out = await _call(bot, "memory.search", request_id=rid, **search)
        served = [h for h in out["results"] if h["memory_key"] == key and not h.get("governed")]
    elif read == "for_file":
        out = await _call(bot, "memory.for_file", request_id=rid, path=PATH)
        served = [h for h in out["hits"] if h["memory_key"] == key and h["namespace"] == ns]
    elif read == "stack":
        out = await _call(bot, "memory.stack", request_id=rid, **whole)
        served = [e for e in out["entries"] if e["memory_key"] == key]
    else:
        section, cited, body = {
            "pack_query": ("memories", f"memory:{ns}/{key}", {"query": QUERY}),
            "pack_listing": ("memories", f"memory:{ns}/{key}", listing),
            "pack_stack": ("memory_stack", f"/{key}", {**whole, **listing}),
        }[read]
        out = await _call(bot, "context.pack", request_id=rid, only_sections=[section], **body)
        served = [
            g
            for g in out["use_guidance"]
            if g["section"] == section and g["citation"].endswith(cited)
        ]
    return served[0].get("use_guidance") if served else None


def _dispute(guidance: dict[str, Any]) -> dict[str, Any]:
    """What a guidance says of its definition's dispute."""
    return {
        "dispute": guidance["dispute"],
        "reasons": [r for r in guidance["reasons"] if r.startswith("dispute_")],
        "definition_dispute": guidance.get("definition_dispute"),
    }


async def _agreed(bot: Any, key: str, *, review: str, dispute: str) -> dict[str, dict[str, Any]]:
    """The guidance of each read for the definition under `key`, once every read serves
    it at `review` and `dispute`. Fails when a read never does, or when two reads that do
    say another thing of the dispute."""
    seen: dict[str, Any] = {}

    async def every_read() -> dict[str, dict[str, Any]] | None:
        for read in READS:
            seen[read] = await _read(bot, read, key)
        held = [
            g is not None and (g["review"], g["dispute"]) == (review, dispute)
            for g in seen.values()
        ]
        return dict(seen) if all(held) else None

    try:
        served = await eventually(
            every_read, max_wait=30.0, description=f"every read at {review} and {dispute}"
        )
    except AssertionError:
        pytest.fail(
            f"not every read reached review={review} dispute={dispute}: "
            + str(
                {
                    read: g and (g["review"], g["dispute"], g["next_step"])
                    for read, g in seen.items()
                }
            )
        )
    said = {read: _dispute(g) for read, g in served.items()}
    assert all(one == said["search"] for one in said.values()), said
    steps = {read: g["next_step"] for read, g in served.items()}
    assert len(set(steps.values())) == 1, steps
    return served


def _stages(ch_client: Any, rid: str) -> list[str]:
    """The stage of each mark statement the request `rid` sent, but the claims read."""
    return sorted(s for s, *_ in _mark_statements(ch_client, rid) if s in MARK_STAGES)


async def test_a_definition_reads_the_same_dispute_on_every_read_that_serves_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a read that lists rows says another dispute, reason, step or object
    for a definition than `memory.search` says for the same revision at any step:
    unreviewed, verified by a process, verified by a person, edited, disputed by a
    second definition, and recorded as applying beside it. Fails too when the receipt
    of such a read does not name the other claim it carried."""
    from loom import Agent

    lead, reader, org, ns = _agents(control_plane_url, mint_test_token, "dispute-rows")
    person = mint_test_token(
        org=org, namespaces=[ns], roles=["writer"], subject="rita", is_service_account=False
    )
    reviewer = Agent(
        org=org, namespace=ns, agent="rita", base_url=control_plane_url, api_key=person
    )
    async with lead as admin, reader as bot, reviewer as rita:
        plain = await _define(admin, PLAIN_KEY, THIRTY)
        row = {"agent": "-", "memory_key": PLAIN_KEY}

        served = await _agreed(bot, PLAIN_KEY, review="none", dispute="none")
        assert served["search"]["next_step"] == "validate_lead"
        assert all("definition_dispute" not in g for g in served.values())

        await _call(admin, "memory.verify", **row)
        served = await _agreed(bot, PLAIN_KEY, review="process", dispute="none")
        assert served["search"]["next_step"] == "validate_lead"

        await _call(rita, "memory.verify", **row)
        served = await _agreed(bot, PLAIN_KEY, review="human", dispute="none")

        edited = {**THIRTY, "body": "Signed in during the last 28 days."}
        plain = await _define(admin, PLAIN_KEY, edited)
        served = await _agreed(bot, PLAIN_KEY, review="stale", dispute="none")
        assert served["search"]["next_step"] == "obtain_review"

        finance = await _define(admin, FINANCE_KEY, NINETY)
        served = await _agreed(bot, PLAIN_KEY, review="stale", dispute="unresolved")
        for read, guidance in served.items():
            assert guidance["next_step"] == "clarify_dispute", read
            assert guidance["reasons"][0] == "dispute_unresolved", read
            detail = guidance["definition_dispute"]
            assert (detail["state"], detail["names"]) == ("suspected", ["active user"]), read
            (other,) = detail["others"]
            assert (
                other["memory_key"],
                other["memory_id"],
                other["version"],
                other["content_sha256"],
                other["body"],
            ) == (
                FINANCE_KEY,
                finance["memory_id"],
                finance["version"],
                finance["content_sha256"],
                NINETY["body"],
            ), read

        # Each read that lists rows names the other claim it carried in its receipt.
        for read in ROW_READS:
            rid = f"rows-{uuid.uuid4().hex[:12]}"
            guidance = await _read(bot, read, PLAIN_KEY, rid)
            assert guidance is not None and guidance["dispute"] == "unresolved", read
            noted = await _other_receipts(ch_client, org, ns, rid)
            assert finance["version"] in [int(v) for v, _ in noted], read

        allowed = await _call(
            admin,
            "conflicts.resolve",
            memory_id=plain["memory_id"],
            peer_id=finance["memory_id"],
            decision="allow",
            reason="two teams count different windows",
            approved_sha256=plain["content_sha256"],
            peer_approved_sha256=finance["content_sha256"],
        )
        assert allowed, allowed
        served = await _agreed(bot, PLAIN_KEY, review="stale", dispute="none")
        for read, guidance in served.items():
            assert guidance["definition_dispute"]["state"] == "allowed", read
            assert "dispute_unresolved" not in guidance["reasons"], read


async def test_a_read_that_lists_rows_locates_the_definitions_once_or_not_at_all(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when `memory.for_file`, `memory.stack` or a pack with no query sends a
    statement of the comparison while it serves no definition saved for the whole
    namespace, or more than one locate, one names read and one read of the recorded
    pairs when it serves two definitions of one name."""
    lead, reader, _org, _ns = _agents(control_plane_url, mint_test_token, "dispute-rows-cost")
    async with lead as admin, reader as bot:
        await _call(
            admin, "memory.set", agent="-", memory_key="on_call", files=[PATH], value="Monday"
        )
        own = {"agent": "-", "memory_key": "definition/own-term", "memory_type": "definition"}
        await _call(admin, "memory.set", **{**own, "agent": "lead"}, value=THIRTY, files=[PATH])

        async def listed(read: str, key: str) -> str | None:
            rid = f"rows-{uuid.uuid4().hex[:12]}"
            return rid if await _read(bot, read, key, rid) is not None else None

        # A note saved for the whole namespace and a definition saved for one agent.
        for read in ("for_file", "stack", "pack_listing"):
            rid = await eventually(lambda r=read: listed(r, "on_call"), description=f"{read} lists")
            assert _stages(ch_client, rid) == [], read

        await _define(admin, PLAIN_KEY, THIRTY)
        await _define(admin, FINANCE_KEY, NINETY)

        async def disputed(read: str) -> str | None:
            rid = f"rows-{uuid.uuid4().hex[:12]}"
            guidance = await _read(bot, read, PLAIN_KEY, rid)
            return rid if guidance and guidance["dispute"] == "unresolved" else None

        for read in ROW_READS:
            rid = await eventually(
                lambda r=read: disputed(r), description=f"{read} reads unresolved"
            )
            stages = _stages(ch_client, rid)
            assert stages.count("located") == 1, (read, stages)
            assert stages.count("names") <= 1 and stages.count("exceptions") <= 1, (read, stages)


async def test_under_the_postgres_authority_a_listed_definition_serves_a_trailing_claim_at_its_head(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Five edits of the other definition, each followed at once by every read that
    lists rows. Under the Postgres authority the comparison finds the definitions in
    ClickHouse, which trails the heads it then reads, and waits for no publication, as
    a search's does. Fails when a read lists the other claim at an earlier revision
    than its head and does not say the object is incomplete, when a read says `none`
    while the claim it compared is behind, or when the last edit never reaches a read."""
    from server.core import pg

    if not pg.enabled():
        pytest.skip("runs under the Postgres authority (the integration-postgres job)")
    lead, reader, _org, _ns = _agents(control_plane_url, mint_test_token, "dispute-rows-trail")
    async with lead as admin, reader as bot:
        await _define(admin, PLAIN_KEY, THIRTY)
        await _define(admin, FINANCE_KEY, NINETY)

        async def unresolved(read: str) -> dict[str, Any] | None:
            guidance = await _read(bot, read, PLAIN_KEY)
            return guidance if guidance and guidance["dispute"] == "unresolved" else None

        for read in ROW_READS:
            await eventually(lambda r=read: unresolved(r), description=f"{read} reads unresolved")
        edited: dict[str, Any] = {}
        for days in range(91, 96):
            body = f"Signed in during the last {days} days."
            edited = await _define(admin, FINANCE_KEY, {**NINETY, "body": body})
            for read in ROW_READS:
                guidance = await _read(bot, read, PLAIN_KEY) or {}
                detail = guidance.get("definition_dispute")
                if not detail:
                    # No object: the dispute is not known, never "nobody disagrees".
                    assert guidance.get("dispute") != "none", (read, days, guidance)
                    continue
                others = {o["memory_key"]: o for o in detail["others"]}
                assert detail["incomplete"] or FINANCE_KEY in others, (read, days, detail)
                if FINANCE_KEY in others and not detail["incomplete"]:
                    other = others[FINANCE_KEY]
                    assert (other["version"], other["content_sha256"], other["body"]) == (
                        edited["version"],
                        edited["content_sha256"],
                        body,
                    ), (read, days)

        async def at_head(read: str) -> dict[str, Any] | None:
            guidance = await unresolved(read)
            others = ((guidance or {}).get("definition_dispute") or {}).get("others") or []
            return others[0] if others and others[0]["version"] == edited["version"] else None

        for read in ROW_READS:
            other = await eventually(
                lambda r=read: at_head(r), description=f"{read} at the last edit"
            )
            assert other["content_sha256"] == edited["content_sha256"], read
