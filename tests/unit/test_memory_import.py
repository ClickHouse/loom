"""memory.import: items another memory system distilled, written through the bulk
write path under keys derived from their text.

The key is a digest of the text, so a re-run writes nothing new and the item is embedded
and lexically indexed by its value alone; every check the bulk write makes answers per
entry; a dry run makes the checks and writes nothing; a registered category is linked
through the statements memory.assign_category uses, and an unregistered one is noted,
not refused.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest
from loom.memory import COALESCE_MAX_BATCH

import server.memory.store as memory_repo
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import (
    REFUSED,
    REJECTED_BEFORE,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_crud import MemorySetOutput
from server.memory.api.models_import import MAX_IMPORT_ENTRIES, MemoryImportInput
from server.memory.app import bulk_labels, labels
from server.memory.app import bulk_set as _bulk_set_mod
from server.memory.app import memory_import as _import_mod
from server.memory.app.memory_import import handle_memory_import
from server.memory.domain import temporal_sql
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.excerpt import EXCERPT_LIMIT, build_excerpt
from server.memory.domain.import_keys import import_key, is_import_key
from server.memory.domain.labels import LabelSet
from server.memory.domain.set_chunk_session import SetChunks
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.operations.base import Role
from server.settings import settings
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.item_link_rows import insert_sql
from tests.unit.memory_rows import projection_row

_IDENT = {
    "org": "test",
    "namespace": "personal",
    "agent": "cursor",
    "user_id": "u",
    "session_id": "s",
}


def _row(**cols: Any) -> dict[str, Any]:
    """A live loom.memory row of the caller's identity unless `cols` say otherwise."""
    ident = {k: cols.pop(k, v) for k, v in _IDENT.items()}
    return projection_row(**ident, **cols)


def _identity(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(row[k]) for k in (*_IDENT, "memory_key"))


def _tombstone(row: dict[str, Any]) -> dict[str, Any]:
    """The version a delete writes over `row`: the same row, newer, tombstoned."""
    return {**row, "version": int(row["version"]) + 1, "tombstoned_at": naive_utc_now()}


def _newest(rows: list[dict[str, Any]], key: Any) -> list[dict[str, Any]]:
    """The newest version (highest `version`) of each group of `rows` that `key` names."""
    out: dict[Any, dict[str, Any]] = {}
    for row in rows:
        group = key(row)
        if group not in out or int(row["version"]) > int(out[group]["version"]):
            out[group] = row
    return list(out.values())


class _StoreCH(StubCH):
    """A recording client that answers the reads of an import as the store would, from
    the stubbed rows plus every loom.memory row it was sent (so a second import meets the
    first one's rows), versions merged as ReplacingMergeTree merges them:

    - the live-row lookup: each asked identity key's newest version, unless a tombstone;
    - identity dedup: each identity key's newest version, kept when it holds an asked
      hash and is live;
    - the import's own read (`key_heads`): each asked key's newest version across
      sessions, a tombstone or a superseded row included.

    The category read answers the namespace's `registry` (name → id), and the link read
    the newest link row it was sent per (key, category)."""

    def __init__(
        self, rows: list[dict[str, Any]] | None = None, *, registry: dict[str, str] | None = None
    ) -> None:
        super().__init__()
        self.rows = list(rows or [])
        self.registry = dict(registry or {})

    def _stored(self, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        sent = [{**r, "value_text": r["value"]} for r in self.rows_for("loom.memory")]
        rows = [*self.rows, *sent]
        if params is None:
            return rows
        # The identity dedup names its namespaces as the label scope's names list.
        names = params.get("lk_n") or [params["ns"]]
        ident = (params["org"], params["agent"], params["uid"])
        return [
            r
            for r in rows
            if (r["org"], r["agent"], r["user_id"]) == ident and r["namespace"] in names
        ]

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = params or {}
        if "FROM loom.memory_categories" in sql:
            sent = self.rows_for("loom.memory_categories")
            asked = [r for r in sent if r["memory_key"] in params["keys"]]
            heads: dict[tuple[str, str], dict[str, Any]] = {}
            for r in asked:  # ReplacingMergeTree(created_at): the latest row of a link wins
                heads[(r["memory_key"], r["category_id"])] = r
            return [
                {"memory_key": k, "category_id": c, "live": r["tombstoned_at"] is None}
                for (k, c), r in heads.items()
            ]
        if "FROM loom.categories" in sql:
            return [
                {"name": n, "category_id": self.registry[n]}
                for n in params["names"]
                if n in self.registry
            ]
        if "IN {keys:Array(Tuple(" in sql:
            wanted = {tuple(k) for k in params["keys"]}
            asked = [r for r in self._stored() if _identity(r) in wanted]
            return [r for r in _newest(asked, _identity) if r["tombstoned_at"] is None]
        if "content_sha256 IN" in sql:
            heads = _newest(self._stored(params), _identity)
            return [
                {
                    "namespace": r["namespace"],
                    "head_sha": r["content_sha256"],
                    "session_id": r["session_id"],
                    "memory_key": r["memory_key"],
                    "memory_id": r["memory_id"],
                    "head_tags": r["tags"],
                }
                for r in heads
                if r["content_sha256"] in params["shas"]
                and r["tombstoned_at"] is None
                and r["status"] in LIVE_STATUSES
            ]
        return []

    async def key_heads(
        self, org: str, ns: str, agent: str, uid: str, keys: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        """`memory_repo.key_heads_across_sessions`: each key's newest version."""
        params = {"org": org, "ns": ns, "agent": agent, "uid": uid}
        asked = [r for r in self._stored(params) if r["memory_key"] in keys]
        return [
            {
                "memory_key": r["memory_key"],
                "deleted": r["tombstoned_at"] is not None,
                "head_status": r["status"],
                "head_sha256": r["content_sha256"],
                "head_sensitivity": r.get("sensitivity", ""),
                "head_valid_to": r.get("valid_to"),
            }
            for r in _newest(asked, lambda r: r["memory_key"])
        ]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        return None


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    """Wire the bulk write to a `_StoreCH` with nothing reaching a server, and record
    what it leaves: embedding rows, usage events and audit rows. `verdicts` scripts the
    conflict check per value (clear otherwise); `blacklist` names a refused substring."""
    import server.core.ch as ch_mod

    no_delete_in_flight(monkeypatch)
    real_client = ch_mod.get_client
    stubs: list[Any] = []

    def make(ch: _StoreCH, *, blacklist: str = "") -> SimpleNamespace:
        rec = SimpleNamespace(
            embedder=BatchEmbedder(), embedded=[], events=[], audits=[], verdicts={}
        )
        wire_stubs(monkeypatch, ch, rec.embedder, rec.embedded)
        stubs.append(lambda: ch)
        monkeypatch.setattr(ch_mod, "get_client", stubs[-1])
        monkeypatch.setattr(memory_repo, "key_heads_across_sessions", ch.key_heads)

        async def _find_match(*, org: str, namespace: str, value: str, policy: Any = None) -> Any:
            if blacklist and blacklist in value:
                return SimpleNamespace(pattern_id="p-1", scope="namespace", reason="test")
            return None

        async def _check(**kw: Any) -> ConflictResult:
            return rec.verdicts.get(
                json.loads(kw["new_value"]), ConflictResult(verdict="clear", peers=[])
            )

        async def _usage(**kw: Any) -> None:
            rec.events.append(kw)

        async def _audit(event_type: str, **kw: Any) -> str:
            rec.audits.append((event_type, kw))
            return ""

        async def _announce(_changes: Any) -> bool:
            return False

        monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", _find_match)
        monkeypatch.setattr("server.memory.app.conflicts.check_on_commit", _check)
        monkeypatch.setattr("server.memory.store.usage.record_usage_event", _usage)
        monkeypatch.setattr("server.observability.audit.emit", _audit)
        monkeypatch.setattr("server.memory.app.webhooks.announce", _announce)
        return rec

    yield make
    # A module first imported during the test bound the stub with `from server.core.ch
    # import get_client`; give it the real client back, or later tests write into `ch`.
    for mod in list(sys.modules.values()):
        if any(getattr(mod, "get_client", None) is stub for stub in stubs):
            mod.get_client = real_client


def _input(*entries: dict[str, Any], dry_run: bool = False) -> MemoryImportInput:
    return MemoryImportInput(**_IDENT, entries=list(entries), dry_run=dry_run)


def _outcomes(out: Any) -> list[tuple[str, str]]:
    return [(r.outcome, r.reason) for r in out.results]


# ---- the key ---------------------------------------------------------------


def test_the_key_is_import_and_24_hex_of_the_sha256_of_the_text() -> None:
    value = "Prefers dark roast coffee."
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert import_key(value) == "import:" + digest[:24]


def test_the_key_hashes_the_text_as_given() -> None:
    assert import_key("Prefers dark roast.") != import_key("Prefers dark roast. ")
    assert import_key("Prefers dark roast.") != import_key("prefers dark roast.")


# ---- the embedded text -----------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [import_key("Prefers dark roast."), "import:" + "0" * 24, "import:0123456789abcdef01234567"],
)
def test_a_key_of_the_derived_shape_is_an_import_key(key: str) -> None:
    assert is_import_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "import:" + "0" * 23,
        "import:" + "0" * 25,
        "import:" + "A" * 24,  # import_key derives lower case only
        "import:" + "g" * 24,
        "Import:" + "0" * 24,
        "imported:" + "0" * 24,
        "recall_memories_" + "0" * 24,
        " import:" + "0" * 24,
        "import:" + "0" * 24 + "\n",
        "import:" + "0" * 24 + "_notes",
        "import:dark_roast",
        "import:",
        "",
    ],
)
def test_any_other_key_is_not_an_import_key(key: str) -> None:
    assert not is_import_key(key)


