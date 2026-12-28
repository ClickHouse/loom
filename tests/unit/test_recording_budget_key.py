"""Every recording source on one store account and app draws on one upstream budget: the
key is a digest of the credential's account id and client id, never its secret, so a
rotated secret keeps it, and a credential that does not open draws on the source's own."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.clients import recording, upstream_draw
from server.core.secrets_at_rest import seal
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import source_draw
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.upstream_budget_fake import FakeBudgets

KEY = {"account_id": "acc-1", "client_id": "client-1", "client_secret": "secret-1"}


def _credential(**changed: str) -> str:
    return json.dumps(KEY | changed)


def _source(kind: str, credential: str, source_id: str = "src-1") -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="eng",
        name=f"{kind}-{source_id}",
        kind=kind,
        source_id=source_id,
        config={"provider": "zoom", "ids": ["123456789"]} if kind == "recording" else {},
        credential_enc=seal("knowledge_sources.credential", credential),
    )


@pytest.fixture(autouse=True)
def _root_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sealing_secret", "unit-test-root-secret")


def test_the_key_names_the_account_and_app_and_holds_no_secret() -> None:
    key = recording.credential_key(_credential())
    assert len(key) == 32 and all(c in "0123456789abcdef" for c in key)
    assert key == recording.credential_key(_credential(client_secret="rotated"))
    assert key != recording.credential_key(_credential(client_id="client-2"))
    assert key != recording.credential_key(_credential(account_id="acc-2"))
    for part in KEY.values():
        assert part not in key
    with pytest.raises(recording.CredentialRefused):
        recording.credential_key("not json")


def test_recording_sources_of_one_account_and_app_share_one_budget() -> None:
    one = source_draw.key_parts(_source("recording", _credential(), "src-1"))
    other = source_draw.key_parts(_source("recording", _credential(client_secret="x"), "src-2"))
    third = source_draw.key_parts(_source("recording", _credential(client_id="client-2"), "src-3"))
    expected = "account:" + recording.credential_key(_credential())
    assert one == other == (expected, "recording")
    assert third[0] != expected
    unopened = source_draw.key_parts(_source("recording", "not json", "src-4"))
    assert unopened == ("source:src-4", "recording")


def test_another_kind_keeps_its_source_key() -> None:
    assert source_draw.key_parts(_source("gdrive", _credential(), "src-5")) == (
        "source:src-5",
        "gdrive",
    )


def test_a_scope_reads_the_account_key_at_its_first_draw(
    monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    """An op opens its scope before it authorizes the caller: the sealed credential is
    read only once a call is sent, and once for every draw after."""
    src = _source("recording", _credential())
    unsealed: list[str] = []
    real = source_draw._account

    def account(src: KnowledgeSource, credential: str) -> str:
        unsealed.append(src.source_id)
        return real(src, credential)

    monkeypatch.setattr(source_draw, "_account", account)
    expected = "account:" + recording.credential_key(_credential())

    async def calls() -> None:
        with source_draw.live_scope(src):
            assert unsealed == []
            await upstream_draw.draw()
            await upstream_draw.draw()

    asyncio.run(calls())
    assert unsealed == ["src-1"]
    assert upstream_budgets.grants(BudgetKey("acme", expected, "recording", "default")) == 2
    with source_draw.live_scope(src):
        pass  # a scope that sends nothing
    assert unsealed == ["src-1"]
