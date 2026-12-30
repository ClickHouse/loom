"""Unit tests for working_memory.compact and working_memory.append(on_overflow='compact')."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.core import label_scope, lease_writes, naming
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.memory.api.models_context_offload import ContextFetchInput, ContextOffloadInput
from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryCompactInput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import context_offload, labels, offload_heads, private_echo
from server.memory.app import working_memory as wm_handlers
from server.memory.domain.labels import LabelSet
from server.memory.store import pg_working_memory
from tests.unit.claims_fake import FakeLeaseRows
from tests.unit.clock_fake import ManualClock, idle_time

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
            return (
                self.block_rows.pop(0)
                if len(self.block_rows) > 1
                else (self.block_rows[0] if self.block_rows else [])
            )
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        params = params or {}
        if "loom.context_blobs" in sql:
            key = (params["org"], params["ns"], params["key"])
            row = self.blobs.get(key)
            if row is not None and row.get("tombstoned_at") is not None:
                return None
            return row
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


def _head_row(
    content: str, *, char_limit: int = 500, version: int = 10, namespace: str = "n", **extra: Any
) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "block_key": "scratchpad",
        "content": content,
        "char_limit": char_limit,
        "version": version,
        "updated_at": None,
        **extra,
    }


def _postgres_stores(
    monkeypatch: pytest.MonkeyPatch,
    blobs: dict[tuple[str, str, str], dict[str, Any]],
    head: Callable[[str], dict[str, Any]],
    written: Callable[[dict[str, Any]], Any] = lambda row: None,
) -> None:
    """The stores a compaction uses under the Postgres authority, faked: `blobs` keeps each
    archive under (org, namespace, blob key) as `offload_heads.offload` receives it and
    serves it as `offload_heads.fetch` does, and the block's transaction decides over
    `head(block_key)` and hands the row it stores to `written`, which may raise as a
    commit does."""

    async def write(
        identity: Any, block_key: str, decide: Any, *, actor: str = "", held: bool = True
    ) -> Any:
        assert held  # a write that stores text waits for an erasure that may reach it
        decided = decide([head(block_key)])
        written(decided.row)
        return decided

    async def offload(identity: Any, **kwargs: Any) -> None:
        blobs[identity["org"], identity["namespace"], kwargs["blob_key"]] = kwargs

    async def fetch(org: str, namespace: str, blob_key: str) -> Any:
        row = blobs.get((org, namespace, blob_key))
        return (SimpleNamespace(**row), row["text"]) if row else None

    monkeypatch.setattr(pg_working_memory, "write", write)
    monkeypatch.setattr(offload_heads, "offload", offload)
    monkeypatch.setattr(offload_heads, "fetch", fetch)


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
    assert out.archived_blob_key.startswith("wma~/")
    assert out.archived_blob_key in out.pointer
    assert "steps 1-2 findings" not in out.pointer
    assert out.value_length <= 600
    assert out.fill_ratio == round(out.value_length / 600, 3)

    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert len(wm_rows) == 1
    assert wm_rows[0]["content"] == f"{out.pointer} steps 1-2 findings\n{tail}"

    # Exact lossless recovery via context.fetch
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"},
            blob_key=out.archived_blob_key,
        )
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
    assert (
        wm_rows[0]["content"] == f"Goal: fix parser\n{out.pointer} parser traceback\nNext: add test"
    )

    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"},
            blob_key=out.archived_blob_key,
        )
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
    assert wm_rows[0]["content"] == f"{out.pointer} lines 1-3\nline-4 recent note"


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
async def test_compact_releases_block_lease_before_taking_archive_lease(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows.append([_head_row("a" * 300, char_limit=500)])
    _patch_ch(monkeypatch, ch)

    @asynccontextmanager
    async def recording_lease(names, **kwargs: Any):
        [name] = names
        kind = name.split("/")[0]
        ch.events.append(f"{kind}_enter")
        try:
            yield lambda _u: None
        finally:
            ch.events.append(f"{kind}_exit")

    monkeypatch.setattr(lease_writes, "fenced_many", recording_lease)

    await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=250, summary="archived"),
        label=UNLABELLED,
    )

    assert ch.events == [
        "working_memory_enter",
        "wm_read",
        "working_memory_exit",
        "working_memory_archive_enter",
        "offload_insert",
        "working_memory_archive_exit",
        "working_memory_enter",
        "wm_read",
        "wm_insert",
        "working_memory_exit",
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
    assert "[redacted]" not in out.pointer
    wm_rows = [rows[0] for tbl, rows in ch.insert_calls if tbl == "loom.working_memory"]
    assert "SECRET_TOKEN" not in wm_rows[0]["content"]
    assert "[redacted]" in wm_rows[0]["content"]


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
    ch.block_rows.append([_head_row("x" * 190, char_limit=200)])
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_ident(), addition="y" * 20),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    # The refusal names the option that archives the block's oldest text instead.
    assert exc.value.detail["message"] == (
        "working-memory content length 211 exceeds char_limit 200; send "
        'on_overflow="compact" to archive the block\'s oldest text and append'
    )
    assert ch.insert_calls == []
    # The append the refusal names is served.
    out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(**_ident(), addition="y" * 20, on_overflow="compact"),
        label=UNLABELLED,
    )
    assert out.archived_chars == 190 and out.value_length <= 200


def _labelled_head(content: str, char_limit: int) -> dict[str, Any]:
    """A block's head whose label names a namespace, stored in the shadow of `n`."""
    from server.core import naming

    return _head_row(
        content,
        char_limit=char_limit,
        namespace=naming.shadow_of("n"),
        input_namespaces=["secret-ns"],
        label_set_id=12345,
        reach_removed=[],
        derived_from_run="",
    )


