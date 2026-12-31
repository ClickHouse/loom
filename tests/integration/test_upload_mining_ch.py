"""Upload mining on the real schema: a `.vtt` transcript uploaded over HTTP into a collection
whose `mine_uploads` is on is mined by the decision mining worker's pass, with no other
step, into decisions whose quotes carry the turn and its offset into the recording; the
pass's model calls book in `cost.summary` to the collection's uploads, named "Uploaded
files in <collection>" in a read of the collection and in Health's org-wide read of the
worker's spend, which finds the uploads' namespace from their mining rows. In a
collection with the switch off the same upload is not mined.

The ingest job and the worker's pass run in this process, as a worker runs them, under
the fake model chosen on purpose; the switch, the upload and the summary go over HTTP.

A defect these fail on: an upload left out of the scan or the backfill, a source's copy
rule applied to an upload, a quote stored without its turn's offset, a call booked to no
source or to an id `cost.summary` cannot name for one namespace or org-wide, and an upload
mined with the switch off.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.knowledge.app import decision_mining
from server.knowledge.domain import mining
from server.knowledge.store import decision_mining as mining_store
from server.memory.domain.lineage import quotes_from_json
from tests.fixtures.mining_sources import mine
from tests.integration import _lineage as lineage
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration.test_transcript_uploads import _client, _ingest, _post

pytestmark = pytest.mark.usefixtures("ch_target_required")

# Ana's turn, said one second into the recording, states the outcome and its reason.
VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
<v Ana Ruiz>We keep the zeppelin cache for one more quarter. The cold start costs too much.</v>

2
00:00:04.000 --> 00:00:06.000
<v Ben>Agreed.</v>
"""


@pytest.fixture(autouse=True)
def fake_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake model chosen on purpose: the extractor refuses one it fell back to. Each of
    its calls reports usage, as a provider's client does: the fake sends no request, so it
    reports none, and a pass with no spend books no ledger row."""
    from server.llm.fake import FakeLLMClient
    from server.observability import cost_accumulator
    from server.settings import Settings, settings

    answer = FakeLLMClient.complete

    async def billed(self: FakeLLMClient, *args: Any, **kwargs: Any) -> Any:
        cost_accumulator.report_llm("gpt-6.1-sol", 1000, 100)
        return await answer(self, *args, **kwargs)

    monkeypatch.setattr(FakeLLMClient, "complete", billed)
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)


async def _pass(org: str) -> decision_mining.MiningPassResult:
    """One pass of the worker over `org` (`mine`), over the collections whose uploads are
    mined as `run_pass` reads them; then the ledger rows of its calls are written."""
    from server.identity.app import upload_mining
    from server.observability import events

    result = await mine(org, uploads=(await upload_mining.homes()).get(org, ()))
    await events.get_emitter().flush_now()
    return result


def _collection(c: httpx.Client, org: str, col: str, *, mine: bool) -> None:
    _post(c, "collection.create", {"org": org, "namespace": col})
    if mine:
        set_ = _post(
            c, "collection.settings_set", {"org": org, "namespace": col, "mine_uploads": True}
        )
        assert set_["mine_uploads"] is True and not set_.get("ignored_args"), set_
    got = _post(c, "namespace.get", {"org": org, "namespace": col})
    assert got["mine_uploads"] is mine, got


def _setup(url: str, mint: Callable[..., str], *, mine: bool) -> tuple[str, str, str, str]:
    """An org with a collection holding one uploaded `.vtt` transcript, its switch as
    `mine` says: the org, the collection, the upload's address and an admin's token."""
    org, col = unique_org("upload-mining"), f"col-um-{uuid.uuid4().hex[:8]}"
    uri = "uploads/standup"
    token = mint(
        org=org,
        namespaces=[col],
        roles=["admin"],
        subject="ana@example.com",
        is_service_account=False,
    )
    with _client(url, token) as c:
        _collection(c, org, col, mine=mine)
        _ingest(c, org, col, VTT.encode(), "standup.vtt", uri)
    return org, col, uri, token


def test_an_uploaded_transcript_is_mined_into_decisions_with_offsets(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the upload is not mined by the pass, a quote of its decision lacks Ana's
    turn or its offset, or `cost.summary` does not name the uploads its calls book to, in a
    read of the collection or in the org-wide read Health's spend panel makes."""
    org, col, uri, token = _setup(control_plane_url, mint_test_token, mine=True)
    result = run(lambda: _pass(org))
    assert (result.mined, result.failed, result.errors) == (1, 0, []), result
    uploads = mining.uploads_source_id(org, col)
    rows = run(lambda: mining_store.rows_of(org, [(uploads, col, uri)]))
    [row] = rows.values()
    assert (row.namespace, row.origin, row.state) == (col, "meeting", "mined"), row

    edges: list[dict[str, Any]] = run(lambda: lineage.edges(org, namespace=col, source_uri=uri))
    assert edges, "no decision was mined from the upload"
    quotes = [q for e in edges for q in quotes_from_json(e["quotes"])]
    assert {e["origin"] for e in edges} == {"meeting"}, edges
    assert any((q.speaker, q.offset_start_ms) == ("Ana Ruiz", 1000) for q in quotes), quotes

    today = datetime.now(UTC).date().isoformat()
    window = {"org": org, "from_date": today, "to_date": today}
    with _client(control_plane_url, token) as c:
        summary = _post(c, "cost.summary", {**window, "namespace": col, "group_by": ["source"]})
    by_source = {r["source"]: r for r in summary["rows"]}
    assert uploads in by_source, summary["rows"]
    assert by_source[uploads]["source_name"] == f"Uploaded files in {col}"

    # Health's spend panel reads the org whole, here as Ana with the org admin claim: her
    # creator grant admits the collection, and the uploads' namespace comes from their
    # mining rows.
    org_admin = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin"],
        subject="ana@example.com",
        is_service_account=False,
    )
    org_wide = {
        **window,
        "namespace": None,
        "operation": f"worker.{decision_mining.WORKER}",
        "group_by": ["source", "day"],
    }
    with _client(control_plane_url, org_admin) as c:
        summary = _post(c, "cost.summary", org_wide)
    by_source = {r["source"]: r for r in summary["rows"]}
    assert uploads in by_source, summary["rows"]
    assert by_source[uploads]["source_name"] == f"Uploaded files in {col}"


def test_an_upload_is_not_mined_with_the_switch_off(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, col, uri, _token = _setup(control_plane_url, mint_test_token, mine=False)
    result = run(lambda: _pass(org))
    assert (result.discovered, result.mined) == (0, 0), result
    uploads = mining.uploads_source_id(org, col)
    assert run(lambda: mining_store.rows_of(org, [(uploads, col, uri)])) == {}
    assert run(lambda: lineage.edges(org, namespace=col, source_uri=uri)) == []
