"""Whether the people whose words a source's document holds were told that a language
model reads them: one answer (`mining.notice_hold`) for every model read of a source's
words, the decision mining worker's and `loom decisions extract`'s among them. A chat
document is held while its channel's members were told a notice without mining or the
source records no entry for its channel, and a document of any other kind needs no
notice; the source's `mining` view counts its read channels waiting for that notice."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import KnowledgeSourceChannel
from server.knowledge.app import decision_mining, mining_notice, mining_view, slack_sources
from server.knowledge.domain import mining
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import KnowledgeSource

ORG, NS = "acme", "eng"
READ_FROM = "2026-12-01T00:00:00+00:00"
TOLD, PENDING, NOT_TOLD, OLDER, NO_ENTRY = (
    "C0000TOLD",
    "C0000PEND",
    "C0000NOTT",
    "C0000OLDB",
    "C0000NONE",
)
# Each read channel's entry, by what its members were last told; an older build wrote none.
ENTRIES: dict[str, Any] = {
    TOLD: {"read_from": READ_FROM, "status": "ok", "mining_notice": "named"},
    PENDING: {"read_from": READ_FROM, "status": "ok", "mining_notice": "pending"},
    NOT_TOLD: {"read_from": READ_FROM, "status": "ok", "mining_notice": "not_named"},
    OLDER: {"read_from": READ_FROM, "status": "ok"},
}


def _chat(**changed: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "eng-chat",
        "kind": "slack",
        "source_id": "id-chat",
        "mine_decisions": True,
    }
    return KnowledgeSource(**(fields | changed))


def _thread(channel: str) -> str:
    return slack_domain.thread_address("T0ACME01", channel, "1765700000.000100")


def _hold(src: KnowledgeSource, uri: str, detail: dict[str, Any] | None = None) -> str:
    state = {"slack_channels": ENTRIES} if detail is None else detail
    return mining.notice_hold(src, uri, mining.notice_entries(src, state))


@pytest.mark.parametrize(
    ("channel", "held"),
    [
        (TOLD, ""),
        (PENDING, "notice"),
        (NOT_TOLD, "notice"),
        # An older build's entry: its source mined it, so it stays mined.
        (OLDER, ""),
        (NO_ENTRY, "no_entry"),
    ],
)
def test_a_chat_document_is_held_until_its_channel_was_told_of_mining(
    channel: str, held: str
) -> None:
    assert _hold(_chat(), _thread(channel)) == held


def test_a_chat_document_of_a_channel_day_or_a_mirrored_copy_reads_its_channel() -> None:
    day = slack_domain.day_address("T0ACME01", PENDING, date(2026, 12, 1))
    assert _hold(_chat(), day) == "notice"
    assert _hold(_chat(), f"{_thread(TOLD)}#{uuid.UUID(int=1)}") == ""


@pytest.mark.parametrize(
    "uri", ["slack://T0ACME01/C0000TOLD", "https://docs.example.com/plan", "slack://", ""]
)
def test_a_chat_document_whose_address_names_no_channel_is_held(uri: str) -> None:
    """Fails when a chat source's document whose channel cannot be told apart is mined: no
    notice can have been confirmed for it."""
    assert _hold(_chat(), uri) == "no_entry"


def test_an_entry_an_older_build_wrote_holds_on_a_source_that_does_not_mine() -> None:
    """Fails when a model reads a channel of a source whose mining is off and whose older
    entry never said a model reads it."""
    assert _hold(_chat(mine_decisions=False), _thread(OLDER)) == "notice"
    assert _hold(_chat(mine_decisions=False), _thread(TOLD)) == ""


def test_a_channel_read_no_more_holds_its_copies() -> None:
    waiting = {"follow": "pending_notice", "status": "ok", "mining_notice": "named"}
    assert _hold(_chat(), _thread(TOLD), {"slack_channels": {TOLD: waiting}}) == "notice"


def test_a_confirmation_no_sync_turn_took_yet_counts_at_once() -> None:
    confirmed = {PENDING: {"at": "2026-12-02T00:00:00+00:00", "notice_sha256": "a" * 64}}
    detail = {"slack_channels": ENTRIES, slack_domain.MINING_CONFIRMED: confirmed}
    assert _hold(_chat(), _thread(PENDING), detail) == ""
    assert _hold(_chat(), _thread(NOT_TOLD), detail) == "notice"


@pytest.mark.parametrize("kind", ["gdrive", "linear", "github", "recording"])
def test_a_document_of_a_kind_without_channel_notices_is_never_held(kind: str) -> None:
    src = _chat(kind=kind)
    assert mining.notice_entries(src, {"slack_channels": ENTRIES}) == {}
    assert mining.notice_hold(src, _thread(PENDING), {}) == ""


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The chat source's stored follow members, read by `slack_sources.follow_states`; each
    read's source names."""
    reads: list[list[str]] = []

    async def follow_states(org: str, namespace: str, srcs: Any) -> dict[str, Any]:
        reads.append([s.name for s in srcs])
        return {s.source_id: {"slack_channels": ENTRIES} for s in srcs}

    monkeypatch.setattr(slack_sources, "follow_states", follow_states)
    return reads