def _admit_labelled_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the request read the head `_labelled_head` builds, whose set carries no item."""
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope

    shadow = naming.shadow_of("n")

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=("n",), shadows={shadow: (12345,)})

    async def namespace_only(
        org: str, namespace: str, label_set: int
    ) -> tuple[int, tuple[Any, ...]]:
        assert (org, namespace, label_set) == ("o", shadow, 12345)
        return 0, ()

    async def stored(org: str, ns: str, label_set: LabelSet, *, actor: str = "") -> None:
        return None

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(labels, "items_of_set", namespace_only)
    monkeypatch.setattr(labels, "record_write", stored)


class _Refusal(NamedTuple):
    """One state that refuses an overflowing append sent with `on_overflow="compact"`: the
    block's head, the addition, and the status, code and field of the refusal ('' where
    it carries none); then what else brings the state about: a token that reads below the
    namespace, the `compact_summary` sent and the `context_offload_max_bytes` set."""

    head: dict[str, Any]
    addition: str
    status: int
    code: str
    field: str = ""
    narrowed: bool = False
    summary: str = ""
    max_bytes: int | None = None

    @property
    def answer(self) -> tuple[int, str, str]:
        """The refusal as `_answer` reads one."""
        return self.status, self.code, self.field


def _answer(refusal: Any) -> tuple[int, str, str]:
    """A refusal's status, its code and the field it names, '' for one it does not carry."""
    detail = getattr(refusal, "detail", None)
    code = detail["code"] if isinstance(detail, dict) else getattr(refusal, "code", "")
    return refusal.status_code, code, getattr(refusal, "extra", {}).get("field", "")


# An overflowing append whose block cannot be archived, by the state that refuses it.
_OLDER = "older " * 50
_NOT_ARCHIVED: dict[str, _Refusal] = {
    "narrow_token": _Refusal(
        _head_row(_OLDER, char_limit=320), "extra " * 10, 403, "AUTH_INSUFFICIENT", narrowed=True
    ),
    "labelled": _Refusal(
        _labelled_head(_OLDER, 320), "extra " * 10, 422, "LABELLED_COMPACTION_UNSUPPORTED"
    ),
    "reach_removed": _Refusal(
        _head_row(_OLDER, char_limit=320, reach_removed=["secret-ns#1:left"]),
        "extra " * 10,
        422,
        "LABELLED_COMPACTION_UNSUPPORTED",
    ),
    "no_room": _Refusal(
        _head_row("x" * 90, char_limit=100), "y" * 20, 422, "WORKING_MEMORY_LIMIT_EXCEEDED"
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(_NOT_ARCHIVED))
async def test_an_overflow_refusal_names_the_option_only_where_it_archives(
    monkeypatch, state: str
) -> None:
    """Fails when the 422 of an overflowing append names `on_overflow="compact"` to a
    caller whose append with that option is refused: a token that reads below the
    namespace, a block whose label names a namespace or holds a removal entry, and an
    addition with no room beside the pointer once the whole block is archived."""
    refusal = _NOT_ARCHIVED[state]
    head, addition = refusal.head, refusal.addition
    ch = StubCH()
    ch.block_rows = [[dict(head)]]
    _patch_ch(monkeypatch, ch)
    _admit_labelled_head(monkeypatch)
    monkeypatch.setattr(wm_handlers, "request_narrowed", lambda: refusal.narrowed)

    with pytest.raises(HTTPException) as plain:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_ident(), addition=addition), label=UNLABELLED
        )
    length = len(f"{head['content']}\n{addition}")
    assert plain.value.detail["message"] == (
        f"working-memory content length {length} exceeds char_limit {head['char_limit']}"
    )
    with pytest.raises((HTTPException, AuthInsufficientError)) as asked:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(**_ident(), addition=addition, on_overflow="compact"),
            label=UNLABELLED,
        )
    assert _answer(asked.value) == refusal.answer
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_an_overflow_refusal_leaves_the_option_out_for_a_slice_over_the_offload_limit(
    monkeypatch,
) -> None:
    """Fails when the 422 of an overflowing append names `on_overflow="compact"` while the
    slice that option archives is over `context_offload_max_bytes`, which the offload
    refuses with 413, or leaves the option out for a slice of exactly that many bytes."""
    ch = StubCH()
    # No room for a tail beside the pointer and the addition: the slice is the whole block.
    ch.block_rows = [[_head_row("x" * 190, char_limit=200)]]
    _patch_ch(monkeypatch, ch)
    append = WorkingMemoryAppendInput(**_ident(), addition="y" * 20)
    refusal = "working-memory content length 211 exceeds char_limit 200"

    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 189)
    with pytest.raises(HTTPException) as plain:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert plain.value.detail["message"] == refusal
    with pytest.raises(HTTPException) as asked:
        await wm_handlers.handle_working_memory_append(
            append.model_copy(update={"on_overflow": "compact"}), label=UNLABELLED
        )
    assert asked.value.status_code == 413
    assert ch.insert_calls == []

    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 190)
    with pytest.raises(HTTPException) as named:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert named.value.detail["message"] == refusal + wm_handlers._COMPACT_REMEDY
    out = await wm_handlers.handle_working_memory_append(
        append.model_copy(update={"on_overflow": "compact"}), label=UNLABELLED
    )
    assert out.archived_chars == 190


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_slice_over_the_offload_limit_is_refused_beside_an_archive_it_could_adopt(
    monkeypatch, postgres: bool
) -> None:
    """Fails when an overflowing append sent with `on_overflow="compact"` adopts a stored
    archive of a slice over `context_offload_max_bytes`, or reads that archive before it
    answers 413."""
    # No room for a tail beside the pointer and the addition: the slice is the whole block.
    head = _head_row("x" * 190, char_limit=200)
    ch = StubCH()
    ch.block_rows = [[head]]
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: postgres)
    stored = context_offload._stored
    reads: list[str] = []

    async def read(request: ContextFetchInput) -> Any:
        reads.append(request.blob_key)
        return await stored(request)

    _postgres_stores(monkeypatch, ch.blobs, lambda key: head)
    monkeypatch.setattr(context_offload, "_stored", read)
    append = WorkingMemoryAppendInput(
        **_ident(), addition="y" * 20, on_overflow="compact", ttl_seconds=60
    )

    first = await wm_handlers.handle_working_memory_append(
        append.model_copy(update={"ttl_seconds": 86400}), label=UNLABELLED
    )
    key = ("o", "n", first.archived_blob_key)
    archive = dict(ch.blobs[key])
    assert first.archived_chars == 190 and reads == [first.archived_blob_key]

    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 189)
    with pytest.raises(HTTPException) as refused:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert refused.value.status_code == 413
    assert reads == [first.archived_blob_key] and ch.blobs[key] == archive

    # At the limit the same append adopts the archive: it reads it and writes none.
    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 190)
    adopted = await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert adopted.archived_blob_key == first.archived_blob_key
    assert reads == [first.archived_blob_key] * 2 and ch.blobs[key] == archive


