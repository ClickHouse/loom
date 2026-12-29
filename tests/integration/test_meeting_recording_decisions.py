"""A meeting's decision, from the meeting store to an attendee's agent, in this process over
HTTP and MCP on a server that requires a token (`_item_decisions.readers`), with a scripted
model and every fleet gate open.

A recording source of `eng` whose audience is each meeting's attendees reads the host's
meetings from the meeting store fake (`tests/fixtures/recording_store.py`). Its sync turn
runs in this process (`source_sync.run_sync`) and keeps the meeting's transcript in `eng`'s
mirror, read by the host, the participants the store lists and the source's group: Ana
Ruiz, whom x signs in as, attended, and r, who reads `eng`, did not. A namespace admin turns
the source's mining on (`knowledge.source.update`, which stores the switch in its controls),
and one pass of the decision mining worker mines the transcript into the mirror: Ben's line
is the decision, and Ana's commits her to it, so the model proposes her as its owner. x's
agent finds the decision through `loom_search`, under `eng` with `access: per_item`, with
the speaker and offset of its outcome quote and its owner, and replays the quote's `next`
through `loom_fetch` to read the transcript whole. r gets neither: `loom_search` answers r
the same before the decision is mined and after, as does `decision.precedents`, and
`knowledge.get` of the meeting answers r as for an address never written.

A defect this fails on: a recording source kept for each meeting's attendees whose mining an
admin cannot turn on, or whose transcript the worker leaves unmined once it is on; a meeting
decision mined outside the meeting's mirror or for a person's `user_id`; an attendee not
served it, or served it under the mirror or without its speaker, offset or owner; a quote
whose `next` does not read the transcript; and a transcript, decision, count or total a
non-attendee is served. The cases read the stored rows from ClickHouse, so they skip under
the Postgres authority, as `served` does.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.fixtures.mining_sources import mine
from tests.fixtures.recording_store import SCOPES, RecordingStore
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    Readers,
    mirror_decisions,
    readers,
    served,
    settled,
)
from tests.integration._resources import mirrored_sources_on
from tests.integration.per_item_world import ENG, email

pytestmark = pytest.mark.asyncio

NAME = "team-calls"
HOST = "ben@example.com"
GROUP = "leads@example.com"
PARTICIPANTS_SCOPE = "meeting:read:list_past_participants:admin"
ZOOM_KEY = json.dumps({"account_id": "acc", "client_id": "zc", "client_secret": "zs"})
# Ben states the outcome 12:34 into the recording, and Ana, its next speaker, commits to
# what follows from it: the model reads Ben's line as the decision and Ana's as its reason.
OUTCOME = "I decided we ship the export on Friday."
OWNED = "I will write the release notes by Friday."
VTT = f"""WEBVTT

1
00:12:34.000 --> 00:12:38.000
Ben: {OUTCOME}

2
00:12:39.000 --> 00:12:43.000
Ana Ruiz: {OWNED}
"""
QUERY = "ship the export on Friday"
# The toolset whose `loom_search` and `loom_fetch` an agent reads with.
CONTEXT = "context"


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _results(answer: dict[str, Any], section: str) -> list[dict[str, Any]]:
    """The hits of a `loom_search` answer's `section`, none when it serves none."""
    return list((answer.get(section) or {}).get("results") or [])


