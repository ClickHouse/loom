"""`knowledge.catalog`'s admin fields on the test's own ClickHouse, through the real HTTP
transport in this process on a server that requires a token: a viewer reads no spend, rate
or lint and has `lint` named in `ignored_args`, a namespace admin reads all three; the
spend over the window, summed from the ledger rows booked to each source, split into
embedding and extraction by the rows' model entries, with a mirrored source's mirror rows
(written by the mirrored turn's own path) counted for a platform admin alone; and a viewer
no access list of a mirror admits, who finds no trace of its private channel over HTTP or
in `loom sources catalog --json`."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loom import cli_catalog

from tests.integration import _mirrored_copy
from tests.integration._catalog import PRIVATE_KEY, PRIVATE_NAME, post, private_channel
from tests.integration._catalog import served as served  # the fixture
from tests.integration._resources import unique_org

DESCRIPTION = "Holds the support team's chat. Dates are when a thread was updated."
# A priced embedding model, so the mirrored turn's embedding has a price.
EMBED_MODEL, EMBED_TOKENS = "text-embedding-3-small", 1_000_000


def _person(org: str, ns: str, subject: str, role: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject,
        org,
        [ns],
        [role],
        ttl_seconds=600,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )


async def _shared_source(org: str, ns: str) -> str:
    """An active chat source every reader of `ns` reads, with a card; its id."""
    from server.knowledge.app import catalog_admin
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name="chat",
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=[{"type": "channel", "id": "C1"}],
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    await catalog_admin.insert_add_card(src, {"description": DESCRIPTION})
    return src.source_id


async def _booked(
    org: str,
    ns: str,
    source_id: str,
    usd: float,
    *,
    operation: str = "worker.knowledge_source_sync.turn",
    kind: str = "worker",
    llm_calls: int = 0,
    by_model: tuple[tuple[str, float], ...] = (),
    days_ago: float = 1,
) -> None:
    """One ledger row of `ns` booked to `source_id`, `days_ago` days back, its `by_model`
    entries (kind, dollars) in `cost_by_model`."""
    from server.observability import events
    from server.observability.cost_accumulator import ModelCost

    await events.write_event(
        events.AgentEvent(
            ts=datetime.now(UTC) - timedelta(days=days_ago),
            org=org,
            namespace=ns,
            agent="-",
            user_id="-",
            session_id="-",
            operation=operation,
            request_id=str(uuid.uuid4()),
            latency_ms=1,
            success=True,
            kind=kind,
            args={"source_id": source_id},
            upstream_cost_usd=usd,
            llm_calls=llm_calls,
            cost_by_model=[
                ModelCost(f"m-{k}", k, 1, 10, 0, 0, 0, c, 0)  # type: ignore[arg-type]
                for k, c in by_model
            ],
        )
    )


async def _mirrored_turn(org: str, mirror: str, source_id: str) -> None:
    """A mirrored turn's spend, filed under its mirror by the turn's own path: one priced
    embedding and one model call of $0.25."""
    from server.knowledge.app import private_sync
    from server.observability import cost_accumulator

    with cost_accumulator.isolated_op(), private_sync.scope():
        async with private_sync.mirror_costs(
            org, mirror, "knowledge_source_sync", source_id=source_id
        ):
            cost_accumulator.report_embed(EMBED_MODEL, EMBED_TOKENS)
            cost_accumulator.report_charge("fake-echo-1", 0.25)


async def _cards(client: Any, bearer: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await post(client, bearer, body)
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


def _named(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {card["name"]: card for card in answer["sources"]}


async def _printed(
    served: Any,
    bearer: str,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> list[dict[str, Any]]:
    """The answers `loom sources catalog <argv> --json` prints for `bearer`; a non-zero exit
    fails. The command runs in a thread on its own event loop, and each request it sends is
    answered by the in-process server on this loop."""
    import httpx
    from loom import cli

    loop = asyncio.get_running_loop()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", bearer)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")

    def answer(request: httpx.Request) -> httpx.Response:
        sent = served.request(
            request.method, request.url.path, content=request.content, headers=request.headers
        )
        r = asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=60)
        return httpx.Response(r.status_code, content=r.content, headers=r.headers)

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(answer)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    capsys.readouterr()
    code = await asyncio.to_thread(cli.main, ["sources", "catalog", *argv, "--json"], "loom")
    printed = capsys.readouterr()
    assert code == 0, printed.err[:500]
    return list(json.loads(printed.out))


# Fails when a viewer is sent a spend, rate or lint part, or its `lint` is not named
# ignored; or when a namespace admin's card lacks any of the three.
async def test_a_viewer_reads_no_admin_part_and_a_namespace_admin_reads_all_three(
    served: Any,
) -> None:
    org, ns = unique_org("catalog-admin"), "support"
    source_id = await _shared_source(org, ns)
    await _booked(org, ns, source_id, 0.1, operation="knowledge.source.worker.put")
    body = {"org": org, "namespace": ns, "lint": True}

    viewer = await _cards(served, _person(org, ns, "viewer-v", "viewer"), body)
    [card] = viewer["sources"]
    assert (card["cost_30d"], card["rate"], card["card_lint"]) == (None, None, None)
    assert viewer["ignored_args"] == ["lint"]

    admin = await _cards(served, _person(org, ns, "admin-a", "admin"), body)
    [card] = admin["sources"]
    assert card["cost_30d"] == {
        "embedding_usd": 0.1,
        "extraction_usd": 0.0,
        "includes_mirrors": True,
        "window_days": 30,
    }
    assert card["rate"] is not None and isinstance(card["card_lint"], list)
    assert admin.get("ignored_args") is None
    # A card asked without the spend reads no ledger and answers none.
    alone = await _cards(served, _person(org, ns, "admin-a", "admin"), {**body, "fields": ["rate"]})
    assert alone["sources"][0]["cost_30d"] is None


# Fails when a row its source's turns or operations did not book counts, a row outside
# the window or the namespace counts, a row's spend splits otherwise than by its model
# entries (a row with none by whether it called a model), a namespace admin's figure
# counts a mirror's rows or does not say it leaves them out, or a platform admin's leaves
# them out.
async def test_the_spend_sums_the_rows_booked_to_each_source_and_a_mirrors_for_a_platform_admin(
    served: Any, mint_test_token: Any
) -> None:
    from server.core.ch import own_write_reads
    from server.knowledge.domain.access_list import AccessList
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.observability.cost_accumulator import embed_cost_usd

    org, ns = unique_org("catalog-spend"), "team"
    chat = await _shared_source(org, ns)
    copy = await _mirrored_copy.install(
        org, ns, "a private plan", AccessList(owner="m"), name="private", actor=SYNC_WORKER_ACTOR
    )
    await _booked(org, ns, chat, 0.35, llm_calls=1, by_model=(("embedding", 0.3), ("llm", 0.05)))
    await _booked(org, ns, chat, 0.1, operation="knowledge.source.worker.put", kind="request")
    await _booked(org, ns, chat, 0.02, llm_calls=2)
    # Not the source's spend: a search that names it, a row past the window, and one of
    # another namespace.
    await _booked(org, ns, chat, 0.5, operation="knowledge.search", kind="request")
    await _booked(org, ns, chat, 0.7, days_ago=31)
    await _booked(org, "elsewhere", chat, 0.9)
    # The mirrored source's worker put on its namespace, and its turn's spend in the mirror.
    await _booked(
        org, ns, copy.source, 0.01, operation="knowledge.source.worker.put", kind="request"
    )
    await _mirrored_turn(org, copy.mirror, copy.source)
    mirror_embedding = embed_cost_usd(EMBED_MODEL, EMBED_TOKENS)
    assert mirror_embedding > 0
    body = {"org": org, "namespace": ns, "fields": ["cost_30d"]}

    with own_write_reads():
        admin = _named(await _cards(served, _person(org, ns, "admin-a", "admin"), body))
        platform = _named(
            await _cards(
                served, mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"]), body
            )
        )
        viewer = _named(await _cards(served, _person(org, ns, "m", "viewer"), body))

    spend = admin["chat"]["cost_30d"]
    assert spend["embedding_usd"] == pytest.approx(0.4)
    assert spend["extraction_usd"] == pytest.approx(0.07)
    assert spend["includes_mirrors"] is True
    assert admin["private"]["cost_30d"] == {
        "embedding_usd": 0.01,
        "extraction_usd": 0.0,
        "includes_mirrors": False,
        "window_days": 30,
    }
    assert platform["chat"]["cost_30d"] == spend
    private = platform["private"]["cost_30d"]
    assert private["embedding_usd"] == pytest.approx(0.01 + mirror_embedding)
    assert private["extraction_usd"] == pytest.approx(0.25)
    assert private["includes_mirrors"] is True
    # A member the mirror's lists admit is a viewer: no spend, as for any other.
    assert all(card["cost_30d"] is None for card in viewer.values())


# Fails when a viewer no access list of the mirror admits finds a trace of its private
# channel, as an item, a waiting channel, a name or a count, over HTTP or in
# `loom sources catalog --source private --json`, which asks for the source's items; or
# when the two serve the card otherwise.
async def test_a_viewer_the_mirror_does_not_admit_finds_no_trace_of_its_private_channel(
    served: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org, ns = unique_org("catalog-private"), "team"
    member = f"member-{uuid.uuid4().hex[:6]}"
    await private_channel(org, ns, member)
    # What the command sends with --json and one --source.
    body = {
        "org": org,
        "namespace": ns,
        "sources": ["private"],
        "fields": list(cli_catalog.PRINTED_PARTS),
        "include_items": True,
    }
    # The member the mirror's lists admit reads the channel and its count.
    [card] = (await _cards(served, _person(org, ns, member, "viewer"), body))["sources"]
    assert [(item["key"], item["documents"]) for item in card["items"]] == [(PRIVATE_KEY, 4)]

    viewer = _person(org, ns, "viewer-n", "viewer")
    http = await _cards(served, viewer, body)
    argv = ["--org", org, "--namespace", ns, "--source", "private"]
    [printed] = await _printed(served, viewer, argv, monkeypatch, tmp_path, capsys)

    [card] = http["sources"]
    assert (card["items"], card["pending_notice"], card["documents"]) == ([], [], 0)
    assert printed["sources"] == http["sources"]
    for answer in (http, printed):
        text = json.dumps(answer)
        assert PRIVATE_KEY not in text and PRIVATE_NAME not in text
