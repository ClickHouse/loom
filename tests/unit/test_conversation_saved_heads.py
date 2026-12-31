"""A conversation message's saved state under the Postgres authority: a save claims the
message's head and an unsave clears or releases it, each published before it answers, and
no statement rewrites the rows' saved state (docs/architecture/storage-layout.md,
"Conversation state")."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.errors import ValidationError
from server.core.pg_lease import PublicationPending
from server.knowledge.app import conversations as app
from server.knowledge.app import saved_boot, state_publish, state_saves
from server.knowledge.store import conversations as repo
from server.knowledge.store import pg_conversation_states
from server.knowledge.store.pg_conversation_states import Head
from server.workers import pg_publish_jobs
from tests.unit.ch_fake import RecordingCH
from tests.unit.session_reach_fakes import everyone
from tests.unit.test_conversation_live_reads import Recorder
from tests.unit.test_conversation_saved_messages import (
    _embedding,
    _save_input,
    _Store,
    _stored,
    _stub_unsave,
    _unsave_input,
)

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
KEY = ("c-1", "client", "m-1")


@pytest.fixture(autouse=True)
def _leases_and_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import held_leases
    from tests.unit.session_reach_fakes import every_session

    held_leases(monkeypatch)
    monkeypatch.setattr(app, "session_reach", every_session)


class _Heads:
    """state_saves and the replay probe under the Postgres authority: what each was given.
    `refuse` makes a claim refused, `late` a send answer PUBLICATION_PENDING, `replay` the
    probe find a publication not landed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.claims: list[tuple[Any, ...]] = []
        self.unsaves: list[tuple[Any, ...]] = []
        self.sent: list[Any] = []
        self.probed: list[Any] = []
        self.refuse = self.late = self.replay = False

        async def claim(org, namespace, key, *, ts, user_id):
            self.claims.append((org, namespace, key, ts, user_id))
            return None if self.refuse else ["job"]

        async def unsave(org, namespace, key, *, user_id, remove):
            self.unsaves.append((org, namespace, key, user_id, remove))
            return ["job"]

        async def send(held):
            self.sent.append(list(held))
            if self.late:
                raise PublicationPending

        async def replayed(org, namespace, keys):
            self.probed.append(list(keys))
            if self.replay:
                raise PublicationPending

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(state_saves, "claim", claim)
        monkeypatch.setattr(state_saves, "unsave", unsave)
        monkeypatch.setattr(state_publish, "send", send)
        monkeypatch.setattr(state_publish, "replayed", replayed)


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> _Heads:
    return _Heads(monkeypatch)


# --- save ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_save_claims_the_head_and_flags_no_row(monkeypatch, heads) -> None:
    store = _Store(
        monkeypatch,
        [_stored(owners=("-",), unsaved=1), _stored(owners=("-", "u-1"), unsaved=0)],
        _embedding(current=1, unsaved=1),
    )

    out = await app.handle_conversation_save_message(_save_input())

    assert out.indexed is True and out.reason == ""
    assert [c[2:] for c in heads.claims] == [(KEY, _stored().ts, "u-1")]
    assert heads.sent == [["job"]]
    # the embedding takes its version row; the transcript rows keep what they hold
    assert store.marked == [("loom.conversation_embeddings", "u-1")]
    assert heads.probed == [[KEY]]


@pytest.mark.asyncio
async def test_a_saved_turn_written_by_the_save_carries_no_flag(monkeypatch, heads) -> None:
    """A turn the transcript does not hold is written with its saver as its user, and the
    head holds the saved state."""
    store = _Store(
        monkeypatch,
        [None, _stored(owners=("u-1",), unsaved=1), _stored(owners=("u-1",), unsaved=0)],
        _embedding(current=0),
    )

    await app.handle_conversation_save_message(_save_input())

    [(row, _)] = store.appends
    assert row.user_id == "u-1" and row.is_saved is False and row.saved_at is None
    assert len(heads.claims) == 1 and store.embeddings[0]["is_saved"] is True


