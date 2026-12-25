"""Unit tests for working_memory.compact and working_memory.append(on_overflow='compact')."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.core import lease_writes
from server.memory.api.models_context_offload import ContextFetchInput
from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryCompactInput,
)
from server.memory.app import context_offload, private_echo
from server.memory.app import working_memory as wm_handlers
from server.memory.domain.labels import LabelSet
from server.memory.store import pg_working_memory

UNLABELLED = LabelSet((), (), "person", "person")


class StubCH:
    """In-memory ClickHouse stub for both `loom.working_memory` and `loom.context_blobs`."""

    def __init__(self) -> None:
        self.block_rows: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.blobs: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.events: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        if "{names:Array(String)}" in sql:
            self.events.append("wm_read")
            return self.block_rows.pop(0) if len(self.block_rows) > 1 else (self.block_rows[0] if self.block_rows else [])
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        params = params or {}
        if "loom.context_blobs" in sql:
            key = (params["org"], params["ns"], params["key"])
            return self.blobs.get(key)
        return None

    async def insert(self, table: str, rows: list[dict[str, Any]]):
        self.insert_calls.append((table, rows))
        if table == "loom.context_blobs":
            self.events.append("offload_insert")
            for r in rows:
                self.blobs[(r["org"], r["namespace"], r["blob_key"])] = dict(r)
        elif table == "loom.working_memory":
            self.events.append("wm_insert")


def _patch_ch(monkeypatch: pytest.MonkeyPatch, ch: StubCH) -> None:
    monkeypatch.setattr(wm_handlers, "get_client", lambda: ch)
    monkeypatch.setattr(context_offload, "get_client", lambda: ch)


def _ident(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "agent-a",
        "user_id": "u",
        "session_id": "s",
        "run_id": "r",
        "block_key": "scratchpad",
    }
    data.update(overrides)
    return data


def _head_row(content: str, *, char_limit: int = 500, version: int = 10, namespace: str = "n", **extra: Any) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "block_key": "scratchpad",
        "content": content,
        "char_limit": char_limit,
        "version": version,
        "updated_at": None,
        **extra,
    }


# ── Input validation ─────────────────────────────────────────────────────────


def test_compact_input_requires_exactly_one_selector() -> None:
    with pytest.raises(PydanticValidationError, match="exactly one"):
        WorkingMemoryCompactInput(**_ident())

    with pytest.raises(PydanticValidationError, match="exactly one"):
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=10, keep_tail_chars=50)

    with pytest.raises(PydanticValidationError, match="exactly one"):
        WorkingMemoryCompactInput(**_ident(), target_text="abc", keep_tail_chars=50)


# ── working_memory.compact modes ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compact_replace_prefix_chars_and_fetch_roundtrip(monkeypatch) -> None:
    ch = StubCH()
    prefix = "step 1: inspected auth.py\nstep 2: found race condition\n"
    tail = "step 3: active hypothesis"
    ch.block_rows.append([_head_row(prefix + tail, char_limit=600)])
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(),
            replace_prefix_chars=len(prefix),
            summary="steps 1-2 findings",
            ttl_seconds=3600,
        ),
        label=UNLABELLED,
    )

    assert out.archived_chars == len(prefix)
    assert out.archived_blob_key.startswith("blob/")
    assert out.archived_blob_key in out.pointer
    assert "steps 1-2 findings" in out.pointer
    assert out.value_length <= 600
    assert out.fill_ratio == round(out.value_length / 600, 3)

    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert len(wm_rows) == 1
    assert wm_rows[0]["content"] == f"{out.pointer}\n{tail}"

    # Exact lossless recovery via context.fetch
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(**{k: v for k, v in _ident().items() if k != "block_key"}, blob_key=out.archived_blob_key)
    )
    assert fetched.found is True
    assert fetched.content == prefix
    assert fetched.summary == "steps 1-2 findings"


@pytest.mark.asyncio
async def test_compact_target_text_replaces_exact_slice(monkeypatch) -> None:
    ch = StubCH()
    target = "Traceback (most recent call last):\n  File 'a.py', line 9\nValueError: boom"
    full = f"Goal: fix parser\n{target}\nNext: add test"
    ch.block_rows.append([_head_row(full, char_limit=600)])
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), target_text=target, summary="parser traceback"),
        label=UNLABELLED,
    )

    assert out.archived_chars == len(target)
    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert wm_rows[0]["content"] == f"Goal: fix parser\n{out.pointer}\nNext: add test"

    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(**{k: v for k, v in _ident().items() if k != "block_key"}, blob_key=out.archived_blob_key)
    )
    assert fetched.found is True
    assert fetched.content == target


@pytest.mark.asyncio
async def test_compact_keep_tail_chars_respects_newline_boundary(monkeypatch) -> None:
    ch = StubCH()
    content = "line-1 older note\nline-2 older note\nline-3 middle note\nline-4 recent note"
    ch.block_rows.append([_head_row(content, char_limit=600)])
    _patch_ch(monkeypatch, ch)

    # keep_tail_chars=25 falls inside line-3, so cut snaps forward to start of line-4.
    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), keep_tail_chars=25, summary="lines 1-3"),
        label=UNLABELLED,
    )

    expected_archived = "line-1 older note\nline-2 older note\nline-3 middle note\n"
    assert out.archived_chars == len(expected_archived)
    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert wm_rows[0]["content"] == f"{out.pointer}\nline-4 recent note"


@pytest.mark.asyncio
async def test_compact_keep_tail_chars_noop_when_already_within_budget(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("short note", char_limit=500, version=42)])
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), keep_tail_chars=100),
        label=UNLABELLED,
    )

    assert out.version == 42
    assert out.archived_chars == 0
    assert out.archived_blob_key == ""
    assert out.pointer == ""
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_compact_missing_block_and_missing_target_and_empty_block(monkeypatch) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)

    # Missing block -> 404
    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=10),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "WORKING_MEMORY_BLOCK_NOT_FOUND"
    assert ch.insert_calls == []

    # Missing target_text -> 422 SUBSTRING_NOT_FOUND
    ch.block_rows.append([_head_row("hello world")])
    with pytest.raises(HTTPException) as exc2:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), target_text="absent"),
            label=UNLABELLED,
        )
    assert exc2.value.status_code == 422
    assert exc2.value.detail["code"] == "SUBSTRING_NOT_FOUND"
    assert ch.insert_calls == []

    # Empty block with replace_prefix_chars -> 422 WORKING_MEMORY_EMPTY
    ch.block_rows = [[_head_row("")]]
    with pytest.raises(HTTPException) as exc3:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=5),
            label=UNLABELLED,
        )
    assert exc3.value.status_code == 422
    assert exc3.value.detail["code"] == "WORKING_MEMORY_EMPTY"
    assert ch.insert_calls == []


# ── Lease atomicity, private-echo stripping, size-limit precheck ─────────────


@pytest.mark.asyncio
async def test_compact_offloads_outside_lease_and_commits_under_lease(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("a" * 300, char_limit=500)])
    _patch_ch(monkeypatch, ch)

    @asynccontextmanager
    async def recording_lease(*args: Any, **kwargs: Any):
        ch.events.append("lease_enter")
        try:
            yield lambda _u: None
        finally:
            ch.events.append("lease_exit")

    monkeypatch.setattr(lease_writes, "fenced_many", recording_lease)

    await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=250, summary="archived"),
        label=UNLABELLED,
    )

    assert ch.events == [
        "lease_enter",
        "wm_read",
        "lease_exit",
        "offload_insert",
        "lease_enter",
        "wm_read",
        "wm_insert",
        "lease_exit",
    ]


@pytest.mark.asyncio
async def test_compact_strips_private_echo_from_summary(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("public line 1\npublic line 2\npublic line 3", char_limit=600)])
    _patch_ch(monkeypatch, ch)

    async def fake_unechoed(org: str, ns: str, text: str) -> str:
        return text.replace("SECRET_TOKEN", "[redacted]")

    monkeypatch.setattr(private_echo, "unechoed", fake_unechoed)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(),
            replace_prefix_chars=14,
            summary="notes with SECRET_TOKEN inside",
        ),
        label=UNLABELLED,
    )

    assert "SECRET_TOKEN" not in out.pointer
    assert "[redacted]" in out.pointer


@pytest.mark.asyncio
async def test_compact_rejects_oversized_pointer_before_offload(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("a" * 80, char_limit=100)])
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(
                **_ident(),
                replace_prefix_chars=50,
                summary="s" * 200,
            ),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    assert ch.insert_calls == []


# ── working_memory.append with on_overflow ───────────────────────────────────


@pytest.mark.asyncio
async def test_append_default_on_overflow_remains_error(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("x" * 90, char_limit=100)])
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_ident(), addition="y" * 20),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_append_on_overflow_compact_archives_prefix_and_appends(monkeypatch) -> None:
    ch = StubCH()
    lines = [f"entry-{i:02d}: details about step {i}" for i in range(1, 16)]
    existing = "\n".join(lines)
    char_limit = len(existing) + 10  # room for existing, but not + new addition
    addition = "entry-16: final diagnosis and patch plan"
    ch.block_rows.append([_head_row(existing, char_limit=char_limit)])
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(
            **_ident(),
            addition=addition,
            on_overflow="compact",
            compact_summary="entries 1-N",
            ttl_seconds=7200,
        ),
        label=UNLABELLED,
    )

    assert out.value_length <= char_limit
    assert out.archived_blob_key is not None and out.archived_blob_key.startswith("blob/")
    assert out.archived_chars > 0
    assert out.pointer is not None and "entries 1-N" in out.pointer

    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    new_content = wm_rows[0]["content"]
    assert new_content.startswith(out.pointer)
    assert new_content.endswith(addition)
    assert len(new_content) <= char_limit

    # Verify exact displaced prefix is recoverable via context.fetch
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"},
            blob_key=out.archived_blob_key,
        )
    )
    assert fetched.found is True
    assert existing.startswith(fetched.content)
    assert len(fetched.content) == out.archived_chars
    # Cut respected newline boundary
    assert fetched.content.endswith("\n") or fetched.content == existing


@pytest.mark.asyncio
async def test_append_on_overflow_compact_noop_when_within_limit(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("one", char_limit=500)])
    _patch_ch(monkeypatch, ch)

    out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(**_ident(), addition="two", on_overflow="compact"),
        label=UNLABELLED,
    )

    assert out.archived_blob_key is None
    assert out.archived_chars == 0
    assert out.pointer is None
    assert [tbl for tbl, _ in ch.insert_calls] == ["loom.working_memory"]


@pytest.mark.asyncio
async def test_append_on_overflow_compact_rejects_when_even_full_archive_cannot_fit(
    monkeypatch,
) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("old", char_limit=100)])
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_ident(), addition="z" * 99, on_overflow="compact"),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    assert ch.insert_calls == []


# ── Postgres authority async decide support ──────────────────────────────────


@pytest.mark.asyncio
async def test_compact_works_under_postgres_authority(monkeypatch) -> None:
    from server.memory.app import offload_heads

    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: True)

    stored_rows: list[dict[str, Any]] = []
    offloaded: list[dict[str, Any]] = []
    in_tx = False
    offload_saw_tx: list[bool] = []

    async def fake_offload(identity, **kwargs: Any) -> None:
        offload_saw_tx.append(in_tx)
        offloaded.append({"identity": identity, **kwargs})

    async def fake_pg_write(identity, block_key, decide, *, actor=""):
        nonlocal in_tx
        in_tx = True
        try:
            rows = [_head_row("part1\npart2\npart3", char_limit=500, version=5)]
            decided = decide(rows)
            if decided.row is not None:
                stored_rows.append(decided.row)
            return decided
        finally:
            in_tx = False

    monkeypatch.setattr(offload_heads, "offload", fake_offload)
    monkeypatch.setattr(pg_working_memory, "write", fake_pg_write)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=6, summary="part 1"),
        label=UNLABELLED,
    )

    assert out.archived_chars == 6
    assert offload_saw_tx == [False]
    assert len(offloaded) == 1
    assert offloaded[0]["text"] == "part1\n"
    assert offloaded[0]["blob_key"] == out.archived_blob_key
    assert len(stored_rows) == 1
    assert stored_rows[0]["content"] == f"{out.pointer}\npart2\npart3"


@pytest.mark.asyncio
async def test_compact_retries_when_block_changes_between_offload_and_commit(monkeypatch) -> None:
    from server.memory.app import offload_heads

    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: True)

    heads = [
        [_head_row("old1\nold2\nkeep", char_limit=500, version=5)],
        [_head_row("new1\nold2\nkeep", char_limit=500, version=6)],
        [_head_row("new1\nold2\nkeep", char_limit=500, version=6)],
    ]
    stored_rows: list[dict[str, Any]] = []
    offloaded_texts: list[str] = []

    async def fake_offload(identity, **kwargs: Any) -> None:
        offloaded_texts.append(kwargs["text"])

    async def fake_pg_write(identity, block_key, decide, *, actor=""):
        rows = heads.pop(0)
        decided = decide(rows)
        if decided.row is not None:
            stored_rows.append(decided.row)
        return decided

    monkeypatch.setattr(offload_heads, "offload", fake_offload)
    monkeypatch.setattr(pg_working_memory, "write", fake_pg_write)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=5, summary="first line"),
        label=UNLABELLED,
    )

    assert offloaded_texts == ["old1\n", "new1\n"]
    assert len(stored_rows) == 1
    assert stored_rows[0]["content"] == f"{out.pointer}\nold2\nkeep"


@pytest.mark.asyncio
async def test_compact_propagates_head_label_to_shadow_namespace(monkeypatch) -> None:
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope
    from server.memory.app import labels as app_labels

    ch = StubCH()
    shadow_ns = naming.shadow_of("n")
    ch.block_rows.append(
        [
            _head_row(
                "restricted line 1\nrestricted line 2",
                char_limit=600,
                version=3,
                namespace=shadow_ns,
                input_namespaces=["secret-ns"],
                label_set_id=12345,
                reach_removed=[],
                derived_from_run="",
            )
        ]
    )
    _patch_ch(monkeypatch, ch)

    async def allow_all_scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=("n",), shadows={shadow_ns: (12345,)})

    recorded: list[LabelSet] = []

    async def fake_record_write(org: str, ns: str, label_set: LabelSet, *, actor: str = "") -> None:
        recorded.append(label_set)

    monkeypatch.setattr(label_scope, "scope", allow_all_scope)
    monkeypatch.setattr(app_labels, "record_write", fake_record_write)

    out = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=18, summary="line 1"),
        label=UNLABELLED,
    )

    assert out.archived_chars == 18
    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert len(wm_rows) == 1
    assert wm_rows[0]["namespace"] == shadow_ns
    assert wm_rows[0]["input_namespaces"] == ["secret-ns"]


# ── Python SDK client ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sdk_working_memory_client_compact_and_append_on_overflow() -> None:
    from loom.working_memory import WorkingMemoryClient

    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeTransport:
        async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((path, payload))
            return {"block_key": payload["block_key"], "version": 1}

    class FakeMemory:
        def _identity(self, user_id, session_id, *, run_id=None, agent_id=None):
            return {
                "org": "o",
                "namespace": "n",
                "agent": agent_id or "a",
                "user_id": user_id or "u",
                "session_id": session_id or "s",
                "run_id": run_id or "r",
            }

    class FakeAgent:
        transport = FakeTransport()
        memory = FakeMemory()

    client = WorkingMemoryClient(FakeAgent())  # type: ignore[arg-type]

    await client.compact(keep_tail_chars=500, summary="old notes", ttl_seconds=3600)
    await client.append(
        "new line",
        on_overflow="compact",
        compact_summary="older",
        ttl_seconds=1800,
    )

    assert calls[0][0] == "/v1/working_memory.compact"
    assert calls[0][1]["keep_tail_chars"] == 500
    assert calls[0][1]["summary"] == "old notes"
    assert calls[0][1]["ttl_seconds"] == 3600

    assert calls[1][0] == "/v1/working_memory.append"
    assert calls[1][1]["on_overflow"] == "compact"
    assert calls[1][1]["compact_summary"] == "older"
    assert calls[1][1]["ttl_seconds"] == 1800
