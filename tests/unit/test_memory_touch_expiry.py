"""Memory.touch changes only the expiry — clear it, or set
it on many keys at once — without touching value, entities or
reinforcement."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

import server.memory.store as memory_repo
from server.core.errors import PreconditionFailedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryTouchInput
from server.memory.app import handlers as mem_handlers
from server.memory.app import restore as _restore_mod
from server.memory.app import stack as _stack_mod
from server.memory.domain import protection
from server.memory.store import protection_gate
from server.memory.store.rows import build_memory_version_row, identity_key
from tests.unit.test_memory_write_path_mirror import _mk_row


def test_a_full_read_and_a_timer_return_an_exact_decimal_version() -> None:
    from server.memory.api.models_crud import (
        MemoryGetByIdOutput,
        MemoryTouchOutput,
        MemoryTouchResult,
    )

    version = 1_798_216_111_000_000_007
    assert int(float(version)) != version
    found = MemoryGetByIdOutput(found=True, version=version)
    touched = MemoryTouchOutput(touched=True, version=version)
    member = MemoryTouchResult(memory_key="clock", touched=True, version=version)
    many = MemoryTouchOutput(touched=True, results=[member])
    assert found.model_dump()["version_text"] == str(version)
    assert touched.model_dump()["version_text"] == str(version)
    assert many.model_dump()["results"][0]["version_text"] == str(version)
    assert many.version_text is None
    assert MemoryGetByIdOutput(found=False).version_text is None
    assert MemoryTouchOutput(touched=False).version_text is None
    clear = MemoryTouchInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key="clock",
        clear_expiry_at_version=touched.version_text,
    )
    assert int(clear.clear_expiry_at_version or 0) == version


class _CH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.heads: dict[Any, Any] = {}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "FROM loom.memory FINAL" in sql:
            return [
                build_memory_version_row(self.heads[key])
                for key in params["keys"]
                if key in self.heads
            ]
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


def _row(key: str, **kw: Any) -> Any:
    r = _mk_row()
    return r.model_copy(update={"memory_key": key, **kw})


@pytest.fixture()
def stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ch = _CH()
    calls: dict[str, Any] = {"many": [], "one": [], "reemit_many": [], "reemit_one": []}
    rows = {
        k: _row(
            k,
            entities=["mergetree"],
            reinforcement_count=4,
            content_sha256=k * 64 if k != "c" else "",
        )
        for k in ("a", "b", "c")
    }
    ch.heads = {identity_key(row): row for row in rows.values()}

    async def _get_many(
        ident: Any, keys: list[str], *, ch: Any = None, strong: bool = False, scope: Any = None
    ) -> list[Any]:
        calls["many"].append((list(keys), strong))
        return [rows[k] for k in keys if k in rows]

    async def _get_one(ident: Any, key: str, **kw: Any) -> Any:
        calls["one"].append(key)
        return rows.get(key)

    async def _reemit_many(items: list[Any], *, ch: Any = None, of_content: Any = None) -> int:
        calls["reemit_many"].append(items)
        calls["content_hashes"] = of_content
        return len(items)

    async def _reemit_one(*args: Any, ch: Any = None, **ov: Any) -> int:
        calls["reemit_one"].append((args, ov))
        return 1

    monkeypatch.setattr(mem_handlers, "get_client", lambda: ch)
    monkeypatch.setattr(_stack_mod, "get_client", lambda: ch)
    monkeypatch.setattr(_restore_mod, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.write.get_client", mem_handlers.get_client)
    monkeypatch.setattr("server.memory.app.update.get_client", mem_handlers.get_client)
    monkeypatch.setattr("server.memory.store.get_many_by_keys", _get_many)
    monkeypatch.setattr("server.memory.store.get_by_key", _get_one)
    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_keys", _reemit_many)
    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_key", _reemit_one)
    return {"ch": ch, "calls": calls, "rows": rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("decimal", [False, True])
async def test_clear_expiry_only_on_the_reviewed_head(stubs: dict[str, Any], decimal: bool) -> None:
    old = stubs["rows"]["a"]
    version = old.version
    form = MemoryTouchInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key="a",
        clear_expiry_at_version=str(version) if decimal else version,
    )
    out = await mem_handlers.handle_memory_touch(form)
    assert out.touched and out.expires_at is None
    assert len(stubs["ch"].inserts) == 1
    assert stubs["ch"].inserts[0][1][0]["expire_reason"] == ""
    assert stubs["ch"].inserts[0][1][0]["on_expire"] == ""
    assert stubs["calls"]["reemit_many"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["a", "missing"])
async def test_a_later_timer_and_a_missing_head_are_left_alone(
    stubs: dict[str, Any], key: str
) -> None:
    form = MemoryTouchInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key=key,
        clear_expiry_at_version=str(stubs["rows"]["a"].version + 1),
    )
    with pytest.raises(PreconditionFailedError):
        await mem_handlers.handle_memory_touch(form)
    assert not stubs["ch"].inserts and not stubs["calls"]["reemit_many"]


@pytest.mark.parametrize("value", ["", True, False, 3.5, -1, 2**64, "1.0", "1e10", "-2"])
def test_the_reviewed_timer_version_must_be_exact(value: Any) -> None:
    with pytest.raises(ValidationError):
        MemoryTouchInput(
            org="o", namespace="n", agent="a", memory_key="a", clear_expiry_at_version=value
        )


@pytest.mark.asyncio
async def test_clear_expiry_on_one_key(stubs: dict[str, Any]) -> None:
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(org="o", namespace="n", agent="a", memory_key="a", clear_expiry=True)
    )
    assert out.touched and out.expires_at is None and out.results == []
    ((table, rows),) = stubs["ch"].inserts
    assert table == "loom.memory" and rows[0]["expires_at"] is None
    assert rows[0]["entities"] == ["mergetree"] and rows[0]["reinforcement_count"] == 4
    ([(key, ov)],) = stubs["calls"]["reemit_many"]
    assert key[-1] == "a" and ov == {"expires_at": None, "version": out.version}
    assert stubs["calls"]["content_hashes"][key] == "a" * 64


@pytest.mark.asyncio
async def test_a_new_ttl_brings_back_a_row_past_its_expiry(
    stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A touch reads its row with rows past their expiry included, so a new `ttl_seconds`
    reaches a `medium` row that a read by key or by id answers as missing, and ends it
    later. Fails when the touch's read asks for no row past its expiry: it finds no row
    and writes nothing."""
    stubs["rows"]["a"] = _row("a", sensitivity="medium", expires_at=datetime(2000, 1, 1))
    held = memory_repo.get_by_key

    async def keyed(ident: Any, key: str, **sent: Any) -> Any:
        # As the store's keyed read: a row past its expiry is hidden from a read that
        # asks for none.
        return await held(ident, key, **sent) if sent.get("include_expired", True) else None

    monkeypatch.setattr("server.memory.store.get_by_key", keyed)
    before = datetime.now(UTC)
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(org="o", namespace="n", agent="a", memory_key="a", ttl_seconds=3600)
    )
    ((table, (row,)),) = stubs["ch"].inserts
    assert table == "loom.memory" and row["expires_at"] > before
    assert (row["memory_key"], row["sensitivity"]) == ("a", "medium")
    # The answer names the new expiry in naive UTC.
    assert out.touched and out.expires_at == row["expires_at"].replace(tzinfo=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "written"),
    [
        ({"clear_expiry": True}, ("", "")),
        (
            {"clear_expiry": True, "on_expire": "demote", "expire_reason": "aging"},
            ("demote", "aging"),
        ),
        ({"ttl_seconds": 60}, ("tombstone", "Misled twice")),
    ],
)
async def test_a_cleared_expiry_takes_its_action_and_reason_with_it(
    stubs: dict[str, Any], sent: dict[str, Any], written: tuple[str, str]
) -> None:
    stubs["rows"]["a"] = _row("a", on_expire="tombstone", expire_reason="Misled twice")
    await mem_handlers.handle_memory_touch(
        MemoryTouchInput(org="o", namespace="n", agent="a", memory_key="a", **sent)
    )
    ((_, (row,)),) = stubs["ch"].inserts
    assert (row["on_expire"], row["expire_reason"]) == written


