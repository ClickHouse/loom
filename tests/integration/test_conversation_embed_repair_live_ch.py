"""The conversation embedding repair walk against live ClickHouse: an appended turn whose
vector never landed is embedded by a pass, and a later pass finds it holding its row.

Skips cleanly when LOOM_CH_HOST is unset. Each test writes under its own org, and its passes
take that org's turns alone: the walk reads every org's recent turns, and another test's
turn left without a vector is that test's to judge.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.memory.app import after_write
from tests.integration._resources import unique_org

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _pass() -> dict[str, int]:
    from server.knowledge.workers import conversation_embed_repair as repair
    from server.workers import pass_context

    pass_context.begin("conversation_embed_repair")
    try:
        return await repair.run_pass()
    finally:
        pass_context.clear()


_CONTENT = "the deploy window moved to thursday afternoon"


def _turn(org: str) -> Any:
    from server.knowledge.api.models_conversations import ConversationAppendInput

    return ConversationAppendInput(
        org=org,
        namespace="repair",
        agent="a",
        thread_id="t",
        msg_id="m-1",
        role="user",
        content=_CONTENT,
        user_id="u-1",
        run_id="r-1",
    )


# The columns an embedding row copies from its turn.
_TURN_COLUMNS = (
    "msg_id, thread_id, agent, role, writer, user_id, run_id, ts, is_saved, saved_at, "
    "label_set_id, reach_removed"
)


async def _vectors(ch: Any, org: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT " + _TURN_COLUMNS + ", content_excerpt, embedding_model, "
        "embedding_dim > 0 AS has_vector, embed_attempts, embed_last_error, embed_failed_at "
        "FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = 'repair' AND tombstoned_at IS NULL",
        params={"org": org},
    )


async def _vector_of_turn(ch: Any, org: str) -> dict[str, Any]:
    """The embedded row of the test's turn: the stored turn's columns, its text, the current
    model, a vector, one attempt and no error."""
    from server.embedding import get_embedder

    [turn] = await ch.query_all(
        "SELECT " + _TURN_COLUMNS + " FROM loom.conversations "
        "WHERE org = {org:String} AND namespace = 'repair'",
        params={"org": org},
    )
    return turn | {
        "content_excerpt": _CONTENT,
        "embedding_model": get_embedder().model_name,
        "has_vector": 1,
        "embed_attempts": 1,
        "embed_last_error": "",
        "embed_failed_at": None,
    }


async def _walk_takes_now(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """The test's namespace records conversations. The walk takes a turn past its grace;
    this test's was stored a moment ago. It takes this test's org alone."""
    from server.identity.app.conversation_logging import set_conversation_logging
    from server.knowledge.workers import conversation_embed_repair as repair

    await set_conversation_logging(org, "repair", True)
    monkeypatch.setattr(repair.conversations, "STORE_GRACE_S", 0)
    monkeypatch.setattr(repair.org_registry, "takes_work", lambda o, refused: o == org)


async def _append_whose_store_fails(org: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.knowledge.app import conversations
    from server.knowledge.store import conversations as conversation_repo

    async def store_fails(*_a: object, **_kw: object) -> None:
        raise RuntimeError("store failed")

    with monkeypatch.context() as m:
        m.setattr(conversation_repo, "insert_embedding", store_fails)
        out = await conversations.handle_conversation_append(_turn(org))
        await after_write.drain(timeout_s=30)
    return out


@pytest.mark.asyncio
async def test_a_turn_left_without_a_vector_is_embedded_by_the_walk(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import conversations

    org = unique_org("embed-repair")
    await _walk_takes_now(monkeypatch, org)
    out = await _append_whose_store_fails(org, monkeypatch)
    assert (out.stored, out.not_indexed) == (True, "pending")
    assert await _vectors(ch, org) == []

    first = await _pass()
    assert (first["tried"], first["embedded"], first["failed"]) == (1, 1, 0)
    assert await _vectors(ch, org) == [await _vector_of_turn(ch, org)]

    again = await _pass()
    assert again["tried"] == 0
    resent = await conversations.handle_conversation_append(_turn(org))
    assert (resent.reason, resent.indexed, resent.not_indexed) == ("duplicate", True, "")


@pytest.mark.asyncio
async def test_a_turn_whose_embed_failed_is_embedded_by_the_walk(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed embed after the answer stores a row with no vector, which the walk reads as
    no vector: it embeds the turn over that row."""
    from server.knowledge.app import conversations

    org = unique_org("embed-repair")
    await _walk_takes_now(monkeypatch, org)

    async def embed_fails(*_a: object, **_kw: object) -> list[list[float]]:
        raise RuntimeError("embedder down")

    with monkeypatch.context() as m:
        m.setattr(conversations, "document_vectors", embed_fails)
        out = await conversations.handle_conversation_append(_turn(org))
        await after_write.drain(timeout_s=30)
    assert (out.stored, out.not_indexed) == (True, "pending")
    [failed] = await _vectors(ch, org)
    assert failed.pop("embed_failed_at") is not None
    expected = await _vector_of_turn(ch, org)
    del expected["embed_failed_at"]
    assert failed == expected | {
        "has_vector": 0,
        "embed_attempts": 0,
        "embed_last_error": "RuntimeError: embedder down",
    }

    first = await _pass()
    assert (first["tried"], first["embedded"], first["failed"]) == (1, 1, 0)
    assert await _vectors(ch, org) == [await _vector_of_turn(ch, org)]


@pytest.mark.asyncio
async def test_a_turn_of_a_namespace_that_stopped_recording_is_not_walked(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk reads the turns of namespaces that record conversations, as the titler does:
    a turn left without a vector before its namespace stopped recording keeps none."""
    from server.identity.app.conversation_logging import set_conversation_logging

    org = unique_org("embed-repair")
    await _walk_takes_now(monkeypatch, org)
    out = await _append_whose_store_fails(org, monkeypatch)
    assert (out.stored, out.not_indexed) == (True, "pending")
    await set_conversation_logging(org, "repair", False)

    first = await _pass()
    assert first["tried"] == 0
    assert await _vectors(ch, org) == []


@pytest.mark.asyncio
async def test_a_turn_whose_text_fails_the_walks_embed_is_not_walked_again(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk's embed fails only for the text itself, as the provider answers the probe
    after it: the failed row records the attempt, and a later pass reads the turn no
    more."""
    from server.core.errors import ProviderUnavailableError
    from server.knowledge.app import conversations

    org = unique_org("embed-repair")
    await _walk_takes_now(monkeypatch, org)
    await _append_whose_store_fails(org, monkeypatch)

    async def never_this_text(*_a: object, **_kw: object) -> list[list[float]]:
        raise ProviderUnavailableError("the embedder did not answer")

    with monkeypatch.context() as m:
        m.setattr(conversations, "document_vectors", never_this_text)
        first = await _pass()
    assert (first["tried"], first["failed"]) == (1, 1)
    [failed] = await _vectors(ch, org)
    assert failed.pop("embed_failed_at") is not None
    assert failed.pop("embed_last_error").startswith("ProviderUnavailableError:")
    expected = await _vector_of_turn(ch, org)
    del expected["embed_failed_at"], expected["embed_last_error"]
    assert failed == expected | {"has_vector": 0}
    assert (await _pass())["tried"] == 0
    assert [row["has_vector"] for row in await _vectors(ch, org)] == [0]