@pytest.mark.asyncio
async def test_a_late_save_publication_answers_pending_after_the_embedding(
    monkeypatch, heads
) -> None:
    """A send that did not land answers PUBLICATION_PENDING once the embedding row is
    written, so the saved search finds the message once its head lands, with no retry."""
    heads.late = True
    store = _Store(
        monkeypatch,
        [_stored(unsaved=1), _stored(owners=("-", "u-1"), unsaved=0)],
        _embedding(current=0),
    )

    with pytest.raises(PublicationPending):
        await app.handle_conversation_save_message(_save_input())

    assert len(store.embeddings) == 1 and store.embeddings[0]["user_id"] == "u-1"


@pytest.mark.asyncio
async def test_a_save_replay_answers_pending_until_its_publication_lands(
    monkeypatch, heads
) -> None:
    heads.replay = True
    store = _Store(monkeypatch, [_stored(owners=("u-1",), unsaved=0)], _embedding())

    with pytest.raises(PublicationPending):
        await app.handle_conversation_save_message(_save_input())
    assert heads.claims == [] and store.marked == []

    heads.replay = False
    out = await app.handle_conversation_save_message(_save_input())
    assert out.indexed is True and out.reason == "duplicate"


@pytest.mark.asyncio
async def test_a_claim_the_head_refuses_answers_as_another_users_turn(monkeypatch, heads) -> None:
    """Refused for a tombstone in ClickHouse alone, or an erasure still running: answered as
    ClickHouse-only answers a turn another user claimed, with nothing more written."""
    heads.refuse = True
    store = _Store(monkeypatch, [_stored(unsaved=1)], _embedding(current=1, unsaved=1))

    out = await app.handle_conversation_save_message(_save_input())

    assert out.indexed is False and out.reason == "owner_mismatch"
    assert store.marked == [] and heads.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["conversation_id", "agent", "message_id", "user_id"], ids=lambda f: f
)
async def test_a_save_of_a_key_postgres_cannot_store_answers_422(
    monkeypatch, heads, field: str
) -> None:
    store = _Store(monkeypatch, [_stored(unsaved=1)], _embedding())
    data = _save_input().model_dump()
    data[field] = "a\x00b"

    with pytest.raises(ValidationError) as refused:
        await app.handle_conversation_save_message(type(_save_input())(**data))

    assert refused.value.extra["field"] == field
    assert store.appends == [] and store.marked == [] and heads.claims == []


# An id of 256 four-byte characters, the longest the wire takes, and two of 200: with the
# org, the namespace and the agent they pass the index entry Postgres takes.
LONG = "\U0001f600" * 256
SHORTER = "\U0001f600" * 200


@pytest.mark.asyncio
async def test_a_save_of_a_key_too_long_for_postgres_answers_422(monkeypatch, heads) -> None:
    """The refusal names the longest part of the key, here the user."""
    store = _Store(monkeypatch, [_stored(unsaved=1)], _embedding())
    data = {"conversation_id": SHORTER, "message_id": SHORTER, "user_id": LONG}

    with pytest.raises(ValidationError) as refused:
        await app.handle_conversation_save_message(
            type(_save_input())(**{**_save_input().model_dump(), **data})
        )

    assert refused.value.extra["field"] == "user_id"
    assert store.appends == [] and store.marked == [] and heads.claims == []


# --- unsave -------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("recording", [False, True], ids=["removing", "clearing"])
async def test_an_unsave_writes_the_head_after_the_rows(monkeypatch, heads, recording) -> None:
    calls = _stub_unsave(monkeypatch, owner="u-1", recording=recording)

    out = await app.handle_conversation_unsave_message(_unsave_input())

    assert out.found is True and out.removed is (not recording)
    # the embedding first, then the transcript rows, then the head
    assert [c["table"] for c in calls] == ["loom.conversation_embeddings", "loom.conversations"]
    assert heads.unsaves == [("o", "n", ("c-1", "chat-bot", "m-1"), "u-1", not recording)]
    assert heads.sent == [["job"]]


