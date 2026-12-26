"""An imported chat document goes through the secret screen of the write that stores it
(docs/architecture/document-sources.md, "Archive import"), over the real sync turn, the
real `discussion_writes.write_item` and the real `source_sync.write_document`, with the
store's write recorded after the real screen (`writes.screened_body`): a credential is
masked under `redact` and held under `hold`, in neither case stored or handed to the
embedder, and refused under `refuse`, which the preview counted the same, unless it sits
only in what the source's strip rules remove, which the write strips before its screen.

The credential-shaped value is joined from parts while a test runs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import discussion_writes, screening, source_sync, source_sync_slack
from server.knowledge.domain import screen
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.slack_archive import ArchiveCounts
from server.knowledge.store import held_items
from server.settings import settings
from tests.unit.slack_fake import TEAM
from tests.unit.test_knowledge_source_slack import DESIGN, _added, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import BEN, _Docs, _msg
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_source_sync_slack_archive import LINKS, OLD, Leg
from tests.unit.test_knowledge_source_sync_slack_archive import leg as leg
from tests.unit.test_slack_speaker_suppression import _stripping

# The real write, kept before the `docs` fixture replaces it.
WRITE_ITEM = discussion_writes.write_item
CLOUD = "AKIA" + "Q7" * 8  # a cloud key's shape
DAY_URI = slack_domain.day_address(TEAM, DESIGN, OLD.date())


@dataclass
class Upserts:
    """Each store write the import sent, after the real screen under the turn's policy:
    the text it stores, the values it holds and the chunk texts it would embed. The
    recorder repeats the steps `writes.prepare_text` takes to choose those chunks (the
    screen's marks, the chunking, and leaving out a chunk that holds a held value's
    placeholder) on the text the screen stores: it shows what the import hands the
    upsert, while tests/integration/test_document_screening.py checks that the upsert
    itself embeds no held value."""

    stored: dict[str, str] = field(default_factory=dict)
    held: list[screen.SecretSpan] = field(default_factory=list)
    embedded: list[str] = field(default_factory=list)

    async def upsert(self, request: KnowledgeUpsertInput, **kw: Any) -> None:
        from server.knowledge.app import writes

        body, screened = await writes.screened_body(request, kw["screen_policy"])
        marks = writes._marks(kw.get("hidden"), None, body.content, screened)
        shape = writes.shape_of(body, None, kw.get("turn_map"))
        chunks = writes.chunk_text(body.content, marks=marks, shape=shape)
        held = writes._held_chunks(writes._chunk_marks(marks, chunks, None))
        self.stored[body.source_uri] = body.content
        self.held.extend(screened.held)
        self.embedded.extend(c.text for i, c in enumerate(chunks) if i not in held)


@pytest.fixture
def upserts(world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch) -> Upserts:
    sent = Upserts()

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return b"k" * 32

    async def decisions(*_: Any, **__: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", WRITE_ITEM)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", sent.upsert)
    return sent


def _imported(
    world: _World,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    said: str = f"the token is {CLOUD}",
) -> tuple[ArchiveCounts, ArchiveCounts]:
    """A channel-day of the export, one message of it `said` (holding a credential),
    previewed and imported under `policy`: the preview's counts and the run's."""
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _msg(OLD + timedelta(minutes=1), said, BEN),
    ]
    world.set_controls(src)
    world.controls[src.name]["secret_policy"] = policy  # the policy the turn binds
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = ArchiveCounts.from_json(leg.row(job).counts)
    leg.confirm(job)
    _turn(world, src, monkeypatch)
    assert leg.row(job).state == "done"
    return preview, leg.run_counts(job)


def test_a_credential_is_masked_under_redact_and_never_embedded(
    world: _World, leg: Leg, upserts: Upserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, run = _imported(world, leg, monkeypatch, "redact")
    assert run.to_json() == preview.to_json() and run.documents == 1
    text = upserts.stored[DAY_URI]
    assert "[secret removed: cloud_key]" in text and CLOUD not in text
    assert upserts.embedded and not any(CLOUD in chunk for chunk in upserts.embedded)
    assert upserts.held == []


def test_a_credential_is_held_under_hold(
    world: _World, leg: Leg, upserts: Upserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, run = _imported(world, leg, monkeypatch, "hold")
    assert run.to_json() == preview.to_json() and run.documents == 1
    text = upserts.stored[DAY_URI]
    assert "[secret held: cloud_key " in text and CLOUD not in text
    assert [h.kind for h in upserts.held] == ["cloud_key"]
    # The held value's chunk is never embedded; the rest of the day is.
    assert not any("[secret held" in chunk or CLOUD in chunk for chunk in upserts.embedded)
    assert any("kickoff" in chunk for chunk in upserts.embedded)


def test_a_credential_is_refused_under_refuse(
    world: _World, leg: Leg, upserts: Upserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, run = _imported(world, leg, monkeypatch, "refuse")
    assert preview.skipped == {"secret_refused": 2} and preview.documents == 0
    assert run.to_json() == preview.to_json()
    assert upserts.stored == {} and upserts.embedded == []


def test_a_credential_only_in_stripped_boilerplate_is_not_refused(
    world: _World, leg: Leg, upserts: Upserts, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stripping(monkeypatch, r" \[footer:[^\]]*\]")
    preview, run = _imported(world, leg, monkeypatch, "refuse", f"see the plan [footer: {CLOUD}]")
    assert (preview.skipped, preview.documents) == ({}, 1)
    assert run.to_json() == preview.to_json()
    text = upserts.stored[DAY_URI]
    assert "see the plan" in text and "footer" not in text and CLOUD not in text
