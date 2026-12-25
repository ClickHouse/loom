"""A push source is assigned with the push contract, and a table or push source's owner
webhook and `derived` flag are written to its card by knowledge.source.worker_assign:
each refused where it does not belong, held back until every live process stores it, and
an owner webhook taken only when it is the namespace's and takes the erasure notice."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_catalog import SourceCardSummary
from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignPreviewInput
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app.catalog_admin import with_owner
from server.knowledge.domain.assigned_source import OWNER_WEBHOOK_MIGRATION, PUSH_PROFILE_DIGEST
from server.knowledge.store import catalog as catalog_store
from server.memory.api.models_webhook import WebhookRegisterInput
from server.memory.app import webhooks
from server.memory.domain.webhook_events import ERASURE_NOTICE, MEMORY_EVENT_TYPES
from tests.unit.test_assigned_source import (
    HOME,
    HOST,
    ORG,
    _as,
    _assign,
    _body,
    _preview,
    _Registry,
)
from tests.unit.test_assigned_source import registry as registry  # the fixture

PUSH: dict[str, Any] = {
    "reader": "push",
    "profile_digest": PUSH_PROFILE_DIGEST,
    "selection": "listed",
    "items": [{"id": "*"}],
}
OWNER_HOOK = "wh-owner"


class _Cards:
    """The card table's rows by (namespace, key, source id), and every row written."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], catalog_store.CardRow] = {}
        self.written: list[catalog_store.CardRow] = []