@pytest.mark.asyncio
async def test_a_late_unsave_publication_answers_pending_after_its_writes(
    monkeypatch, heads
) -> None:
    heads.late = True
    calls = _stub_unsave(monkeypatch, owner="u-1", recording=False)

    with pytest.raises(PublicationPending):
        await app.handle_conversation_unsave_message(_unsave_input())
    assert len(calls) == 2 and len(heads.unsaves) == 1


@pytest.mark.asyncio
async def test_an_unsave_replay_answers_pending_until_its_publication_lands(
    monkeypatch, heads
) -> None:
    """The replay reads the head its first run released (no saver) and the embedding it
    unsaved: without the probe it would answer found=false at once."""
    heads.replay = True
    _stub_unsave(monkeypatch, owner=None, recording=False)

    with pytest.raises(PublicationPending):
        await app.handle_conversation_unsave_message(_unsave_input())

    heads.replay = False
    out = await app.handle_conversation_unsave_message(_unsave_input())
    assert out.found is False


def _saved_headless(**fields: Any) -> Head:
    return Head(
        org="o",
        namespace="n",
        thread_id="c-1",
        agent="client",
        msg_id="m\x00",
        user_id="u-1",
        is_saved=True,
        saved_at=AT,
        tombstoned_at=None,
        summary_msg_id="",
        released=False,
        released_by=None,
        released_ts=None,
        ts=AT,
        version=5,
    )._replace(**fields)


class _Headless:
    """The handler's headless unsave with the projection's saved version `saved`: the keys
    it read and the versions it unsaved."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, saved: Head | None) -> None:
        self.read: list[pg_conversation_states.Key] = []
        self.unsaved: list[tuple[Head, bool]] = []

        async def headless_saved(org, namespace, key):
            self.read.append(key)
            return saved

        async def unsave_headless(version, *, remove):
            self.unsaved.append((version, remove))

        monkeypatch.setattr(state_saves, "headless_saved", headless_saved)
        monkeypatch.setattr(state_saves, "unsave_headless", unsave_headless)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"message_id": "m\x00"},
        {"user_id": "u\x00"},
        {"conversation_id": SHORTER, "message_id": SHORTER, "user_id": LONG},
    ],
    ids=["nul-key", "nul-saver", "too-long"],
)
async def test_an_unsave_of_a_key_with_no_head_reads_its_saver_from_the_projection(
    monkeypatch, heads, data
) -> None:
    """The boot copy put the save in the projection alone: the unsave reads the saved
    version there once, not a head, and after the rows unsaves that version."""
    calls = _stub_unsave(monkeypatch, owner=None, recording=False)
    unsave = type(_unsave_input())(**{**_unsave_input().model_dump(), **data})
    saved = _saved_headless(user_id=unsave.user_id)
    headless = _Headless(monkeypatch, saved)

    out = await app.handle_conversation_unsave_message(unsave)

    key = (unsave.conversation_id, unsave.agent, unsave.message_id)
    assert out.found is True and headless.read == [key]
    assert len(calls) == 2 and headless.unsaved == [(saved, True)]
    assert heads.unsaves == [] and heads.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_owner", [None, "u-1"])
@pytest.mark.parametrize(
    "saved", [None, _saved_headless(user_id="u-2")], ids=["unsaved", "another-users"]
)
async def test_an_unsave_of_a_key_with_no_head_and_no_saved_version_of_its_own_writes_none(
    monkeypatch, heads, saved, embedding_owner
) -> None:
    """Another user's saved version answers not found and stays; with no saved version
    (none, or a tombstone) the user may own only the embedding's save, and the projection
    gets no live version after it."""
    calls = _stub_unsave(monkeypatch, owner=embedding_owner, recording=False)
    unsave = type(_unsave_input())(**{**_unsave_input().model_dump(), "message_id": "m\x00"})
    headless = _Headless(monkeypatch, saved)

    out = await app.handle_conversation_unsave_message(unsave)

    found = saved is None and embedding_owner == "u-1"
    assert out.found is found and len(calls) == (2 if found else 0)
    assert headless.unsaved == [] and heads.unsaves == []


class _Projection:
    """state_saves' headless reads and writes with the projection's latest version `latest`
    and the Postgres clock `clock`: the rows it inserted and the namespaces it marked.
    Postgres is never opened."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, latest: Head | None, clock: int = 9
    ) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.marked: list[set[tuple[str, str]]] = []

        async def latest_version(org, namespace, key):
            return latest

        async def clock_us(conn=None):
            return clock

        async def insert(table, rows):
            self.inserted.append((table, rows))

        async def mark(pairs):
            self.marked.append(set(pairs))

        def transaction():
            raise AssertionError("a key with no head reached Postgres")

        monkeypatch.setattr(pg_conversation_states, "latest_version", latest_version)
        monkeypatch.setattr(pg_conversation_states, "clock_us", clock_us)
        monkeypatch.setattr(pg_conversation_states, "mark", mark)
        monkeypatch.setattr(pg_publish_jobs, "insert", insert)
        monkeypatch.setattr(pg, "transaction", transaction)


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True], ids=["clearing", "removing"])
@pytest.mark.parametrize(("clock", "version"), [(9, 9), (3, 6)], ids=["clock", "clock-behind"])
async def test_an_unsave_of_a_key_with_no_head_writes_its_version_into_the_projection(
    monkeypatch, remove, clock, version
) -> None:
    """The saved version unsaved past the version it supersedes, even when the Postgres
    clock reads behind it, in the same partition (`ts`), keeping the claim or, removing,
    naming nobody, as a published head of either reads."""
    saved = _saved_headless()
    projection = _Projection(monkeypatch, saved, clock)

    await state_saves.unsave_headless(saved, remove=remove)

    [(table, [row])] = projection.inserted
    assert table == state_publish.PROJECTION
    unsaved = saved._replace(
        user_id="-" if remove else "u-1", is_saved=False, saved_at=None, version=version
    )
    assert row == state_publish.head_row(unsaved)
    assert projection.marked == [{("o", "n")}]