@pytest.mark.parametrize(
    ("channel", "told"),
    [(TOLD, True), (PENDING, False), (NOT_TOLD, False), (NO_ENTRY, False)],
)
def test_told_of_model_reading_answers_from_the_source_s_stored_channels(
    states: list[list[str]], channel: str, told: bool
) -> None:
    assert asyncio.run(mining_notice.told_of_model_reading(ORG, _chat(), _thread(channel))) is told
    assert states == [["eng-chat"]]


def test_told_of_model_reading_reads_nothing_for_a_kind_without_channel_notices(
    states: list[list[str]],
) -> None:
    src = _chat(kind="gdrive")
    assert asyncio.run(mining_notice.told_of_model_reading(ORG, src, "gdrive://doc/1")) is True
    assert states == []


def test_the_holds_of_a_source_s_documents_read_its_sync_state_once(
    states: list[list[str]],
) -> None:
    """Fails when `notice_holds` reads the source's sync state once a document, answers a
    document otherwise than `notice_hold`, or reads it for a kind without channel notices."""
    src = _chat()
    uris = [_thread(c) for c in (TOLD, PENDING, NO_ENTRY)]
    held = asyncio.run(mining_notice.notice_holds(ORG, src, uris))
    assert held == {uris[0]: "", uris[1]: "notice", uris[2]: "no_entry"}
    assert states == [["eng-chat"]]
    other = asyncio.run(mining_notice.notice_holds(ORG, _chat(kind="gdrive"), ["gdrive://doc/1"]))
    assert other == {"gdrive://doc/1": ""} and states == [["eng-chat"]]


def test_a_failed_read_tells_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(*_: Any) -> dict[str, Any]:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(slack_sources, "follow_states", unreadable)
    with pytest.raises(ConnectionError):
        asyncio.run(mining_notice.told_of_model_reading(ORG, _chat(), _thread(TOLD)))


def test_the_worker_and_the_predicate_hold_the_same_documents(states: list[list[str]]) -> None:
    """Fails when the decision mining worker mines a document the predicate says its
    people were not told of, or holds one it says they were."""
    src = _chat()
    entries = asyncio.run(decision_mining._notices(ORG, [decision_mining.Mining(src, 0)]))
    for channel in (TOLD, PENDING, NOT_TOLD, OLDER, NO_ENTRY):
        uri = _thread(channel)
        held = mining.notice_hold(src, uri, entries[src.source_id])
        told = asyncio.run(mining_notice.told_of_model_reading(ORG, src, uri))
        assert told is (held == ""), channel


def test_the_view_counts_the_channels_waiting_for_the_mining_notice() -> None:
    notice = "Loom now reads the public messages of this channel. A language model reads them."
    channels = [
        KnowledgeSourceChannel(id=TOLD, name="design", status="ok"),
        KnowledgeSourceChannel(id=PENDING, name="eng-api", status="mining_pending_notice"),
        KnowledgeSourceChannel(id=NOT_TOLD, name="eng-web", status="mining_pending_notice"),
        KnowledgeSourceChannel(id=NO_ENTRY, name="ops", follow="pending_notice"),
    ]
    held = mining_view.pending_notice(channels, notice)
    assert held is not None
    assert (held.count, held.channels) == (2, [PENDING, NOT_TOLD])
    assert held.notice_sha256 == sha256_text(notice)
    # An answer that holds no notice pins none, and one with no channel waiting holds none.
    unpinned = mining_view.pending_notice(channels, "")
    assert unpinned is not None and unpinned.notice_sha256 == ""
    assert mining_view.pending_notice(channels[:1], notice) is None