@pytest.mark.asyncio
async def test_an_overflow_refusal_leaves_the_option_out_for_a_summary_postgres_cannot_store(
    monkeypatch,
) -> None:
    """Fails when, under the Postgres authority, the 422 of an overflowing append sent
    with a `compact_summary` Postgres cannot store names `on_overflow="compact"`, which
    the offload refuses with 422 naming `summary`; when that refusal reads or writes an
    archive or hands the store a row; or when the 422 leaves the option out for a summary
    Postgres stores."""
    head = _head_row(_OLDER, char_limit=320)
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: True)
    rows: list[dict[str, Any]] = []

    async def reached(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an archive Postgres cannot store reached its store")

    _postgres_stores(monkeypatch, ch.blobs, lambda key: head, rows.append)
    monkeypatch.setattr(offload_heads, "fetch", reached)
    monkeypatch.setattr(offload_heads, "offload", reached)
    append = WorkingMemoryAppendInput(
        **_ident(), addition="extra " * 10, compact_summary="older\x00notes"
    )
    refusal = "working-memory content length 361 exceeds char_limit 320"

    with pytest.raises(HTTPException) as plain:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert plain.value.detail["message"] == refusal
    with pytest.raises(ValidationError) as asked:
        await wm_handlers.handle_working_memory_append(
            append.model_copy(update={"on_overflow": "compact"}), label=UNLABELLED
        )
    assert asked.value.extra["field"] == "summary"
    assert not ch.insert_calls and not rows

    with pytest.raises(HTTPException) as named:
        await wm_handlers.handle_working_memory_append(
            append.model_copy(update={"compact_summary": "older notes"}), label=UNLABELLED
        )
    assert named.value.detail["message"] == refusal + wm_handlers._COMPACT_REMEDY


# What else refuses an overflowing append sent with `on_overflow="compact"` before it
# archives, each refusal `_compact_remedy` reads: the states of `_NOT_ARCHIVED`, a slice
# over the offload limit and, under the Postgres authority, a summary Postgres cannot
# store.
_ALSO_REFUSED: dict[str, _Refusal] = {
    **_NOT_ARCHIVED,
    # The whole 190-character block is the slice, one byte over the limit.
    "offload_limit": _Refusal(
        _head_row("x" * 190, char_limit=200), "y" * 20, 413, "", max_bytes=189
    ),
    "summary": _Refusal(
        _head_row(_OLDER, char_limit=320),
        "extra " * 10,
        422,
        "VALIDATION_FAILED",
        field="summary",
        summary="older\x00notes",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(_ALSO_REFUSED))
async def test_text_postgres_cannot_store_is_refused_before_any_other_overflow_refusal(
    monkeypatch, lease_row_table: FakeLeaseRows, state: str
) -> None:
    """Fails when, under the Postgres authority, an overflowing append sent with
    `on_overflow="compact"` whose addition holds a NUL character and that meets one more
    refusal answers that one in place of the store's 422 for content it cannot store, or
    when either refusal archives a slice, takes the archive's lease or hands the store a
    row. The same append with the NUL left out answers the other refusal, so both hold
    at once."""
    other = _ALSO_REFUSED[state]
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: True)
    _admit_labelled_head(monkeypatch)
    rows: list[dict[str, Any]] = []
    _postgres_stores(monkeypatch, ch.blobs, lambda key: dict(other.head), rows.append)
    monkeypatch.setattr(wm_handlers, "request_narrowed", lambda: other.narrowed)
    if other.max_bytes is not None:
        monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", other.max_bytes)
    append = WorkingMemoryAppendInput(
        **_ident(), addition=other.addition, compact_summary=other.summary, on_overflow="compact"
    )

    with pytest.raises((HTTPException, AuthInsufficientError, ValidationError)) as alone:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert _answer(alone.value) == other.answer
    with pytest.raises(ValidationError) as refused:
        await wm_handlers.handle_working_memory_append(
            append.model_copy(update={"addition": "\x00" + other.addition[1:]}), label=UNLABELLED
        )
    with pytest.raises(ValidationError) as stores:
        pg_working_memory.refuse_unstorable_content("\x00")
    assert _answer(refused.value) == (422, "VALIDATION_FAILED", "")
    assert refused.value.message == stores.value.message
    assert not ch.blobs and not ch.insert_calls and not rows
    # Neither refusal takes the archive's lease, a row of `loom.leases` under Postgres.
    assert lease_row_table.sent == []


@pytest.mark.asyncio
async def test_an_overflowing_append_keeps_a_nul_under_the_clickhouse_authority(
    monkeypatch,
) -> None:
    """Fails when an overflowing append whose addition holds a NUL character, which
    ClickHouse stores, is refused as text Postgres cannot store: its 422 names
    `on_overflow="compact"`, and sent with it the append archives and stores the
    addition."""
    ch = StubCH()
    ch.block_rows = [[_head_row(_OLDER, char_limit=320)]]
    _patch_ch(monkeypatch, ch)
    append = WorkingMemoryAppendInput(**_ident(), addition="extra\x00" * 10)

    with pytest.raises(HTTPException) as named:
        await wm_handlers.handle_working_memory_append(append, label=UNLABELLED)
    assert named.value.detail["message"].endswith(wm_handlers._COMPACT_REMEDY)
    out = await wm_handlers.handle_working_memory_append(
        append.model_copy(update={"on_overflow": "compact"}), label=UNLABELLED
    )
    [row] = [rows[0] for table, rows in ch.insert_calls if table == "loom.working_memory"]
    assert out.archived_chars > 0 and row["content"].endswith(append.addition)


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
    assert out.archived_blob_key is not None and out.archived_blob_key.startswith("wma~/")
    assert out.archived_chars > 0
    assert out.pointer is not None and "entries 1-N" not in out.pointer
    assert out.archived_blob_key in out.pointer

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
    # The append asked to compact: its refusal does not name the option again.
    assert "on_overflow" not in exc.value.detail["message"]
    assert ch.insert_calls == []


# ── Postgres authority async decide support ──────────────────────────────────


@pytest.mark.asyncio
async def test_compact_works_under_postgres_authority(monkeypatch) -> None:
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

    async def fake_fetch(org: str, ns: str, blob_key: str) -> None:
        return None

    monkeypatch.setattr(offload_heads, "fetch", fake_fetch)

    async def fake_pg_write(identity, block_key, decide, *, actor="", held=True):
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
    assert stored_rows[0]["content"] == f"{out.pointer} part 1\npart2\npart3"


@pytest.mark.asyncio
async def test_compact_retries_when_block_changes_between_offload_and_commit(monkeypatch) -> None:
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

    archives: list[dict[str, Any]] = []

    async def fake_offload(identity, **kwargs: Any) -> None:
        offloaded_texts.append(kwargs["text"])
        archives.append(kwargs)

    async def fake_fetch(org: str, ns: str, blob_key: str) -> None:
        return None

    monkeypatch.setattr(offload_heads, "fetch", fake_fetch)

    async def fake_pg_write(identity, block_key, decide, *, actor="", held=True):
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
    for archive in archives:
        assert archive["expires_at"] > archive["created_at"]
    assert archives[0]["blob_key"] not in stored_rows[0]["content"]
    assert archives[1]["blob_key"] == out.archived_blob_key
    assert len(stored_rows) == 1
    assert stored_rows[0]["content"] == f"{out.pointer} first line\nold2\nkeep"


@pytest.mark.asyncio
async def test_compact_and_overflow_append_refuse_labelled_content_without_writing_blob(
    monkeypatch,
) -> None:
    ch = StubCH()
    ch.block_rows = [[_labelled_head("restricted line 1\nrestricted line 2", 50)]]
    _patch_ch(monkeypatch, ch)
    _admit_labelled_head(monkeypatch)

    # 1. working_memory.compact on a labelled block is refused before any blob write
    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=18, summary="line 1"),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "LABELLED_COMPACTION_UNSUPPORTED"
    assert ch.insert_calls == []

    # 2. working_memory.append(on_overflow="compact") on a labelled block is refused on overflow
    with pytest.raises(HTTPException) as exc2:
        await wm_handlers.handle_working_memory_append(
            WorkingMemoryAppendInput(
                **_ident(),
                addition="overflowing addition text that exceeds 50 chars",
                on_overflow="compact",
            ),
            label=UNLABELLED,
        )
    assert exc2.value.status_code == 422
    assert exc2.value.detail["code"] == "LABELLED_COMPACTION_UNSUPPORTED"
    assert ch.insert_calls == []

    # 3. Non-overflowing append(on_overflow="compact") on a labelled block still succeeds
    out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(**_ident(), addition="ok", on_overflow="compact"),
        label=UNLABELLED,
    )
    assert out.archived_blob_key is None
    assert [tbl for tbl, _ in ch.insert_calls] == ["loom.working_memory"]