@pytest_asyncio.fixture
async def w(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Readers:
    """`eng`'s readers, the meeting store fake answering this process's store calls with
    the host's meeting, which Ana (x) attended, and mirrored sources on."""
    from server.clients import recording
    from server.knowledge.app import sources as source_ops

    store = RecordingStore(scopes=f"{SCOPES} {PARTICIPANTS_SCOPE}", vtt=VTT)
    store.add_user("u-host", HOST)
    store.participants = [{"id": "p-1", "name": "Ana Ruiz", "user_email": email("x")}]
    store.add_meeting(HOST, store.meeting("m-1", _days_ago(10)))
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    monkeypatch.setattr(source_ops, "credential_of", lambda src, *, warn=True: ZOOM_KEY)
    mirrored_sources_on(monkeypatch)
    return await readers(served, mint_test_token, monkeypatch)


async def _register(org: str) -> str:
    """A recording source of `eng` reading the host's meetings for each meeting's
    attendees, as an add stores it; its id."""
    from server.knowledge.domain import recording_scope
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources

    sent = {
        "provider": "zoom",
        "scope": "users",
        "users": [HOST],
        "backfill_days": 30,
        "audience": "participants",
        "audience_groups": [GROUP],
    }
    source_id = str(uuid.uuid4())
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ENG,
            name=NAME,
            kind="recording",
            source_id=source_id,
            created_at=datetime.now(UTC).replace(microsecond=0),
            config=recording_scope.stored(recording_scope.parse(sent)[0]),
            credential_enc="sealed-elsewhere",
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    return source_id


async def test_an_attendee_s_agent_finds_the_meeting_s_decision_and_a_non_attendee_nothing(
    w: Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import set_current_auth
    from server.clients import recording
    from server.knowledge.app.mirrors import live_mirror
    from server.knowledge.app.source_sync import run_sync
    from server.knowledge.domain.sources import mirror_uri

    meeting = f"https://api.zoom.us/v2/meetings/{recording.uuid_path('m-1')}/recordings"
    model = v.scripted(monkeypatch)
    model.fields = {"owner": {"name": "Ana Ruiz", "evidence": OWNED.removesuffix(".")}}
    source_id = await _register(w.org)
    fetch = {"namespace": ENG, "source_uri": meeting}
    never_written = await w.call("r", "knowledge.get", fetch)

    # The sync worker's turn keeps the transcript in the mirror, and the decision mining
    # worker mines it there. Each runs for no caller: a request's caller reads no mirror.
    set_current_auth(None)
    await run_sync(org=w.org, namespace=ENG, only=NAME)
    mirror = await live_mirror(w.org, ENG)
    search = {"namespace": ENG, "query": QUERY, "sections": ["memory", "knowledge"]}
    before = settled(await w.tool("r", "loom_search", search, toolset=CONTEXT))
    precedents = {"namespace": ENG, "query": QUERY, "top_k": 5, "agent": "*"}
    before_precedents = settled(await w.call("r", "decision.precedents", precedents))
    uri = mirror_uri(meeting, source_id)
    on = {"namespace": ENG, "name": NAME, "mine_decisions": True}
    await w.call("admin", "knowledge.source.update", on)
    set_current_auth(None)
    mined = await mine(w.org, only=NAME)
    assert (mined.mined, mined.failed, mined.errors) == (1, 0, []), mined
    ((key, record),) = (await mirror_decisions(w.store, w.org, mirror)).items()
    assert (record["origin_item"], record["user_id"]) == (uri, "-"), record

    # The attendee's agent finds the decision, says who said it and when, and who owns it.
    async def found(*, explain: bool = False) -> dict[str, Any] | None:
        asked = {"namespace": ENG, "query": QUERY, "sections": ["memory"]}
        if explain:
            asked["explain"] = True
        answer = await w.tool("x", "loom_search", asked, toolset=CONTEXT)
        hits = _results(answer, "memory")
        return next((h for h in hits if h["memory_key"] == key and h.get("quote")), None)

    hit = await eventually(found, max_wait=45, interval=1, description="x's decision hit")
    assert hit is not None
    # MCP leaves out a hit's namespace when it is the one the request read.
    assert (hit.get("namespace", ENG), hit["access"]) == (ENG, "per_item"), hit
    assert (hit["owner"], hit["owner_basis"]) == ("Ana Ruiz", "stated"), hit
    quote = hit["quote"]
    # MCP leaves out the milliseconds of a place its words name.
    said = (quote["speaker"], quote["offset_text"])
    assert said == ("Ben", "12:34 into the recording"), quote
    assert mirror not in json.dumps(hit)
    assert "offset_start_ms" not in quote
    # The detailed answer also carries the timestamp for seeking in the recording.
    details = await found(explain=True)
    assert details is not None
    assert details["quote"]["offset_start_ms"] == 754_000, details
    assert details["quote"]["offset_text"] == quote["offset_text"]
    assert mirror not in json.dumps(details)
    # Replaying the quote's `next` as given reads the transcript whole.
    replay = quote["next"]
    assert replay == {"tool": "loom_fetch", "arguments": fetch}, replay
    whole = await w.tool("x", replay["tool"], replay["arguments"], toolset=CONTEXT)
    assert whole["found"] and OUTCOME in whole["content"] and OWNED in whole["content"], whole

    # The non-attendee is served neither the transcript nor the decision, nor a count.
    after = settled(await w.tool("r", "loom_search", search, toolset=CONTEXT))
    assert after == before
    assert (_results(after, "memory"), _results(after, "knowledge")) == ([], [])
    assert settled(await w.call("r", "decision.precedents", precedents)) == before_precedents
    assert before_precedents["precedents"] == []
    hidden = await w.call("r", "knowledge.get", fetch)
    assert settled(hidden) == settled(never_written) and hidden["found"] is False