def test_an_import_key_adds_nothing_to_the_text_and_a_readable_key_keeps_its_suffix() -> None:
    value = json.dumps("Prefers dark roast coffee.")
    digest = import_key("Prefers dark roast coffee.")
    assert embedding_texts("semantic", value, value, digest) == (value, value, "")
    framed = f"{value} (#coffee_order)"
    assert embedding_texts("semantic", value, value, "coffee_order") == (
        framed,
        framed,
        "coffee order",
    )
    # A key that only resembles a digest keeps its words.
    near = "import:" + "0" * 23
    assert build_excerpt(value, memory_key=near) == f"{value} (#{near})"
    # With no suffix to make room for, a long value keeps the whole clip.
    long = "x" * (EXCERPT_LIMIT + 50)
    assert build_excerpt(long, memory_key=digest) == "x" * EXCERPT_LIMIT


@pytest.mark.asyncio
async def test_an_imported_item_is_embedded_and_indexed_by_its_value_alone(harness) -> None:
    """The key is a digest with no words in it: the text embedded and lexically indexed
    is the value as stored, with no `(#key)` suffix, and no key-axis vector is built."""
    ch = _StoreCH()
    rec = harness(ch)
    await handle_memory_import(_input({"value": "Prefers dark roast coffee."}))
    (row,) = ch.rows_for("loom.memory")
    assert row["value"] == json.dumps("Prefers dark roast coffee.")
    assert {text for batch in rec.embedder.batches for text in batch} == {row["value"]}
    (embedding,) = rec.embedded
    assert embedding["content_excerpt"] == row["value"]
    assert embedding["memory_key_embedding_dim"] == 0


@pytest.mark.asyncio
async def test_a_readable_key_still_frames_its_value(harness) -> None:
    ch = _StoreCH()
    rec = harness(ch)
    bulk = MemoryBulkSetInput(
        **_IDENT, entries=[_BulkSetEntry(memory_key="coffee_order", value="Dark roast.")]
    )
    await _bulk_set_mod.handle_memory_bulk_set(bulk)
    framed = json.dumps("Dark roast.") + " (#coffee_order)"
    assert {text for batch in rec.embedder.batches for text in batch} == {framed, "coffee order"}
    (embedding,) = rec.embedded
    assert embedding["content_excerpt"] == framed
    assert embedding["memory_key_embedding_dim"] == rec.embedder.dim


@pytest.mark.asyncio
async def test_a_restatement_of_an_imported_key_is_embedded_as_the_import_was(harness) -> None:
    """memory.set (whose texts `embedding_texts` builds) and memory.bulk_set write a digest
    key's item under the text the import wrote, so the two vectors stay comparable."""
    value = "Prefers dark roast coffee."
    stored = json.dumps(value)
    assert embedding_texts("semantic", value, stored, import_key(value)) == (stored, stored, "")
    ch = _StoreCH()
    rec = harness(ch)
    bulk = MemoryBulkSetInput(
        **_IDENT, entries=[_BulkSetEntry(memory_key=import_key(value), value=value)]
    )
    await _bulk_set_mod.handle_memory_bulk_set(bulk)
    assert {text for batch in rec.embedder.batches for text in batch} == {stored}
    (embedding,) = rec.embedded
    assert (embedding["content_excerpt"], embedding["memory_key_embedding_dim"]) == (stored, 0)


# ---- a long item ------------------------------------------------------------

# About 5 KB of notes whose one distinctive term sits past the excerpt.
_LONG_ITEM = (
    "\n\n".join(
        f"Note {i}: the nightly export retried its upload and the queue drained by morning."
        for i in range(60)
    )
    + "\n\nThe export bucket is named saffron-ledger."
)
_UNSTORED = "Embedder down: "


@pytest.fixture
def chunk_writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    """Each chunk write the batch asks for: the write and the row it is over. A write
    over a value holding `_UNSTORED` stores no chunk, as one whose embedder failed."""
    calls: list[tuple[Any, dict[str, Any]]] = []

    async def _write(input: Any, *, head: dict[str, Any], **_: Any) -> int:
        calls.append((input, head))
        return 0 if _UNSTORED in input.value else 1

    monkeypatch.setattr("server.memory.app.set_chunks.write_set_chunks_fail_open", _write)
    return calls


@pytest.mark.asyncio
async def test_a_long_item_is_also_cut_into_chunks_over_its_row(harness, chunk_writes) -> None:
    """An item its excerpt does not hold whole is written as memory.set writes a long value:
    the row, then its chunks under its key, in the caller's identity and labelled as the
    row; a short item writes none."""
    assert "saffron" not in build_excerpt(json.dumps(_LONG_ITEM), memory_key=import_key("x"))
    ch = _StoreCH()
    harness(ch)
    out = await handle_memory_import(_input({"value": _LONG_ITEM}, {"value": "Likes tea."}))
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert (out.chunked, out.clipped) == (1, 0)
    rows = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    ((write, head),) = chunk_writes
    assert head == rows[import_key(_LONG_ITEM)]
    assert {k: getattr(write, k) for k in (*_IDENT, "memory_key", "memory_type", "value")} == {
        **_IDENT,
        "memory_key": import_key(_LONG_ITEM),
        "memory_type": "semantic",
        "value": _LONG_ITEM,
    }


@pytest.mark.asyncio
async def test_a_dry_run_counts_a_long_item_and_writes_no_chunk(harness, chunk_writes) -> None:
    ch = _StoreCH()
    harness(ch)
    out = await handle_memory_import(
        _input({"value": _LONG_ITEM}, {"value": "Likes tea."}, dry_run=True)
    )
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert (out.chunked, out.clipped) == (1, 0)
    assert chunk_writes == [] and ch.insert_calls == []


@pytest.mark.asyncio
async def test_an_item_past_the_chunk_cap_counts_as_clipped(
    harness, chunk_writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 2)
    ch = _StoreCH()
    harness(ch)
    dry = await handle_memory_import(_input({"value": _LONG_ITEM}, dry_run=True))
    out = await handle_memory_import(_input({"value": _LONG_ITEM}))
    assert (dry.chunked, dry.clipped) == (out.chunked, out.clipped) == (1, 1)
    assert len(chunk_writes) == 1


