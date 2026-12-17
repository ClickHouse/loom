"""The request form of a speaker erasure is built in one place per language from a saved
preview: `loom.erasure.speaker_request_from_preview` (SDK and CLI) and the dashboard's
`speakerRequestFromPreview`, kept equal by one shared fixture
(`frontend/src/api/speakerPreview.fixture.json`), which the server's checks accept."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.scopes import parse_speaker_scope

FIXTURE = Path(__file__).parents[2] / "frontend" / "src" / "api" / "speakerPreview.fixture.json"


@pytest.fixture(scope="module")
def fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _scope(request: dict[str, Any]) -> dict[str, Any]:
    return json.loads(request["scope_value"])


def test_the_fixture_answer_hashes_its_own_selection_and_turns(fixture: dict[str, Any]) -> None:
    blocks = fixture["saved"]["answer"]["namespaces"]
    selection = {
        b["namespace"]: {d["source_uri"]: d["selected_names"] for d in b["documents"]}
        for b in blocks
    }
    turns = {
        b["namespace"]: {
            d["source_uri"]: d["turn_sha256s"] for d in b["documents"] if d["selected_names"]
        }
        for b in blocks
    }
    assert fixture["saved"]["answer"]["preview_sha256"] == sm.preview_sha256(selection, turns)


def test_the_builder_writes_the_fixture_request(fixture: dict[str, Any]) -> None:
    built = speaker_request_from_preview(fixture["saved"], **fixture["choices"])
    assert built == fixture["request"]


def test_the_request_names_what_the_preview_answered(fixture: dict[str, Any]) -> None:
    scope = _scope(fixture["request"])
    # The checked namespaces only: `sales` was left unchecked.
    assert scope["namespaces"] == ["eng", "support"]
    # The resolved Slack member ids join the request's, once each, in order.
    assert scope["identifiers"]["slack_user_ids"] == ["U0123", "U0456"]
    # The skipped document is left out and sends no turns.
    assert scope["selection"]["eng"]["zoom://eng/2"] == []
    assert "zoom://eng/2" not in scope["preview_turns"]["eng"]
    # One of two names selected.
    assert scope["selection"]["eng"]["zoom://eng/3"] == ["Ana Ruiz"]
    # Slack owns a channel's name: its title is not sent.
    assert scope["titles"] == {"eng": {"zoom://eng/1": "retitle", "zoom://eng/3": "keep"}}
    assert fixture["request"]["preview_sha256"] == fixture["saved"]["answer"]["preview_sha256"]


def test_a_keep_title_naming_no_title_refuses(fixture: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="keep_titles names no title of this preview: eng/x"):
        speaker_request_from_preview(fixture["saved"], requester="r", keep_titles=["eng/x"])


def test_a_preview_listing_nothing_still_builds_a_request() -> None:
    saved = {
        "request": {"identifiers": {"emails": ["ana@acme.com"]}},
        "answer": {"namespaces": [{"namespace": "eng"}], "preview_sha256": "a" * 64},
    }
    scope = _scope(speaker_request_from_preview(saved, requester="r"))
    assert scope["selection"] == {"eng": {}}
    assert scope["identifiers"] == {
        "emails": ["ana@acme.com"],
        "slack_user_ids": [],
        "speaker_names": [],
    }


async def test_the_server_accepts_the_fixture_request(
    fixture: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_entries(org: str, ns: str) -> int:
        return 0

    async def unchanged(org: str, ns: str, scope: Any, person: Any) -> tuple[dict, list]:
        return {}, []

    monkeypatch.setattr(speaker_entries, "active_count", no_entries)
    monkeypatch.setattr(speaker_saga, "_narrowed", unchanged)
    body = ErasureRequestInput(org="acme", **fixture["request"])
    stored = await speaker_saga.prepare(body, decisions_reach="scope")
    assert stored.preview_sha256 == ""
    scope = parse_speaker_scope(stored.scope_value)
    assert scope.hashed
    assert scope.namespaces == ("eng", "support")


def test_a_report_id_rides_the_request_and_the_server_takes_it(fixture: dict[str, Any]) -> None:
    built = speaker_request_from_preview(fixture["saved"], report_id="rep-1", **fixture["choices"])
    assert built == {**fixture["request"], "report_id": "rep-1"}
    assert ErasureRequestInput(org="acme", **built).report_id == "rep-1"
    # Without one, the request holds no such field: a server a release behind takes it as is.
    assert "report_id" not in speaker_request_from_preview(fixture["saved"], requester="r")
