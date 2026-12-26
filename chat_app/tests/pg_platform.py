"""A platform held in Postgres tables, so replicas in separate processes share it.

`fake_messages` holds the questions, `fake_posts` every post with its metadata's part,
deleted ones kept and flagged, `fake_marks` the marks on the questions, and `fake_holds`
the turns whose post never returns: the post is committed, then the call blocks, as a
replica killed between posting and recording would leave it. Every conversation is a
direct one, which shows no session status. It delivers no events; the test writes the
turns.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import asyncpg
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    FoundPost,
    MessageRef,
    Person,
    PlatformError,
    PlatformEvent,
    Posted,
    SessionState,
    Target,
    ThreadMessage,
    ThreadRef,
)
from loom_chat_app.adapters.testing import (
    DIRECT,
    LIMITS,
    member,
    message,
    plain_mentions,
    render,
)
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.renderer import ir

NAME = "pg"
SCHEMA = """
CREATE TABLE IF NOT EXISTS fake_messages (message_key text PRIMARY KEY, text text NOT NULL);
CREATE TABLE IF NOT EXISTS fake_posts (
    id bigserial PRIMARY KEY,
    turn_id text NOT NULL,
    conversation text NOT NULL,
    thread_key text NOT NULL,
    message_key text NOT NULL,
    part text NOT NULL,
    text text NOT NULL,
    deleted boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS fake_marks (
    message_key text NOT NULL,
    mark text NOT NULL,
    PRIMARY KEY (message_key, mark)
);
CREATE TABLE IF NOT EXISTS fake_holds (turn_id text PRIMARY KEY);
"""


class PgPlatform:
    name = NAME
    limits = LIMITS
    SETTLED: ClassVar[frozenset[str]] = frozenset({"no_post", "no_mark"})
    GONE: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._opening = asyncio.Lock()  # turns in flight share one pool

    async def _conn(self) -> asyncpg.Pool:
        async with self._opening:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=8)
        return self._pool

    def scopes_used(self) -> frozenset[str]:
        return frozenset()

    async def granted_scopes(self) -> frozenset[str]:
        return frozenset()

    def down_for(self) -> float:
        return 0.0

    async def events(self) -> AsyncIterator[PlatformEvent]:
        await asyncio.Future()  # never: no event arrives
        for event in ():
            yield event

    async def ack(self, event: PlatformEvent) -> None:
        return None

    async def message(self, ref: MessageRef) -> ThreadMessage | None:
        pool = await self._conn()
        text = await pool.fetchval("SELECT text FROM fake_messages WHERE message_key = $1", ref.key)
        return None if text is None else message(ref, "", text, datetime.now(UTC))

    async def thread(self, ref: ThreadRef, *, before: datetime, keep: int) -> list[ThreadMessage]:
        return []  # questions are at the top of their conversation

    async def count_since(
        self, conversation: str, thread_key: str, after: datetime, *, limit: int
    ) -> tuple[int, bool]:
        return 0, False

    async def permalink(self, ref: MessageRef, thread_key: str = "") -> str:
        return f"https://chat.example.com/{ref.conversation}/{ref.key}"

    async def person(self, user_id: str) -> Person:
        return member(user_id)

    async def conversation(self, ref: ConversationRef) -> ConversationInfo:
        return DIRECT

    async def post_private(self, target: Target, user_id: str, payload: ir.Rendered) -> None:
        raise NotImplementedError("a direct conversation takes no private post")

    async def mark(self, ref: MessageRef, mark: str) -> None:
        pool = await self._conn()
        await pool.execute(
            "INSERT INTO fake_marks (message_key, mark) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            ref.key,
            mark,
        )

    async def unmark(self, ref: MessageRef, mark: str) -> None:
        pool = await self._conn()
        done = await pool.execute(
            "DELETE FROM fake_marks WHERE message_key = $1 AND mark = $2", ref.key, mark
        )
        if done == "DELETE 0":
            raise PlatformError("no_mark", retryable=False)

    async def update(self, posted: Posted, payload: ir.Rendered) -> None:
        pool = await self._conn()
        await pool.execute(
            "UPDATE fake_posts SET text = $2 WHERE message_key = $1 AND NOT deleted",
            posted.key,
            payload.text,
        )

    async def delete(self, posted: Posted) -> None:
        pool = await self._conn()
        done = await pool.execute(
            "UPDATE fake_posts SET deleted = true WHERE message_key = $1 AND NOT deleted",
            posted.key,
        )
        if done == "UPDATE 0":
            raise PlatformError("no_post", retryable=False)

    def status_in(self, kind: ConversationKind) -> bool:
        return False

    async def set_status(
        self, ref: ThreadRef, state: SessionState, *, title: str = "", initiator: str = ""
    ) -> None:
        raise NotImplementedError("a direct conversation here shows no session status")

    def render(self, doc: ir.Document) -> ir.Payload:
        return render(doc)

    async def plain_mentions(self, text: str) -> str:
        return plain_mentions(text)

    async def post(
        self, target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        pool = await self._conn()
        row = await pool.fetchrow(
            "WITH next AS (SELECT nextval('fake_posts_id_seq') AS id) "
            "INSERT INTO fake_posts "
            "(id, turn_id, conversation, thread_key, message_key, part, text) "
            "SELECT id, $1, $2, $3, 'post-' || id, $4, $5 FROM next "
            "RETURNING message_key, EXISTS (SELECT 1 FROM fake_holds WHERE turn_id = $1) AS held",
            metadata["turn_id"],
            target.conversation,
            target.thread_key,
            metadata["part"],
            payload.text,
        )
        if row["held"]:
            await asyncio.Future()  # committed, and the call never returns
        return Posted(target.conversation, row["message_key"])

    async def find_post(self, target: Target, turn_id: str) -> list[FoundPost]:
        pool = await self._conn()
        rows = await pool.fetch(
            "SELECT message_key FROM fake_posts WHERE turn_id = $1 AND conversation = $2 "
            "AND part = 'answer' AND NOT deleted ORDER BY id",
            turn_id,
            target.conversation,
        )
        return [FoundPost(Posted(target.conversation, row["message_key"])) for row in rows]


__all__ = ["LIMITS", "NAME", "PgPlatform", "factory", "render"]


def factory(cfg: ChatAppConfig) -> PgPlatform:
    """The DSN, with the test's schema, is the file `platform.credential_files.dsn`."""
    return PgPlatform(Path(cfg.platform.credential_files["dsn"]).read_text().strip())