@pytest.mark.asyncio
async def test_many_keys_are_one_read_one_insert_one_reemit(stubs: dict[str, Any]) -> None:
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(
            org="o", namespace="n", agent="a", memory_keys=["a", "b", "missing"], clear_expiry=True
        )
    )
    assert out.touched_count == 2 and out.touched
    assert [(r.memory_key, r.touched) for r in out.results] == [
        ("a", True),
        ("b", True),
        ("missing", False),
    ]
    assert stubs["calls"]["many"] == [
        (["a", "b", "missing"], True)
    ]  # strong: the heads feed a write
    assert len(stubs["ch"].inserts) == 1 and len(stubs["ch"].inserts[0][1]) == 2
    assert all(
        r["expires_at"] is None and r["reinforcement_count"] == 4 for r in stubs["ch"].inserts[0][1]
    )
    (items,) = stubs["calls"]["reemit_many"]
    assert [k[-1] for k, _ in items] == ["a", "b"] and all(
        ov == {"expires_at": None, "version": res.version}
        for (_, ov), res in zip(items, out.results[:2], strict=True)
    )
    assert stubs["calls"]["reemit_one"] == []


@pytest.mark.asyncio
async def test_many_keys_with_a_new_ttl(stubs: dict[str, Any]) -> None:
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(
            org="o", namespace="n", agent="a", memory_keys=["a", "b"], ttl_seconds=3600
        )
    )
    assert out.touched_count == 2 and out.expires_at is not None
    assert {r.expires_at for r in out.results} == {out.expires_at}


