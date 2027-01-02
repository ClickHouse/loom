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


async def test_backfill_embedding_repos_scopes_label_set_and_excluded_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import ErasureUnfinished
    from server.knowledge.store import erasure_hold

    queried: list[tuple[str, dict[str, Any]]] = []
    executed: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    held_checks: list[tuple[str, str, tuple[str, ...]]] = []

    class _ExecCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[dict[str, Any]]:
            queried.append((sql, dict(params or {})))
            return [
                {"org": "ok-org", "namespace": "ns-held", "thread_id": "t1", "h": 1},
                {"org": "ok-org", "namespace": "ns-held", "thread_id": "t2", "h": 2},
                {"org": "ok-org", "namespace": "ns-mix", "thread_id": "t-held", "h": 3},
                {"org": "ok-org", "namespace": "ns-mix", "thread_id": "t-ok", "h": 4},
            ]

        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
            executed.append((sql, dict(params or {}), dict(kw)))
            return 1

    async def fake_hold(
        org: str,
        namespace: str,
        *,
        what: str,
        sessions: tuple[str, ...] = (),
        ch: Any = None,
    ) -> None:
        held_checks.append((org, namespace, tuple(sessions)))
        if namespace == "ns-held":
            raise ErasureUnfinished("held", whole_namespace=True)
        if sessions == ("t-held",):
            raise ErasureUnfinished("held", whole_namespace=False)

    monkeypatch.setattr(erasure_hold, "hold", fake_hold)
    since = datetime(2026, 6, 1, 0, 0)
    written = await conversation_repo.backfill_embedding_repos(
        since=since,
        exclude_orgs=("suspended-org",),
        ch=_ExecCH(),  # type: ignore[arg-type]
    )
    assert written == 1
    assert len(queried) == 1
    q_sql, q_params = queried[0]
    assert "e.label_set_id = c.label_set_id" in q_sql
    assert "e.org NOT IN {excluded:Array(String)}" in q_sql
    assert "ORDER BY h, e.org, e.namespace, e.thread_id" in q_sql
    assert q_params["since"] == since
    assert q_params["limit"] == 500
    assert q_params["excluded"] == ["suspended-org"]
    assert isinstance(q_params["seed"], int)
    # Whole-namespace hold skips t2 without a second ledger check; session hold keeps t-ok.
    assert held_checks == [
        ("ok-org", "ns-held", ("t1",)),
        ("ok-org", "ns-mix", ("t-held",)),
        ("ok-org", "ns-mix", ("t-ok",)),
    ]
    assert len(executed) == 1
    sql, params, kw = executed[0]
    assert "e.label_set_id = c.label_set_id" in sql
    assert "e.repo = ''" in sql
    assert "e.embedding_dim > 0" in sql
    normalized_sql = " ".join(sql.split())
    assert (
        "(e.org, e.namespace, e.thread_id) IN {eligible:Array(Tuple(String, String, String))}"
        in normalized_sql
    )
    assert params == {"since": since, "eligible": [("ok-org", "ns-mix", "t-ok")]}
    assert kw.get("dedup") is False
    assert not kw.get("form_params")


