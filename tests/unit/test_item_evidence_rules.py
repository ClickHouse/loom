"""What attributes a write to per-item reads (`labels.item_evidence`): every item entry of
its record, and for a bot that keeps contexts apart, an entry under its writer identity
key only when it was read for the write's delegator and audience; an `item_incomplete`
marker; and each mirror a namespace row names with no item entry. The bot's flags are
read only when such an entry is there."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core.label_scope import ItemRef
from server.memory.app import labels, run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import ItemEntry
from server.memory.domain.run_reads import RunReads
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
SECOND = "acl-" + "cd" * 12
PLAN = ItemRef(MIRROR, "https://docs.example.com/plan")
AT = datetime(2026, 1, 1)
WID = "wid:bot:sa:helper"


def _entry(key: str, delegator: str = "", audience: str = "", item: ItemRef = PLAN) -> ItemEntry:
    return ItemEntry(item, "", delegator, audience, AT, key)


def test_without_a_context_every_entry_attributes() -> None:
    entries = (_entry(WID, "ana@example.com", "g1"), _entry("run:r1", "bo@example.com"))
    got = rules.item_evidence(entries, (), incomplete=False, writer_key=WID, context=None)
    assert got.entries == entries


def test_a_context_keeps_the_identity_entries_of_its_own_and_every_run_entry() -> None:
    own = _entry(WID, "ana@example.com", "g1")
    other = _entry(WID, "bo@example.com", "g1")
    run = _entry("run:r1", "bo@example.com", "g2")
    got = rules.item_evidence(
        (own, other, run),
        (),
        incomplete=True,
        writer_key=WID,
        context=("ana@example.com", "g1"),
    )
    assert got.entries == (own, run) and got.incomplete


def test_a_mirror_read_with_no_item_entry_is_named() -> None:
    got = rules.item_evidence(
        (_entry("run:r1"),),
        (f"{MIRROR}#3", f"{SECOND}#1", "team#2", "user:ana@example.com"),
        incomplete=False,
        writer_key=WID,
        context=None,
    )
    assert got.mirror_without_items == (SECOND,)


def test_a_mirror_whose_only_item_entry_is_another_contexts_is_named() -> None:
    """An entry dropped for its context covers no mirror: the namespace row that names
    the mirror is a read no kept item entry records."""
    other = _entry(WID, "bo@example.com", "g1")
    got = rules.item_evidence(
        (other,),
        (f"{MIRROR}#0",),
        incomplete=False,
        writer_key=WID,
        context=("ana@example.com", "g1"),
    )
    assert got.entries == () and got.mirror_without_items == (MIRROR,)
    kept = rules.item_evidence(
        (other,), (f"{MIRROR}#0",), incomplete=False, writer_key=WID, context=None
    )
    assert kept.entries == (other,) and kept.mirror_without_items == ()


def _reads(*items: ItemEntry) -> RunReads:
    return RunReads(
        run_key="run:r1",
        begin=None,
        entries=frozenset(),
        audiences=frozenset(),
        chain=("run:r1",),
        recorded=False,
        incomplete=False,
        truncated=False,
        items=items,
    )


def _ctx(auth: AuthInfo, audience: str = "") -> labels.WriteContext:
    return labels.WriteContext(
        ORG, "team", OPERATIONS_BY_NAME["memory.set"], auth, run_reads.principal(auth), audience
    )


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _own_token(isolates: bool) -> AuthInfo:
    return AuthInfo(
        subject="sa:helper",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=True,
        token_id="jti-1",
        bot_flags=BotFlags(isolates_contexts=isolates),
    )


@pytest.mark.parametrize("isolates", [True, False])
async def test_a_bots_own_token_flag_decides(isolates: bool) -> None:
    elsewhere = _entry(WID, "", "g1")
    got = await labels.item_evidence(_ctx(_own_token(isolates), audience="g2"), _reads(elsewhere))
    assert got.entries == (() if isolates else (elsewhere,))


async def test_a_delegated_token_reads_the_bots_row(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def get(name: str) -> dict[str, Any]:
        asked.append(name)
        return {"org": ORG, "isolates_contexts": True}

    monkeypatch.setattr(machines, "get", get)
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-2",
        act="sa:helper",
        credential_kind="registered_bot",
    )
    own = _entry(WID, "ana@example.com", "")
    for_another = _entry(WID, "bo@example.com", "")
    got = await labels.item_evidence(_ctx(auth), _reads(own, for_another))
    assert got.entries == (own,) and asked == ["helper"]
    # With no entry under the writer identity key, the row is not read.
    asked.clear()
    assert (await labels.item_evidence(_ctx(auth), _reads(_entry("run:r1")))).entries
    assert asked == []


async def test_a_bot_of_another_org_is_not_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get(name: str) -> dict[str, Any]:
        return {"org": "globex", "isolates_contexts": True}

    monkeypatch.setattr(machines, "get", get)
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-3",
        impersonated_by="sa:helper",
    )
    entry = _entry(WID, "bo@example.com", "")
    assert (await labels.item_evidence(_ctx(auth), _reads(entry))).entries == (entry,)


async def test_a_person_is_never_isolated() -> None:
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-4",
    )
    entry = _entry("wid:tok:jti-4", "", "g1")
    assert (await labels.item_evidence(_ctx(auth), _reads(entry))).entries == (entry,)
