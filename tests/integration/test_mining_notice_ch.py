# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Turning decision mining on for a Slack source whose channels were confirmed under a
notice that did not name mining, on the test's own ClickHouse, through the real HTTP
router in this process (`tests/integration/_archived.py`) and the decision mining worker's
pass with its model leg recorded rather than run.

Channels #design and #eng-api are read and wait for the notice that names mining: `inspect`
lists both `mining_pending_notice` and counts them in `mining.pending_notice`, pinned to the
notice's SHA-256. A pass mines none of their documents, nor one of #ops, for which the
source records no entry: each waits in `loom.decision_mining`, counted as held for its
notice or for its entry. An admin confirms #design with the notice through
`knowledge.source.update`: `inspect` counts #eng-api alone, a later pass mines #design's
document, and #eng-api's and #ops's stay held, as `told_of_model_reading` answers for each.

A defect these fail on: a held document mined, a held row counted as pending or queued,
a confirmation the worker or the predicate does not read from the stored state, or a
count the card and `inspect` read from anywhere but the source's channels.

Runs under the ClickHouse authority. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._archived import post, served  # noqa: F401 — fixture reuse
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NAME = "eng-chat"
TEAM = "T0ACME01"
DESIGN, ENG_API, OPS = "C0000DSGN", "C0000EAPI", "C0000OPSX"
PENDING = "mining_pending_notice"


def _thread(channel: str) -> str:
    return f"slack://{TEAM}/{channel}/1765700000.000100"


async def _place(served: Any, mint_test_token: Any) -> tuple[str, str, str]:
    """A registered namespace of a new org and an admin token for it."""
    org, ns = unique_org("mining-notice"), f"team-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    r = await post(
        served,
        admin,
        "namespace.register",
        {"org": org, "namespace": ns, "owner_email": ""},
    )
    assert r.status_code == 200, r.text[:300]
    return org, ns, admin


async def _chat_source(org: str, ns: str) -> Any:
    """A Slack source that mines, reading #design and #eng-api, whose members were told a
    notice without mining before mining was turned on: its row and its sync state as an
    add, a turn and the switch leave them."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    read_from = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0).isoformat()
    on_at = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0).isoformat()
    config = {"backfill_days": 0, "team_id": TEAM}
    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name=NAME,
        kind="slack",
        source_id=str(uuid.uuid4()),
        config=config,
        items=[{"type": "channel", "id": c, "read_from": read_from} for c in (DESIGN, ENG_API)],
        credential_enc="not-a-sealed-value",
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
        mine_decisions=True,
    )
    await sources.insert_source(src)
    entry = {"read_from": read_from, "status": "ok", "mining_notice": "pending"}
    await sources.write_state(
        org,
        ns,
        NAME,
        source_id=src.source_id,
        state_value="",
        detail={
            "slack_config": config,
            "slack_channels": {
                DESIGN: {**entry, "name": "design"},
                ENG_API: {**entry, "name": "eng-api"},
            },
            "mining_on_at": on_at,
        },
    )
    return src


async def _pass(org: str, src: Any) -> None:
    """One mining pass over the source's ripe rows."""
    from server.knowledge.app import decision_mining

    await decision_mining.mine_batch(
        org,
        [decision_mining.Mining(src, 0)],
        decision_mining.PassClock.starting(100.0),
        decision_mining.MiningPassResult(),
    )


async def _states(org: str, src: Any) -> dict[str, tuple[str, str]]:
    """Each document's mining state and reason, by channel."""
    from server.knowledge.store import decision_mining as store

    keys = [(src.source_id, src.namespace, _thread(c)) for c in (DESIGN, ENG_API, OPS)]
    rows = await store.rows_of(org, keys)
    return {k[2].split("/")[3]: (r.state, r.reason) for k, r in rows.items()}