@pytest.mark.asyncio
async def test_the_saved_version_of_a_key_with_no_head_is_its_latest_saved_one(
    monkeypatch,
) -> None:
    saved = _saved_headless()
    for latest, found in [
        (saved, saved),
        (_saved_headless(is_saved=False), None),
        (_saved_headless(is_saved=False, tombstoned_at=AT), None),
        (None, None),
    ]:
        _Projection(monkeypatch, latest)
        assert await state_saves.headless_saved("o", "n", ("c-1", "client", "m\x00")) == found


def test_a_key_or_saver_postgres_cannot_store_has_no_head() -> None:
    assert not pg.unstorable_key(("o", "n", *KEY, "u-1"))
    assert pg.unstorable_key(("o", "n", *KEY, "u\x00"))
    assert pg.unstorable_key(("o", "n", "c-1", "client", "m\x00", "u-1"))
    assert pg.unstorable_key(("o", "n", "c-1", "client", "m" * 2600, "u-1"))


# --- the boot copy ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clickhouse_only_boot_copies_nothing(monkeypatch) -> None:
    async def sent(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a statement was sent")

    monkeypatch.setattr(pg_conversation_states, "copy_ended", sent)
    ch = RecordingCH()
    assert await saved_boot.copy_at_boot(ch) == saved_boot.Copied()
    assert ch.statements() == []


@pytest.mark.asyncio
async def test_saved_rows_past_the_boot_budget_refuse_the_boot_naming_loom_migrate(
    monkeypatch,
) -> None:
    async def not_ended() -> bool:
        return False

    async def walked(*_a: Any, **_k: Any) -> saved_boot.Copied:
        raise AssertionError("walked")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_conversation_states, "copy_ended", not_ended)
    monkeypatch.setattr(saved_boot, "walk", walked)
    many = saved_boot.SAVED_BOOT_COPY_MAX_ROWS + 1
    ch = RecordingCH().on("SELECT count() AS n", [{"n": many}])
    with pytest.raises(saved_boot.SavedCopyTooLarge, match="`loom migrate`"):
        await saved_boot.copy_at_boot(ch)


# --- the point reads ----------------------------------------------------------------------