@pytest.mark.asyncio
async def test_only_compaction_returns_a_pointer_and_it_excludes_user_text(
    monkeypatch,
) -> None:
    ch = StubCH()
    ch.block_rows = [[_head_row("step A completed\nstep B pending", char_limit=500)]]
    _patch_ch(monkeypatch, ch)

    # Empty summary: slice text must NOT appear in returned pointer
    out_empty = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=17),
        label=UNLABELLED,
    )
    assert "step A completed" not in out_empty.pointer
    assert out_empty.archived_blob_key in out_empty.pointer

    # Caller-supplied summary: summary text must NOT appear in returned pointer
    ch.block_rows = [[_head_row("step A completed\nstep B pending", char_limit=500)]]
    out_named = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(), replace_prefix_chars=17, summary="caller secret note"
        ),
        label=UNLABELLED,
    )
    assert "caller secret note" not in out_named.pointer
    assert "step A completed" not in out_named.pointer

    # Only append can compact as part of another mutation.
    ch.block_rows = [[_head_row("hello world", char_limit=500)]]
    set_out = await wm_handlers.handle_working_memory_set(
        WorkingMemorySetInput(**_ident(), content="hello world"), label=UNLABELLED
    )
    rep_out = await wm_handlers.handle_working_memory_replace(
        WorkingMemoryReplaceInput(**_ident(), old="hello", new="hi"), label=UNLABELLED
    )
    app_out = await wm_handlers.handle_working_memory_append(
        WorkingMemoryAppendInput(**_ident(), addition="again"), label=UNLABELLED
    )
    for result in (set_out, rep_out):
        assert not {"pointer", "archived_blob_key", "archived_chars"} & result.model_dump().keys()
    assert app_out.pointer is None and app_out.archived_blob_key is None