@pytest.fixture
def cards(monkeypatch: pytest.MonkeyPatch, registry: _Registry) -> _Cards:
    fake = _Cards()

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {k: fake.rows[k] for k in keys if k in fake.rows}

    async def next_version(*_: Any, **__: Any) -> int:
        return len(fake.written) + 1

    async def write_card(row: catalog_store.CardRow, **_: Any) -> None:
        fake.written.append(row)
        fake.rows[(row["namespace"], row["card_key"], row["source_id"])] = row

    async def namespace_webhooks(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        if namespace != HOME:
            return []
        return [
            {"webhook_id": OWNER_HOOK, "events": [ERASURE_NOTICE]},
            {"webhook_id": "wh-memory", "events": list(MEMORY_EVENT_TYPES)},
        ]

    monkeypatch.setattr(catalog_store, "read_cards", read_cards)
    monkeypatch.setattr(catalog_store, "card_next_version", next_version)
    monkeypatch.setattr(catalog_store, "write_card", write_card)
    monkeypatch.setattr(webhooks.store, "namespace_webhooks", namespace_webhooks)
    return fake


def _detail(**changes: Any) -> tuple[int, dict[str, Any]]:
    with pytest.raises(LoomServerError) as refused:
        _assign(**changes)
    return refused.value.status_code, refused.value.to_detail()


def test_a_push_source_is_assigned_with_the_push_contract(
    registry: _Registry, cards: _Cards
) -> None:
    """Fails when a push assignment with another profile digest, selection or items is
    written, or its refusal does not name each such field; or when a push assignment with
    the contract is refused, or writes a card row though it sent no owner field."""
    status, detail = _detail(
        **{**PUSH, "profile_digest": "ab" * 32, "selection": "selected", "items": [{"id": "a"}]}
    )
    assert (status, detail["code"]) == (422, "BAD_CONFIG")
    assert "check profile_digest, selection, items" in detail["message"]
    assert registry.written == []
    assert _assign(**PUSH).created is True
    assert cards.written == []  # no owner field sent: no card row


def test_owner_fields_belong_to_a_table_or_push_source(registry: _Registry, cards: _Cards) -> None:
    """Fails when another reader's assignment that sets an owner field is written, or
    one that sends the fields at their defaults is refused or writes a card row."""
    status, detail = _detail(owner_webhook=OWNER_HOOK)
    assert (status, detail["code"]) == (422, "BAD_CONFIG")
    assert detail["message"].startswith("owner_webhook: only a source of the reader table or push")
    assert registry.written == []
    # The defaults say nothing: another reader's assignment that sends them is taken.
    assert _assign(owner_webhook="", derived=False).created is True
    assert cards.written == []


@pytest.mark.parametrize("sent", [{"derived": True}, {"owner_webhook": OWNER_HOOK}])
def test_owner_fields_wait_for_the_fleet(
    registry: _Registry, cards: _Cards, sent: dict[str, Any]
) -> None:
    """Fails when an owner field is set beside a process that would drop it on a card
    write, or that refusal is not the rollout's 503 with its 30 s wait; or when a table
    assignment that sets none is held back."""
    registry.fleet_behind = {OWNER_WEBHOOK_MIGRATION}
    status, detail = _detail(reader="table", **sent)
    assert (status, detail["code"]) == (503, "OVERLOADED")
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert registry.written == [] and cards.written == []
    # Without them the table source is assigned beside the older process.
    assert _assign(reader="table", derived=False).created is True


def test_a_push_source_waits_for_the_fleet(registry: _Registry, cards: _Cards) -> None:
    """Fails when a push source, or its preview, is assigned beside a process that makes
    a push turn full by the age of the source's last full listing, and would record an
    incremental session as the source's whole set."""
    registry.fleet_behind = {OWNER_WEBHOOK_MIGRATION}
    for call in (_assign, _preview):
        with pytest.raises(LoomServerError) as refused:
            call(**PUSH)
        detail = refused.value.to_detail()
        assert (refused.value.status_code, detail["reason"]) == (503, "rollout_incomplete")
    assert registry.written == [] and cards.written == []
    registry.fleet_behind = set()
    assert _assign(**PUSH).created is True


def test_webhook_register_of_the_notice_waits_for_the_fleet(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a webhook for `source.erasure_notice` is registered beside a process
    whose webhook.list cannot read the event back, or when the default registration of
    the memory events names the notice."""
    registry.fleet_behind = {OWNER_WEBHOOK_MIGRATION}
    body = WebhookRegisterInput(
        org=ORG,
        namespace=HOME,
        url="https://hooks.example.com/loom",
        secret_ref="LOOM_WEBHOOK_SECRET_ACME__OWNER",
        events=[ERASURE_NOTICE],
    )
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(webhooks.handle_webhook_register(body))
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"]) == (503, "rollout_incomplete")
    assert registry.fleet_asked == [OWNER_WEBHOOK_MIGRATION]
    # Memory events alone do not ask: the default registration is never held back.
    assert (
        ERASURE_NOTICE
        not in WebhookRegisterInput(
            org=ORG, namespace=HOME, url="https://hooks.example.com/loom", secret_ref="x"
        ).events
    )


@pytest.mark.parametrize("webhook_id", ["wh-memory", "wh-elsewhere", "wh-unknown"])
def test_an_owner_webhook_is_the_namespaces_and_takes_the_notice(
    registry: _Registry, cards: _Cards, webhook_id: str
) -> None:
    """Fails when an owner webhook that does not take the notice, is another
    namespace's or does not exist is stored, or its refusal does not name the field."""
    status, detail = _detail(**PUSH, owner_webhook=webhook_id)
    assert (status, detail["code"]) == (422, "VALIDATION_FAILED")
    assert (detail["field"], detail["reason"]) == ("owner_webhook", "owner_webhook_unknown")
    assert registry.written == [] and cards.written == []


def test_another_namespaces_webhook_is_not_taken(cards: _Cards) -> None:
    """Fails when a webhook that takes the notice in one namespace is taken as the owner
    webhook of a source in another."""

    async def check() -> bool:
        return await webhooks.takes(ORG, "elsewhere", OWNER_HOOK, ERASURE_NOTICE)

    assert asyncio.run(check()) is False


def test_the_owner_fields_go_to_the_card_and_keep_what_it_holds(
    registry: _Registry, cards: _Cards, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the owner fields are not written to the card, when an assignment that
    sends one of them drops the card's description, tags or the other field, when the
    same values write a row again, when the log names the webhook's id, or when the
    registry row holds either field."""
    out = _assign(**PUSH, owner_webhook=OWNER_HOOK, derived=True)
    assert out.created is True
    [first] = cards.written
    assert (first["card_key"], first["source_id"]) == ("notes", out.source_id)
    assert (first["owner_webhook"], first["derived"]) == (OWNER_HOOK, True)
    # An admin wrote the card's description and tags since; an assignment sending only
    # `derived` keeps them, and the webhook.
    key = (HOME, "notes", out.source_id)
    cards.rows[key] = {**first, "description": "Pages of the handbook", "tags": ["handbook"]}
    with caplog.at_level(logging.INFO, logger=assigned.__name__):
        again = _assign(**PUSH, derived=False)
    assert (again.created, again.changed) == (False, True)
    # The log names the fields the call sent, never the webhook's id.
    assert "owner_webhook=- derived=False" in caplog.text and OWNER_HOOK not in caplog.text
    last = cards.written[-1]
    assert (last["description"], last["tags"]) == ("Pages of the handbook", ["handbook"])
    assert (last["owner_webhook"], last["derived"]) == (OWNER_HOOK, False)
    # The same values again write nothing.
    count = len(cards.written)
    assert _assign(**PUSH, derived=False).changed is False
    assert len(cards.written) == count
    # The registry row holds neither field.
    assert OWNER_HOOK not in repr(registry.written[-1])


def test_a_preview_answers_a_card_change_and_writes_nothing(
    registry: _Registry, cards: _Cards
) -> None:
    """Fails when a preview that would change only an owner field answers no change, or
    writes a card row."""
    _assign(**PUSH)

    async def preview() -> Any:
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(**PUSH, derived=True).model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    assert asyncio.run(preview()).changed is True
    assert cards.written == []


def test_the_audit_subject_says_whether_a_webhook_is_named_never_which(
    registry: _Registry,
) -> None:
    """Fails when the audit row of an assignment leaves out the owner fields it sent, or
    names the owner webhook's id."""
    subject = assigned.worker_assign_audit_subject(
        _body(**PUSH, owner_webhook=OWNER_HOOK, derived=True),
        {"name": "notes", "source_id": "s-1", "created": True, "changed": True},
    )
    assert subject["owner_webhook_set"] is True and subject["derived"] is True
    assert OWNER_HOOK not in repr(subject)


def test_a_viewer_reads_no_owner_webhook() -> None:
    """Fails when anyone but a namespace admin reads a card's owner webhook, or a source
    with no card shows an admin anything but the defaults."""
    row = {**catalog_store.CARD_DEFAULTS, "owner_webhook": OWNER_HOOK, "derived": True}
    viewer = with_owner(SourceCardSummary(), row, admin=False)
    assert (viewer.owner_webhook, viewer.derived) == (None, True)
    assert with_owner(SourceCardSummary(), row, admin=True).owner_webhook == OWNER_HOOK
    # A source with no card names none to an admin, as a card without a webhook does.
    blank = with_owner(SourceCardSummary(), None, admin=True)
    assert (blank.owner_webhook, blank.derived) == ("", False)
    assert with_owner(SourceCardSummary(), None, admin=False).owner_webhook is None