@pytest.mark.asyncio
async def test_many_keys_leave_the_one_held_under_its_other_name_and_touch_a_proposal(
    stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both keys hold a protected memory under the other name. A proposal serves nothing, so
    it takes no memory's place, whatever else the batch holds."""
    rows, ch, commit = stubs["rows"], stubs["ch"], memory_repo.insert_versions_over_heads
    rows["b"] = rows["b"].model_copy(update={"status": "proposed"})
    ch.heads = {identity_key(row): row for row in rows.values()}
    protected = rows["a"].model_copy(update={"pinned": True, "version": rows["a"].version + 1})

    async def beside(keys: list[Any], **_: Any) -> dict[Any, Any]:
        return {k: protected for k in keys if k[5] in ("a", "b")}

    async def refuses_a(new: list[dict[str, Any]], read: list[Any], **kw: Any) -> Any:
        if any(r["memory_key"] == "a" for r in new):
            raise protection.refusal(protected, "pin", "text")
        return await commit(new, read, **kw)

    monkeypatch.setattr(protection_gate, "memory_rows_by_identity_keys", beside)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", refuses_a)
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(
            org="o", namespace="n", agent="a", memory_keys=["a", "b", "c"], ttl_seconds=60
        )
    )
    assert [r.memory_key for r in out.results if r.touched] == ["b", "c"]
    assert out.skipped_protected == ["a"]


def test_arguments_name_exactly_one_target_and_one_expiry() -> None:
    for bad in (
        {"memory_key": "a"},  # neither ttl nor clear
        {"memory_keys": ["a"], "clear_expiry_at_version": 1},
        {"memory_key": "a", "clear_expiry_at_version": 1, "ttl_seconds": 60},
        {"memory_key": "a", "clear_expiry_at_version": 1, "clear_expiry": True},
        {"memory_key": "a", "clear_expiry_at_version": 1, "on_expire": "demote"},
        {"memory_key": "a", "clear_expiry_at_version": 1, "expire_reason": "future"},
        {"memory_key": "a", "ttl_seconds": 60, "clear_expiry": True},  # both
        {"ttl_seconds": 60},  # no key
        {"memory_key": "a", "memory_keys": ["b"], "ttl_seconds": 60},  # both key forms
    ):
        with pytest.raises(ValidationError):
            MemoryTouchInput(org="o", namespace="n", agent="a", **bad)
    with pytest.raises(ValidationError):
        MemoryTouchInput(
            org="o",
            namespace="n",
            agent="a",
            memory_keys=[str(i) for i in range(1001)],
            clear_expiry=True,
        )
    assert (
        MemoryTouchInput(
            org="o", namespace="n", agent="a", memory_key="a", ttl_seconds=60
        ).ttl_seconds
        == 60
    )