def _head(*, user_id: str = "u-1", saved: bool = True, gone: bool = False) -> Head:
    return Head(
        org="o",
        namespace="n",
        thread_id="t",
        agent="a",
        msg_id="m",
        user_id=user_id,
        is_saved=saved,
        saved_at=AT if saved else None,
        tombstoned_at=AT if gone else None,
        summary_msg_id="",
        released=False,
        released_by=None,
        released_ts=None,
        ts=AT,
        version=1,
    )


@pytest.mark.parametrize(
    ("head", "caller", "unsaved"),
    [
        (_head(), "u-1", 0),
        (_head(), "u-2", 1),
        (_head(saved=False), "u-1", 1),
        (None, "u-1", 1),
    ],
    ids=["caller-saved", "another-user", "claim-cleared", "no-head"],
)
def test_the_head_decides_a_messages_saved_state(head, caller: str, unsaved: int) -> None:
    """The rows' own flags never read 0 under the Postgres authority, where a save leaves
    them as written: the head decides, and its saver is an owner and the message's user."""
    rows = _stored(owners=("-",), unsaved=1)
    folded = repo._with_head(rows, head, caller)
    assert folded.unsaved == unsaved
    if head is None:
        assert folded == rows.model_copy(update={"saved_at": None})
        return
    assert folded.owners == ("-", "u-1") and folded.user_id == "u-1"
    assert folded.saved_at == (AT.replace(tzinfo=None) if head.is_saved else None)


def test_a_tombstone_head_on_its_way_reads_as_tombstoned() -> None:
    folded = repo._with_head(_stored(), _head(user_id="-", saved=False, gone=True), "u-1")
    assert folded.tombstoned is True


@pytest.mark.asyncio
async def test_point_reads_skip_a_key_postgres_cannot_store(monkeypatch) -> None:
    """Such a key has no head, so no read of one is sent."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await repo.saved_message_owner("o", "n", "a", "t", "m\x00") is None


# --- statements ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_thread_shows_each_messages_saver(monkeypatch) -> None:
    """conversation.get and conversation.list show a saved '-' turn's saver as its user, as
    ClickHouse-only shows the row the save rewrote."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = Recorder()
    await repo.list_thread("o", "ns", None, "t", reach=everyone("ns"), ch=ch)
    [sql] = ch.sql
    # in a derived shadow, only on a copy the saver owns: its copies share the key's head
    own = "(NOT match(c.namespace, '^.+~derived$') OR states.state_user = c.user_id)"
    user = f"if(states.state_user NOT IN ('-', '') AND {own}, states.state_user, c.user_id)"
    assert f"SELECT c.* REPLACE ({user} AS user_id) FROM (" in sql
    assert "FROM loom.conversation_states WHERE org = {org:String}" in sql


# --- the Postgres-mode mutation inventory --------------------------------------------------