@pytest.mark.asyncio
async def test_an_item_whose_chunks_are_not_stored_is_not_counted(
    harness, chunk_writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The counts are of the chunks stored: an item whose chunk write stores none (its
    embedder failed, the key's head changed meanwhile, or its writer holds a `high` memory
    of the key) is neither chunked nor clipped, though its dry run counts it."""
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 2)
    lost = _UNSTORED + _LONG_ITEM
    ch = _StoreCH()
    harness(ch)
    dry = await handle_memory_import(_input({"value": lost}, {"value": _LONG_ITEM}, dry_run=True))
    out = await handle_memory_import(_input({"value": lost}, {"value": _LONG_ITEM}))
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert (dry.chunked, dry.clipped) == (2, 2)
    assert (out.chunked, out.clipped) == (1, 1)
    assert sorted(w.memory_key for w, _ in chunk_writes) == sorted(
        map(import_key, (lost, _LONG_ITEM))
    )


@pytest.mark.asyncio
async def test_a_cancelled_import_cancels_its_chunk_writes(
    harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call cancelled while its follow-ups run (its client gone, a shutdown) cancels the
    chunk writes beside them, rather than waiting them out first."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def _write(input: Any, **_: Any) -> int:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return 1

    async def _follow_ups(*_: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("server.memory.app.set_chunks.write_set_chunks_fail_open", _write)
    monkeypatch.setattr(_bulk_set_mod, "_bulk_follow_ups", _follow_ups)
    harness(_StoreCH())
    call = asyncio.create_task(handle_memory_import(_input({"value": _LONG_ITEM})))
    await asyncio.wait_for(started.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 5)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_only_a_written_embedded_item_that_is_no_duplicate_is_chunked(
    harness, chunk_writes
) -> None:
    """A `high` item is never embedded, a duplicate's canonical answers for it, and a
    re-run writes no row: none of them is chunked."""
    secret, near = "Badge 4242. " + _LONG_ITEM, "Again: " + _LONG_ITEM
    ch = _StoreCH()
    rec = harness(ch)
    rec.verdicts[near] = ConflictResult(verdict="duplicate", peers=[], duplicate_of_id="m-peer")
    out = await handle_memory_import(
        _input({"value": secret, "sensitivity": "high"}, {"value": near}, {"value": _LONG_ITEM})
    )
    assert _outcomes(out) == [("written", ""), ("written", "duplicate"), ("written", "")]
    assert out.chunked == 1
    assert [w.memory_key for w, _ in chunk_writes] == [import_key(_LONG_ITEM)]
    again = await handle_memory_import(_input({"value": _LONG_ITEM}))
    assert _outcomes(again) == [("skipped", "unchanged")]
    assert again.chunked == 0 and len(chunk_writes) == 1


def test_an_entry_written_alone_answers_its_write_chunk_plan() -> None:
    """A labelled entry is written alone by memory.set, which writes its chunks: the
    entry's result carries what that write's chunk step did, or on a dry run would do, and
    nothing for a merge, which stores no row."""
    entry = _BulkSetEntry(memory_key=import_key(_LONG_ITEM), value=_LONG_ITEM)
    label = LabelSet(entries=(), reach_removed=(), writer_rule="", writer_kind="")
    out = MemoryBulkSetOutput(written=[])
    for verdict, dry_run, chunks in [
        ("clear", False, SetChunks(chunked=True)),
        ("clear", True, SetChunks(chunked=True)),
        ("merge", True, SetChunks()),
    ]:
        done = MemorySetOutput(version=7, conflict_verdict=verdict, dry_run=dry_run)
        done._set_chunks = SetChunks(chunked=True)
        result = bulk_labels._answer_alone(entry, label, done, out, skipped=())
        assert result._set_chunks == chunks


# ---- writes ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_item_is_written_under_its_key_as_imported(harness) -> None:
    ch = _StoreCH()
    rec = harness(ch)
    known = datetime(2024, 5, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    out = await handle_memory_import(
        _input(
            {
                "value": "Dog is Biscuit.",
                "tags": ["pets"],
                "valid_at": known,
                "source_trace": "n/7",
            },
            {"value": "Deploys happen on Tuesday."},
        )
    )
    keys = [import_key("Dog is Biscuit."), import_key("Deploys happen on Tuesday.")]
    assert [(r.index, r.key) for r in out.results] == [(0, keys[0]), (1, keys[1])]
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert out.totals.model_dump() == {"written": 2, "held": 0, "skipped": 0, "refused": 0}
    rows = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    dog, deploys = rows[keys[0]], rows[keys[1]]
    assert dog["value"] == json.dumps("Dog is Biscuit.") and "pets" in dog["tags"]
    assert {dog["source_class"], deploys["source_class"]} == {"imported"}
    assert {r["source_class"] for r in rec.embedded} == {"imported"}
    # The source's time is the validity time, as naive UTC; creation is the server's.
    assert dog["valid_at"] == datetime(2024, 5, 1, 10, 0)
    assert abs(naive_utc_now() - dog["created_at"]) < timedelta(minutes=5)
    assert deploys["valid_at"] is None
    # An item that names no source is traced by its key.
    assert (dog["source_trace"], deploys["source_trace"]) == ("n/7", keys[1])


@pytest.mark.asyncio
async def test_reruns_write_nothing_new_and_reinforce_nothing(harness) -> None:
    """Three re-runs of two items add no row, no vector and no usage event."""
    ch = _StoreCH()
    rec = harness(ch)
    items = ({"value": "Dog is Biscuit."}, {"value": "Deploys happen on Tuesday."})
    first = await handle_memory_import(_input(*items))
    assert first.totals.written == 2
    rows, vectors = len(ch.rows_for("loom.memory")), len(rec.embedded)
    for _ in range(3):
        again = await handle_memory_import(_input(*items))
        assert _outcomes(again) == [("skipped", "unchanged"), ("skipped", "unchanged")]
        assert again.totals.model_dump() == {
            "written": 0,
            "held": 0,
            "skipped": 2,
            "refused": 0,
        }
    assert (len(ch.rows_for("loom.memory")), len(rec.embedded)) == (rows, vectors) == (2, 2)
    assert rec.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dedup_scope", ["identity", "session"])
async def test_the_item_imported_in_another_session_is_skipped(
    harness, monkeypatch, dedup_scope: str
) -> None:
    """The heads read spans sessions, so the key holding the text in another session is
    the item already imported, whatever scope the bulk write's own dedup has."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_bulk_dedup_scope", dedup_scope)
    value = "Dog is Biscuit."
    ch = _StoreCH(
        [
            _row(
                memory_key=import_key(value),
                session_id="earlier",
                memory_id="mid-1",
                content_sha256=sha256_value(value),
            )
        ]
    )
    rec = harness(ch)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", "unchanged")]
    assert ch.rows_for("loom.memory") == [] and rec.events == []


@pytest.mark.asyncio
async def test_a_rerun_keeps_the_stored_labels(harness) -> None:
    value = "Dog is Biscuit."
    ch = _StoreCH()
    harness(ch)
    await handle_memory_import(_input({"value": value, "tags": ["pets"]}))
    again = await handle_memory_import(_input({"value": value, "tags": ["animals"]}))
    assert _outcomes(again) == [("skipped", "unchanged")]
    (row,) = ch.rows_for("loom.memory")
    assert "pets" in row["tags"] and "animals" not in row["tags"]


@pytest.mark.asyncio
async def test_a_rerun_naming_another_sensitivity_says_the_stored_level_stands(harness) -> None:
    """The stored row keeps its level, and the entry says so rather than `unchanged`."""
    value = "Dog is Biscuit."
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    await handle_memory_import(_input({"value": value, "sensitivity": "low"}))
    again = await handle_memory_import(
        _input({"value": value, "sensitivity": "high", "category": "pets"})
    )
    assert [(r.outcome, r.reason, r.note) for r in again.results] == [
        ("skipped", "sensitivity_kept", "")
    ]
    (row,) = ch.rows_for("loom.memory")
    assert row["sensitivity"] == "low"
    same = await handle_memory_import(_input({"value": value, "sensitivity": "low"}))
    assert _outcomes(same) == [("skipped", "unchanged")]


# ---- an item that ends ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_items_end_is_stored_on_its_row_and_vector_in_utc(harness) -> None:
    """The bulk write stores the end on the memory row and the embedding row, the two
    a memory.set with that `valid_to` writes, and the answer counts it."""
    ch = _StoreCH()
    rec = harness(ch)
    ended = datetime(2024, 6, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    out = await handle_memory_import(
        _input(
            {"value": "Dog is Biscuit.", "valid_at": "2024-01-01T00:00:00Z", "valid_to": ended},
            {"value": "Deploys happen on Tuesday."},
        )
    )
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert out.valid_to_written == 1
    keys = [import_key("Dog is Biscuit."), import_key("Deploys happen on Tuesday.")]
    rows = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    vectors = {r["memory_key"]: r for r in rec.embedded}
    assert rows[keys[0]]["valid_at"] == datetime(2024, 1, 1)
    assert rows[keys[0]]["valid_to"] == vectors[keys[0]]["valid_to"] == datetime(2024, 6, 1, 10)
    assert rows[keys[1]]["valid_to"] is None and vectors[keys[1]]["valid_to"] is None


@pytest.mark.asyncio
async def test_a_rerun_of_an_ended_item_writes_nothing(harness) -> None:
    """The key holds the text past its end, so a re-run naming the same end, to the
    second, is unchanged and does not bring the item back."""
    value = "Dog is Biscuit."
    ch = _StoreCH()
    rec = harness(ch)
    await handle_memory_import(_input({"value": value, "valid_to": "2024-06-01T12:00:00+02:00"}))
    again = await handle_memory_import(
        _input({"value": value, "valid_to": "2024-06-01T10:00:00.400Z"})
    )
    assert _outcomes(again) == [("skipped", "unchanged")] and again.valid_to_written == 0
    assert (len(ch.rows_for("loom.memory")), len(rec.embedded)) == (1, 1)
    assert rec.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "2024-06-01T10:00:00Z"])
async def test_a_rerun_naming_another_end_says_the_stored_end_stands(
    harness, stored: str | None
) -> None:
    """The stored row keeps its end, none included (a row a server that does not read
    `valid_to` wrote), and the entry says so on a dry run and for real; its key holds
    the item, so its category is linked. An entry naming no end is unchanged."""
    value = "Dog is Biscuit."
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    await handle_memory_import(_input({"value": value, "valid_to": stored}))
    other = {"value": value, "valid_to": "2025-06-01T10:00:00Z", "category": "pets"}
    dry = await handle_memory_import(_input(other, dry_run=True))
    real = await handle_memory_import(_input(other))
    for out in (dry, real):
        assert [(r.outcome, r.reason, r.note) for r in out.results] == [
            ("skipped", "valid_to_kept", "")
        ]
        assert out.valid_to_written == 0
    (row,) = ch.rows_for("loom.memory")
    assert row["valid_to"] == (datetime(2024, 6, 1, 10) if stored else None)
    links = ch.rows_for("loom.memory_categories")
    assert [(r["memory_key"], r["category_id"]) for r in links] == [(import_key(value), "cat-1")]
    same = await handle_memory_import(_input({"value": value}))
    assert _outcomes(same) == [("skipped", "unchanged")]


@pytest.mark.asyncio
async def test_a_dry_run_counts_the_ends_it_would_write(harness) -> None:
    ch = _StoreCH()
    rec = harness(ch)
    out = await handle_memory_import(
        _input(
            {"value": "Dog is Biscuit.", "valid_to": "2024-06-01T10:00:00Z"},
            {"value": "Cat is Miso."},
            dry_run=True,
        )
    )
    assert out.dry_run is True and out.valid_to_written == 1
    assert _outcomes(out) == [("written", ""), ("written", "")]
    assert ch.insert_calls == [] and rec.embedded == []


@pytest.mark.asyncio
async def test_the_same_text_under_another_key_is_held_and_never_reinforced(harness) -> None:
    value = "Dog is Biscuit."
    ch = _StoreCH(
        [
            _row(
                memory_key="user_dog_name",
                memory_id="mid-keeper",
                content_sha256=sha256_value(value),
            )
        ]
    )
    rec = harness(ch)
    for _ in range(2):
        out = await handle_memory_import(_input({"value": value}))
        assert _outcomes(out) == [("held", "identity_duplicate")]
    assert out.results[0].held_by == "user_dog_name"
    assert out.totals.held == 1 and ch.rows_for("loom.memory") == []
    assert rec.events == []


@pytest.mark.asyncio
async def test_a_text_repeated_in_one_request_is_written_once(harness) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    item = {"value": "Dog is Biscuit.", "category": "pets"}
    out = await handle_memory_import(_input(item, item))
    assert _outcomes(out) == [("written", ""), ("skipped", "repeated")]
    assert out.results[0].key == out.results[1].key
    assert len(ch.rows_for("loom.memory")) == 1
    # The repeat's key holds the item, so its category is linked.
    links = ch.rows_for("loom.memory_categories")
    assert [(r["memory_key"], r["category_id"]) for r in links] == [(out.results[0].key, "cat-1")]