@pytest.mark.asyncio
async def test_compact_preserves_longest_ttl_in_both_orders(monkeypatch) -> None:
    from datetime import timedelta

    # Order 1: 86400s first, then 60s on a second block with identical 16-char slice
    ch1 = StubCH()
    _patch_ch(monkeypatch, ch1)
    same_slice = "0123456789abcdef"

    ch1.block_rows = [[_head_row(f"{same_slice}\ntail-a", char_limit=500)]]
    out_a = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(block_key="block-a"), replace_prefix_chars=16, ttl_seconds=86400
        ),
        label=UNLABELLED,
    )
    blob_a = ch1.blobs[("o", "n", out_a.archived_blob_key)]
    exp_after_a = blob_a["expires_at"]

    ch1.block_rows = [[_head_row(f"{same_slice}\ntail-b", char_limit=500)]]
    out_b = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(block_key="block-b"), replace_prefix_chars=16, ttl_seconds=60
        ),
        label=UNLABELLED,
    )
    assert out_a.archived_blob_key == out_b.archived_blob_key
    blob_after_b = ch1.blobs[("o", "n", out_b.archived_blob_key)]
    assert blob_after_b["expires_at"] >= exp_after_a

    # Order 2: 60s first, then 86400s -> lifetime is extended to ~86400s
    ch2 = StubCH()
    _patch_ch(monkeypatch, ch2)

    ch2.block_rows = [[_head_row(f"{same_slice}\ntail-a", char_limit=500)]]
    out_c = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(block_key="block-a"), replace_prefix_chars=16, ttl_seconds=60
        ),
        label=UNLABELLED,
    )
    short = ch2.blobs[("o", "n", out_c.archived_blob_key)]
    exp_short = short["expires_at"]
    # The previous writer's clock ran ahead of the one extending the TTL.
    short["version"] = 1 << 62

    ch2.block_rows = [[_head_row(f"{same_slice}\ntail-b", char_limit=500)]]
    out_d = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(block_key="block-b"), replace_prefix_chars=16, ttl_seconds=86400
        ),
        label=UNLABELLED,
    )
    extended = ch2.blobs[("o", "n", out_d.archived_blob_key)]
    assert extended["version"] > short["version"]
    exp_extended = extended["expires_at"]
    assert exp_extended >= exp_short + timedelta(seconds=80000)


@pytest.mark.asyncio
async def test_compact_bounds_archive_lifetime_when_block_disappears_between_reads(
    monkeypatch,
) -> None:
    from datetime import timedelta

    ch = StubCH()
    # First read returns a live block; second read returns no block (deleted concurrently)
    ch.block_rows = [[_head_row("ephemeral slice\nrest", char_limit=500)], []]
    _patch_ch(monkeypatch, ch)

    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=16, ttl_seconds=60),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 404

    assert ch.events == ["wm_read", "offload_insert", "wm_read"]
    [archive] = ch.blobs.values()
    assert archive["expires_at"] - archive["created_at"] == timedelta(seconds=60)
    assert archive["tombstoned_at"] is None


@pytest.mark.asyncio
async def test_compact_preserves_existing_bookmark_blob_when_second_block_disappears(
    monkeypatch,
) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    shared_slice = "shared slice text\n"

    # Block A commits the content-addressed blob
    ch.block_rows = [[_head_row(f"{shared_slice}tail-a", char_limit=500)]]
    out_a = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(
            **_ident(block_key="block-a"), replace_prefix_chars=len(shared_slice)
        ),
        label=UNLABELLED,
    )

    # Block B tries to compact the same slice but disappears between reads -> 404
    ch.block_rows = [[_head_row(f"{shared_slice}tail-b", char_limit=500)], []]
    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(
                **_ident(block_key="block-b"), replace_prefix_chars=len(shared_slice)
            ),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 404

    # Block A's blob must remain intact and recoverable
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"},
            blob_key=out_a.archived_blob_key,
        )
    )
    assert fetched.found is True
    assert fetched.content == shared_slice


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

    await client.compact(keep_tail_chars=500, summary="old notes", ttl_seconds=3600, labels=[])
    await client.append(
        "new line",
        on_overflow="compact",
        compact_summary="older",
        ttl_seconds=1800,
    )

    assert calls[0][0] == "/v1/working_memory.compact"
    assert calls[0][1]["labels"] == []
    assert calls[0][1]["keep_tail_chars"] == 500
    assert calls[0][1]["summary"] == "old notes"
    assert calls[0][1]["ttl_seconds"] == 3600

    assert calls[1][0] == "/v1/working_memory.append"
    assert calls[1][1]["on_overflow"] == "compact"
    assert calls[1][1]["compact_summary"] == "older"
    assert calls[1][1]["ttl_seconds"] == 1800