class _SQLCapture:
    """Answers the locate with one head and the fetch with that head's row, recording
    both: a fetch without the located row would be located again."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        head = {"memory_id": "m", "version": 1, "memory_key": "k"}
        if len(self.sql) == 1:
            return [{**head, "agent": "a", "user_id": "-", "session_id": "-", "created_at": None}]
        return [{**build_memory_version_row(_mk_row(), version=1), **head}]


@pytest.mark.asyncio
async def test_the_heads_a_touch_writes_from_are_whole_rows() -> None:
    """The strong bulk read feeds build_memory_version_row, so
    its fetch selects every column the builder carries forward. A bulk_get-style
    subset without last_reinforced_at would fail the insert on the None
    DateTime. Locate under FINAL, fetch without it."""
    import re

    from server.memory import store as mr

    ident = mr.Identity(org="o", namespace="n", agent="a", user_id="-", session_id="-")
    written = mr.build_memory_version_row(_mk_row(), version=1)
    ch = _SQLCapture()
    await mr.get_many_by_keys(ident, ["k"], ch=ch, strong=True, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert len(ch.sql) == 2 and "FINAL" not in ch.sql[1]
    select = ch.sql[1].split("FROM loom.memory", 1)[0]
    missing = [c for c in written if not re.search(rf"\b{c}\b", select)]
    assert missing == []
    # the plain bulk read (memory.bulk_get) keeps its narrower fetch
    ch = _SQLCapture()
    await mr.get_many_by_keys(ident, ["k"], ch=ch, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert "last_reinforced_at" not in ch.sql[1].split("FROM loom.memory", 1)[0]


@pytest.mark.asyncio
async def test_hashless_touch_updates_embedding_expiry_without_pinning_its_version(stubs):
    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(org="o", namespace="n", agent="a", memory_key="c", clear_expiry=True)
    )
    assert out.touched and out.expires_at is None
    ([(key, overrides)],) = stubs["calls"]["reemit_many"]
    assert key[-1] == "c"
    assert overrides == {"expires_at": None}
    assert stubs["calls"]["content_hashes"] == {}


@pytest.mark.asyncio
async def test_a_failed_expiry_mirror_is_recorded_and_the_repair_copies_the_new_expiry(
    stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Search reads the vector row's own `expires_at`, so a touch whose mirror failed is
    served to its old expiry. The failure is recorded, and the repair copies each touched
    head onto its vectors, through the embeddings store's own copy code: a key with a
    content hash and one without, in one failure for the call."""
    import json
    from types import SimpleNamespace

    from server.memory.app import projection_failures as pf
    from server.memory.store import embeddings
    from tests.unit.claims_fake import no_erasure

    rows = stubs["rows"]

    def vector(key: str) -> dict[str, Any]:
        head = rows[key]
        return {
            **{c: getattr(head, c) for c in ("org", "namespace", "agent", "user_id", "session_id")},
            "memory_key": key,
            "scope": "agent",
            "embedding_model": "m",
            "content_sha256": head.content_sha256,
            "content_excerpt": f"what {key} says",
            "embedding": [0.1],
            "tags": ["pets"],
            "confidence": 0.8,
            "expires_at": None,
            "version": 50,
            "created_at": head.created_at,
        }

    live = [vector("a"), vector("c")]
    down = True
    inserted: list[dict[str, Any]] = []

    async def live_rows(ch: Any, keys: Any, **_: Any) -> list[dict[str, Any]]:
        wanted = set(keys)
        return [r for r in live if embeddings.identity_key(r) in wanted]

    async def insert(rows: Any, *, ch: Any = None, **_: Any) -> list[dict[str, Any]]:
        if down:
            raise ConnectionError("insert refused")
        inserted.extend(rows)
        return list(rows)

    async def nothing(*_: Any, **__: Any) -> int:
        return 0

    recorded: list[dict[str, Any]] = []

    async def record(rows: Any, **_: Any) -> None:
        recorded.extend(rows)

    monkeypatch.setattr(
        "server.memory.store.reemit_embedding_rows_for_keys",
        embeddings.reemit_embedding_rows_for_keys,
    )
    monkeypatch.setattr(embeddings, "_live_rows_for_keys", live_rows)
    monkeypatch.setattr(embeddings, "insert_embedding_rows", insert)
    monkeypatch.setattr(embeddings, "retire_copies_under_unembedded_heads", nothing)
    monkeypatch.setattr(pf, "insert_projection_failures", record)

    out = await mem_handlers.handle_memory_touch(
        MemoryTouchInput(org="o", namespace="n", agent="a", memory_keys=["a", "c"], ttl_seconds=60)
    )
    assert out.touched_count == 2  # the memory rows landed
    versions = {r.memory_key: r.version for r in out.results}
    [failure] = recorded
    assert (failure["projection"], failure["source_operation"], failure["memory_keys"]) == (
        pf.EXPIRY_MIRROR,
        "memory.touch",
        ["a", "c"],
    )
    keys = {k: list(identity_key(rows[k])) for k in ("a", "c")}
    assert json.loads(failure["payload"]) == {
        "items": [[keys[k], versions[k], "demote"] for k in ("a", "c")],
        "user_id": "-",
    }

    down = False
    ((_, written),) = stubs["ch"].inserts
    # The heads as a read answers them, the expiry in naive UTC.
    heads = {
        tuple(keys[r["memory_key"]]): SimpleNamespace(
            **(r | {"expires_at": r["expires_at"].astimezone(UTC).replace(tzinfo=None)})
        )
        for r in written
    }

    async def read_heads(wanted: Any, **_: Any) -> dict[Any, Any]:
        return {k: heads[k] for k in wanted if k in heads}

    marked: list[Any] = []

    class Repair:
        async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
            marked.append(params["failure_ids"])

    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", read_heads)
    no_erasure(monkeypatch)
    [result] = await pf.retry_failures([pf._row_from_ch(failure)], ch=Repair())
    assert result.resolved and marked == [[failure["failure_id"]]]
    copies = {r["memory_key"]: r for r in inserted}
    assert set(copies) == {"a", "c"}
    for key, copy in copies.items():
        # The vector ends with its memory, the touch's new expiry.
        assert copy["expires_at"] == out.expires_at is not None
        # At the head's version + 1: a vector a write lands above it keeps its own.
        assert copy["tags"] == rows[key].tags and copy["version"] == versions[key] + 1
        assert (copy["content_excerpt"], copy["embedding"]) == (f"what {key} says", [0.1])