# An `ALTER TABLE … UPDATE` or an `UPDATE … SET` whose table is a conversation table or
# the variable `table`, or a text handed over as `mutation=`.
_UPDATE = re.compile(
    r"ALTER\s+TABLE\s+(?:loom\.conversation(?:s|_embeddings)\b|\{+table\}+)\s+UPDATE\b"
    r"|\bUPDATE\s+(?:loom\.conversation(?:s|_embeddings)\b|\{+table\}+)\s+SET\b"
    r"|mutation=f?\"UPDATE\b"
)
# A mutation's text with no table, `UPDATE <column> = …`, which its sender hands over
# beside the table: by keyword or by position, inline, as a member of a tuple, or as a
# module-level constant.
_MUTATION_TEXT = re.compile(r"f?\"UPDATE\s+\w+\s*=")
# Each function that sends either, and why under the Postgres authority it rewrites no
# state column of a loom.conversations row (tombstoned_at, is_saved, saved_at, user_id) and
# no loom.conversation_embeddings row.
UPDATES = {
    "server/knowledge/store/conversations.py:mark_message_saved": (
        "an embedding row takes a version row; a turn's rows are refused"
    ),
    "server/knowledge/store/conversations.py:unsave_message": (
        "an embedding row takes a version row; a turn's rows take a lightweight DELETE"
    ),
    "server/knowledge/store/conversations.py:tombstone_messages": (
        "ClickHouse-only: compaction writes tombstone heads"
    ),
    "server/knowledge/store/conversation_batches.py:<module>": (
        "ClickHouse-only: the undo writes tombstone heads"
    ),
    # Exempt: they rewrite loom.conversations' retention stamps by range, in that mode
    # alone, and the stamps hold no state.
    "server/erasure/workers/retention_backfill.py:backfill_step": "the retention stamps",
    "server/erasure/workers/retention_restamp.py:_submit": "the retention stamps",
    "server/erasure/store/retention_restamp.py:lightweight_update": "the retention stamps",
    # Other tables.
    "server/erasure/store/mutations.py:tombstone_scoped": (
        "loom.memory, and the chunk, digest, entity summary, record and shared copy tables"
    ),
    "server/erasure/store/steps_ledgers.py:scrub_kept_lines": "the task and run line tables",
    "server/erasure/store/steps_ledgers.py:blank_kept_answers": "loom.tasks",
    "server/erasure/store/steps_ledgers.py:scrub_usage_labels_by_user": (
        "loom.memory_usage_events"
    ),
    "server/erasure/store/steps_ledgers.py:delete_knowledge_reports_by_user": (
        "loom.knowledge_reports"
    ),
    "server/erasure/store/steps_ledgers.py:delete_corrections_by_user": "loom.corrections",
    "server/erasure/store/steps_ledgers.py:scrub_stewardship_by_user": "loom.stewardship_events",
    "server/erasure/store/steps_ledgers.py:scrub_decision_reviews_by_user": (
        "loom.decision_reviews"
    ),
    "server/erasure/store/steps_ledgers.py:scrub_schema_checks_by_user": (
        "loom.knowledge_schema_checks"
    ),
    "server/erasure/store/steps_ledgers.py:scrub_entity_decisions_by_user": (
        "loom.entity_decisions"
    ),
    "server/erasure/store/steps_ledgers.py:blank_source_requester_by_user": (
        "the source rule and change tables"
    ),
    "server/erasure/store/steps_living_documents.py:scrub_document_people": "loom.documents",
    "server/erasure/store/steps_memory.py:supersede_replaced_by_user": "loom.documents",
    "server/erasure/store/steps_memory.py:erase_blobs_by_user": "loom.documents",
    "server/erasure/store/steps_memory.py:stamp_blobs_erased": "loom.documents",
    "server/erasure/store/steps_memory.py:delete_change_requests_by_user": (
        "loom.memory_change_requests"
    ),
    "server/erasure/store/steps_memory.py:scrub_principals_by_user": "the memory tables",
    "server/erasure/store/steps_memory.py:scrub_events_by_user": "the agent event tables",
    "server/erasure/store/steps_memory.py:scrub_speaker_events": "the agent event tables",
    "server/erasure/store/steps_principals.py:delete_person_aliases_by_user": (
        "loom.person_aliases"
    ),
    "server/erasure/store/steps_principals.py:remove_from_frozen_groups": "loom.principal_groups",
    "server/erasure/store/steps_principals.py:forget_frozen_owner": "loom.collections",
    "server/memory/store/lifecycle.py:_tombstone_where": "the memory tables",
    "server/cli/secrets.py:_reseal_pg_table": "Postgres tables",
    "server/knowledge/store/pg_heads.py:<module>": "Postgres tables: the report and correction heads",
    "server/core/governance_replay.py:pg_update": "Postgres tables: the governance heads",
}

# A string literal's prefix and opening quote. An f-string's start token is all of it, and
# its end token is the quote alone.
_OPENING = re.compile(r"[A-Za-z]*('''|\"\"\"|'|\")")
# The end of a literal that names a mutation's table and stops before its command.
_TABLE_END = re.compile(r"ALTER\s+TABLE\s+loom\.(\w+)\s*('''|\"\"\"|'|\")$")
_CONVERSATION_TABLES = frozenset({"conversations", "conversation_embeddings"})