@pytest.mark.asyncio
async def test_compact_wire_preserves_an_explicit_empty_declaration(monkeypatch) -> None:
    ch = StubCH()
    ch.block_rows = [[_head_row("first\nrest")]]
    _patch_ch(monkeypatch, ch)
    seen = []

    async def capture(ctx, declaration):
        seen.append(declaration)
        return UNLABELLED

    monkeypatch.setattr(labels, "label_for_write", capture)
    out = await wm_handlers.handle_working_memory_compact_op(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=6, labels=[])
    )
    assert seen == [labels.Declared(labels=())]
    assert out.archived_chars == 6
    assert out.archived_blob_key == context_offload.content_key("first\n", archive_user="u")[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["set", "append", "replace"])
async def test_wire_write_preserves_declaration(monkeypatch, op: str) -> None:
    class ReachedLabelCheck(Exception):
        pass

    seen = []

    async def capture(ctx, declaration):
        seen.append(declaration)
        raise ReachedLabelCheck

    monkeypatch.setattr(labels, "label_for_write", capture)
    args = _ident(labels=["required"], derived_from_run="source", derived_from_complete=True)
    with pytest.raises(ReachedLabelCheck):
        if op == "append":
            await wm_handlers.handle_working_memory_append_op(
                WorkingMemoryAppendInput(**args, addition="a")
            )
        elif op == "set":
            await wm_handlers.handle_working_memory_set_op(
                WorkingMemorySetInput(**args, content="a")
            )
        else:
            await wm_handlers.handle_working_memory_replace_op(
                WorkingMemoryReplaceInput(**args, old="a", new="b")
            )
    assert seen == [labels.Declared(labels=("required",), derived_from_run="source", complete=True)]


@pytest.mark.asyncio
async def test_compact_lost_ack_keeps_stored_bookmark_fetchable(monkeypatch) -> None:
    class LostAck(StubCH):
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            await super().insert(table, rows)
            if table == "loom.working_memory":
                raise TimeoutError("lost acknowledgement")

    ch = LostAck()
    _patch_ch(monkeypatch, ch)
    ch.block_rows = [[_head_row("step A completed\nstep B pending")]]
    with pytest.raises(BackendUnavailableError) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=16), label=UNLABELLED
        )
    assert exc.value.extra["outcome_unknown"] is True
    [stored] = [
        rows[0]["content"] for table, rows in ch.insert_calls if table == "loom.working_memory"
    ]
    key = stored.split("blob_key=", 1)[1].split()[0]
    assert stored.endswith("step B pending")
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(**{k: v for k, v in _ident().items() if k != "block_key"}, blob_key=key)
    )
    assert fetched.found
    assert fetched.content == "step A completed"


@pytest.mark.asyncio
async def test_second_block_adopts_archive_before_first_is_refused(monkeypatch) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    real_offload = wm_handlers._offload_slice
    prefix = "shared slice text\n"
    adopted = []

    async def interleaved(*args):
        monkeypatch.setattr(wm_handlers, "_offload_slice", real_offload)
        result = await real_offload(*args)
        ch.block_rows = [[_head_row(prefix + "tail-b", block_key="block-b")]]
        adopted.append(
            await wm_handlers.handle_working_memory_compact(
                WorkingMemoryCompactInput(
                    **_ident(block_key="block-b"), replace_prefix_chars=len(prefix), ttl_seconds=60
                ),
                label=UNLABELLED,
            )
        )
        ch.block_rows = [[]]
        return result

    monkeypatch.setattr(wm_handlers, "_offload_slice", interleaved)
    ch.block_rows = [[_head_row(prefix + "tail-a", block_key="block-a")]]
    with pytest.raises(HTTPException) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(
                **_ident(block_key="block-a"), replace_prefix_chars=len(prefix), ttl_seconds=86400
            ),
            label=UNLABELLED,
        )
    assert exc.value.status_code == 404
    [out] = adopted
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"},
            blob_key=out.archived_blob_key,
        )
    )
    assert fetched.found
    assert fetched.content == prefix


@pytest.mark.asyncio
async def test_postgres_lost_commit_ack_keeps_bookmark_fetchable(monkeypatch) -> None:
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: True)
    stored = []

    def lost(row: dict[str, Any]) -> None:
        stored.append(row)
        raise wm_handlers.pg.PostgresUnavailableError(
            "lost commit acknowledgement", outcome_unknown=True
        )

    _postgres_stores(monkeypatch, {}, lambda key: _head_row("prefix\ntail"), lost)

    with pytest.raises(wm_handlers.pg.PostgresUnavailableError) as exc:
        await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=7), label=UNLABELLED
        )
    assert wm_handlers.pg.may_have_committed(exc.value)
    [row] = stored
    key = row["content"].split("blob_key=", 1)[1].split()[0]
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(**{k: v for k, v in _ident().items() if k != "block_key"}, blob_key=key)
    )
    assert fetched.found
    assert fetched.content == "prefix\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("first_ttl,second_ttl", [(60, 86400), (86400, 60)])