async def test_backfill_embedding_repos_skips_write_when_no_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import erasure_hold

    class _EmptyCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[dict[str, Any]]:
            return []

        async def execute(self, *args: Any, **kwargs: Any) -> int:
            raise AssertionError("execute must not run when no candidates exist")

    async def fail_hold(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("erasure_hold must not run when no candidates exist")

    monkeypatch.setattr(erasure_hold, "hold", fail_hold)
    status: dict[str, bool] = {}
    assert (
        await conversation_repo.backfill_embedding_repos(
            since=datetime(2026, 6, 1, 0, 0),
            exclude_orgs=("suspended-org",),
            status=status,
            ch=_EmptyCH(),  # type: ignore[arg-type]
        )
        == 0
    )
    # Excluded orgs mean the window is clean only for admitted orgs, never globally complete.
    assert status == {"admitted_complete": True, "complete": False}


async def test_backfill_embedding_repos_pages_past_held_namespaces_beyond_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import ErasureUnfinished
    from server.knowledge.store import erasure_hold

    ordered = [
        {"org": "o", "namespace": "ns-held-1", "thread_id": "t1", "h": 10},
        {"org": "o", "namespace": "ns-held-2", "thread_id": "t2", "h": 20},
        {"org": "o", "namespace": "ns-mix", "thread_id": "t-sess-held", "h": 25},
        {"org": "o", "namespace": "ns-ok", "thread_id": "t-ok", "h": 30},
    ]
    calls: list[dict[str, Any]] = []
    executed: list[dict[str, Any]] = []

    class _PagedCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[dict[str, Any]]:
            p = dict(params or {})
            calls.append(p)
            after = (
                (p["after_h"], p["after_org"], p["after_ns"], p["after_tid"])
                if "after_h" in p
                else None
            )
            held = set(map(tuple, p.get("held_ns", ())))
            rows = [
                r
                for r in ordered
                if (r["org"], r["namespace"]) not in held
                and (after is None or (r["h"], r["org"], r["namespace"], r["thread_id"]) > after)
            ]
            return rows[: p["limit"]]

        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
            executed.append(dict(params or {}))
            return 1

    async def fake_hold(
        org: str,
        namespace: str,
        *,
        what: str,
        sessions: tuple[str, ...] = (),
        ch: Any = None,
    ) -> None:
        if namespace.startswith("ns-held-"):
            raise ErasureUnfinished("held", whole_namespace=True)
        if sessions == ("t-sess-held",):
            raise ErasureUnfinished("held", whole_namespace=False)

    monkeypatch.setattr(erasure_hold, "hold", fake_hold)
    written = await conversation_repo.backfill_embedding_repos(
        since=datetime(2026, 6, 1, 0, 0),
        limit=1,
        ch=_PagedCH(),  # type: ignore[arg-type]
    )
    assert written == 1
    assert len(calls) == 4
    assert "after_h" not in calls[0]
    assert calls[1]["held_ns"] == [("o", "ns-held-1")]
    assert calls[2]["held_ns"] == [("o", "ns-held-1"), ("o", "ns-held-2")]
    assert calls[3]["after_tid"] == "t-sess-held"
    assert executed[0]["eligible"] == [("o", "ns-ok", "t-ok")]


async def test_backfill_embedding_repos_chunks_long_multibyte_thread_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch_params import FIELD_BYTES, url_width
    from server.knowledge.store import erasure_hold

    # 500 distinct valid 254-char multibyte thread IDs (250 copies of '測' + 4-digit suffix).
    cjk_rows = [
        {"org": "o", "namespace": "n", "thread_id": ("測" * 250) + f"{i:04d}", "h": i}
        for i in range(500)
    ]
    executed: list[tuple[dict[str, Any], dict[str, Any]]] = []

    class _ChunkCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[dict[str, Any]]:
            return cjk_rows

        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
            p = dict(params or {})
            executed.append((p, dict(kw)))
            return len(p["eligible"])

    async def allow_all(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(erasure_hold, "hold", allow_all)
    status: dict[str, bool] = {}
    written = await conversation_repo.backfill_embedding_repos(
        since=datetime(2026, 6, 1, 0, 0),
        status=status,
        ch=_ChunkCH(),  # type: ignore[arg-type]
    )
    assert written == 500
    assert status["complete"] is False
    assert len(executed) > 1
    seen: list[tuple[str, str, str]] = []
    for params, kw in executed:
        assert kw.get("dedup") is False
        assert not kw.get("form_params")
        part = params["eligible"]
        assert 2 + sum(url_width(item) for item in part) <= FIELD_BYTES
        seen.extend(part)
    assert len(seen) == 500
    assert len(set(seen)) == 500


async def test_backfill_embedding_repos_keeps_approved_scopes_when_deadline_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_mod

    from server.knowledge.store import erasure_hold

    clock = {"now": 100.0}
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock["now"])
    held_calls: list[tuple[str, ...]] = []
    executed: list[list[tuple[str, str, str]]] = []

    class _SlowHoldCH:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[dict[str, Any]]:
            return [
                {"org": "o", "namespace": "n", "thread_id": "t1", "h": 1},
                {"org": "o", "namespace": "n", "thread_id": "t2", "h": 2},
            ]

        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
            eligible = list((params or {})["eligible"])
            executed.append(eligible)
            return len(eligible)

    async def slow_hold(
        org: str,
        namespace: str,
        *,
        what: str,
        sessions: tuple[str, ...] = (),
        ch: Any = None,
    ) -> None:
        held_calls.append(tuple(sessions))
        # Deadline expires during the first hold check after approving t1.
        clock["now"] = 105.0

    monkeypatch.setattr(erasure_hold, "hold", slow_hold)
    status: dict[str, bool] = {}
    written = await conversation_repo.backfill_embedding_repos(
        since=datetime(2026, 6, 1, 0, 0),
        max_execution_time=1,
        status=status,
        ch=_SlowHoldCH(),  # type: ignore[arg-type]
    )
    assert held_calls == [("t1",)]
    assert executed == [[("o", "n", "t1")]]
    assert written == 1
    assert status["complete"] is False
