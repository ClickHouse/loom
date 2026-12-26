"""The writer identity a request's item reads are recorded under and a write gathers them
from: one key per sign-in session, per bot (its own, delegated and acting-for tokens
alike) or per token, built in one place (`run_reads.writer_key`). The recorder, the
write's evidence (`labels.item_evidence`) and the platform function a loader without the
memory plane calls (`reader_identity.writer_identity`) agree for every kind of token."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import reader_identity
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core.label_scope import ItemRef
from server.memory.app import labels, run_reads
from server.memory.domain.labels import ItemEntry
from server.memory.domain.run_reads import RunReads
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"


def _auth(subject: str, token: str, **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=claims.pop("is_service_account", False),
        token_id=token,
        **claims,
    )


CASES = {
    "sign-in session": (_auth("ana@example.com", "jti-1", session_id="sid-1"), "wid:ses:sid-1"),
    "person token": (_auth("ana@example.com", "jti-2"), "wid:tok:jti-2"),
    # A personal agent follows the person rules: its own subject is no bot family.
    "personal agent": (
        _auth(
            "sa:ana-agent",
            "jti-3",
            is_service_account=True,
            creator="ana@example.com",
            reads_as_creator=True,
        ),
        "wid:tok:jti-3",
    ),
    "bot's own token": (
        _auth(
            "sa:helper",
            "jti-4",
            is_service_account=True,
            bot_flags=BotFlags(declares_derivation=True),
        ),
        "wid:bot:sa:helper",
    ),
    "delegated token of the bot": (
        _auth("ana@example.com", "jti-5", act="sa:helper", credential_kind="registered_bot"),
        "wid:bot:sa:helper",
    ),
    "acting-for token of the bot": (
        _auth("ana@example.com", "jti-6", impersonated_by="sa:helper"),
        "wid:bot:sa:helper",
    ),
    # A public client's delegation follows the person rules.
    "public client delegation": (
        _auth("ana@example.com", "jti-7", act="sa:notes-app", credential_kind="public_client"),
        "wid:tok:jti-7",
    ),
    "service token": (_auth("sa:ci", "jti-8", is_service_account=True), "wid:bot:sa:ci"),
}


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


@pytest.mark.parametrize(("auth", "key"), CASES.values(), ids=list(CASES))
def test_the_recorder_and_the_loader_build_one_key(auth: AuthInfo, key: str) -> None:
    assert run_reads.writer_key(run_reads.principal(auth), auth) == key
    family = run_reads.bot_family(auth)
    assert "wid:" + reader_identity.writer_identity(auth, bot_family=family) == key


@pytest.mark.parametrize(("auth", "key"), CASES.values(), ids=list(CASES))
async def test_the_writes_evidence_reads_the_same_key(
    auth: AuthInfo, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry read in another context is left out only under the writer identity key,
    so dropping it shows `item_evidence` built the recorder's key."""

    async def isolates(ctx: Any, p: Any) -> bool:
        return True

    monkeypatch.setattr(labels, "isolates_contexts", isolates)
    entry = ItemEntry(
        ItemRef("acl-" + "ab" * 12, "https://docs.example.com/plan"),
        "",
        "someone-else@example.com",
        "group:other",
        datetime(2026, 1, 1),
        key,
    )
    p = run_reads.principal(auth)
    ctx = labels.WriteContext(ORG, "team", OPERATIONS_BY_NAME["memory.set"], auth, p, "")
    reads = RunReads(
        run_key="run:r1",
        begin=None,
        entries=frozenset(),
        audiences=frozenset(),
        chain=("run:r1",),
        recorded=False,
        incomplete=False,
        truncated=False,
        items=(entry,),
    )
    assert (await labels.item_evidence(ctx, reads)).entries == ()


def test_a_session_outranks_a_bot_and_a_bot_outranks_the_token() -> None:
    auth = _auth("ana@example.com", "jti-9", session_id="sid-2")
    assert reader_identity.writer_identity(auth, bot_family="sa:helper") == "ses:sid-2"
    assert reader_identity.writer_identity(_auth("x", "jti-9"), bot_family="sa:b") == "bot:sa:b"


def test_with_auth_off_there_is_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    auth = _auth("ana@example.com", "jti-2")
    assert run_reads.writer_key(run_reads.principal(auth), auth) == ""
    assert run_reads.writer_key(None, None) == ""