@pytest.mark.asyncio
async def test_a_repeat_counts_once_among_the_labels_applied(harness) -> None:
    """Fails when `labels_applied` counts a repeat, whose label is never computed: only
    the first entry of a text is labelled."""
    ch = _StoreCH()
    harness(ch)
    item = {"value": "Dog is Biscuit.", "labels": []}
    out = await handle_memory_import(_input(item, item, {"value": "Cat is Tom."}))
    assert _outcomes(out) == [("written", ""), ("skipped", "repeated"), ("written", "")]
    assert out.labels_applied == 1


def test_a_repeat_with_other_labels_is_refused() -> None:
    """A repeat is not written again, so labels it adds would be dropped."""
    with pytest.raises(pydantic.ValidationError, match="entries 0 and 1"):
        _input({"value": "Dog is Biscuit."}, {"value": "Dog is Biscuit.", "sensitivity": "high"})


@pytest.mark.asyncio
async def test_a_repeat_of_a_refused_entry_is_refused_as_it_was(harness) -> None:
    secret = "The launch code is zq-1."
    ch = _StoreCH()
    harness(ch, blacklist="launch code")
    out = await handle_memory_import(_input({"value": secret}, {"value": secret}))
    assert _outcomes(out) == [("refused", "blacklist"), ("refused", "blacklist")]
    assert out.results[0].message == out.results[1].message
    assert out.totals.refused == 2 and ch.rows_for("loom.memory") == []


# ---- deleted and superseded items ------------------------------------------


@pytest.mark.asyncio
async def test_a_rerun_leaves_an_item_its_owner_deleted_deleted(harness) -> None:
    """No live row holds a deleted key, so a bulk write alone would bring it back; the
    import reads the key's newest version, a tombstone, and skips it."""
    ch = _StoreCH(registry={"pets": "cat-1"})
    rec = harness(ch)
    item = {"value": "Dog is Biscuit.", "category": "pets"}
    await handle_memory_import(_input(item))
    (row,) = ch.rows_for("loom.memory")
    ch.rows.append(_tombstone(row))
    again = await handle_memory_import(_input(item, item))
    assert _outcomes(again) == [("skipped", "deleted"), ("skipped", "deleted")]
    assert len(ch.rows_for("loom.memory")) == 1 and rec.events == []
    assert len(ch.rows_for("loom.memory_categories")) == 1  # the first import's link only
    bulk = MemoryBulkSetInput(
        **_IDENT, entries=[_BulkSetEntry(memory_key=row["memory_key"], value="Dog is Biscuit.")]
    )
    assert (await _bulk_set_mod.handle_memory_bulk_set(bulk, dry_run=True)).written[0].version


@pytest.mark.asyncio
async def test_an_item_superseded_in_another_session_is_not_recreated(harness) -> None:
    """Identity dedup counts no superseded row, so another session would write the fact
    again as a new active row; the import skips the key its newest version retired."""
    value = "Deploys happen on Tuesday."
    retired = _row(
        memory_key=import_key(value),
        session_id="earlier",
        content_sha256=sha256_value(value),
        status="superseded",
        version=5,
    )
    ch = _StoreCH([retired])
    harness(ch)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", "superseded")]
    assert ch.rows_for("loom.memory") == []


@pytest.mark.asyncio
async def test_a_key_its_owner_corrected_is_left_corrected(harness) -> None:
    value = "Dog is Biscuit."
    corrected = _row(memory_key=import_key(value), value="Dog is Rex.", content_sha256="f" * 64)
    ch = _StoreCH([corrected])
    harness(ch)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", "revised")]
    assert ch.rows_for("loom.memory") == []


@pytest.mark.asyncio
async def test_a_key_restored_after_its_delete_is_unchanged(harness) -> None:
    ch = _StoreCH()
    harness(ch)
    item = {"value": "Dog is Biscuit."}
    await handle_memory_import(_input(item))
    (row,) = ch.rows_for("loom.memory")
    tombstone = _tombstone(row)
    ch.rows += [tombstone, {**row, "version": int(tombstone["version"]) + 1}]
    again = await handle_memory_import(_input(item))
    assert _outcomes(again) == [("skipped", "unchanged")]


# ---- outcome mapping -------------------------------------------------------


def test_every_verdict_a_bulk_write_refuses_names_its_check() -> None:
    # rejected_before refuses only a session capture held for review, which no import is.
    assert set(_import_mod._CHECK_OF) == REFUSED - {REJECTED_BEFORE}


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["s", "earlier"])
async def test_a_rejected_key_is_left_rejected_in_every_session(harness, session: str) -> None:
    """memory.reject flips the status in place, with no tombstone: the live-row lookup
    still sees the row, and identity dedup does not. The key stays rejected, whichever
    session imports it, and nothing is written or linked."""
    value = "Dog is Biscuit."
    rejected = _row(
        memory_key=import_key(value),
        session_id=session,
        content_sha256=sha256_value(value),
        status="rejected",
    )
    ch = _StoreCH([rejected], registry={"pets": "cat-1"})
    rec = harness(ch)
    out = await handle_memory_import(
        _input({"value": value, "category": "pets"}, {"value": "Cat is Miso."})
    )
    assert _outcomes(out) == [("skipped", "rejected"), ("written", "")]
    assert [r["memory_key"] for r in ch.rows_for("loom.memory")] == [import_key("Cat is Miso.")]
    assert ch.rows_for("loom.memory_categories") == [] and rec.events == []


@pytest.mark.asyncio
async def test_a_proposed_key_is_left_on_trial(harness) -> None:
    """A proposal moves only through memory.proposal_decide: importing its text does not
    write a new row or promote it."""
    value = "Deploys happen on Tuesday."
    proposal = _row(
        memory_key=import_key(value), content_sha256=sha256_value(value), status="proposed"
    )
    ch = _StoreCH([proposal])
    harness(ch)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", "proposed")]
    assert ch.rows_for("loom.memory") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["s", "earlier"])
async def test_a_concurrent_import_landing_after_the_read_is_unchanged(
    harness, monkeypatch, session: str
) -> None:
    """Another import of the same text lands between this import's read of the key and
    the bulk write's lookup: the skip gate (same session) or identity dedup (another
    session) finds the row, and the entry is skipped as unchanged, not crashed on."""
    value = "Dog is Biscuit."
    ch = _StoreCH()
    rec = harness(ch)
    read = memory_repo.key_heads_across_sessions

    async def _read_then_race(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        heads = await read(*args, **kwargs)
        ch.rows.append(
            _row(
                memory_key=import_key(value), session_id=session, content_sha256=sha256_value(value)
            )
        )
        return heads

    monkeypatch.setattr(memory_repo, "key_heads_across_sessions", _read_then_race)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", "unchanged")]
    assert ch.rows_for("loom.memory") == [] and rec.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("tombstoned", "deleted"),
        # A status a newer schema adds, which this build does not know.
        ("archived", "unknown"),
    ],
)
async def test_a_head_status_that_is_not_live_leaves_the_key_as_it_is(
    harness, caplog, status: str, reason: str
) -> None:
    value = "Dog is Biscuit."
    head = _row(memory_key=import_key(value), content_sha256=sha256_value(value), status=status)
    ch = _StoreCH([head])
    harness(ch)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("skipped", reason)]
    assert ch.rows_for("loom.memory") == []
    assert ("unknown head status" in caplog.text) == (reason == "unknown")


