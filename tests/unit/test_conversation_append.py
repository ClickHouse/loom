"""conversation.append's embedding row, built after its answer, and what append and import
reply about the turn's search vector."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from server.core.log_every import LogEvery
from server.embedding._provider import EmbedderInputTooLarge
from server.embedding.outage import PROBE_TEXT
from server.memory.app import after_write
from tests.unit._fake_credentials import OPENAI_KEY
from tests.unit.conversation_fakes import home_of


async def _no_label(_ctx):
    return None


@pytest.fixture(autouse=True)
def _saved_write_leases(monkeypatch):
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)


def _patch_append(monkeypatch, *, append, embed):
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    async def enabled(org, ns, **k):
        return True

    written = False

    async def record(*a, **k):
        nonlocal written
        await append(*a, **k)
        written = True

    async def exists(*a, **k):
        return written

    rows: list[dict] = []

    async def fake_insert_embedding(row, **k):
        rows.append(row)

    async def recheck(*a, **k):
        return None

    class _Embedder:
        model_name = "fake"
        dim = 3

        async def embed(self, text):
            return await embed(text)

        async def embed_many(self, texts):
            return [await embed(text) for text in texts]

    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", enabled)
    monkeypatch.setattr(conversation_repo, "message_exists", exists)
    monkeypatch.setattr(
        conversation_repo, "message_home", home_of(conversation_repo.message_exists)
    )
    # No item attributes the turn, whoever the token is.
    monkeypatch.setattr(h.labels, "turn_label", _no_label)
    monkeypatch.setattr(conversation_repo, "append", record)
    monkeypatch.setattr(conversation_repo, "insert_embedding", fake_insert_embedding)
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", recheck)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", recheck)
    monkeypatch.setattr(h, "get_embedder", lambda: _Embedder())
    return h, rows


def _turn(content: str = "hi"):
    from server.knowledge.api.models_conversations import ConversationAppendInput

    return ConversationAppendInput(
        org="dev",
        namespace="x",
        agent="a",
        thread_id="t",
        msg_id="m4",
        role="user",
        content=content,
    )


@pytest.mark.asyncio
async def test_the_embedding_row_keeps_the_text_its_vector_was_built_from(monkeypatch) -> None:
    """A re-embed rebuilds a conversation vector from `content_excerpt`, so the row
    holds the text append embedded, not the shorter excerpt a hit shows."""
    embedded: list[str] = []

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        embedded.append(text)
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    content = "a" * 300 + " the deploy moved to friday " + "b" * 3000
    await h.handle_conversation_append(_turn(content))
    await after_write.drain(timeout_s=1.0)
    [row] = rows
    assert embedded == [content[:2048]]
    assert row["content_excerpt"] == content[:2048]


@pytest.mark.asyncio
async def test_a_queued_turn_holds_only_the_text_its_embed_reads(monkeypatch) -> None:
    """After the answer the queue keeps a turn's excerpt, not its whole text, reasoning or
    metadata; the store of its failed embed still compares the whole text's digest."""
    from server.core.hashing import sha256_text
    from server.knowledge.store import conversations as conversation_repo

    started, release = asyncio.Event(), asyncio.Event()

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        started.set()
        await release.wait()
        raise RuntimeError("embedder down")

    compared: list[str] = []

    async def no_vector(*a, content_sha256, **k):
        compared.append(content_sha256)
        return conversation_repo.StoredEmbedding(current=0, unsaved=0, foreign=0)

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    monkeypatch.setattr(conversation_repo, "embedding_state", no_vector)
    content = "the deploy moved to friday " + "x" * 10_000
    turn = _turn(content).model_copy(update={"reasoning": "r" * 10_000, "metadata": {"k": "v"}})
    await h.handle_conversation_append(turn)
    await started.wait()
    [queue] = h._live
    [(row, digest)] = queue.turns
    assert (row.content, row.reasoning, row.metadata) == (content[:2048], "", "{}")
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert compared == [digest] == [sha256_text(content)]
    [stored] = rows
    assert (stored["content_excerpt"], stored["embedding_dim"]) == (content[:2048], 0)


@pytest.mark.asyncio
async def test_a_failed_message_insert_stores_no_embedding(monkeypatch) -> None:
    """The embedding row is written only once the message row landed: a failed
    insert leaves no turn that search returns and the transcript does not hold."""

    async def failing_append(*a, **k):
        raise RuntimeError("insert failed")

    async def embed(text):
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=failing_append, embed=embed)
    with pytest.raises(RuntimeError):
        await h.handle_conversation_append(_turn())
    assert await after_write.drain(timeout_s=1.0) == 0
    assert rows == []


@pytest.mark.asyncio
async def test_a_failed_embed_stores_the_row_with_its_error(monkeypatch) -> None:
    """The append answered before its embed ran; the embed's failure lands on the row, with
    no attempt recorded: it may be the provider's, so the repair walk still tries the
    turn."""

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        raise RuntimeError("embedder down")

    from server.knowledge.store import conversations as conversation_repo

    async def no_vector(*a, **k):
        # A failed embed's row is stored only where no vector is: the store reads first.
        return conversation_repo.StoredEmbedding(current=0, unsaved=0, foreign=0)

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    monkeypatch.setattr(conversation_repo, "embedding_state", no_vector)
    out = await h.handle_conversation_append(_turn())
    assert (out.stored, out.indexed, out.not_indexed) == (True, False, "pending")
    await after_write.drain(timeout_s=1.0)
    [row] = rows
    assert (row["embedding"], row["embedding_dim"], row["embed_attempts"]) == ([], 0, 0)
    assert row["embed_last_error"] == "RuntimeError: embedder down"
    assert row["embed_failed_at"] is not None
    assert (row["content_excerpt"], row["embedding_model"]) == ("hi", "fake")


@pytest.mark.asyncio
async def test_a_turn_holding_a_credential_is_stored_without_an_embedding_row(monkeypatch) -> None:
    """The message is stored as written; it gets no embedding row and its text never
    reaches the embedder, so conversation.search never ranks it."""
    stored: list = []

    async def ok_append(row, *a, **k):
        stored.append(row)

    async def embed(text):
        raise AssertionError("a credential turn must not reach the embedder")

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    out = await h.handle_conversation_append(_turn(f"my key is {OPENAI_KEY}, keep it safe"))
    assert (out.reason, out.indexed, out.not_indexed) == ("", False, "high_sensitivity")
    assert [r.content for r in stored] == [f"my key is {OPENAI_KEY}, keep it safe"]
    assert rows == []


@pytest.mark.asyncio
async def test_a_large_turn_is_checked_for_a_credential_off_the_event_loop(monkeypatch) -> None:
    """A turn can be megabytes long; checking it on the event loop would stall every
    other request on the replica."""

    async def ok_append(*a, **k):
        return None

    async def embed(text):
        return [0.1, 0.2, 0.3]

    h, rows = _patch_append(monkeypatch, append=ok_append, embed=embed)
    checked_in_thread: list[int] = []
    to_thread = asyncio.to_thread

    async def recording_to_thread(fn, *args, **kwargs):
        if fn is h.reads_high:
            checked_in_thread.append(len(args[0]))
        return await to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(h.asyncio, "to_thread", recording_to_thread)
    content = "log line\n" * 400_000
    await h.handle_conversation_append(_turn(content))
    await after_write.drain(timeout_s=1.0)
    assert checked_in_thread == [len(content)]
    assert len(rows) == 1


