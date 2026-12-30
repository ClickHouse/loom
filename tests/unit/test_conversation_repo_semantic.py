"""Repository scoping on `conversation_embeddings` and `conversation_search.vector_search`."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, cast

import pytest

from server.core.vectors.index import class_index
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_conversations import ConversationAppendOutput
from server.knowledge.app import conversation_search
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain.conversations import repo_of_metadata
from server.knowledge.store import conversations as conversation_repo
from server.memory.app import after_write
from tests.unit.session_reach_fakes import everyone


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"repo": "acme/loom"}', "acme/loom"),
        ('{"repo": "repo-1", "other": 1}', "repo-1"),
        ('{"repo": ""}', ""),
        ('{"other": "x"}', ""),
        ("{}", ""),
        ("", ""),
        (None, ""),
        ("not-json", ""),
        ("[]", ""),
        ('{"repo": 123}', ""),
        ('{"repo": true}', ""),
        ('{"repo": null}', ""),
        ('{"repo": ["a"]}', ""),
        ('{"repo": "acme/loom", "x": NaN}', ""),
    ],
)
def test_repo_of_metadata_matches_clickhouse_json_extract_string(
    raw: object, expected: str
) -> None:
    assert repo_of_metadata(raw) == expected


class _CaptureCH:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sql.append(sql)
        self.params.append(dict(params or {}))
        return []


def _query(repo: str | None) -> conversation_search.ConversationVectorQuery:
    return conversation_search.ConversationVectorQuery(
        org="o",
        namespace="n",
        agent="a",
        embedding_model="m",
        query_vec=[0.1, 0.2],
        top_k=5,
        scope=WHOLE_NAMESPACE,
        reach=everyone("n"),
        repo=repo,
    )


async def test_vector_search_filters_repo_and_marks_query_narrowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    async def fake_nearest(
        table: str,
        org: str,
        namespace: str,
        *,
        run: Any,
        filtered: bool,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        captured.append({"table": table, "filtered": filtered})
        return cast(list[dict[str, Any]], await run(None, 5, codes=False))

    monkeypatch.setattr(class_index, "nearest", fake_nearest)

    ch = _CaptureCH()
    await conversation_search.vector_search(_query("repo-alpha"), ch=ch)  # type: ignore[arg-type]
    assert captured == [{"table": "conversation_embeddings", "filtered": True}]
    assert "repo = {repo:String}" in ch.sql[0]
    assert ch.params[0]["repo"] == "repo-alpha"

    captured.clear()
    ch_all = _CaptureCH()
    await conversation_search.vector_search(_query(None), ch=ch_all)  # type: ignore[arg-type]
    assert captured == [{"table": "conversation_embeddings", "filtered": False}]
    assert "repo = {repo:String}" not in ch_all.sql[0]
    assert "repo" not in ch_all.params[0]


async def test_embed_after_answer_preserves_repo_and_drops_other_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[Any] = []

    def fake_schedule(coro: Any, *, name: str) -> Any:
        coro.close()
        return None

    monkeypatch.setattr(after_write, "schedule", fake_schedule)
    monkeypatch.setattr(conversations_app, "_joinable", {})
    monkeypatch.setattr(conversations_app, "_live", set())
    orig_thread_queue = conversations_app._ThreadQueue

    def capture_queue(turns: list[Any]) -> Any:
        queued.extend(turns)
        return orig_thread_queue(turns)

    monkeypatch.setattr(conversations_app, "_ThreadQueue", capture_queue)

    msg = conversation_repo.MessageInsert(
        org="o",
        namespace="n",
        agent="a",
        thread_id="t1",
        msg_id="m1",
        role="user",
        content="hello world",
        metadata=json.dumps({"repo": "acme/loom", "large": "x" * 500}),
        ts=datetime(2026, 6, 1, 12, 0),
        writer="agent:a",
    )
    assert conversations_app._embed_after_answer(object(), msg) is True
    assert len(queued) == 1
    assert json.loads(queued[0].row.metadata) == {"repo": "acme/loom"}


async def test_store_embedding_stamps_repo_from_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted: list[dict[str, Any]] = []

    async def fake_insert(row: dict[str, Any]) -> None:
        inserted.append(row)

    async def fake_tombstone(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(conversation_repo, "insert_embedding", fake_insert)
    monkeypatch.setattr(conversation_repo, "tombstone_embedding_if_message_gone", fake_tombstone)

    msg = conversation_repo.MessageInsert(
        org="o",
        namespace="n",
        agent="a",
        thread_id="t1",
        msg_id="m1",
        role="user",
        content="hello",
        metadata=json.dumps({"repo": "acme/loom"}),
        ts=datetime(2026, 6, 1, 12, 0),
        writer="agent:a",
    )
    embedded = conversations_app.EmbeddedTurn("hello", [0.1, 0.2], 2, "m", "")
    await conversations_app._store_embedding(msg, embedded)
    assert inserted[0]["repo"] == "acme/loom"

    msg_empty = msg.model_copy(update={"msg_id": "m2", "metadata": "{}"})
    await conversations_app._store_embedding(msg_empty, embedded)
    assert inserted[1]["repo"] == ""


async def test_embed_and_store_preserves_stored_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_rows: list[Any] = []

    async def fake_embed(*args: Any, **kwargs: Any) -> conversations_app.EmbeddedTurn:
        return conversations_app.EmbeddedTurn("hello", [0.1, 0.2], 2, "m", "")

    async def fake_store_turn(repo: Any, msg_row: Any, embedded: Any) -> Any:
        seen_rows.append(msg_row)
        return conversations_app._Stored(
            reply=ConversationAppendOutput(msg_id=msg_row.msg_id, ts=msg_row.ts, indexed=True),
            wrote=True,
        )

    monkeypatch.setattr(conversations_app, "_embed_turn", fake_embed)
    monkeypatch.setattr(conversations_app, "_store_turn_embedding", fake_store_turn)

    stored = conversation_repo.StoredMessage(
        role="user",
        content="hello",
        user_id="-",
        run_id="-",
        ts=datetime(2026, 6, 1, 12, 0),
        owners=("-",),
        tombstoned=False,
        unsaved=0,
        writer="agent:a",
        repo="acme/loom",
    )
    key = conversations_app.TurnKey("o", "n", "a", "t1", "m1")
    await conversations_app._embed_and_store(conversation_repo, key, stored)
    assert len(seen_rows) == 1
    assert repo_of_metadata(seen_rows[0].metadata) == "acme/loom"


async def test_backfill_embedding_repos_scopes_label_set_and_excluded_orgs() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _ExecCH:
        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
            executed.append((sql, dict(params or {})))
            return 2

    since = datetime(2026, 6, 1, 0, 0)
    written = await conversation_repo.backfill_embedding_repos(
        since=since,
        exclude_orgs=("suspended-org",),
        ch=_ExecCH(),  # type: ignore[arg-type]
    )
    assert written == 2
    assert len(executed) == 1
    sql, params = executed[0]
    assert "e.label_set_id = c.label_set_id" in sql
    assert "e.repo = ''" in sql
    assert "e.embedding_dim > 0" in sql
    assert "e.org NOT IN {excluded:Array(String)}" in sql
    assert params == {"since": since, "excluded": ["suspended-org"]}