@pytest.mark.asyncio
async def test_a_pin_or_lock_landing_after_the_read_refuses_the_entry(harness, monkeypatch) -> None:
    """The heads read saw nothing; then the keys were pinned and locked with other text.
    The bulk write's own guards refuse the entries."""
    pinned, locked = "Dog is Biscuit.", "Cat is Miso."
    ch = _StoreCH()
    harness(ch)
    read = memory_repo.key_heads_across_sessions

    async def _read_then_race(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        heads = await read(*args, **kwargs)
        ch.rows += [
            _row(memory_key=import_key(pinned), content_sha256="0" * 64, pinned=1),
            _row(memory_key=import_key(locked), content_sha256="1" * 64, lock_mode="read_only"),
        ]
        return heads

    monkeypatch.setattr(memory_repo, "key_heads_across_sessions", _read_then_race)
    out = await handle_memory_import(_input({"value": pinned}, {"value": locked}))
    assert _outcomes(out) == [("refused", "pinned"), ("refused", "locked")]
    assert ch.rows_for("loom.memory") == []


# ---- the inherited checks, per entry ---------------------------------------


@pytest.mark.asyncio
async def test_the_refusals_and_corrected_keys_are_named(harness) -> None:
    """A pinned or locked key holding other text was corrected by its owner: it is left as
    `revised` before the bulk write's own pin and lock guards are reached."""
    plain, secret = "Deploys happen on Tuesday.", "The launch code is zq-1."
    pinned, locked, close = "Dog is Biscuit.", "Cat is Miso.", "Deploys happen on Friday."
    ch = _StoreCH(
        [
            _row(memory_key=import_key(pinned), content_sha256="0" * 64, pinned=1),
            _row(memory_key=import_key(locked), content_sha256="1" * 64, lock_mode="read_only"),
        ],
        registry={"pets": "cat-1"},
    )
    rec = harness(ch, blacklist="launch code")
    rec.verdicts[close] = ConflictResult(verdict="rejected", peers=[], pinned_blocker_id="m-pin")
    out = await handle_memory_import(
        _input(
            {"value": plain},
            {"value": secret},
            {"value": pinned, "category": "pets"},
            {"value": locked},
            {"value": close},
        )
    )
    assert _outcomes(out) == [
        ("written", ""),
        ("refused", "blacklist"),
        ("skipped", "revised"),
        ("skipped", "revised"),
        ("refused", "pinned_peer"),
    ]
    assert out.totals.model_dump() == {"written": 1, "held": 0, "skipped": 2, "refused": 2}
    assert [r["memory_key"] for r in ch.rows_for("loom.memory")] == [import_key(plain)]
    # A refused or skipped entry's category is not linked.
    assert ch.rows_for("loom.memory_categories") == []


@pytest.mark.asyncio
async def test_the_conflict_verdicts_that_write_or_hold_are_named(harness, monkeypatch) -> None:
    same, near = "Prod deploys are Tuesdays.", "Prod deploys happen Tuesdays."
    other = "Prod deploys are Fridays."
    ch = _StoreCH()
    rec = harness(ch)

    marks: list[tuple[str, list[str]]] = []

    async def _mark(*, org: str, namespace: str, new_memory_id: str, peer_ids: list[str]) -> str:
        marks.append((new_memory_id, peer_ids))  # the mark lands and flags the new row
        return "conflict"

    monkeypatch.setattr("server.memory.app.conflicts.mark_peers_conflicted", _mark)
    rec.verdicts[same] = ConflictResult(
        verdict="merge", peers=[], existing_memory_id="m-keep", existing_namespace="personal"
    )
    rec.verdicts[near] = ConflictResult(verdict="duplicate", peers=[], duplicate_of_id="m-peer")
    rec.verdicts[other] = ConflictResult(
        verdict="conflict",
        peers=[ConflictPeer("m-rival", "deploy_day", 0.9, False, "", agent="cursor", user_id="u")],
    )
    out = await handle_memory_import(_input({"value": same}, {"value": near}, {"value": other}))
    assert _outcomes(out) == [
        ("held", "merge"),
        ("written", "duplicate"),
        ("written", "conflicted"),
    ]
    rows = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    assert (rows[import_key(near)]["status"], rows[import_key(near)]["duplicate_of"]) == (
        "duplicate",
        "m-peer",
    )
    assert marks == [(rows[import_key(other)]["memory_id"], ["m-rival"])]
    assert rec.events == []  # the merge target is not reinforced


@pytest.mark.asyncio
async def test_an_item_that_retires_a_live_memory_says_so(harness, monkeypatch) -> None:
    """Under newest_wins the conflict check can answer `refines`: the item is written and
    retires the live memories it updates, and the entry names that."""
    value = "Prod deploys are Fridays."
    peer = ConflictPeer("m-old", "deploy_day", 0.9, False, "", agent="cursor", user_id="u")
    ch = _StoreCH()
    rec = harness(ch)
    rec.verdicts[value] = ConflictResult(verdict="refines", peers=[peer], refined_peers=[peer])
    retired: list[tuple[str, list[str]]] = []

    async def _refine(*, new_memory_key: str, refined_peers: list[Any], **_: Any) -> int:
        retired.append((new_memory_key, [p.memory_id for p in refined_peers]))
        return len(refined_peers)

    monkeypatch.setattr("server.memory.app.conflicts.apply_refines", _refine)
    out = await handle_memory_import(_input({"value": value}))
    assert _outcomes(out) == [("written", "refines")]
    assert retired == [(import_key(value), ["m-old"])]


_CAPITALS = [
    "The capital of Soviet Union is Moscow",
    "The capital of Soviet Union is Russellville",
    "The capital of Soviet Union is Paris",
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("valid_at", "active", "valid_to"),
    [
        (["2024-06-01T00:00:00Z", "2021-01-01T00:00:00"], {0}, None),  # newest first; naive is UTC
        (["2021-01-01T00:00:00", "2024-06-01T00:00:00Z"], {1}, None),
        ([None, None], {1}, None),  # undated: the later in the request
        (["2021-01-01T00:00:00Z", None], {1}, None),  # an undated item counts as said now
        ([None, "2021-01-01T00:00:00Z"], {0}, None),
        (["2024-06-01T00:00:00Z", None, "2021-01-01T00:00:00Z"], {1}, None),
        # An item that has ended neither retires another nor is retired.
        (["2024-06-01T00:00:00Z", None], {0, 1}, [None, "2021-01-01T00:00:00Z"]),
        ([None, "2024-06-01T00:00:00Z"], {0, 1}, ["2021-01-01T00:00:00Z", None]),
        # One whose end is still ahead counts as said now, as an undated one does: the
        # later in the request.
        ([None, None], {1}, ["2025-01-01T00:00:00Z", None]),
    ],
)
async def test_an_import_keeps_the_newest_statement_of_an_attribute(
    harness,
    monkeypatch,
    valid_at: list[str | None],
    active: set[int],
    valid_to: list[str | None] | None,
) -> None:
    """Under newest_wins, entries stating one attribute differently: whatever order the
    source exported them in, only the newest stays active beside those that have ended, and
    each result keeps its own entry's key."""

    async def _row(*_: Any, **__: Any) -> dict[str, Any]:
        return {"default_conflict_policy": "newest_wins"}

    monkeypatch.setattr("server.memory.store.conflicts.namespace_write_row", _row)
    # An undated item is said at this time, and an end at or before it has passed.
    for clock in (_import_mod, temporal_sql):
        monkeypatch.setattr(clock, "naive_utc_now", lambda: datetime(2024, 9, 1))
    ch = _StoreCH()
    harness(ch)
    ends = valid_to or [None] * len(valid_at)
    entries = [
        {"value": value, "valid_at": at, "valid_to": end}
        for value, at, end in zip(_CAPITALS[: len(valid_at)], valid_at, ends, strict=True)
    ]
    out = await handle_memory_import(_input(*entries))
    assert [r.key for r in out.results] == [import_key(e["value"]) for e in entries]
    assert {r.outcome for r in out.results} == {"written"}
    status = {json.loads(r["value"]): r["status"] for r in ch.rows_for("loom.memory")}
    assert [status[e["value"]] for e in entries] == [
        "active" if i in active else "superseded" for i in range(len(entries))
    ]


@pytest.mark.asyncio
async def test_an_import_never_runs_the_value_update_linker(harness, monkeypatch) -> None:
    """The extraction path's linker may retire a live memory one value token away; an
    import leaves updates to its conflict verdict, whatever the setting says."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_extract_value_updates", True)
    linked: list[Any] = []

    async def _link(**kw: Any) -> Any:
        linked.append(kw)
        return SimpleNamespace(links=[])

    monkeypatch.setattr("server.memory.app.value_updates.link_value_updates", _link)
    ch = _StoreCH()
    harness(ch)
    out = await handle_memory_import(_input({"value": "Dog is Biscuit."}))
    assert _outcomes(out) == [("written", "")] and linked == []


@pytest.mark.asyncio
async def test_the_sensitivity_rule_applies_to_an_imported_item(harness) -> None:
    ch = _StoreCH()
    rec = harness(ch)
    await handle_memory_import(
        _input({"value": "Badge number is 4242.", "sensitivity": "high"}, {"value": "Likes tea."})
    )
    by_key = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    assert by_key[import_key("Badge number is 4242.")]["sensitivity"] == "high"
    # A high row is never embedded.
    assert [r["memory_key"] for r in rec.embedded] == [import_key("Likes tea.")]


# ---- dry run ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dry_run_makes_every_check_and_writes_nothing(harness) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    rec = harness(ch, blacklist="launch code")
    out = await handle_memory_import(
        _input(
            {"value": "Dog is Biscuit.", "category": "pets"},
            {"value": "The launch code is zq-1."},
            {"value": "Cat is Miso.", "category": "nope"},
            dry_run=True,
        )
    )
    assert out.dry_run is True
    assert [(r.outcome, r.reason, r.note) for r in out.results] == [
        ("written", "", ""),
        ("refused", "blacklist", ""),
        ("written", "", "category_unregistered"),
    ]
    assert ch.insert_calls == [] and rec.embedded == []
    assert rec.events == [] and rec.audits == []
    # The checks ran: the values were embedded for the conflict check.
    assert rec.embedder.batches


@pytest.mark.asyncio
async def test_a_dry_run_answers_every_outcome_the_real_run_does(harness) -> None:
    """One request reaching every outcome and reason answers the same dry and for real,
    and the dry run writes no row, vector, event or audit row."""
    texts = {
        "plain": "Deploys happen on Tuesday.",
        "secret": "The launch code is zq-1.",
        "pinned": "Dog is Biscuit.",
        "locked": "Cat is Miso.",
        "close": "Deploys happen on Friday.",
        "same": "Prod deploys are Tuesdays.",
        "near": "Prod deploys happen Tuesdays.",
        "elsewhere": "The wiki lives at docs.example.test.",
        "held": "Lunch is at noon.",
        "deleted": "Standup is at nine.",
        "retired": "Retro is on Friday.",
        "rejected": "Lunch moved to one.",
        "proposed": "Demos are on Thursday.",
    }
    deleted = _row(
        memory_key=import_key(texts["deleted"]),
        content_sha256=sha256_value(texts["deleted"]),
        version=1,
    )
    ch = _StoreCH(
        [
            _row(memory_key=import_key(texts["pinned"]), content_sha256="0" * 64, pinned=1),
            _row(
                memory_key=import_key(texts["locked"]),
                content_sha256="1" * 64,
                lock_mode="read_only",
            ),
            _row(memory_key="wiki_location", content_sha256=sha256_value(texts["elsewhere"])),
            _row(memory_key=import_key(texts["held"]), content_sha256=sha256_value(texts["held"])),
            deleted,
            _tombstone(deleted),
            _row(
                memory_key=import_key(texts["retired"]),
                session_id="earlier",
                content_sha256=sha256_value(texts["retired"]),
                status="superseded",
            ),
            _row(
                memory_key=import_key(texts["rejected"]),
                content_sha256=sha256_value(texts["rejected"]),
                status="rejected",
            ),
            _row(
                memory_key=import_key(texts["proposed"]),
                session_id="earlier",
                content_sha256=sha256_value(texts["proposed"]),
                status="proposed",
            ),
        ]
    )
    rec = harness(ch, blacklist="launch code")
    rec.verdicts[texts["close"]] = ConflictResult(
        verdict="rejected", peers=[], pinned_blocker_id="m-pin"
    )
    rec.verdicts[texts["same"]] = ConflictResult(
        verdict="merge", peers=[], existing_memory_id="m-keep", existing_namespace="personal"
    )
    rec.verdicts[texts["near"]] = ConflictResult(
        verdict="duplicate", peers=[], duplicate_of_id="m-peer"
    )
    entries = [{"value": text} for text in texts.values()]
    entries += [{"value": texts["plain"]}, {"value": texts["secret"]}]
    expected = [
        ("written", ""),
        ("refused", "blacklist"),
        ("skipped", "revised"),
        ("skipped", "revised"),
        ("refused", "pinned_peer"),
        ("held", "merge"),
        ("written", "duplicate"),
        ("held", "identity_duplicate"),
        ("skipped", "unchanged"),
        ("skipped", "deleted"),
        ("skipped", "superseded"),
        ("skipped", "rejected"),
        ("skipped", "proposed"),
        ("skipped", "repeated"),
        ("refused", "blacklist"),
    ]
    dry = await handle_memory_import(_input(*entries, dry_run=True))
    assert _outcomes(dry) == expected and dry.dry_run is True
    assert ch.insert_calls == [] and rec.embedded == []
    assert rec.events == [] and rec.audits == []
    real = await handle_memory_import(_input(*entries))
    assert _outcomes(real) == expected and real.dry_run is False
    assert sorted(r["memory_key"] for r in ch.rows_for("loom.memory")) == sorted(
        [import_key(texts["plain"]), import_key(texts["near"])]
    )


# ---- categories ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_registered_category_is_linked_and_an_unregistered_one_noted(harness) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    rec = harness(ch)
    out = await handle_memory_import(
        _input(
            {"value": "Dog is Biscuit.", "category": "pets"},
            {"value": "Cat is Miso.", "category": "nope"},
        )
    )
    assert [(r.outcome, r.note) for r in out.results] == [
        ("written", ""),
        ("written", "category_unregistered"),
    ]
    links = ch.rows_for("loom.memory_categories")
    assert [(r["memory_key"], r["category_id"], r["tombstoned_at"]) for r in links] == [
        (import_key("Dog is Biscuit."), "cat-1", None)
    ]
    audited = dict(rec.audits)
    assert audited["memory.import"]["subject"]["category_links"] == [
        {"memory_key": import_key("Dog is Biscuit."), "category": "pets"}
    ]
    # The audit rows hold keys and hashes, never the text.
    assert "content_sha256" in audited["memory.bulk_set"]["subject"]
    assert "Biscuit" not in json.dumps(rec.audits, default=str)


@pytest.mark.asyncio
async def test_the_batchs_audit_row_names_each_entrys_declaration(
    harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry the batch writes leaves its label's declaration out of the
    call's audit row: a bot's `labels: []` there would be audited nowhere, where the same
    write alone records it on its receipt."""
    from server.memory.domain.labels import LabelSet

    rec = harness(_StoreCH())
    computed = LabelSet((), (), "bot", "service_account")
    external = LabelSet((), (), "bot", "service_account", declaration="external")

    async def entry_label(ctx: Any, declared: labels.Declared, **_: Any) -> LabelSet:
        return external if declared.labels == () else computed

    monkeypatch.setattr(labels, "entry_label", entry_label)
    out = await handle_memory_import(
        _input({"value": "Dog is Biscuit.", "labels": []}, {"value": "Cat is Miso."})
    )
    assert _outcomes(out) == [("written", ""), ("written", "")]
    subject = dict(rec.audits)["memory.bulk_set"]["subject"]
    assert (subject["writer_rule"], subject["writer_kind"]) == ("bot", "service_account")
    assert subject["labels"] == {
        import_key("Dog is Biscuit."): {
            "label_checked": True,
            "declaration": "external",
            "derived_from_run": "",
        }
    }


@pytest.mark.asyncio
async def test_an_entry_its_label_refuses_is_answered_refused_with_the_reason(
    harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry whose `labels` declare an access mirror, or whose per-item reads
    pass what one row carries, is answered as a key that holds its text already
    (`skipped`, `unchanged`): its write was refused and nothing was stored."""
    from server.core.errors import DerivedFromMirrorError, PerItemLabelOverLimitError
    from server.memory.domain.labels import LabelSet

    harness(_StoreCH())
    mirror = "acl-0123456789abcdef01234567"

    async def entry_label(ctx: Any, declared: labels.Declared, **_: Any) -> Any:
        if declared.labels == (mirror,):
            return DerivedFromMirrorError(f"names {mirror}", namespaces=[mirror])
        if declared.labels == ("wide",):
            return PerItemLabelOverLimitError(cause="kept_limit")
        return LabelSet((), (), "bot", "service_account")

    monkeypatch.setattr(labels, "entry_label", entry_label)
    out = await handle_memory_import(
        _input(
            {"value": "Dog is Biscuit.", "labels": [mirror]},
            {"value": "Cat is Miso.", "labels": ["wide"]},
            {"value": "Fish is Bubbles."},
        )
    )
    assert _outcomes(out) == [
        ("refused", "derived_from_mirror"),
        ("refused", "per_item_label_over_limit"),
        ("written", ""),
    ]
    assert out.results[0].message == f"names {mirror}"


@pytest.mark.asyncio
async def test_a_rerun_links_a_category_registered_since(harness) -> None:
    ch = _StoreCH()
    harness(ch)
    item = {"value": "Dog is Biscuit.", "category": "pets"}
    first = await handle_memory_import(_input(item))
    assert first.results[0].note == "category_unregistered"
    assert ch.rows_for("loom.memory_categories") == []
    ch.registry["pets"] = "cat-1"
    again = await handle_memory_import(_input(item))
    assert (again.results[0].outcome, again.results[0].note) == ("skipped", "")
    links = ch.rows_for("loom.memory_categories")
    assert [r["memory_key"] for r in links] == [import_key("Dog is Biscuit.")]


@pytest.mark.asyncio
async def test_a_rerun_leaves_a_rescinded_link_rescinded_and_audits_nothing(harness) -> None:
    from server.memory.store import categories

    ch = _StoreCH(registry={"pets": "cat-1"})
    rec = harness(ch)
    item = {"value": "Dog is Biscuit.", "category": "pets"}
    await handle_memory_import(_input(item))
    key = import_key("Dog is Biscuit.")
    await categories.link("test", "personal", [(key, "cat-1")], tombstone=True, ch=ch)
    rec.audits.clear()
    again = await handle_memory_import(_input(item))
    assert (again.results[0].outcome, again.results[0].note) == ("skipped", "category_rescinded")
    links = ch.rows_for("loom.memory_categories")
    assert len(links) == 2 and links[-1]["tombstoned_at"] is not None
    assert "memory.import" not in dict(rec.audits)


@pytest.mark.asyncio
async def test_a_rerun_adds_no_link_already_stored(harness) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    rec = harness(ch)
    item = {"value": "Dog is Biscuit.", "category": "pets"}
    await handle_memory_import(_input(item))
    rec.audits.clear()
    again = await handle_memory_import(_input(item))
    assert (again.results[0].outcome, again.results[0].note) == ("skipped", "")
    assert len(ch.rows_for("loom.memory_categories")) == 1
    assert "memory.import" not in dict(rec.audits)


@pytest.mark.parametrize(
    ("outcome", "reason", "linkable", "registered", "stored_live", "note"),
    [
        ("written", "", False, True, None, "category_refused"),
        ("written", "", True, False, None, "category_unregistered"),
        ("skipped", "revised", True, True, True, ""),  # a live link stays and says nothing
        ("written", "", True, True, False, "category_rescinded"),
        ("refused", "blacklist", True, True, None, "category_not_linked"),
        ("held", "merge", True, True, None, "category_not_linked"),
        ("written", "", True, True, None, ""),  # no note: the key is linked
        ("skipped", "unchanged", True, True, None, ""),
        ("skipped", "repeated", True, True, None, ""),
    ],
)
def test_the_category_note_of_each_case(
    outcome: str,
    reason: str,
    linkable: bool,
    registered: bool,
    stored_live: bool | None,
    note: str,
) -> None:
    from server.memory.domain.memory_import import category_note

    got = category_note(
        outcome,
        reason,
        linkable=linkable,
        registered=registered,
        stored_live=stored_live,
    )
    assert got == note


@pytest.mark.asyncio
async def test_a_corrected_key_keeps_its_link_and_answers_no_note(harness) -> None:
    """The key was imported and linked, then its owner corrected it: the re-run answers
    `revised` and says nothing about a category the key is still linked to."""
    value = "Dog is Biscuit."
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    item = {"value": value, "category": "pets"}
    await handle_memory_import(_input(item))
    ch.rows.append(_row(memory_key=import_key(value), version=2**62, content_sha256="f" * 64))
    again = await handle_memory_import(_input(item))
    assert [(r.outcome, r.reason, r.note) for r in again.results] == [("skipped", "revised", "")]
    assert len(ch.rows_for("loom.memory_categories")) == 1


@pytest.mark.asyncio
async def test_a_category_on_an_entry_its_key_does_not_hold_is_not_linked(harness) -> None:
    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch, blacklist="launch code")
    out = await handle_memory_import(_input({"value": "The launch code is 1.", "category": "pets"}))
    assert [(r.outcome, r.note) for r in out.results] == [("refused", "category_not_linked")]
    assert ch.rows_for("loom.memory_categories") == []


@pytest.mark.asyncio
async def test_a_token_bounded_to_one_user_links_no_category(harness, monkeypatch) -> None:
    """A category link has no user axis, so a user-pinned token links none (it is refused
    memory.assign_category too); the item is still written."""
    from server.identity.domain.read_scope import ReadFilters

    ch = _StoreCH(registry={"pets": "cat-1"})
    harness(ch)
    pinned = ReadFilters(scope="own_user", user_id="u", session_id=None)
    monkeypatch.setattr(_import_mod, "request_scope", lambda: pinned)
    out = await handle_memory_import(
        _input({"value": "Dog is Biscuit.", "category": "pets"}, {"value": "Cat is Miso."})
    )
    assert [(r.outcome, r.note) for r in out.results] == [
        ("written", "category_refused"),
        ("written", ""),
    ]
    assert ch.rows_for("loom.memory_categories") == []
    assert len(ch.rows_for("loom.memory")) == 2


# ---- bounds and declaration ------------------------------------------------


def test_201_entries_are_refused_and_200_accepted() -> None:
    entries = [{"value": f"fact {i}"} for i in range(MAX_IMPORT_ENTRIES + 1)]
    with pytest.raises(pydantic.ValidationError) as caught:
        MemoryImportInput(**_IDENT, entries=entries)
    assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [(("entries",), "too_long")]
    assert len(MemoryImportInput(**_IDENT, entries=entries[:-1]).entries) == 200
    with pytest.raises(pydantic.ValidationError):
        MemoryImportInput(**_IDENT, entries=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk_cap", [0, 50, 200])
async def test_every_entry_is_checked_whatever_the_bulk_cap_says(
    harness, monkeypatch, bulk_cap: int
) -> None:
    """Whatever the bulk write's cap (0, 50 or the default 200), a full import checks
    every entry: the 151st, too close to a pinned memory, is refused, not written unchecked."""
    from server.settings import settings

    monkeypatch.setattr(settings, "bulk_conflict_check_max_entries", bulk_cap)
    rec = harness(_StoreCH())
    entries = [{"value": f"Fact number {i}."} for i in range(MAX_IMPORT_ENTRIES)]
    rec.verdicts["Fact number 150."] = ConflictResult(
        verdict="rejected", peers=[], pinned_blocker_id="m-pin"
    )
    checked: list[str] = []

    async def _check(**kw: Any) -> ConflictResult:
        value = json.loads(kw["new_value"])
        checked.append(value)
        return rec.verdicts.get(value, ConflictResult(verdict="clear", peers=[]))

    monkeypatch.setattr("server.memory.app.conflicts.check_on_commit", _check)
    out = await handle_memory_import(_input(*entries))
    assert sorted(checked) == sorted(e["value"] for e in entries)
    assert (out.results[150].outcome, out.results[150].reason) == ("refused", "pinned_peer")
    assert out.totals.model_dump() == {
        "written": MAX_IMPORT_ENTRIES - 1,
        "held": 0,
        "skipped": 0,
        "refused": 1,
    }


@pytest.mark.asyncio
async def test_a_bulk_write_checks_up_to_its_setting_unless_its_caller_names_a_cap(
    harness, monkeypatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "bulk_conflict_check_max_entries", 1)
    harness(_StoreCH())
    bulk = MemoryBulkSetInput(
        **_IDENT,
        entries=[_BulkSetEntry(memory_key=f"k{i}", value=f"Fact {i}.") for i in range(3)],
    )
    by_setting = await _bulk_set_mod.handle_memory_bulk_set(bulk, dry_run=True)
    named = await _bulk_set_mod.handle_memory_bulk_set(bulk, dry_run=True, conflict_check_cap=3)
    assert (by_setting.unchecked, named.unchecked) == (2, 0)


@pytest.mark.parametrize(
    ("entry", "loc"),
    [
        ({"value": ""}, ("entries", 0, "value")),
        ({"value": " \n\t"}, ("entries", 0, "value")),
        ({"value": "x" * 30_001}, ("entries", 0, "value")),
        ({"value": "v", "tags": ["t"] * 65}, ("entries", 0, "tags")),
        ({"value": "v", "tags": ["t" * 257]}, ("entries", 0, "tags", 0)),
        ({"value": "v", "source_trace": "s" * 513}, ("entries", 0, "source_trace")),
        ({"value": "v", "source_trace": "memory.delete_version:x"}, ("entries", 0, "source_trace")),
        ({"value": "v", "category": "c" * 257}, ("entries", 0, "category")),
        ({"value": "v", "sensitivity": "secret"}, ("entries", 0, "sensitivity")),
        ({"value": "v", "valid_at": "1850-01-01T00:00:00Z"}, ("entries", 0, "valid_at")),
        ({"value": "v", "valid_to": "2200-01-01T00:00:00Z"}, ("entries", 0, "valid_to")),
        # An end in the start's second: the columns hold both to the second.
        (
            {
                "value": "v",
                "valid_at": "2024-01-01T00:00:00Z",
                "valid_to": "2024-01-01T00:00:00.9Z",
            },
            ("entries", 0, "valid_to"),
        ),
        # An end before the start, compared in UTC.
        (
            {
                "value": "v",
                "valid_at": "2024-01-01T02:00:00+02:00",
                "valid_to": "2023-12-31T23:59:59Z",
            },
            ("entries", 0, "valid_to"),
        ),
    ],
)
def test_an_entry_out_of_bounds_is_refused_by_its_own_field(
    entry: dict[str, Any], loc: tuple[Any, ...]
) -> None:
    """Every bound is a field constraint: the refusal names the field, never the model."""
    with pytest.raises(pydantic.ValidationError) as caught:
        MemoryImportInput(**_IDENT, entries=[entry])
    assert [e["loc"] for e in caught.value.errors()] == [loc]


def test_the_op_is_an_experimental_writer_op_called_by_name_over_mcp() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS, op_toolsets

    op = OPERATIONS_BY_NAME["memory.import"]
    assert (op.required_role, op.idempotent, op.audit, op.maturity) == (
        Role.WRITER,
        True,
        False,
        "experimental",
    )
    assert op.mcp_tool_name == "loom_memory_import" and not op.read_only
    assert op.name not in _MCP_HIDDEN_OPS and op_toolsets(op.name) == []


def test_the_op_draws_from_its_own_rate_class() -> None:
    from server.core.ratelimit import op_class_for

    assert op_class_for("memory.import") == "memory.import"


def test_repeats_with_one_time_in_two_zone_spellings_are_the_same_entry() -> None:
    """A naive time is UTC: `...Z` and the same time without a zone are one entry."""
    entries = [
        {"value": "Dog is Biscuit.", "valid_at": "2024-01-01T00:00:00Z"},
        {"value": "Dog is Biscuit.", "valid_at": "2024-01-01T00:00:00"},
    ]
    parsed = MemoryImportInput(**_IDENT, entries=entries)
    assert parsed.entries[0].valid_at == parsed.entries[1].valid_at == datetime(2024, 1, 1)


def test_repeats_with_one_stored_end_are_the_same_entry() -> None:
    """Two zone spellings of one time, and a fraction of its second, which the column
    does not hold, are one end."""
    entries = [
        {"value": "Dog is Biscuit.", "valid_to": "2024-06-01T12:00:00+02:00"},
        {"value": "Dog is Biscuit.", "valid_to": "2024-06-01T10:00:00"},
        {"value": "Dog is Biscuit.", "valid_to": "2024-06-01T10:00:00.4Z"},
    ]
    parsed = MemoryImportInput(**_IDENT, entries=entries)
    assert {e.valid_to for e in parsed.entries} == {datetime(2024, 6, 1, 10)}


def test_a_repeat_with_another_end_is_refused() -> None:
    """A repeat is not written again, so the end it names would be dropped."""
    with pytest.raises(pydantic.ValidationError, match="entries 0 and 1"):
        _input(
            {"value": "Dog is Biscuit.", "valid_to": "2024-06-01T10:00:00Z"},
            {"value": "Dog is Biscuit.", "valid_to": "2025-06-01T10:00:00Z"},
        )


def test_an_end_after_the_start_is_compared_in_utc() -> None:
    """01:00 at UTC+2 is 23:00 UTC the day before, so an end at midnight UTC is after it,
    and an end one second after the start is too."""
    parsed = MemoryImportInput(
        **_IDENT,
        entries=[
            {
                "value": "Dog is Biscuit.",
                "valid_at": "2024-01-01T01:00:00+02:00",
                "valid_to": "2024-01-01T00:00:00Z",
            },
            {
                "value": "Cat is Miso.",
                "valid_at": "2024-01-01T00:00:00Z",
                "valid_to": "2024-01-01T00:00:01Z",
            },
        ],
    )
    assert [(e.valid_at, e.valid_to) for e in parsed.entries] == [
        (datetime(2023, 12, 31, 23), datetime(2024, 1, 1)),
        (datetime(2024, 1, 1), datetime(2024, 1, 1, 0, 0, 1)),
    ]


@pytest.mark.asyncio
async def test_an_entry_the_blacklist_could_not_check_names_that_reason(
    harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Told apart from a match: sent in a smaller import it is checked."""
    from server.memory.app import blacklist_guard as bl

    ch = _StoreCH()
    harness(ch)
    long_text = "A note too long to check in what is left of this request's budget."

    async def _find(*, org: str, namespace: str, value: str, policy: Any = None) -> Any:
        if "too long" in value:
            return bl._over_budget(org, namespace, "namespace", len(value), 300, alone=False)
        return None

    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", _find)
    out = await handle_memory_import(_input({"value": long_text}, {"value": "Dog is Biscuit."}))
    assert _outcomes(out) == [("refused", "blacklist_unchecked"), ("written", "")]
    assert out.totals.refused == 1


@pytest.mark.asyncio
@pytest.mark.suite_gate
async def test_a_suite_refusal_reads_refused_checks_required(harness) -> None:
    """Fails when an item a required regression suite holds ends the import, is written,
    or is reported without the hash to record results under; a dry run must agree."""
    from server.memory.domain.suite_gate import Check, SuiteAnswer
    from server.memory.store import suite_gate

    held_text, free_text = "Deploys go out on Friday.", "Dog is Biscuit."

    async def _required(org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        return SuiteAnswer(
            answered=frozenset((org, namespace, key, sha) for key, sha in pairs),
            checks={
                (org, namespace, key, sha): Check("deploys", 2, "missing")
                for key, sha in pairs
                if sha == sha256_value(held_text)
            },
        )

    before = suite_gate._reader
    suite_gate.use_reader(_required)
    try:
        ch = _StoreCH()
        harness(ch)
        entries = ({"value": held_text}, {"value": free_text}, {"value": held_text})
        dry = await handle_memory_import(_input(*entries, dry_run=True))
        assert ch.rows_for("loom.memory") == []
        out = await handle_memory_import(_input(*entries))
    finally:
        suite_gate.use_reader(before)

    expected = [("refused", "checks_required"), ("written", ""), ("refused", "checks_required")]
    assert _outcomes(out) == _outcomes(dry) == expected
    assert [r.content_sha256 for r in out.results] == [r.content_sha256 for r in dry.results]
    assert [r.content_sha256 for r in out.results] == [
        sha256_value(held_text),
        "",
        sha256_value(held_text),
    ]
    assert out.totals.model_dump() == {"written": 1, "held": 0, "skipped": 0, "refused": 2}
    assert [json.loads(r["value"]) for r in ch.rows_for("loom.memory")] == [free_text]


async def test_a_key_is_judged_against_the_version_its_writer_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an import skips an entry against a shadow version its writer may not
    read, which would confirm that text exists under a label, or keeps an older version
    over the newer one it is served."""
    from server.core import label_scope

    heads = {
        "c": [
            {"memory_key": "newer-apart", "deleted": False, "head_version": 1},
            {"memory_key": "hidden", "deleted": True, "head_version": 4},
            {"memory_key": "gone", "deleted": True, "head_version": 2},
        ],
        "c~derived": [
            {
                "memory_key": "newer-apart",
                "deleted": False,
                "head_version": 5,
                "head_label_set_id": 7,
            },
            {"memory_key": "hidden", "deleted": False, "head_version": 6, "head_label_set_id": 9},
        ],
    }

    async def key_heads(org: str, ns: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return heads[ns]

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=("c",), shadows={"c~derived": (7,)}, loaded={"c~derived": frozenset({7, 9})}
        )

    monkeypatch.setattr(memory_repo, "key_heads_across_sessions", key_heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    body = MemoryImportInput(org="acme", namespace="c", agent="a", entries=[{"value": "x"}])
    got = await _import_mod._key_heads(body, ["newer-apart", "hidden", "gone"], None)
    assert sorted((h["memory_key"], h["namespace"], h["version"]) for h in got) == [
        ("gone", "c", 2),
        ("hidden", "c", 4),
        ("newer-apart", "c~derived", 5),
    ]


async def test_a_key_is_read_under_the_namespace_alone_when_no_shadow_set_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an import reads its keys under the derived shadow for a writer whose
    label scope admits no label set there: no version under it can be served, and each
    read is a sequentially consistent statement."""
    from server.core import label_scope

    read: list[str] = []

    async def key_heads(org: str, ns: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        read.append(ns)
        return [{"memory_key": "k", "deleted": False, "head_version": 3}]

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("c",))

    monkeypatch.setattr(memory_repo, "key_heads_across_sessions", key_heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    body = MemoryImportInput(org="acme", namespace="c", agent="a", entries=[{"value": "x"}])
    got = await _import_mod._key_heads(body, ["k"], None)
    assert read == ["c"]
    assert [(h["memory_key"], h["namespace"], h["version"]) for h in got] == [("k", "c", 3)]


async def test_a_key_is_judged_under_a_capped_shadow_as_a_read_admits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an import leaves out a derived shadow whose label sets the loader capped,
    or judges a version there without its `input_namespaces`: a read admits that version,
    so a re-run would not find the entry an earlier run stored there and would write it
    again. The version's set, which the capped loader did not reach, is read by id in the
    import's org and holds no kept entry (`labels.with_capped_kept`)."""
    from server.auth import namespace_labels
    from server.core import label_scope

    entries = ["r1#0"]
    read: list[str] = []
    by_id: list[tuple[str, str]] = []

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        by_id.append((org, shadow))
        return {i: tuple(entries) for i in ids}

    async def key_heads(org: str, ns: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        read.append(ns)
        if ns != "c~derived":
            return []
        head = {"memory_key": "k", "deleted": False, "head_version": 5}
        return [
            {
                **head,
                "head_label_set_id": label_scope.label_identity(entries, 0),
                "head_input_namespaces": entries,
            }
        ]

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=("c",),
            capped=frozenset({"c~derived"}),
            org="acme",
            admit=label_scope.AdmitContext(allowed=frozenset(entries)),
        )

    monkeypatch.setattr(memory_repo, "key_heads_across_sessions", key_heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
    body = MemoryImportInput(org="acme", namespace="c", agent="a", entries=[{"value": "x"}])
    got = await _import_mod._key_heads(body, ["k"], None)
    assert read == ["c", "c~derived"] and by_id == [("acme", "c~derived")]
    assert [(h["memory_key"], h["namespace"], h["version"]) for h in got] == [("k", "c~derived", 5)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", ["own_only", "per_item_own"])
async def test_a_key_is_judged_against_the_writers_own_row_of_a_set_read_on_its_own_rows(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The keys' heads read on clickhouse-local under a scope that reads set 7 of the shadow
    on the writer's own rows alone, as a set read on those rows alone
    (`LabelScope.own_only`) or as a readable set that carries items under per-item `own`:
    the writer's own row there is the version its entry is compared with, as the bulk
    write's pair read serves it (`labels.key_pairs`), and another writer's row of that set
    is never compared. Fails when the shadow is left out, or its heads are judged with no
    writer, which compares a re-run with no version and writes it again over the writer's
    own row."""
    from server.core import label_scope, per_item_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    def head(key: str, actor: str) -> dict[str, Any]:
        return {
            "org": "acme", "namespace": "c~derived", "agent": "a", "user_id": "-",
            "session_id": "-", "memory_key": key, "version": 2, "actor": actor,
            "label_set_id": 7, "input_namespaces": ["r1#0"],
        }  # fmt: skip

    ch = LocalCH(
        ddl("memory"), insert_sql("loom.memory", [head("mine", "sa:x"), head("theirs", "sa:y")])
    )
    own = {"c~derived": frozenset({7})}
    held = (
        label_scope.LabelScope(targets=("c",), own_only=own, own_actor="sa:x", loaded=own)
        if kind == "own_only"
        else label_scope.LabelScope(
            targets=("c",),
            shadows={"c~derived": (7,)},
            per_item=own,
            own_actor="sa:x",
            loaded=own,
        )
    )

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return held

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(reads.pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "scope", scope)
    facts = per_item_scope.RequestFacts(op="memory.import", transport="http", own_actor="sa:x")
    sent = None if kind == "own_only" else "own"
    body = MemoryImportInput(org="acme", namespace="c", agent="a", entries=[{"value": "x"}])
    with per_item_scope.bound(per_item_scope.resolve(per_item_scope.CensusClass.READ, sent, facts)):
        got = await _import_mod._key_heads(body, ["mine", "theirs"], WHOLE_NAMESPACE)
    assert [(h["memory_key"], h["namespace"], h["version"]) for h in got] == [
        ("mine", "c~derived", 2)
    ]


def test_a_refused_entry_says_why_as_its_write_does() -> None:
    """Fails when a refused import entry answers its reason alone, dropping the code or
    the text the bulk result carries (a quota, the namespaces a label names)."""
    said = "QUOTA_EXCEEDED: the org holds its most memories"
    result = _BulkSetResult(memory_key="k", version=0, conflict_verdict="write_refused", next=said)
    assert _import_mod._entry_outcome("k", result, None) == _import_mod._Answer(
        "refused", "write_refused", "", said
    )
    wide = _BulkSetResult(
        memory_key="k", version=0, conflict_verdict="label_too_wide", next="names 9: r1, r2"
    )
    assert _import_mod._entry_outcome("k", wide, None).message == "names 9: r1, r2"
    written = _BulkSetResult(memory_key="k", version=3, next="stored")
    assert _import_mod._entry_outcome("k", written, None).message == ""


def test_an_import_takes_no_more_entries_than_a_call_writes_alone() -> None:
    """Fails when an import may send more entries than one bulk call writes alone for
    their labels: the import has no reason for an entry refused past that bound, and
    would answer it `skipped`."""
    assert MAX_IMPORT_ENTRIES <= labels.ALONE_MAX


def test_no_coalesced_flush_meets_the_bound_on_entries_written_alone() -> None:
    """Fails when one bulk call writes alone fewer entries than the Python SDK coalesces
    into one memory.bulk_set: an SDK of an earlier release reads a coalesced set refused
    past that bound as a set that changed nothing, with no error."""
    assert labels.ALONE_MAX >= COALESCE_MAX_BATCH