# What append and import reply about the turn's search vector (`indexed`, `not_indexed`).

_NOW = datetime(2026, 7, 1, 12, 0, 0)


class _MemoryStore:
    """The conversation store calls append and import make, held in memory: message rows,
    the msg_ids a delete tombstoned, and embedding rows, the newest embedding row of a key
    winning as under FINAL."""

    def __init__(self) -> None:
        self.logging_on = True
        self.retention_days = 0
        self.messages: list = []
        self.tombstoned: set[str] = set()
        self.embeddings: list[dict] = []

    async def namespace_logging_enabled(self, org, ns, **k):
        return self.logging_on

    def _turn(self, agent, thread_id, msg_id) -> list:
        return [
            m
            for m in self.messages
            if (m.agent, m.thread_id, m.msg_id) == (agent, thread_id, msg_id)
        ]

    async def message_exists(self, org, ns, agent, thread_id, msg_id, *, live_only=False, **k):
        if live_only and msg_id in self.tombstoned:
            return False
        return bool(self._turn(agent, thread_id, msg_id))

    async def message_home(self, org, ns, agent, thread_id, msg_id, **k):
        from server.knowledge.store.conversations import TurnHome

        rows = self._turn(agent, thread_id, msg_id)
        return TurnHome(rows[0].namespace) if rows else None

    async def append(self, row, **k):
        self.messages.append(row)

    async def message_state(self, org, ns, agent, thread_id, msg_id, *, user_id, **k):
        from server.knowledge.store.conversations import StoredMessage

        rows = self._turn(agent, thread_id, msg_id)
        if not rows:
            return None
        row = rows[-1]
        return StoredMessage(
            role=row.role,
            content=row.content,
            user_id=row.user_id,
            run_id=row.run_id,
            ts=row.ts,
            owners=(row.user_id,),
            tombstoned=msg_id in self.tombstoned,
            unsaved=1,
        )

    async def embedding_state(self, org, ns, agent, thread_id, msg_id, *, embedding_model, **k):
        from server.knowledge.store.conversations import StoredEmbedding

        key = (thread_id, msg_id, embedding_model)
        rows = [
            e for e in self.embeddings if (e["thread_id"], e["msg_id"], e["embedding_model"]) == key
        ]
        vectors = 1 if rows and rows[-1]["embedding_dim"] > 0 else 0
        any_model = {
            e["embedding_model"]
            for e in self.embeddings
            if (e["thread_id"], e["msg_id"]) == (thread_id, msg_id) and e["embedding_dim"] > 0
        }
        return StoredEmbedding(
            current=vectors,
            unsaved=0,
            foreign=0,
            key_current=vectors,
            version_ts=rows[-1]["ts"] if rows else None,
            key_version_ts=rows[-1]["ts"] if rows else None,
            key_any_vector=len(any_model),
        )

    async def insert_embedding(self, row, **k):
        self.embeddings.append(row)

    async def nothing(self, *a, **k):
        return None


class _SwitchableEmbedder:
    model_name = "fake"
    dim = 3

    def __init__(self) -> None:
        self.down = False
        self.texts: list[str] = []

    async def embed_many(self, texts):
        self.texts.extend(texts)
        if self.down:
            raise RuntimeError("embedder down")
        return [[0.1, 0.2, 0.3] for _ in texts]


@pytest.fixture
def store(monkeypatch):
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    s = _MemoryStore()
    for name in (
        "namespace_logging_enabled",
        "message_exists",
        "message_home",
        "append",
        "message_state",
        "embedding_state",
        "insert_embedding",
    ):
        monkeypatch.setattr(conversation_repo, name, getattr(s, name))
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", s.nothing)
    monkeypatch.setattr(conversation_repo, "saved_message_owner", s.nothing)

    async def retention(org, ns):
        return s.retention_days

    monkeypatch.setattr(h, "_conversation_retention_days", retention)
    monkeypatch.setattr(h, "naive_utc_now", lambda: _NOW)
    return s


@pytest.fixture
def embedder(monkeypatch):
    from server.knowledge.app import conversations as h

    e = _SwitchableEmbedder()
    monkeypatch.setattr(h, "get_embedder", lambda: e)
    return e


def _import(content: str = "the deploy moved to friday", *, role: str = "user", days_ago: int = 5):
    from server.knowledge.api.models_conversations import ConversationImportInput

    return ConversationImportInput(
        org="dev",
        namespace="x",
        agent="a",
        thread_id="t",
        msg_id="m1",
        role=role,
        content=content,
        ts=_NOW.replace(tzinfo=UTC) - timedelta(days=days_ago),
    )


def _vector_reply(out) -> tuple:
    return (out.stored, out.reason, out.indexed, out.not_indexed)