def _other_tables_joined(source: str) -> str:
    """`source` with a string literal joined to the literal before it where that one ends
    with `ALTER TABLE` and a table of `loom` that is no conversation table: the closing
    quote of the first and the prefix and opening quote of the second are cut, so the
    second reads as that table's command and as no mutation's text of its own. Every
    other literal stays as it is written, a literal after a conversation table or after
    a table in a replacement field included, and every line keeps its number."""
    lines = io.StringIO(source).readlines()
    cuts: list[tuple[int, int, int]] = []
    last: tokenize.TokenInfo | None = None  # the token that ends the literal before
    tail = middle = ""  # how that literal ends; the text piece just read in an f-string
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in (tokenize.NL, tokenize.COMMENT):
            continue
        if last is not None and token.type in (tokenize.STRING, tokenize.FSTRING_START):
            named = _TABLE_END.search(tail)
            if named and named.group(1) not in _CONVERSATION_TABLES:
                closing = len(named.group(2))
                opening = _OPENING.match(token.string).end()
                cuts.append((last.end[0], last.end[1] - closing, last.end[1]))
                cuts.append((token.start[0], token.start[1], token.start[1] + opening))
        if token.type == tokenize.STRING:
            last, tail = token, token.string
        elif token.type == tokenize.FSTRING_END:
            last, tail = token, middle + token.string
        else:
            last = None
        middle = token.string if token.type == tokenize.FSTRING_MIDDLE else ""
    for row, start, end in sorted(cuts, reverse=True):
        lines[row - 1] = lines[row - 1][:start] + lines[row - 1][end:]
    return "".join(lines)


def test_a_literal_after_another_tables_alter_is_that_tables_command() -> None:
    """A literal that follows `ALTER TABLE` and another table of `loom`, over a line end
    or a comment, is no mutation's text of its own. One that follows either conversation
    table, a table in a replacement field, a table whose name ends in a replacement
    field, or a comma stays a mutation's text."""
    # No space ends the `loom.conversation{rest}` literal, on purpose: the piece before
    # the field is then the last text the literal holds, and a walker that kept it past
    # the field would read `loom.conversation` as the table and join the next literal.
    source = (
        "run(\n"
        '    "ALTER TABLE loom.blacklist "  # the table\n'
        '    f"UPDATE hit_count = {n} "\n'
        "    'WHERE a = 1',\n"
        '    "ALTER TABLE loom.conversations "  # the turns\n'
        '    "UPDATE is_saved = 0",\n'
        '    "ALTER TABLE loom.conversation_embeddings "\n'
        '    "UPDATE vector = 0",\n'
        '    f"ALTER TABLE {name} " \\\n'
        '    "UPDATE saved_at = 0",\n'
        '    f"ALTER TABLE loom.{name} "\n'
        '    "UPDATE user_id = 0",\n'
        '    f"ALTER TABLE loom.conversation{rest}"\n'
        '    "UPDATE kind = 0",\n'
        "    f'''ALTER TABLE loom.tasks''' 'UPDATE answer = 0',\n"
        '    "UPDATE b = 2",\n'
        ")\n"
    )
    text = _other_tables_joined(source)
    assert text == (
        "run(\n"
        '    "ALTER TABLE loom.blacklist   # the table\n'
        '    UPDATE hit_count = {n} "\n'
        "    'WHERE a = 1',\n"
        '    "ALTER TABLE loom.conversations "  # the turns\n'
        '    "UPDATE is_saved = 0",\n'
        '    "ALTER TABLE loom.conversation_embeddings "\n'
        '    "UPDATE vector = 0",\n'
        '    f"ALTER TABLE {name} " \\\n'
        '    "UPDATE saved_at = 0",\n'
        '    f"ALTER TABLE loom.{name} "\n'
        '    "UPDATE user_id = 0",\n'
        '    f"ALTER TABLE loom.conversation{rest}"\n'
        '    "UPDATE kind = 0",\n'
        "    f'''ALTER TABLE loom.tasks UPDATE answer = 0',\n"
        '    "UPDATE b = 2",\n'
        ")\n"
    )
    assert len(text.splitlines()) == len(source.splitlines())
    assert _MUTATION_TEXT.findall(text) == [
        '"UPDATE is_saved =',
        '"UPDATE vector =',
        '"UPDATE saved_at =',
        '"UPDATE user_id =',
        '"UPDATE kind =',
        '"UPDATE b =',
    ]
    assert not _UPDATE.search(text)


