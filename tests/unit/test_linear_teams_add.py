"""What `knowledge.source.add` and `.update` refuse of a tracker source's team and
workspace items before anything is asked of the tracker: data sets named outside an item,
items no one source reads together, customer requests outside a restricted namespace, and
the migration gate the new item shapes need."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.errors import BackendUnavailableError, BadConfigError
from server.knowledge.app import source_gates
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import LINEAR_ISSUES_MIGRATION

PROJECT = "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"


def test_a_tracker_source_takes_its_data_sets_inside_its_items() -> None:
    with pytest.raises(BadConfigError, match="set per team") as refused:
        app._include(["issues"], "linear")
    assert refused.value.extra["reason"] == "include"
    assert app._include(None, "linear") is None


@pytest.mark.parametrize(
    ("items", "mode", "match"),
    [
        ([{"type": "team", "key": "ENG"}], "connected", "need a shared source"),
        (
            [{"type": "team", "key": "ENG"}, {"type": "project", "id": PROJECT}],
            "shared",
            "projects or teams",
        ),
        ([{"type": "workspace"}, {"type": "team", "key": "ENG"}], "shared", "remove the team"),
    ],
)
def test_items_no_source_reads_together_are_refused_on_add(
    items: list[dict[str, Any]], mode: str, match: str
) -> None:
    sent = app.KnowledgeSourceAddInput(
        org="acme",
        namespace="eng",
        name="tracker",
        kind="linear",
        items=items,
        credential_mode=mode,
    )
    with pytest.raises(BadConfigError, match=match):
        app._registration(sent, "linear", ["items"])


def _restricted(monkeypatch: pytest.MonkeyPatch, answer: bool | None) -> list[str]:
    asked: list[str] = []

    async def is_restricted(org: str, namespace: str) -> bool:
        asked.append(namespace)
        if answer is None:
            raise ClassificationUnavailable("unread")
        return answer

    monkeypatch.setattr(app.namespace_classification, "is_restricted", is_restricted)
    return asked


CUSTOMER = [{"type": "team", "id": "t1", "include": ["issues", "customer_requests"]}]


def test_customer_requests_need_a_restricted_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _restricted(monkeypatch, False)
    with pytest.raises(BadConfigError, match="only on a restricted namespace") as refused:
        asyncio.run(app._require_customer_requests("acme", "eng", CUSTOMER))
    assert refused.value.extra["reason"] == "namespace_not_restricted"
    _restricted(monkeypatch, True)
    asyncio.run(app._require_customer_requests("acme", "eng", CUSTOMER))


def test_an_unread_classification_refuses_customer_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _restricted(monkeypatch, None)
    with pytest.raises(BackendUnavailableError, match="classification unavailable"):
        asyncio.run(app._require_customer_requests("acme", "eng", CUSTOMER))


def test_items_without_customer_requests_read_no_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _restricted(monkeypatch, None)
    items = [{"type": "team", "id": "t1"}, {"type": "workspace"}, {"id": "p1"}]
    asyncio.run(app._require_customer_requests("acme", "eng", items))
    assert asked == []


@pytest.mark.parametrize(
    ("items", "gate"),
    [
        ([{"type": "project", "id": "p1"}], 0),
        ([{"type": "team", "id": "t1"}], LINEAR_ISSUES_MIGRATION),
        ([{"type": "workspace"}], LINEAR_ISSUES_MIGRATION),
    ],
)
def test_team_and_workspace_items_wait_for_their_migration(
    items: list[dict[str, Any]], gate: int
) -> None:
    assert source_gates.gate_of("linear", items, {}, {}) == gate