@pytest.mark.asyncio
async def test_append_answers_pending_and_its_vector_follows(store, embedder) -> None:
    """The answer waits for the message row alone; a re-send after the vector landed reports
    it."""
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "", False, "pending")
    assert len(store.messages) == 1
    await after_write.drain(timeout_s=1.0)
    [row] = store.embeddings
    assert (row["msg_id"], row["embedding_dim"], row["ts"]) == ("m4", 3, _NOW)
    again = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(again) == (True, "duplicate", True, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("imported", [False, True])
async def test_inline_data_is_removed_before_storage_and_embedding(store, embedder, imported):
    from server.knowledge.app import conversations as h

    text = (
        "look ![](data:image/png;base64,"
        + "A" * 32000
        + ") after ✨ DATA:audio/wav;BASE64,YQ==. YQ=="
    )
    expected = (
        "look ![](data:image/png;base64,[elided]) after ✨ DATA:audio/wav;BASE64,[elided]. YQ=="
    )
    if imported:
        await h.handle_conversation_import(_import(text))
    else:
        await h.handle_conversation_append(_turn(text))
        await after_write.drain(timeout_s=1.0)
    assert [row.content for row in store.messages] == [expected]
    assert embedder.texts == [expected]
    assert [row["content_excerpt"] for row in store.embeddings] == [expected]


@pytest.mark.asyncio
async def test_different_inline_images_keep_distinct_message_ids(store, embedder):
    from server.knowledge.app import conversations as h

    for data in ("YQ==", "Yg=="):
        turn = _turn("data:image/png;base64," + data).model_copy(update={"msg_id": ""})
        await h.handle_conversation_append(turn)
    await after_write.drain(timeout_s=1.0)
    assert len({row.msg_id for row in store.messages}) == 2


@pytest.mark.asyncio
async def test_inline_data_cannot_change_a_turns_sensitivity(store, embedder):
    from server.core.errors import ValidationError
    from server.knowledge.app import conversations as h

    with pytest.raises(ValidationError, match="sensitivity"):
        await h.handle_conversation_import(_import("data:text/plain;base64,4111111111111111"))
    assert (store.messages, embedder.texts) == ([], [])

    out = await h.handle_conversation_import(_import(f"{OPENAI_KEY} data:image/png;base64,YQ=="))
    assert out.not_indexed == "high_sensitivity"
    assert [row.content for row in store.messages] == [
        f"{OPENAI_KEY} data:image/png;base64,[elided]"
    ]
    assert embedder.texts == []


@pytest.mark.asyncio
async def test_import_embed_failure_reports_not_indexed(store, embedder) -> None:
    """The turn is stored with a vectorless embedding row, and the reply says so."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    out = await h.handle_conversation_import(_import())
    assert _vector_reply(out) == (True, "", False, "embed_failed")
    assert len(store.messages) == 1
    [row] = store.embeddings
    assert (row["embedding_dim"], row["embed_last_error"]) == (0, "RuntimeError: embedder down")


@pytest.mark.asyncio
async def test_import_high_sensitivity_reports_not_indexed(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_import(_import(f"my key is {OPENAI_KEY}, keep it safe"))
    assert _vector_reply(out) == (True, "", False, "high_sensitivity")
    assert len(store.messages) == 1
    assert (store.embeddings, embedder.texts) == ([], [])


@pytest.mark.asyncio
async def test_import_system_turn_reports_role(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    out = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(out) == (True, "", False, "role")
    assert len(store.messages) == 1
    assert (store.embeddings, embedder.texts) == ([], [])


@pytest.mark.asyncio
async def test_instance_import_saves_once_and_respects_a_later_unsave(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    turn = _import().model_copy(update={"user_id": "reader"})
    saved = _NOW - timedelta(days=1)
    out = await h.import_turn(turn, saved_at=saved, mapped_writer="human:reader")
    assert out.stored
    [row] = store.messages
    assert row.writer == "human:reader" and row.user_id == "reader"
    assert row.is_saved and row.saved_at == saved
    store.messages[0] = row.model_copy(update={"is_saved": False, "saved_at": None})
    retry = await h.import_turn(turn, saved_at=saved, mapped_writer="human:reader")
    assert retry.reason == "duplicate"
    [existing] = store.messages
    assert not existing.is_saved


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["YQ==", "4111111111111111"])
async def test_instance_import_keeps_the_stored_text_of_inline_data(
    store, embedder, payload
) -> None:
    from server.knowledge.app import conversations as h

    turn = _import(f"before data:image/png;base64,{payload} after")
    for writer in ("human:reader", ""):
        store.messages.clear()
        assert (await h.import_turn(turn, mapped_writer=writer)).stored
        assert [row.content for row in store.messages] == [turn.content]


@pytest.mark.asyncio
async def test_mirrored_import_records_items_once_and_replays_only_its_label(
    store, embedder, monkeypatch
) -> None:
    from server.core import label_scope
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as repo
    from server.memory.domain.labels import LabelSet

    items = (label_scope.ItemRef("acl-" + "1" * 24, "doc:one"),)
    label = LabelSet(
        (), (), "", "", checked=False, items=items, item_set_id=label_scope.item_set_id(items)
    )
    writes = []

    async def exists(org, ns, agent, thread_id, msg_id, *, label_sets, **kwargs):
        assert ns == "x~derived" and tuple(label_sets) == (label.label_set_id,)
        return await store.message_exists(org, ns, agent, thread_id, msg_id, **kwargs)

    async def record_items(org, landed, *, counted):
        assert not counted and landed == label
        writes.append("items")

    async def record_label(org, ns, landed):
        assert not store.messages and ns == "x" and landed == label
        writes.append("label")

    monkeypatch.setattr(repo, "message_exists", exists)
    monkeypatch.setattr(h.labels, "record_items", record_items)
    monkeypatch.setattr(h, "_record_label", record_label)
    turn = _import()
    store.retention_days = 1
    assert (await h.import_turn(turn, imported_label=label)).reason == "deleted"
    assert not writes
    store.retention_days = 0
    assert (await h.import_turn(turn, imported_label=label)).stored
    assert (await h.import_turn(turn, imported_label=label)).reason == "duplicate"
    assert writes == ["items", "label"]
    [row] = store.messages
    assert row.namespace == "x~derived" and row.label_set_id == label.label_set_id


@pytest.mark.asyncio
async def test_replayed_import_reembeds_and_reports_indexed(store, embedder) -> None:
    """Re-sending an import whose embed failed embeds the stored turn again; a later
    re-send finds that vector and embeds nothing."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    first = await h.handle_conversation_import(_import())
    assert _vector_reply(first) == (True, "", False, "embed_failed")

    embedder.down = False
    replayed = await h.handle_conversation_import(_import())
    assert _vector_reply(replayed) == (True, "duplicate", True, "")
    assert embedder.texts == ["the deploy moved to friday"] * 2
    assert [e["embedding_dim"] for e in store.embeddings] == [0, 3]

    again = await h.handle_conversation_import(_import())
    assert _vector_reply(again) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 2
    assert len(store.messages) == 1


@pytest.mark.asyncio
async def test_replayed_import_of_an_unembedded_turn_reports_why(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    await h.handle_conversation_import(_import("compaction summary", role="system"))
    out = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(out) == (True, "duplicate", False, "role")


@pytest.mark.asyncio
async def test_append_duplicate_reports_the_stored_vector(store, embedder) -> None:
    """A re-sent append writes and embeds nothing; its reply reads the stored vector."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    embedder.down = False
    failed = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(failed) == (True, "duplicate", False, "embed_failed")

    store.embeddings[0] = {**store.embeddings[0], "embedding_dim": 3}
    embedded = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(embedded) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 1
    assert len(store.messages) == 1


@pytest.mark.asyncio
async def test_not_stored_is_not_indexed(store, embedder) -> None:
    from server.knowledge.app import conversations as h

    store.logging_on = False
    off = await h.handle_conversation_import(_import())
    assert _vector_reply(off) == (False, "logging_disabled", False, "")

    store.logging_on = True
    store.retention_days = 30
    too_old = await h.handle_conversation_import(_import(days_ago=60))
    assert _vector_reply(too_old) == (False, "deleted", False, "")
    assert (store.messages, store.embeddings, embedder.texts) == ([], [], [])


@pytest.mark.asyncio
async def test_a_replayed_import_past_retention_reports_its_vector_and_embeds_nothing(
    store, embedder
) -> None:
    """Retention will remove the stored turn, so its re-sent import finishes no vector and
    reports the one the turn holds."""
    from server.knowledge.app import conversations as h

    embedder.down = True
    await h.handle_conversation_import(_import(days_ago=20))
    embedder.down = False
    store.retention_days = 10
    failed = await h.handle_conversation_import(_import(days_ago=20))
    assert _vector_reply(failed) == (True, "duplicate", False, "embed_failed")
    assert len(embedder.texts) == 1

    store.embeddings[0] = {**store.embeddings[0], "embedding_dim": 3}
    embedded = await h.handle_conversation_import(_import(days_ago=20))
    assert _vector_reply(embedded) == (True, "duplicate", True, "")
    assert len(embedder.texts) == 1
    assert len(store.embeddings) == 1


def _vector_row(msg_id: str) -> dict:
    """An embedding row holding a vector, as compaction writes for its summary turn."""
    return {
        "thread_id": "t",
        "msg_id": msg_id,
        "embedding_model": "fake",
        "embedding_dim": 3,
        "ts": _NOW,
    }


@pytest.mark.asyncio
async def test_a_resent_append_of_a_deleted_turn_reports_deleted(store, embedder) -> None:
    """The turn was deleted after it landed, its embedding row still live (another agent
    holds the shared row): the re-sent append is not a duplicate holding a vector."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    store.tombstoned.add("m4")
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (False, "deleted", False, "")
    assert out.ts == _NOW
    assert (len(store.messages), len(store.embeddings), len(embedder.texts)) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_resent_append_is_judged_on_the_stored_turn(store, embedder) -> None:
    """A client that reuses a msg_id with other text gets the answer for the stored turn."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    out = await h.handle_conversation_append(_turn(f"my key is {OPENAI_KEY}, keep it safe"))
    assert _vector_reply(out) == (True, "duplicate", True, "")
    assert embedder.texts == ["the deploy moved to friday"]


@pytest.mark.asyncio
async def test_a_resent_summary_turn_reports_its_vector(store, embedder) -> None:
    """A compaction summary is a system turn that holds a vector: a duplicate reports the
    vector before the role, and embeds nothing."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_import(_import("compaction summary", role="system"))
    await h.handle_conversation_append(
        _turn("compaction summary").model_copy(update={"role": "system"})
    )
    store.embeddings += [_vector_row("m1"), _vector_row("m4")]

    imported = await h.handle_conversation_import(_import("compaction summary", role="system"))
    assert _vector_reply(imported) == (True, "duplicate", True, "")
    appended = await h.handle_conversation_append(
        _turn("compaction summary").model_copy(update={"role": "system"})
    )
    assert _vector_reply(appended) == (True, "duplicate", True, "")
    assert (embedder.texts, len(store.embeddings)) == ([], 2)


@pytest.mark.asyncio
async def test_a_replayed_import_whose_rows_were_erased_reports_deleted(
    store, embedder, monkeypatch
) -> None:
    """Erasure removed the turn's rows between the dedupe check and the state read."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    await h.handle_conversation_import(_import())

    async def erased(*a, **k):
        return None

    monkeypatch.setattr(conversation_repo, "message_state", erased)
    out = await h.handle_conversation_import(_import())
    assert _vector_reply(out) == (False, "deleted", False, "")
    assert (len(store.embeddings), len(embedder.texts)) == (1, 1)


@pytest.mark.asyncio
async def test_a_late_failed_embed_reports_the_vector_a_concurrent_write_stored(
    store, embedder
) -> None:
    """A replay's embed that fails after a concurrent write stored the key's vector writes
    nothing and reports that vector."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    await h.handle_conversation_import(_import())
    [row] = store.messages
    out = await h._store_turn_embedding(
        conversation_repo, row, h.EmbeddedTurn("x", [], 0, "fake", "down")
    )
    assert not out.wrote
    assert _vector_reply(out.reply) == (True, "", True, "")
    assert [e["embedding_dim"] for e in store.embeddings] == [3]


@pytest.mark.asyncio
async def test_a_duplicate_does_not_report_another_agents_vector(
    store, embedder, monkeypatch
) -> None:
    """The key's one embedding row holds another agent's different turn logged under the
    same thread_id and msg_id, so this turn has no vector of its own."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store.conversations import StoredEmbedding

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)

    async def other_agents_row(*a, **k):
        return StoredEmbedding(
            current=0, unsaved=0, foreign=0, key_current=1, key_other_agent=1, version_ts=_NOW
        )

    monkeypatch.setattr(conversation_repo, "embedding_state", other_agents_row)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "duplicate", False, "embed_failed")


@pytest.mark.asyncio
async def test_the_answer_does_not_wait_for_the_embedder(store, embedder, monkeypatch) -> None:
    """A re-send while the vector is still on its way reports it pending."""
    from server.knowledge.app import conversations as h

    release = asyncio.Event()

    async def slow_embed_many(texts):
        await release.wait()
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", slow_embed_many)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "", False, "pending")
    resent = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(resent) == (True, "duplicate", False, "pending")
    assert (len(store.messages), store.embeddings) == (1, [])
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert [e["embedding_dim"] for e in store.embeddings] == [3]


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [3, 4])
async def test_the_store_after_the_answer_takes_a_busy_thread_lock_again(
    store, embedder, monkeypatch, caplog, busy
) -> None:
    """A burst of turns on one thread queues their stores on its lock; a store that waited
    its full bound takes the lock again, up to `_STORE_LOCK_TAKES` times, and leaves the
    turn to the repair walk after that."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    takes = 0

    @contextlib.asynccontextmanager
    async def busy_lock(*_a):
        nonlocal takes
        takes += 1
        if takes <= busy:
            raise conversation_repo.ThreadLockBusy("the conversation's saved state is busy")
        yield

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", busy_lock)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "", False, "pending")
    with caplog.at_level(logging.WARNING, logger=h.log.name):
        await after_write.drain(timeout_s=1.0)
    assert takes == min(busy + 1, h._STORE_LOCK_TAKES)
    stored = busy < h._STORE_LOCK_TAKES
    assert [e["embedding_dim"] for e in store.embeddings] == ([3] if stored else [])
    assert ("its vector was not stored" in caplog.text) is not stored


@pytest.mark.asyncio
async def test_the_store_after_the_answer_does_not_take_the_lock_again_for_another_overload(
    store, embedder, monkeypatch, caplog
) -> None:
    """Only the thread lock's own busy error is waited out again: a full connection pool
    leaves its batch to the repair walk, with a line for each turn, and the thread's next
    batch is stored."""
    from server.core.errors import OverloadedError
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    calls: list[list[str]] = []
    started = asyncio.Event()
    gates = [asyncio.Event() for _ in range(3)]

    async def held(texts):
        calls.append(list(texts))
        started.set()
        await gates[len(calls) - 1].wait()
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", held)
    lock = conversation_repo.saved_message_write_lock
    takes = 0

    @contextlib.asynccontextmanager
    async def full_pool_on_second_take(*a):
        nonlocal takes
        takes += 1
        if takes == 2:
            raise OverloadedError("the ClickHouse pool is full")
        async with lock(*a):
            yield

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", full_pool_on_second_take)
    await h.handle_conversation_append(_turn_n(0))
    await asyncio.wait_for(_embeds_started(started, calls, 1), timeout=1.0)
    for i in (1, 2):
        await h.handle_conversation_append(_turn_n(i))
    gates[0].set()
    await asyncio.wait_for(_embeds_started(started, calls, 2), timeout=1.0)
    await h.handle_conversation_append(_turn_n(3))
    with caplog.at_level(logging.WARNING, logger=h.log.name):
        gates[1].set()
        gates[2].set()
        await after_write.drain(timeout_s=1.0)
    assert calls == [["turn 0"], ["turn 1", "turn 2"], ["turn 3"]]
    assert takes == 3
    for msg in ("m1", "m2"):
        assert f"msg={msg}): its vector was not stored" in caplog.text
    assert [e["msg_id"] for e in store.embeddings] == ["m0", "m3"]


def _held_embeds(embedder, monkeypatch) -> tuple[asyncio.Event, asyncio.Event, list[list[str]]]:
    """Hold every embed until released; an event set as each embed starts, the release, and
    the texts of each provider call."""
    started, release = asyncio.Event(), asyncio.Event()
    calls: list[list[str]] = []

    async def held(texts):
        calls.append(list(texts))
        started.set()
        await release.wait()
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", held)
    return started, release, calls


async def _embeds_started(started: asyncio.Event, calls: list[list[str]], n: int) -> None:
    """Wait until `n` held embeds have started."""
    while len(calls) < n:
        started.clear()
        await started.wait()


def _turn_n(i: int):
    return _turn(f"turn {i}").model_copy(update={"msg_id": f"m{i}"})


@pytest.mark.asyncio
async def test_an_in_process_import_stores_each_turns_vector_before_its_next_write(
    store, embedder
) -> None:
    """`loom import-recall` in-process waits for a turn's vector before its next write, so a
    long transcript leaves no backlog for the command's exit to cut off."""
    from server.cli.import_recall import _recall_inproc_ops

    append = _recall_inproc_ops()["conversation.append"]
    for i in range(3):
        await append(_turn_n(i).model_dump())
        assert [e["msg_id"] for e in store.embeddings] == [f"m{j}" for j in range(i + 1)]


@pytest.mark.asyncio
async def test_turns_appended_while_their_thread_stores_go_in_one_embed_and_one_lock_take(
    store, embedder, monkeypatch
) -> None:
    """A burst on one thread takes its lock once a batch, not once a turn: the turns
    appended while the first store runs are embedded in one provider call and stored under
    one take."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    started, release, calls = _held_embeds(embedder, monkeypatch)
    lock = conversation_repo.saved_message_write_lock
    takes = 0

    @contextlib.asynccontextmanager
    async def counted(*a):
        nonlocal takes
        takes += 1
        async with lock(*a):
            yield

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", counted)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    for i in (1, 2, 3):
        out = await h.handle_conversation_append(_turn_n(i))
        assert out.not_indexed == "pending"
    takes = 0
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert calls == [["turn 0"], ["turn 1", "turn 2", "turn 3"]]
    assert takes == 2
    assert [e["msg_id"] for e in store.embeddings] == ["m0", "m1", "m2", "m3"]
    assert (h._joinable, h._live) == ({}, set())


@pytest.mark.asyncio
async def test_a_burst_longer_than_a_batch_is_stored_a_batch_a_take(
    store, embedder, monkeypatch
) -> None:
    """A queue embeds and stores `_STORE_BATCH` turns at a time, so a long burst holds the
    thread's lock for one batch's store at a time and frees it between batches, where a save
    or delete waiting on it can get in."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    monkeypatch.setattr(h, "_STORE_BATCH", 2)
    started, release, calls = _held_embeds(embedder, monkeypatch)
    lock = conversation_repo.saved_message_write_lock
    takes = 0

    @contextlib.asynccontextmanager
    async def counted(*a):
        nonlocal takes
        takes += 1
        async with lock(*a):
            yield

    monkeypatch.setattr(conversation_repo, "saved_message_write_lock", counted)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    for i in range(1, 5):
        await h.handle_conversation_append(_turn_n(i))
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert calls == [["turn 0"], ["turn 1", "turn 2"], ["turn 3", "turn 4"]]
    assert takes == 3
    assert [e["msg_id"] for e in store.embeddings] == [f"m{i}" for i in range(5)]


@pytest.mark.asyncio
async def test_a_turn_whose_store_fails_leaves_the_rest_of_its_batch_to_store(
    store, embedder, monkeypatch, caplog
) -> None:
    """One turn's failed store is logged and left to the repair walk; the other turns of its
    batch are stored under the same take."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    started, release, calls = _held_embeds(embedder, monkeypatch)
    insert = store.insert_embedding

    async def failing_for_m2(row, **k):
        if row["msg_id"] == "m2":
            raise RuntimeError("the insert failed")
        await insert(row, **k)

    monkeypatch.setattr(conversation_repo, "insert_embedding", failing_for_m2)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    for i in (1, 2, 3):
        await h.handle_conversation_append(_turn_n(i))
    with caplog.at_level(logging.WARNING, logger=h.log.name):
        release.set()
        await after_write.drain(timeout_s=1.0)
    assert calls == [["turn 0"], ["turn 1", "turn 2", "turn 3"]]
    assert [e["msg_id"] for e in store.embeddings] == ["m0", "m1", "m3"]
    assert "msg=m2): its vector was not stored" in caplog.text
    assert "msg=m1): its vector was not stored" not in caplog.text


@pytest.mark.asyncio
async def test_turns_left_by_a_stopped_task_are_logged(
    store, embedder, monkeypatch, caplog
) -> None:
    """A store task stopped before its queue is empty logs how many turns it left to the
    repair walk, and its queue takes no more turns."""
    from server.knowledge.app import conversations as h

    started, _, _ = _held_embeds(embedder, monkeypatch)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    for i in (1, 2):
        await h.handle_conversation_append(_turn_n(i))
    (queue,) = h._live
    with caplog.at_level(logging.WARNING, logger=h.log.name):
        queue.task.cancel()
        await after_write.drain(timeout_s=1.0)
    assert "3 turn(s) left without a vector: the task stopped" in caplog.text
    assert store.embeddings == []
    assert (h._joinable, h._live) == ({}, set())


@pytest.mark.asyncio
async def test_a_turn_after_the_join_window_is_stored_on_its_own(
    store, embedder, monkeypatch
) -> None:
    """A thread's queue takes turns for `_QUEUE_JOIN_S` after its first; a later turn's
    embed starts at once beside the running store, and the queue cap counts the turns of
    both: a third turn is left to the repair walk."""
    from server.knowledge.app import conversations as h

    monkeypatch.setattr(h, "_QUEUED_MAX", 2)
    started, release, calls = _held_embeds(embedder, monkeypatch)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    monkeypatch.setattr(h, "_QUEUE_JOIN_S", 0.0)
    for i in (1, 2):
        await h.handle_conversation_append(_turn_n(i))
    await asyncio.wait_for(_embeds_started(started, calls, 2), timeout=1.0)
    assert calls == [["turn 0"], ["turn 1"]]
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert sorted(e["msg_id"] for e in store.embeddings) == ["m0", "m1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False], ids=["repair_on", "repair_off"])
async def test_a_turn_past_the_queue_cap_is_left_to_the_repair_walk(
    store, embedder, monkeypatch, caplog, repair
) -> None:
    """A process holds at most `_QUEUED_MAX` turns for their vectors, the batch being stored
    included; a turn past it is left to the repair walk, so it answers `pending` while the
    walk reaches it and `embed_failed` with the worker off."""
    from server.knowledge.app import conversations as h
    from server.settings import settings

    monkeypatch.setattr(settings, "conversation_embed_repair_enabled", repair)
    monkeypatch.setattr(h, "_QUEUED_MAX", 2)
    started, release, calls = _held_embeds(embedder, monkeypatch)
    await h.handle_conversation_append(_turn_n(0))
    await started.wait()
    monkeypatch.setattr(h, "_turned_away", LogEvery(60.0))
    with caplog.at_level(logging.WARNING, logger=h.log.name):
        queued = await h.handle_conversation_append(_turn_n(1))
        turned_away = await h.handle_conversation_append(_turn_n(2))
    assert queued.not_indexed == "pending"
    assert turned_away.not_indexed == ("pending" if repair else "embed_failed")
    assert "msg=m2): its vector was not stored" in caplog.text
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert calls == [["turn 0"], ["turn 1"]]
    assert [e["msg_id"] for e in store.embeddings] == ["m0", "m1"]


@pytest.mark.asyncio
async def test_turns_of_two_identities_on_one_thread_go_out_in_calls_of_their_own(
    store, embedder, monkeypatch
) -> None:
    """One model call names one identity: a turn joins the queue of its thread only for the
    identity that queued it, and each call goes out under its own turns' identity."""
    from server.knowledge.app import conversations as h
    from server.llm import customer

    started, release = asyncio.Event(), asyncio.Event()
    calls: list[tuple[str, list[str]]] = []

    async def embed_many(texts):
        calls.append((customer.attribution().subject, list(texts)))
        started.set()
        await release.wait()
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_many)

    async def append(i: int, subject: str) -> None:
        with customer.for_org("dev", namespace="x", subject=subject):
            await h.handle_conversation_append(_turn_n(i))

    await append(0, "agent-a")
    await started.wait()
    await append(1, "agent-b")
    await append(2, "agent-a")
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert sorted(calls) == [
        ("agent-a", ["turn 0"]),
        ("agent-a", ["turn 2"]),
        ("agent-b", ["turn 1"]),
    ]
    assert sorted(e["msg_id"] for e in store.embeddings) == ["m0", "m1", "m2"]


@pytest.mark.asyncio
async def test_a_batch_with_one_input_the_provider_refuses_is_embedded_a_turn_at_a_time(
    embedder, monkeypatch
) -> None:
    """One input the provider refuses fails the call of the whole batch, and the provider
    embeds a probe: each turn is then embedded alone, and only the refused one fails."""
    from server.knowledge.app import conversations as h

    calls: list[list[str]] = []

    async def embed_many(texts):
        calls.append(list(texts))
        if "" in texts:
            raise _answered(400)
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_many)
    turns = await h._embed_turns(
        ["a", "", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2", "m3"]
    )
    assert calls == [["a", "", "b"], [PROBE_TEXT], ["a"], [""], ["b"]]
    assert [t.dim for t in turns] == [3, 0, 3]
    assert turns[1].error == "HTTPStatusError: HTTP 400"


@pytest.mark.asyncio
async def test_a_batch_failed_by_a_provider_outage_is_not_sent_again_a_turn_at_a_time(
    embedder, monkeypatch
) -> None:
    """A provider that does not answer fails every turn alike: the batch's turns fail
    together, with no call a turn."""
    from server.core.errors import ProviderUnavailableError
    from server.knowledge.app import conversations as h

    calls: list[list[str]] = []

    async def embed_many(texts):
        calls.append(list(texts))
        raise ProviderUnavailableError("the embedder did not answer")

    monkeypatch.setattr(embedder, "embed_many", embed_many)
    turns = await h._embed_turns(
        ["a", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["a", "b"], [PROBE_TEXT]]
    assert [t.dim for t in turns] == [0, 0]


@pytest.mark.asyncio
async def test_the_probe_is_never_answered_from_the_embedding_cache(embedder, monkeypatch) -> None:
    """Fails when the probe reads the process cache: the probe's vector, cached under the org
    by an earlier probe, would answer for a provider that is down, and the batch would be
    sent again a turn at a time."""
    from server.core.errors import ProviderUnavailableError
    from server.embedding import _cache, _provider
    from server.knowledge.app import conversations as h
    from server.observability import genai

    probe_key = _cache.batch_key(embedder.model_name, PROBE_TEXT, "dev")
    calls: list[list[str]] = []

    async def embed_many(texts):
        cached, misses, _ = _provider.split_cached(embedder.model_name, texts)
        if not misses:
            return _provider.filled(cached)
        calls.append(list(texts))
        raise ProviderUnavailableError("the embedder did not answer")

    monkeypatch.setattr(_cache, "lookup", lambda key: [0.1, 0.2, 0.3] if key == probe_key else None)
    monkeypatch.setattr(embedder, "embed_many", embed_many)
    genai.set_identity(org="dev", operation="conversation.append")
    turns = await h._embed_turns(
        ["a", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["a", "b"], [PROBE_TEXT]]
    assert [t.dim for t in turns] == [0, 0]


@pytest.mark.asyncio
async def test_a_batch_with_one_text_the_provider_never_answers_is_embedded_a_turn_at_a_time(
    embedder, monkeypatch
) -> None:
    """A call the provider did not answer, followed by a probe it answers, says a text was
    the cause: each turn is embedded alone, and only that text fails."""
    from server.core.errors import ProviderUnavailableError
    from server.knowledge.app import conversations as h

    calls: list[list[str]] = []

    async def embed_many(texts):
        calls.append(list(texts))
        if "slow" in texts:
            raise ProviderUnavailableError("the embedder did not answer")
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_many)
    turns = await h._embed_turns(
        ["slow", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["slow", "b"], [PROBE_TEXT], ["slow"], ["b"]]
    assert [t.dim for t in turns] == [0, 3]
    assert turns[0].error.startswith("ProviderUnavailableError:")


def _answered(status: int) -> httpx.HTTPStatusError:
    """The embedder client's error for a provider's HTTP answer of `status`."""
    request = httpx.Request("POST", "https://embedder.test/v1/embeddings")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def _refused(status: int) -> Exception:
    """The embedder's error for an HTTP refusal of the deployment's key or model."""
    from server.clients._http_errors import configuration_refusal

    return configuration_refusal(_answered(status), "openai", "fake")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "mode", "held"),
    [
        (401, "exchange", "CredentialsRefused"),
        (401, "bearer", "ProviderRefusedError"),
        (404, "exchange", "ProviderRefusedError"),
    ],
    ids=["key", "bearer-own-key", "model"],
)
async def test_a_refused_key_or_model_holds_the_walk_and_is_not_sent_a_turn_at_a_time(
    store, embedder, monkeypatch, status: int, mode: str, held: str
) -> None:
    """The provider refusing the deployment's key or model fails every turn alike: the
    walk's embed raises it and stores nothing, and a batch after the answer fails whole,
    with no call a turn. In the bearer mode, a 401 for a key the client sends itself is such
    a refusal (`configuration_refusal`)."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.settings import settings

    monkeypatch.setattr(settings, "inference_workload_token_mode", mode)
    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []

    async def refused(texts):
        calls.append(list(texts))
        raise _refused(status)

    monkeypatch.setattr(embedder, "embed_many", refused)
    with pytest.raises(h.EMBED_HOLDS) as raised:
        await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4"))
    assert type(raised.value).__name__ == held
    assert store.embeddings == []
    calls.clear()
    turns = await h._embed_turns(
        ["a", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["a", "b"]]
    assert [t.dim for t in turns] == [0, 0]


def _unexplained() -> list[tuple[Exception, str]]:
    """Embed failures no text explains, each with the failure the walk's embed raises."""
    from server.core.errors import EgressRefused, GatewayRequiredError
    from server.embedding._provider import MalformedEmbedding

    return [
        (EgressRefused("embedder.test is not an allowed host"), "EgressRefused"),
        (GatewayRequiredError("embedder.test is not a gateway host"), "GatewayRequiredError"),
        (_answered(401), "ProviderUnavailableError"),
        (MalformedEmbedding("provider returned an empty embedding"), "ProviderUnavailableError"),
        (RuntimeError("the local model failed to load"), "ProviderUnavailableError"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "held"),
    _unexplained(),
    ids=["egress", "gateway", "workload-token-401", "malformed", "local-error"],
)
async def test_a_failure_no_text_explains_holds_the_walk_and_stores_no_row(
    store, embedder, monkeypatch, failure: Exception, held: str
) -> None:
    """An egress or gateway refusal, a 401 for the bearer mode's workload token (the next
    call reads the token again), an answer with no vector or a local error is no text's
    doing: the walk's embed raises it as a failure that holds the walk, sends no probe and
    stores nothing, so a later pass tries the turn again."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.settings import settings

    monkeypatch.setattr(settings, "inference_workload_token_mode", "bearer")
    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []

    async def fails(texts):
        calls.append(list(texts))
        raise failure

    monkeypatch.setattr(embedder, "embed_many", fails)
    with pytest.raises(h.EMBED_HOLDS) as raised:
        await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4"))
    assert type(raised.value).__name__ == held
    assert calls == [["the deploy moved to friday"]]
    assert store.embeddings == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        _answered(400),
        _answered(403),
        _answered(413),
        _answered(422),
        EmbedderInputTooLarge("the turn is past the embedder's limit"),
    ],
    ids=["400", "403", "413", "422", "too-large"],
)
async def test_a_text_the_provider_refuses_spends_the_walks_try(
    store, embedder, monkeypatch, refusal: Exception
) -> None:
    """A refusal of the text, of its input, content, length or form, while the provider
    embeds a probe, or the embedder's own refusal of its length: the walk stores the failed
    row, which records its attempt."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []

    async def refuses(texts):
        calls.append(list(texts))
        if texts == [PROBE_TEXT]:
            return [[0.1, 0.2, 0.3]]
        raise refusal

    monkeypatch.setattr(embedder, "embed_many", refuses)
    assert await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4")) == "failed"
    probed = [] if isinstance(refusal, EmbedderInputTooLarge) else [[PROBE_TEXT]]
    assert calls == [["the deploy moved to friday"], *probed]
    [row] = store.embeddings
    assert row["embed_last_error"] == f"{type(refusal).__name__}: {refusal}"
    assert row["embed_attempts"] == 1


@pytest.mark.asyncio
async def test_the_walks_embed_waits_for_an_unfinished_erasure_before_its_call(
    store, embedder, monkeypatch
) -> None:
    """Fails when the walk embeds a turn an unfinished erasure may reach: the call is
    spent, and the vector's insert refuses it after the call. The ledger is read for the
    turn's namespace and thread before the embed, and nothing is stored."""
    from server.core.errors import ErasureUnfinished
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo
    from server.knowledge.store import erasure_hold

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []
    asked: list[tuple[object, ...]] = []

    async def embeds(texts):
        calls.append(list(texts))
        return [[0.1, 0.2, 0.3] for _ in texts]

    async def held(org, namespace, *, what, sessions=(), conn=None, ch=None):
        asked.append((org, namespace, sessions))
        raise ErasureUnfinished(f"{what} waits", whole_namespace=True)

    monkeypatch.setattr(embedder, "embed_many", embeds)
    monkeypatch.setattr(erasure_hold, "hold", held)
    with pytest.raises(ErasureUnfinished):
        await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4"))
    assert asked == [("dev", "x", ("t",))]
    assert calls == []
    assert store.embeddings == []


def _probe_failures() -> list[tuple[Exception, Exception, str]]:
    """A turn's failure that a probe is sent after, the probe's own failure, and the failure
    the walk's embed raises for them."""
    from server.core.errors import ModelCallRefused, ProviderUnavailableError

    down = ProviderUnavailableError("the embedder did not answer")
    held = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    return [
        (_answered(403), _answered(403), "ProviderUnavailableError"),
        (_answered(400), _answered(400), "ProviderUnavailableError"),
        (_refused(403), _refused(403), "ProviderRefusedError"),
        (_answered(400), down, "ProviderUnavailableError"),
        (_answered(400), held, "ModelCallRefused"),
        (_answered(400), _refused(401), "CredentialsRefused"),
        (down, held, "ModelCallRefused"),
        (down, _answered(403), "ProviderUnavailableError"),
        (down, _refused(404), "ProviderRefusedError"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "probe_failure", "held"),
    _probe_failures(),
    ids=[
        "403",
        "400",
        "configuration-403",
        "400-then-down",
        "400-then-identity-held",
        "400-then-key-refused",
        "down-then-identity-held",
        "down-then-403",
        "down-then-model-refused",
    ],
)
async def test_a_probe_that_fails_too_holds_the_walk_and_stores_no_row(
    store, embedder, monkeypatch, failure: Exception, probe_failure: Exception, held: str
) -> None:
    """A probe that fails after the turn's text was refused or not answered says nothing of
    the text: every call may fail alike (an unknown model, an account without access, an
    outage, a held identity or a refused key). The walk's embed raises the probe's failure
    as a hold, stores nothing, and a batch fails whole, with no call a turn."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []

    async def fails(texts):
        calls.append(list(texts))
        raise probe_failure if texts == [PROBE_TEXT] else failure

    monkeypatch.setattr(embedder, "embed_many", fails)
    with pytest.raises(h.EMBED_HOLDS) as raised:
        await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4"))
    assert type(raised.value).__name__ == held
    assert calls == [["the deploy moved to friday"], [PROBE_TEXT]]
    assert store.embeddings == []
    calls.clear()
    turns = await h._embed_turns(
        ["a", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["a", "b"], [PROBE_TEXT]]
    assert [t.dim for t in turns] == [0, 0]


def _shedding() -> list[Exception]:
    """A provider shedding calls: past this server's retry share, or a 429 after the
    retries."""
    from server.core.errors import ProviderUnavailableError, RetryBudgetExhaustedError

    limited = ProviderUnavailableError("the embedder did not answer: HTTP 429")
    limited.__cause__ = _answered(429)
    return [RetryBudgetExhaustedError("openai", retry_after_s=1), limited]


@pytest.mark.asyncio
@pytest.mark.parametrize("shed", _shedding(), ids=["retry-share", "429"])
async def test_a_provider_shedding_calls_holds_the_walk_with_no_probe(
    store, embedder, monkeypatch, shed: Exception
) -> None:
    """A provider past this server's retry share, or rate limited, fails calls whatever
    their texts, and a probe it answers says nothing of them: the walk's embed raises with
    no probe and no row, and a batch fails whole, with no call a turn."""
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)
    calls: list[list[str]] = []

    async def sheds(texts):
        calls.append(list(texts))
        if texts == [PROBE_TEXT]:
            return [[0.1, 0.2, 0.3]]
        raise shed

    monkeypatch.setattr(embedder, "embed_many", sheds)
    with pytest.raises(h.EMBED_HOLDS) as raised:
        await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4"))
    assert raised.value is shed
    assert calls == [["the deploy moved to friday"]]
    assert store.embeddings == []
    calls.clear()
    turns = await h._embed_turns(
        ["a", "b"], org="dev", namespace="x", thread_id="t", msg_ids=["m1", "m2"]
    )
    assert calls == [["a", "b"]]
    assert [t.dim for t in turns] == [0, 0]


@pytest.mark.asyncio
async def test_a_turn_the_provider_never_answers_spends_the_walks_try_when_it_answers_a_probe(
    store, embedder, monkeypatch
) -> None:
    """A probe the provider answers says the turn's own text drew the failure: the walk
    stores the failed row, which records its attempt so the walk reads the turn no more, and
    goes on, instead of holding every turn behind it."""
    from server.core.errors import ProviderUnavailableError
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)

    async def never_this_text(texts):
        if texts != [PROBE_TEXT]:
            raise ProviderUnavailableError("the embedder did not answer")
        return [[0.1, 0.2, 0.3]]

    monkeypatch.setattr(embedder, "embed_many", never_this_text)
    assert await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4")) == "failed"
    [row] = store.embeddings
    assert row["embed_last_error"].startswith("ProviderUnavailableError:")
    assert row["embed_attempts"] == 1


@pytest.mark.asyncio
async def test_a_failed_embed_after_the_answer_never_replaces_a_vector_stored_meanwhile(
    store, embedder, monkeypatch
) -> None:
    """The repair walk can store a turn's vector while the append's own embed still runs;
    that embed failing afterwards writes no row over the vector."""
    from server.knowledge.app import conversations as h

    started, release = asyncio.Event(), asyncio.Event()

    async def embed_many(texts):
        if not started.is_set():  # the append's own embed, which fails late
            started.set()
            await release.wait()
            raise RuntimeError("embedder down")
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(embedder, "embed_many", embed_many)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await started.wait()
    assert await h.finish_turn_embedding(h.TurnKey("dev", "x", "a", "t", "m4")) == "embedded"
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert [e["embedding_dim"] for e in store.embeddings] == [3]


def _lose_the_vector(monkeypatch) -> None:
    """The append's store after its answer fails, leaving the turn without a row."""
    from server.knowledge.store import conversations as conversation_repo

    async def store_fails(row, **k):
        raise RuntimeError("store failed")

    monkeypatch.setattr(conversation_repo, "insert_embedding", store_fails)


@pytest.mark.asyncio
async def test_a_turn_without_a_row_is_pending_only_while_the_repair_reaches_it(
    store, embedder, monkeypatch
) -> None:
    from server.knowledge.app import conversations as h
    from server.settings import settings

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    assert store.embeddings == []

    async def resent():
        return (await h.handle_conversation_append(_turn("the deploy moved to friday"))).not_indexed

    assert await resent() == "pending"
    # With the walk off, a turn is pending only while its own store may still land.
    monkeypatch.setattr(settings, "conversation_embed_repair_enabled", False)
    assert await resent() == "pending"
    grace = timedelta(seconds=h.STORE_GRACE_S + 1)
    monkeypatch.setattr(h, "naive_utc_now", lambda: _NOW + grace)
    assert await resent() == "embed_failed"
    monkeypatch.setattr(settings, "conversation_embed_repair_enabled", True)
    assert await resent() == "pending"
    window = timedelta(seconds=settings.conversation_embed_repair_window_seconds)
    monkeypatch.setattr(h, "naive_utc_now", lambda: _NOW + window)
    assert await resent() == "embed_failed"


@pytest.mark.asyncio
async def test_a_turn_without_a_row_is_not_pending_while_its_orgs_model_calls_are_off(
    store, embedder, monkeypatch
) -> None:
    """The repair walk passes over an org whose model calls are switched off, so its turn
    left without a row is not `pending`; a switch this process cannot read yet holds the
    walk, so the turn still is."""
    from server.knowledge.app import conversations as h
    from server.llm import customer

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)

    async def off():
        return frozenset({"dev"})

    async def unread():
        raise customer.SwitchUnread("the model-call switch could not be read")

    monkeypatch.setattr(customer, "switched_off_orgs", off)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert out.not_indexed == "embed_failed"
    monkeypatch.setattr(customer, "switched_off_orgs", unread)
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert out.not_indexed == "pending"