def _update_senders() -> set[str]:
    """Each function whose body holds such an UPDATE or a mutation's text, or names a
    module-level constant of its file that holds a mutation's text, and each module that
    holds such an UPDATE outside its functions. A mutation's text written after a literal
    that ends with `ALTER TABLE` and another table of `loom` is that table's command
    (`_other_tables_joined`); any other mutation's text is listed, whatever its table.

    The scan reads a literal that holds such an UPDATE's head whole, from `ALTER TABLE`
    or `UPDATE` to the `UPDATE` or `SET` after the table, and a double-quoted text that
    opens with `UPDATE` right after `mutation=`, or with `UPDATE <column> =`, which is
    how it reads a statement split right before the `UPDATE` of an `ALTER`. Among what it
    does not read: a text a helper builds (`_acts_scrub` in
    server/erasure/store/steps_memory.py); a constant imported from another module; in a
    class method, a constant's name, or a mutation's text that no `mutation=` precedes; a
    mutation's text whose first column is interpolated, unless `mutation=` precedes it; a
    statement written as one text whose table is a variable not named `table`; a
    conversation statement whose head is split anywhere but right before the `UPDATE` of
    an `ALTER` (after `ALTER TABLE`, inside the table's name, between the `UPDATE` of an
    `UPDATE … SET` and its table, or between that table and `SET`); and a mutation's text
    in single quotes, or one whose `UPDATE` does not follow its quote at once."""
    found = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        source = path.read_text()
        if "UPDATE" not in source:
            continue
        text = _other_tables_joined(source)
        if not _UPDATE.search(text) and not _MUTATION_TEXT.search(text):
            continue
        name = str(path.relative_to(ROOT))
        lines = text.splitlines(keepends=True)
        tree = ast.parse(source)
        constants = [
            target.id
            for node in tree.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            and _MUTATION_TEXT.search("".join(lines[node.lineno - 1 : node.end_lineno]))
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name)
        ]
        named = [rf"\b{constant}\b" for constant in constants]
        sends = re.compile("|".join([_UPDATE.pattern, _MUTATION_TEXT.pattern, *named]))
        rest = set(range(len(lines)))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = range(node.lineno - 1, node.end_lineno or node.lineno)
                rest -= set(body)
                if sends.search("".join(lines[i] for i in body)):
                    found.add(f"{name}:{node.name}")
        if _UPDATE.search("".join(lines[i] for i in sorted(rest))):
            found.add(f"{name}:<module>")
    return found


def test_every_update_that_can_reach_a_conversation_table_is_classified() -> None:
    assert _update_senders() == set(UPDATES)


_STATE_MUTATION = re.compile(
    r"ALTER\s+TABLE\s+(?:loom\.conversations|loom\.conversation_embeddings)\b[^;]*?\bUPDATE\b"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("table", repo.SAVED_MESSAGE_TABLES)
async def test_no_save_or_unsave_mutates_a_conversation_row(monkeypatch, table: str) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ch = Recorder()
    args = ("o", "n", "a", "t", "m")
    if table == "loom.conversation_embeddings":
        await repo.mark_message_saved(table, *args, user_id="u", ch=ch)
    else:
        # a save claims the turn's head instead (`state_saves.claim`)
        with pytest.raises(ValueError):
            await repo.mark_message_saved(table, *args, user_id="u", ch=ch)
    for remove in (False, True):
        await repo.unsave_message(table, *args, user_id="u", remove=remove, when=AT, ch=ch)
    assert ch.sql and not [s for s in ch.sql if _STATE_MUTATION.search(s)]
    if table == "loom.conversations":
        # the removing unsave deletes the rows the claim covered
        [delete] = ch.sql
        assert "DELETE FROM loom.conversations" in delete
        assert "user_id IN ('-', '', {uid:String})" in delete