async def test_mining_on_holds_each_channel_until_a_notice_that_names_mining_is_confirmed(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.hashing import sha256_text
    from server.knowledge.app import decision_mining, mining_notice
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, copy_tag
    from server.knowledge.store import decision_mining as store
    from server.knowledge.store.decision_mining import MiningRow
    from server.memory.app.decision_extract import ExtractReport

    org, ns, admin = await _place(served, mint_test_token)
    src = await _chat_source(org, ns)
    at = {"org": org, "namespace": ns, "name": NAME}

    async def inspected() -> dict[str, Any]:
        r = await post(served, admin, "knowledge.source.inspect", at)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    shown = await inspected()
    assert {c["id"]: c["status"] for c in shown["channels"]} == {DESIGN: PENDING, ENG_API: PENDING}
    notice = shown["notice"]
    assert "A language model reads them to find decisions." in notice
    assert shown["mining"]["pending_notice"] == {
        "count": 2,
        "channels": [DESIGN, ENG_API],
        "notice_sha256": sha256_text(notice),
    }

    # Each channel keeps syncing: a document of each, and one of #ops, for which the source
    # records no entry, wait to be mined.
    now = datetime.now(UTC)
    for channel in (DESIGN, ENG_API, OPS):
        await document(
            org,
            ns,
            _thread(channel),
            f"We decided to ship the export on Friday in #{channel}.",
            title=f"#{channel}",
            tags=(copy_tag(src),),
            actor=SYNC_WORKER_ACTOR,
            metadata={"source_name": NAME, "source_revision": "1765700000.000100"},
        )
    await store.write(
        org,
        [
            MiningRow(
                namespace=ns,
                source_id=src.source_id,
                doc_namespace=ns,
                source_uri=_thread(channel),
                revision="",
                origin="chat",
                said_at=now - timedelta(days=1),
                ripe_at=now - timedelta(minutes=1),
                state="pending",
                version=time.time_ns(),
            )
            for channel in (DESIGN, ENG_API, OPS)
        ],
    )
    # The model leg is recorded, not run: each document it is handed is settled mined.
    mined: list[str] = []

    async def recorded(src: Any, doc_namespace: str, uri: str, *_: Any, **__: Any) -> ExtractReport:
        mined.append(uri)
        return ExtractReport(uri, False)

    monkeypatch.setattr(decision_mining, "_mine_one", recorded)
    await _pass(org, src)
    assert mined == []
    held = {DESIGN: ("waiting", "pending_notice"), ENG_API: ("waiting", "pending_notice")}
    assert await _states(org, src) == {**held, OPS: ("waiting", "no_entry")}
    counts = (await store.counts(org, [src.source_id]))[src.source_id]
    assert await store.held_counts([(org, src.source_id)]) == (2, 1)
    assert (counts.pending, counts.queued) == (0, 0)

    # An admin posts the notice that names mining in #design and confirms it.
    r = await post(
        served,
        admin,
        "knowledge.source.update",
        {
            **at,
            "confirm_channels": [DESIGN],
            "members_notified": True,
            "expected_notice_sha256": sha256_text(notice),
        },
    )
    assert r.status_code == 200, r.text[:300]
    assert r.json()["confirmed"] == [DESIGN]
    shown = await inspected()
    assert {c["id"]: c["status"] for c in shown["channels"]} == {DESIGN: "ok", ENG_API: PENDING}
    assert shown["mining"]["pending_notice"] == {
        "count": 1,
        "channels": [ENG_API],
        "notice_sha256": sha256_text(notice),
    }

    # A later pass, past each held row's wait, mines #design's document alone.
    later = datetime.now(UTC) + timedelta(minutes=10)
    monkeypatch.setattr(decision_mining, "utc_now", lambda: later)
    await _pass(org, src)
    assert mined == [_thread(DESIGN)]
    states = await _states(org, src)
    assert states == {
        DESIGN: ("mined", ""),
        ENG_API: ("waiting", "pending_notice"),
        OPS: ("waiting", "no_entry"),
    }
    told = {
        c: await mining_notice.told_of_model_reading(org, src, _thread(c))
        for c in (DESIGN, ENG_API, OPS)
    }
    assert told == {DESIGN: True, ENG_API: False, OPS: False}