@pytest.mark.asyncio
async def test_a_new_turn_is_not_pending_while_its_orgs_model_calls_are_off(
    store, embedder, monkeypatch
) -> None:
    """A switched-off org's model calls fail the embed after the answer and the repair walk
    passes over the org, so a new turn answers `embed_failed`; a switch this process cannot
    read yet fails only the embed after the answer and holds the repair walk, which embeds
    the turn once the switch is read, so the turn is `pending`."""
    from server.knowledge.app import conversations as h
    from server.llm import customer

    async def off():
        return frozenset({"dev"})

    async def unread():
        raise customer.SwitchUnread("the model-call switch could not be read")

    monkeypatch.setattr(customer, "switched_off_orgs", off)
    out = await h.handle_conversation_append(_turn_n(0))
    assert (out.stored, out.not_indexed) == (True, "embed_failed")
    monkeypatch.setattr(customer, "switched_off_orgs", unread)
    out = await h.handle_conversation_append(_turn_n(1))
    assert (out.stored, out.not_indexed) == (True, "pending")
    await after_write.drain(timeout_s=1.0)


@pytest.mark.asyncio
async def test_a_turn_holding_another_models_vector_is_not_pending(store, embedder) -> None:
    """The repair walk leaves a turn that holds a vector of another model to a re-embed, so
    under a new embedder the turn answers `embed_failed`, not `pending`."""
    from server.knowledge.app import conversations as h

    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    embedder.model_name = "next-model"
    out = await h.handle_conversation_append(_turn("the deploy moved to friday"))
    assert _vector_reply(out) == (True, "duplicate", False, "embed_failed")