async def test_overlapping_compactions_keep_later_expiry(
    monkeypatch, postgres: bool, first_ttl: int, second_ttl: int
) -> None:
    from datetime import timedelta

    prefix = "0123456789abcdef"
    first_read = asyncio.Event()
    resume = asyncio.Event()
    stored = context_offload._stored
    pause = lease_writes._pause_before_retry
    writes = []

    class Blocks(StubCH):
        async def query_all(self, sql, params=None):
            return [_head_row(prefix + params["key"], block_key=params["key"])]

        async def insert(self, table, rows):
            if table == "loom.working_memory":
                writes.extend(rows)
            await super().insert(table, rows)

    ch = Blocks()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: postgres)
    monkeypatch.setattr(wm_handlers, "_admission_wait_s", lambda: 5.0)

    async def pause_first_miss(request):
        value = await stored(request)
        if not first_read.is_set():
            assert value is None
            first_read.set()
            await resume.wait()
        return value

    async def on_contention(*args):
        # A serialized writer cannot pass the miss until its predecessor commits.
        resume.set()
        return await pause(*args)

    _postgres_stores(
        monkeypatch,
        ch.blobs,
        lambda key: _head_row(prefix + key, block_key=key),
        writes.append,
    )
    monkeypatch.setattr(context_offload, "_stored", pause_first_miss)
    monkeypatch.setattr(lease_writes, "_pause_before_retry", on_contention)

    async def compact(key, ttl):
        return await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(
                **_ident(block_key=key), replace_prefix_chars=len(prefix), ttl_seconds=ttl
            ),
            label=UNLABELLED,
        )

    async def second():
        await first_read.wait()
        try:
            return await compact("block-b", second_ttl)
        finally:
            # Without serialization the other block commits before the stale miss resumes.
            resume.set()

    # The second writer's retry pause, its admission wait and the bound below run on one
    # clock that moves only while every task waits, so a stalled host spends none of them.
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())
    monkeypatch.setattr(lease_writes, "time", SimpleNamespace(monotonic=clock.monotonic))
    with idle_time(loop, clock):
        async with asyncio.timeout(10):
            a, b = await asyncio.gather(compact("block-a", first_ttl), second())
    assert {row["block_key"] for row in writes} == {"block-a", "block-b"}
    assert a.archived_blob_key == b.archived_blob_key
    assert a.archived_blob_key == context_offload.content_key(prefix, archive_user="u")[1]
    assert all(a.archived_blob_key in row["content"] for row in writes)
    [blob] = ch.blobs.values()
    assert blob["expires_at"] - blob["created_at"] >= timedelta(days=1)
    recovered = await context_offload.handle_context_fetch(
        ContextFetchInput(
            **{k: v for k, v in _ident().items() if k != "block_key"}, blob_key=a.archived_blob_key
        )
    )
    assert recovered.found and recovered.content == prefix


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_ordinary_offload_cannot_shorten_committed_archive(monkeypatch, postgres) -> None:
    prefix = "0123456789abcdef"
    head = _head_row(prefix + "keep")
    ch = StubCH()
    ch.block_rows.append([head])
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: postgres)

    _postgres_stores(monkeypatch, ch.blobs, lambda key: head)
    identity = {k: v for k, v in _ident().items() if k != "block_key"}
    digest, ordinary_key = context_offload.content_key(prefix)
    custom_key = f"wmar/{digest[:20]}"
    custom_request = ContextFetchInput(**identity, blob_key=custom_key)
    await context_offload.handle_context_offload(
        ContextOffloadInput(**identity, content="ordinary content", blob_key=custom_key)
    )
    custom_before = await context_offload.handle_context_fetch(custom_request)
    assert custom_before.found and custom_before.content == "ordinary content"

    compacted = await wm_handlers.handle_working_memory_compact(
        WorkingMemoryCompactInput(**_ident(), replace_prefix_chars=len(prefix), ttl_seconds=86400),
        label=UNLABELLED,
    )
    key = compacted.archived_blob_key
    request = ContextFetchInput(**identity, blob_key=key)
    before = await context_offload.handle_context_fetch(request)
    assert before.found and before.expires_at is not None
    archive = dict(ch.blobs["o", "n", key])

    ordinary = await context_offload.handle_context_offload(
        ContextOffloadInput(**identity, content=prefix, ttl_seconds=60)
    )
    assert ordinary.blob_key == ordinary_key
    assert ordinary.blob_key != key
    for explicit in (key, f"/{key}/"):
        with pytest.raises(PydanticValidationError) as exc:
            ContextOffloadInput(**identity, content="overwrite", blob_key=explicit, ttl_seconds=60)
        assert exc.value.errors()[0]["loc"] == ("blob_key",)

    after = await context_offload.handle_context_fetch(request)
    assert after.found and after.content == prefix
    assert after.expires_at == before.expires_at
    assert ch.blobs["o", "n", key] == archive
    assert await context_offload.handle_context_fetch(custom_request) == custom_before