@pytest.mark.asyncio
async def test_the_repairs_embed_raises_an_outage_and_stores_no_failed_row(
    store, embedder, monkeypatch
) -> None:
    """The repair walk's entry point lets an embed failure that is not the turn's own out
    and stores nothing, so the walk holds on the turn; a replayed import, which does not
    hold, stores the failed row with its error."""
    from server.core.errors import ProviderUnavailableError
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)

    async def down(texts):
        raise ProviderUnavailableError("the embedder did not answer")

    monkeypatch.setattr(embedder, "embed_many", down)
    key = h.TurnKey("dev", "x", "a", "t", "m4")
    with pytest.raises(ProviderUnavailableError):
        await h.finish_turn_embedding(key)
    assert store.embeddings == []
    out = await h._replay_import_turn(conversation_repo, key, "-", _NOW, now=_NOW)
    assert _vector_reply(out) == (True, "duplicate", False, "embed_failed")
    [row] = store.embeddings
    assert row["embedding_dim"] == 0
    assert row["embed_last_error"].startswith("ProviderUnavailableError:")


@pytest.mark.asyncio
async def test_the_repair_embeds_a_turn_left_without_a_row_once(
    store, embedder, monkeypatch
) -> None:
    from server.knowledge.app import conversations as h
    from server.knowledge.store import conversations as conversation_repo

    _lose_the_vector(monkeypatch)
    await h.handle_conversation_append(_turn("the deploy moved to friday"))
    await after_write.drain(timeout_s=1.0)
    monkeypatch.setattr(conversation_repo, "insert_embedding", store.insert_embedding)

    key = h.TurnKey("dev", "x", "a", "t", "m4")
    assert await h.finish_turn_embedding(key) == "embedded"
    [row] = store.embeddings
    assert (row["msg_id"], row["agent"], row["embedding_dim"], row["ts"]) == ("m4", "a", 3, _NOW)
    # Its key holds a row now: a second try, as a walk of another copy sends, stores none.
    assert await h.finish_turn_embedding(key) == "left"
    assert (len(store.embeddings), len(embedder.texts)) == (1, 2)