@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("append", [False, True])
@pytest.mark.parametrize("removal", [True, False])
@pytest.mark.asyncio
async def test_compaction_refuses_item_restrictions_and_removals_before_archiving(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, append: bool, removal: bool
) -> None:
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    shadow = naming.shadow_of("n")
    head = _head_row(
        "sensitive " * 30,
        char_limit=320,
        namespace=shadow,
        label_set_id=43,
        input_namespaces=[],
        reach_removed=[],
        derived_from_run="",
    )
    ch.block_rows = [[head]]
    monkeypatch.setattr(wm_handlers.pg, "enabled", lambda: postgres)

    async def scope(*_args: Any, **_kwargs: Any) -> Any:
        return label_scope.LabelScope(
            targets=("n",), shadows={shadow: (43,)}, per_item={shadow: {43}}
        )

    async def settle(org: str, stored: LabelSet, row: Any, *, ctx: Any) -> LabelSet:
        assert row["label_set_id"] == 43 and not stored.entries
        if removal:
            return LabelSet((), ("source",), "person", "person")
        return LabelSet((), (), "person", "person", item_set_id=9)

    async def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an item-restricted block reached the archive")

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(label_scope, "scope", scope)
    _postgres_stores(monkeypatch, ch.blobs, lambda key: head, rows.append)
    monkeypatch.setattr(labels, "with_revised_items", settle)
    monkeypatch.setattr(wm_handlers, "_offload_slice", forbidden)
    with pytest.raises(HTTPException) as denied:
        if append:
            await wm_handlers.handle_working_memory_append(
                WorkingMemoryAppendInput(**_ident(), addition="extra " * 10, on_overflow="compact"),
                label=UNLABELLED,
            )
        else:
            await wm_handlers.handle_working_memory_compact(
                WorkingMemoryCompactInput(**_ident(), keep_tail_chars=20), label=UNLABELLED
            )
    assert denied.value.detail["code"] == "LABELLED_COMPACTION_UNSUPPORTED"
    # A row goes to ClickHouse under its authority and to the store under Postgres.
    assert not ch.insert_calls and not rows


@pytest.mark.asyncio
@pytest.mark.parametrize("ttls", [(60, 86400), (86400, 60)])
async def test_erasing_one_archive_owner_preserves_the_other_copy(monkeypatch, ttls):
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    text = "A common prefix."
    ch.block_rows = [[_head_row(text + "tail")]]
    keys = {}
    for owner, ttl in zip(("alice", "bob"), ttls, strict=True):
        out = await wm_handlers.handle_working_memory_compact(
            WorkingMemoryCompactInput(
                **_ident(user_id=owner), replace_prefix_chars=len(text), ttl_seconds=ttl
            ),
            label=UNLABELLED,
        )
        keys[owner] = out.archived_blob_key
    assert keys["alice"] != keys["bob"]
    assert {r["user_id"] for r in ch.blobs.values()} == {"alice", "bob"}
    ch.blobs = {k: r for k, r in ch.blobs.items() if r["user_id"] != "alice"}
    identity = _ident(user_id="bob")
    identity.pop("block_key")
    fetched = await context_offload.handle_context_fetch(
        ContextFetchInput(**identity, blob_key=keys["bob"])
    )
    assert fetched.found and fetched.content == text


@pytest.mark.asyncio
async def test_a_refused_archive_takes_no_lease_and_its_retry_takes_one(monkeypatch):
    """Fails when an archive over `context_offload_max_bytes` is refused inside the
    archive's lease, or when the retry that fits takes no lease or leaves it uncertain."""
    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    entered = 0
    held = False

    @asynccontextmanager
    async def lease(names, **kwargs):
        nonlocal entered
        entered += 1

        def mark(value):
            nonlocal held
            held = value

        yield mark

    monkeypatch.setattr(lease_writes, "fenced_many", lease)
    arg = WorkingMemoryCompactInput(**_ident(), keep_tail_chars=0)
    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 3)
    with pytest.raises(HTTPException) as refused:
        await wm_handlers._offload_slice(arg, "long prefix", "note", 60)
    assert refused.value.status_code == 413 and entered == 0
    monkeypatch.setattr(context_offload.settings, "context_offload_max_bytes", 100)
    retried = await wm_handlers._offload_slice(arg, "long prefix", "note", 60)
    assert retried.archived_chars == 11 and entered == 1 and not held


@pytest.mark.asyncio
async def test_caller_summary_cannot_drop_item_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.errors import DerivedFromMirrorError

    async def refuse(ctx: labels.WriteContext, text: str) -> None:
        raise DerivedFromMirrorError(text, namespaces=())

    ch = StubCH()
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(labels, "refuse_drawn_from_items", refuse)
    with pytest.raises(DerivedFromMirrorError, match="working memory summary"):
        await wm_handlers.handle_working_memory_compact_op(
            WorkingMemoryCompactInput(**_ident(), keep_tail_chars=0, summary="restricted summary")
        )
    assert not ch.insert_calls and not ch.events


@pytest.mark.asyncio
async def test_a_narrow_token_can_keep_the_block_but_cannot_archive_it(monkeypatch):
    from server.core.errors import AuthInsufficientError

    ch = StubCH()
    ch.block_rows = [[_head_row("older " * 50, char_limit=320)]]
    _patch_ch(monkeypatch, ch)
    monkeypatch.setattr(wm_handlers, "request_narrowed", lambda: True)
    compact = wm_handlers.handle_working_memory_compact
    append = wm_handlers.handle_working_memory_append
    with pytest.raises(AuthInsufficientError, match="context.fetch"):
        await compact(WorkingMemoryCompactInput(**_ident(), keep_tail_chars=20), label=UNLABELLED)
    with pytest.raises(AuthInsufficientError, match="context.fetch"):
        await append(
            WorkingMemoryAppendInput(**_ident(), addition="extra " * 10, on_overflow="compact"),
            label=UNLABELLED,
        )
    assert not ch.insert_calls
    noop = await compact(
        WorkingMemoryCompactInput(**_ident(), keep_tail_chars=320), label=UNLABELLED
    )
    fits = await append(
        WorkingMemoryAppendInput(**_ident(), addition="short", on_overflow="compact"),
        label=UNLABELLED,
    )
    assert noop.archived_chars == fits.archived_chars == 0
    assert not ch.blobs
