"""memory.delete and summaries built from the deleted row: a dependent whose
sources are all gone goes too; one
with surviving sources is downgraded to `conflicted` with a stale-source tag,
on both tables."""

from __future__ import annotations

import functools
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, rmt_carry
from server.core.errors import ValidationError
from server.memory import store as memory_repo
from server.memory.domain import protection
from server.memory.store import lifecycle, pg_memory, pg_publish, protection_gate
from server.memory.store.rows import identity_key

_SHADOW = "ns~derived"


class _CH:
    def __init__(self) -> None:
        self.all_answers: list[list[dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params or {}))
        return self.all_answers.pop(0) if self.all_answers else []


class _Selecting(_CH):
    """`_CH` answering each row with the columns its statement names alone, as a store
    answers a SELECT list."""

    async def query_all(self, sql, params=None):
        rows = await super().query_all(sql, params)
        return [{c: v for c, v in r.items() if re.search(rf"\b{c}\b", sql)} for r in rows]


def _head(
    mid: str, key: str, srcs: list[str], version: int = 1, **fields: Any
) -> memory_repo.MemoryRow:
    fields.setdefault("content_sha256", "a" * 64)
    return memory_repo.MemoryRow(
        memory_id=mid,
        org="o",
        namespace="ns",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        value="v",
        confidence=1.0,
        version=version,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
        tags=["consolidated", *[f"src:{s}" for s in srcs]],
        **fields,
    )


def _scan(*heads: memory_repo.MemoryRow) -> list[dict[str, Any]]:
    """Either store's answer to the dependents read: each summary's key, tags and label
    columns."""
    cols = (
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "tags",
        "input_namespaces",
        "label_set_id",
        "reach_removed",
    )
    return [{c: getattr(h, c) for c in cols} for h in heads]


class _Written:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.over: list[memory_repo.MemoryRow] = []  # the head each row was committed over
        self.documented: list[bool] = []
        self.reemits: list[tuple[str, dict[str, Any]]] = []
        self.of_content: dict[str, str] = {}
        self.retired: list[tuple[str, int]] = []  # (key, version), retired with no text


def _wire(monkeypatch: pytest.MonkeyPatch, *over: memory_repo.MemoryRow) -> _Written:
    """Each summary written over the head `over` holds for its key (the write's own
    strong read), its vectors re-emitted within the commit's follow-up."""
    from server.core.ch import sequential_reads_active

    out = _Written()
    following: list[bool] = []

    async def _by_keys(keys, *, ch=None, sequential=False, **_):
        assert sequential, "the head written over is read strongly"
        return {identity_key(h): h for h in over if identity_key(h) in keys}

    async def _insert(rows, read, *, ch=None, then=None, documented=None, on_commit=None, **_):
        out.rows.extend(rows)
        out.over.extend(read)
        out.documented.extend(documented or [])
        if on_commit is not None:
            on_commit()
        following.append(True)
        try:
            return 0 if then is None else (await then() or 0)
        finally:
            following.pop()

    async def _reemit(items, *, ch, of_content=None):
        assert following, "the vectors are copied in the commit's follow-up"
        assert sequential_reads_active(), "the vectors are read strongly"
        out.reemits.extend((key[-1], delta) for key, delta in items)
        out.of_content.update({key[-1]: sha for key, sha in (of_content or {}).items()})

    async def _retire(items, *, ch, bare=False):
        assert following and bare, "a tombstone retires the vectors with no text, leased"
        assert sequential_reads_active(), "the vectors are read strongly"
        out.retired.extend((key[-1], version) for key, version in items)
        return len(items)

    monkeypatch.setattr(lifecycle, "memory_rows_by_identity_keys", _by_keys)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", _insert)
    monkeypatch.setattr(lifecycle, "reemit_embedding_rows_for_keys", _reemit)
    monkeypatch.setattr(lifecycle, "retire_vectors_for_keys", _retire)
    return out


@pytest.mark.asyncio
async def test_dependents_are_found_by_the_src_tag_with_their_sources() -> None:
    ch = _CH()
    summary = _head("m1", "s:a", ["k1", "k2"])
    ch.all_answers.append(_scan(summary))
    deps = await memory_repo.consolidated_dependents_of("o", "ns", "k1", ch=ch)
    assert deps == {identity_key(summary): _scan(summary)[0]}
    [(sql, params)] = ch.calls
    assert (
        "SELECT org, namespace, agent, user_id, session_id, memory_key, tags, "
        "input_namespaces, label_set_id, reach_removed" in sql
    )
    assert "has(tags, 'consolidated') AND has(tags, {srctag:String})" in sql
    assert params["srctag"] == "src:k1" and "select_sequential_consistency = 1" in sql
    # A summary built from a key under either of its names is the key's.
    assert params["names"] == ["ns", "ns~derived"]


@pytest.mark.asyncio
async def test_delete_tombstones_orphaned_summaries_and_downgrades_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only_k1, k1_k2 = _head("m1", "s:only_k1", ["k1"]), _head("m2", "s:k1_k2", ["k1", "k2"])
    ch = _CH()
    ch.all_answers.append(_scan(only_k1, k1_k2))
    ch.all_answers.append([{"memory_key": "k2"}])  # the live sources: k2 only
    out = _wire(monkeypatch, only_k1, k1_k2)

    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (1, 1)
    tomb, down = out.rows
    assert tomb["memory_id"] == "m1" and tomb["tombstoned_at"] is not None
    assert down["memory_id"] == "m2" and down["status"] == "conflicted"
    assert down["tags"][-1] == "stale-source:k1" and "src:k2" in down["tags"]
    live_sql, live_params = ch.calls[1]  # one count of the sources, all summaries'
    assert live_params["keys"] == ["k1", "k2"] and "select_sequential_consistency = 1" in live_sql
    # both tables: the embeddings table (what recall reads) takes each change at its row's
    # version, the tombstone with no text; under Postgres only the downgrade owes its
    # search document
    assert out.retired == [("s:only_k1", tomb["version"])]
    assert out.reemits == [
        (
            "s:k1_k2",
            {
                "invalid_at": None,
                "status": "conflicted",
                "tags": down["tags"],
                "version": down["version"],
            },
        ),
    ]
    assert out.documented == [False, True]
    # the downgrade copies only the vectors of its head's own hash
    assert out.of_content == {"s:k1_k2": "a" * 64}


# A request that reads the namespace and label set 3 of its derived shadow.
_SERVED = functools.partial(
    label_scope.admits, scope=label_scope.LabelScope(targets=("ns",), shadows={_SHADOW: (3,)})
)


@pytest.mark.parametrize("hidden", [False, True], ids=["alone", "beside hidden rows"])
@pytest.mark.asyncio
async def test_a_scoped_judgement_counts_what_its_caller_reads_and_judges_every_source(
    monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when a summary is judged on the sources its deleter reads: a summary whose
    other source lives on in a version the deleter cannot read would be tombstoned by one
    deleter and downgraded by another. Every summary is judged on every live source
    version under either name; the counts take the summaries the caller reads alone."""
    read = _head("m1", "s:read", ["k1", "k2"])
    unread = _head("m2", "s:unread", ["k1", "k2"]).model_copy(
        update={"namespace": _SHADOW, "label_set_id": 7}
    )
    ch = _CH()
    ch.all_answers.append(_scan(read, *([unread] if hidden else [])))
    # k2's only live version is one the caller cannot read
    ch.all_answers.append([{"memory_key": "k2"}] if hidden else [])
    out = _wire(monkeypatch, read, unread)
    counts = await memory_repo.downgrade_consolidated_dependents(
        "o", "ns", "k1", ch=ch, served=_SERVED
    )
    assert counts == ((0, 1) if hidden else (1, 0))
    written = {
        r["memory_id"]: ("tombstoned" if r["tombstoned_at"] else r["status"]) for r in out.rows
    }
    assert written == ({"m1": "conflicted", "m2": "conflicted"} if hidden else {"m1": "tombstoned"})
    live_sql, live_params = ch.calls[1]
    assert "SELECT DISTINCT memory_key FROM loom.memory FINAL" in live_sql
    assert (
        live_params["names"] == ["ns", _SHADOW] and "select_sequential_consistency = 1" in live_sql
    )


@pytest.mark.asyncio
async def test_a_judgement_that_leaves_served_summaries_writes_only_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delete that answered as for a missing key changes a summary its caller
    reads, which would tell the caller the key held a version it could not read. The
    summaries it cannot read are judged as any delete judges them, and none is counted."""
    read = _head("m1", "s:read", ["k1"])
    unread = _head("m2", "s:unread", ["k1"]).model_copy(
        update={"namespace": _SHADOW, "label_set_id": 7}
    )
    ch = _CH()
    ch.all_answers.append(_scan(read, unread))
    out = _wire(monkeypatch, read, unread)
    counts = await memory_repo.downgrade_consolidated_dependents(
        "o", "ns", "k1", ch=ch, served=_SERVED, leave_served=True
    )
    assert counts == (0, 0)
    assert [(r["memory_id"], r["tombstoned_at"] is not None) for r in out.rows] == [("m2", True)]
    _, live_params = ch.calls[1]
    assert live_params["keys"] == ["k1"]


@pytest.mark.asyncio
async def test_a_capped_shadow_summary_its_caller_reads_is_left_as_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the dependents read leaves out the entries a summary carries: in a
    shadow whose label sets the loader could not read whole, a summary is judged by the
    entries the request holds, so one its caller reads, as a search serves it, would be
    judged unread and changed by a delete that answered as for a missing key. One that
    carries an entry the caller does not hold is judged as any unread summary."""
    held = "ns#1"
    read = _head("m1", "s:read", ["k1"]).model_copy(
        update={
            "namespace": _SHADOW,
            "label_set_id": label_scope.label_identity([held], 0),
            "input_namespaces": [held],
        }
    )
    unread = _head("m2", "s:unread", ["k1"]).model_copy(
        update={
            "namespace": _SHADOW,
            "label_set_id": label_scope.label_identity([held, "x#1"], 0),
            "input_namespaces": [held, "x#1"],
        }
    )
    capped = label_scope.LabelScope(
        targets=("ns",),
        capped=frozenset({_SHADOW}),
        admit=label_scope.AdmitContext(allowed=frozenset({held})),
    )
    ch = _Selecting()
    ch.all_answers.append(_scan(read, unread))
    out = _wire(monkeypatch, read, unread)
    counts = await memory_repo.downgrade_consolidated_dependents(
        "o",
        "ns",
        "k1",
        ch=ch,
        served=functools.partial(label_scope.admits, scope=capped),
        leave_served=True,
    )
    assert counts == (0, 0)
    assert [(r["memory_id"], r["tombstoned_at"] is not None) for r in out.rows] == [("m2", True)]


@pytest.mark.asyncio
async def test_under_postgres_a_scoped_judgement_reads_the_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []
    held = _head("m1", "s:x", ["k1", "k2"])

    async def _heads(org, ns, key):
        return _scan(held)

    async def _live(org, ns, keys):
        asked.append((org, ns, list(keys)))
        return {"k2"}

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "consolidated_heads", _heads)
    monkeypatch.setattr(pg_memory, "live_keys", _live)
    out = _wire(monkeypatch, held)
    ch = _CH()  # answers nothing: ClickHouse is not read
    counts = await memory_repo.downgrade_consolidated_dependents(
        "o", "ns", "k1", ch=ch, served=_SERVED
    )
    assert counts == (0, 1)
    assert asked == [("o", ["ns", _SHADOW], ["k1", "k2"])]
    assert ch.calls == [] and out.rows[0]["status"] == "conflicted"


@pytest.mark.asyncio
async def test_no_dependents_is_a_noop() -> None:
    ch = _CH()
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 0)
    assert len(ch.calls) == 1


@pytest.mark.parametrize("orphaned", [True, False])
@pytest.mark.parametrize(
    ("over", "lands"),
    [
        (_head("m1", "s:x", ["k1", "k9"], version=250), True),  # clock ahead: above it
        (_head("m1", "s:x", ["k1", "k9"], version=400), True),  # a copy since: above it
        (_head("m1", "s:x", ["k3"], version=400), False),  # rebuilt from other sources
    ],
)
@pytest.mark.asyncio
async def test_a_summary_is_written_while_it_cites_the_sources_judged(
    monkeypatch: pytest.MonkeyPatch, over: memory_repo.MemoryRow, lands: bool, orphaned: bool
) -> None:
    ch = _CH()
    ch.all_answers.append(_scan(_head("m1", "s:x", ["k1", "k9"], version=250)))
    ch.all_answers.append([] if orphaned else [{"memory_key": "k9"}])
    out = _wire(monkeypatch, over)
    monkeypatch.setattr("server.memory.store.rows.next_version", lambda: 100)
    counts = await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch)
    expected = [over.version + 2] if lands else []
    assert counts == ((len(expected), 0) if orphaned else (0, len(expected)))
    assert [w["version"] for w in out.rows] == expected
    # committed over the head it was built from, so a change since refuses it
    assert [h.version for h in out.over] == ([over.version] if lands else [])
    copied = [v for _, v in out.retired] if orphaned else [d["version"] for _, d in out.reemits]
    assert copied == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("orphaned", [False, True], ids=["downgraded", "tombstoned"])
async def test_a_redacted_summary_is_written_with_no_vectors_copied(
    monkeypatch: pytest.MonkeyPatch, orphaned: bool
) -> None:
    """A head redacted in place keeps no vectors: the redaction's purge is the only
    writer of them, so no copy lands above it."""
    summary = _head("m1", "s:x", ["k1", "k2"], redacted_at=datetime(2026, 1, 2))
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [] if orphaned else [{"memory_key": "k2"}]])
    out = _wire(monkeypatch, summary)
    counts = await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch)
    assert counts == ((1, 0) if orphaned else (0, 1))
    assert out.reemits == out.retired == [] and out.documented == [False]


@pytest.mark.asyncio
async def test_a_summary_written_before_hashes_is_downgraded_with_no_vectors_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head with no content hash cannot tell its own vectors from an older version's,
    so it copies none (as a reject keeps none); its document stays owed."""
    summary = _head("m1", "s:x", ["k1", "k2"], content_sha256="0")
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [{"memory_key": "k2"}]])
    out = _wire(monkeypatch, summary)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)
    assert out.rows[0]["status"] == "conflicted"
    assert out.reemits == out.retired == [] and out.of_content == {}
    assert out.documented == [True]


@pytest.mark.asyncio
async def test_a_failed_batch_counts_none_and_the_other_batch_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only_k1, k1_k2 = _head("m1", "s:only_k1", ["k1"]), _head("m2", "s:k1_k2", ["k1", "k2"])
    ch = _CH()
    ch.all_answers.append(_scan(only_k1, k1_k2))
    ch.all_answers.append([{"memory_key": "k2"}])
    _wire(monkeypatch, only_k1, k1_k2)
    real = lifecycle.insert_versions_over_heads

    async def _first_fails(rows, read, **kw):
        if rows[0]["memory_id"] == "m1":
            raise RuntimeError("Failing row contains (secret)")
        return await real(rows, read, **kw)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", _first_fails)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["insert", "vector copy"])
async def test_a_strict_judge_raises_a_failed_write(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """`loom restore-carry` fails the entry of a delete whose summaries were not written,
    and its next run finishes it."""
    summary = _head("m1", "s:x", ["k1", "k2"])
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [{"memory_key": "k2"}]])
    _wire(monkeypatch, summary)

    async def _refused(*a: Any, **kw: Any) -> None:
        raise RuntimeError(f"ClickHouse refused the {fails}")

    target = "insert_versions_over_heads" if fails == "insert" else "reemit_embedding_rows_for_keys"
    monkeypatch.setattr(lifecycle, target, _refused)
    with pytest.raises(RuntimeError, match=f"refused the {fails}"):
        await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch, strict=True)


@pytest.mark.parametrize("other_source", [True, False], ids=["downgraded", "tombstoned"])
@pytest.mark.asyncio
async def test_a_strict_judge_leaves_a_downgrade_the_fence_refuses_and_writes_the_rest(
    monkeypatch: pytest.MonkeyPatch, other_source: bool
) -> None:
    """Fails when one summary that quotes a value a delete refused fails the entry of every
    delete of its sources on each run of `loom restore-carry`. Its downgrade is left, and
    the batch's others are written. A tombstone the fence refuses still fails."""
    quotes, plain = _head("m1", "s:quotes", ["k1", "k2"]), _head("m2", "s:plain", ["k1", "k2"])
    ch = _CH()
    ch.all_answers.extend([_scan(quotes, plain), [{"memory_key": "k2"}] if other_source else []])
    out = _wire(monkeypatch, quotes, plain)
    write = lifecycle.insert_versions_over_heads

    async def _fenced(rows, read, **kw):
        if any(r["memory_id"] == "m1" for r in rows):
            raise ValidationError("The value is refused", reason="forgotten")
        return await write(rows, read, **kw)

    async def _refused_rows(ch, rows, *, wait):
        assert not wait  # it reads which to leave; the fence waits for the erasures
        return [at for at, r in enumerate(rows) if r["memory_id"] == "m1"]

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", _fenced)
    monkeypatch.setattr(lifecycle.refusals, "refused_rows", _refused_rows)
    judge = memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch, strict=True)
    if other_source:
        assert await judge == (0, 1)
        assert [(r["memory_id"], r["status"]) for r in out.rows] == [("m2", "conflicted")]
    else:
        with pytest.raises(ValidationError, match="refused"):
            await judge


@pytest.mark.asyncio
async def test_the_sources_of_many_summaries_are_read_a_field_at_a_time() -> None:
    """One source may have more summaries than one form field holds the other keys of."""
    from server.core.ch_params import FIELD_BYTES

    keys = [f"{i:096d}" for i in range(1500)]
    ch = _CH()
    ch.all_answers.extend([[{"memory_key": keys[0]}], [], [{"memory_key": keys[-1]}]])
    assert await memory_repo.live_source_keys("o", "ns", keys, ch=ch) == {keys[0], keys[-1]}
    sent = [params["keys"] for _, params in ch.calls]
    assert len(sent) == 3 and [k for part in sent for k in part] == keys
    assert all(sum(len(k) for k in part) < FIELD_BYTES for part in sent)


@pytest.mark.asyncio
async def test_a_strict_retry_retires_the_vectors_a_summarys_tombstone_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strict call whose summary tombstone landed and whose retire of the summary's
    vectors raised leaves it out of the live read: the next strict call retires them."""
    from server.core.ch import sequential_reads_active

    summary = _head("m1", "s:x", ["k1"])
    ch = _CH()
    ch.all_answers.extend([_scan(summary), []])  # no source of the summary is live
    out = _wire(monkeypatch, summary)

    async def _refused(items, *, ch, bare=False):
        raise RuntimeError("ClickHouse refused the retire")

    monkeypatch.setattr(lifecycle, "retire_vectors_for_keys", _refused)
    with pytest.raises(RuntimeError, match="refused the retire"):
        await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch, strict=True)
    (tomb,) = out.rows
    assert tomb["tombstoned_at"] is not None

    retired: list[tuple[Any, int]] = []

    async def _retire(items, *, ch, bare=False):
        assert bare and sequential_reads_active(), "retired with no text, read strongly"
        retired.extend(items)
        return len(items)

    monkeypatch.setattr(lifecycle, "retire_vectors_for_keys", _retire)
    cols = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    head = {c: getattr(summary, c) for c in cols} | {"version": tomb["version"]}
    ch.all_answers.extend([[], [head]])  # the live read finds none; the tombstoned head
    got = await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch, strict=True)
    assert got == (0, 0) and retired == [(identity_key(summary), tomb["version"])]
    sql, params = ch.calls[-1]
    assert "tombstoned_at IS NOT NULL AND redacted_at IS NULL" in sql
    assert params["srctag"] == "src:k1" and "select_sequential_consistency = 1" in sql


@pytest.mark.asyncio
async def test_a_failed_vector_copy_still_counts_the_rows_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _head("m1", "s:x", ["k1", "k2"])
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [{"memory_key": "k2"}]])
    out = _wire(monkeypatch, summary)

    async def _refused(items, *, ch, of_content=None):
        raise RuntimeError("ClickHouse refused the copy")

    monkeypatch.setattr(lifecycle, "reemit_embedding_rows_for_keys", _refused)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)
    assert out.rows[0]["status"] == "conflicted" and out.documented == [True]


@pytest.mark.asyncio
async def test_on_clickhouse_a_failed_vector_copy_still_counts_the_row_inserted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is in before the copy runs: a refused copy is logged, not a batch lost."""
    summary = _head("m1", "s:x", ["k1", "k2"])
    inserted: list[dict[str, Any]] = []

    async def _by_keys(keys, **_):
        return {identity_key(summary): summary}

    async def _insert_rows(rows, *, ch=None, **callbacks):
        inserted.extend(rows)
        if on_inserted := callbacks.get("on_inserted"):
            on_inserted()

    async def _refused(items, *, ch, of_content=None):
        raise RuntimeError("ClickHouse refused the copy")

    monkeypatch.setattr(lifecycle, "memory_rows_by_identity_keys", _by_keys)
    monkeypatch.setattr(lifecycle, "insert_memory_versions", _insert_rows)
    monkeypatch.setattr(lifecycle, "reemit_embedding_rows_for_keys", _refused)
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [{"memory_key": "k2"}]])
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)
    assert [r["status"] for r in inserted] == ["conflicted"]


@pytest.mark.asyncio
async def test_under_postgres_the_summaries_and_their_sources_are_read_on_the_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []
    held = _head("m1", "s:x", ["k1", "k2"])

    async def _heads(org, ns, key):
        asked.append(("heads", org, ns, key))
        return _scan(held)

    async def _live(org, ns, keys):
        asked.append(("live", org, ns, list(keys)))
        return {"k2"}

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "consolidated_heads", _heads)
    monkeypatch.setattr(pg_memory, "live_keys", _live)
    out = _wire(monkeypatch, held)
    ch = _CH()  # answers nothing: ClickHouse is not read
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)
    # The summaries and their sources under the namespace and its derived shadow.
    names = ["ns", "ns~derived"]
    assert asked == [("heads", "o", names, "k1"), ("live", "o", names, ["k1", "k2"])]
    assert ch.calls == [] and out.rows[0]["status"] == "conflicted"


# What a downgrade's commit owes: its row, its audit row and its search document.
_OWED = pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW | pg_memory.SEARCH_DOC

# What ClickHouse answers a held-documents read: (committed rows, ids asked) -> the ids
# it holds, each with the embedding model of its copy.
_Held = Callable[[list[dict[str, Any]], list[Any]], dict[Any, str]]


@dataclass
class _Postgres:
    """What a commit under the Postgres authority did: the steps in order, the documents
    settled, the rows committed and the targets each owes."""

    order: list[str] = field(default_factory=list)
    settled: list[Any] = field(default_factory=list)
    committed: list[dict[str, Any]] = field(default_factory=list)
    targets: list[int] = field(default_factory=list)


def _wire_postgres(
    monkeypatch: pytest.MonkeyPatch,
    *heads: memory_repo.MemoryRow,
    held: _Held,
    refused: bool = False,
) -> _Postgres:
    """The summaries `heads`, each keeping source k2, written through the real commit
    path with Postgres faked: `held(committed rows, asked ids)` is what ClickHouse holds,
    and `refused` makes the vector copy fail."""
    out = _Postgres()

    async def _heads(org, ns, key):
        return _scan(*heads)

    async def _live(org, ns, keys):
        return {"k2"}

    async def _by_keys(keys, **_):
        return {identity_key(h): h for h in heads}

    async def _commit(rows, *, targets, **_):
        out.order.append("commit")
        out.targets.extend(targets)
        out.committed.extend(rows)
        seqs = [("o", "ns", i) for i in range(len(rows))]
        return SimpleNamespace(rows=rows, seqs=seqs, deadline=time.monotonic() + 60)

    async def _reemit(items, *, ch, of_content=None):
        out.order.append("leased" if rmt_carry.sent_under_lease() else "unleased")
        if refused:
            raise RuntimeError("ClickHouse refused the copy")

    async def _held(keys, *, ch):
        return held(out.committed, keys)

    async def _complete_each(clears):
        out.settled.extend(clears)

    async def _publish(*_, **__):
        out.order.append("publish")

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "consolidated_heads", _heads)
    monkeypatch.setattr(pg_memory, "live_keys", _live)
    monkeypatch.setattr(pg_memory, "complete_each", _complete_each)
    monkeypatch.setattr(lifecycle, "memory_rows_by_identity_keys", _by_keys)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(lifecycle, "reemit_embedding_rows_for_keys", _reemit)
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _publish)
    monkeypatch.setattr(pg_publish, "held_document_keys", _held)
    return out


def _holding(*keys: str) -> _Held:
    """ClickHouse holds the document of each committed row of these keys, at its version,
    built with model 'm'."""
    return lambda rows, asked: {
        k: "m"
        for r in rows
        if r["memory_key"] in keys and (k := pg_publish.document_key(r)) in asked
    }


def _unanswered(rows: list[dict[str, Any]], ids: list[Any]) -> dict[Any, str]:
    raise ConnectionError("ClickHouse did not answer")


def _cleared(seq: tuple[str, str, int]) -> pg_memory.Clear:
    """The clear of a document ClickHouse holds, naming the model of its copy."""
    return pg_memory.Clear(seq, pg_memory.SEARCH_DOC, model="m")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refused", "held", "settled"),
    [
        (False, _holding("s:x"), [_cleared(("o", "ns", 0))]),
        (False, _holding(), []),
        (True, _holding("s:x"), []),
        (False, _unanswered, []),
    ],
    ids=["copied", "nothing-to-copy", "copy-refused", "held-read-fails"],
)
async def test_under_postgres_the_vectors_are_copied_under_the_commits_lease(
    monkeypatch: pytest.MonkeyPatch, refused: bool, held: _Held, settled: list[Any]
) -> None:
    """The copy runs under the commit's lease, before the publish clears its delivery, so
    a redaction waits it out; the downgrade's document is settled only once ClickHouse
    holds it at the row's version, else it stays owed for the delivery worker."""
    pg = _wire_postgres(monkeypatch, _head("m1", "s:x", ["k1", "k2"]), held=held, refused=refused)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=_CH()) == (0, 1)
    assert pg.order == ["commit", "leased", "publish"]
    assert pg.settled == settled
    assert pg.targets == [_OWED]


@pytest.mark.asyncio
async def test_under_postgres_only_the_documents_clickhouse_holds_are_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of two downgrades, the one whose copy ClickHouse holds at its row's version is
    settled; the other stays owed even if the held read named it at an older version."""
    copied, missed = _head("m1", "s:x", ["k1", "k2"]), _head("m2", "s:y", ["k1", "k2"])

    def held(rows: list[dict[str, Any]], ids: list[Any]) -> dict[Any, str]:
        older = [pg_publish.document_key({**r, "version": int(r["version"]) - 1}) for r in rows]
        return {**dict.fromkeys(older, "m"), **_holding("s:x")(rows, ids)}

    pg = _wire_postgres(monkeypatch, copied, missed, held=held)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=_CH()) == (0, 2)
    assert pg.settled == [_cleared(("o", "ns", 0))]
    assert pg.targets == [_OWED, _OWED]


@pytest.mark.asyncio
async def test_a_batch_whose_head_moved_is_judged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under Postgres another source's delete judging the summary at once moves its head:
    the batch is refused whole, read again, and the summary judged on the new read."""
    summary = _head("m1", "s:x", ["k1"])
    ch = _CH()
    ch.all_answers.extend([_scan(summary), [], _scan(summary), []])  # read twice, no live source
    _wire(monkeypatch, summary)
    real = lifecycle.insert_versions_over_heads
    tries: list[int] = []

    async def _moved_once(rows, read, **kw):
        tries.append(1)
        if len(tries) == 1:
            raise pg_memory.AdmissionContendedError("the memory changed while it was read")
        return await real(rows, read, **kw)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", _moved_once)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (1, 0)
    assert len(tries) == 2


@pytest.mark.asyncio
async def test_a_summary_held_under_its_other_name_is_left_and_the_rest_are_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flagged summary is still served, so the commit refuses the one whose key holds a
    protected memory under the other name. That is no contention: nothing is read again."""
    held, free = _head("m1", "s:held", ["k1", "k2"]), _head("m2", "s:free", ["k1", "k2"])
    protected = held.model_copy(update={"namespace": _SHADOW, "pinned": True, "version": 9})
    ch = _CH()
    ch.all_answers.extend([_scan(held, free), [{"memory_key": "k2"}]])
    out = _wire(monkeypatch, held, free)
    commit = lifecycle.insert_versions_over_heads
    tries: list[list[str]] = []

    async def refuses_held(rows, read, **kw):
        tries.append([r["memory_key"] for r in rows])
        if "s:held" in tries[-1]:
            raise protection.refusal(protected, "pin", "text")
        return await commit(rows, read, **kw)

    async def beside(keys, **_):
        return {k: protected for k in keys if k == identity_key(protected)}

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", refuses_held)
    monkeypatch.setattr(protection_gate, "memory_rows_by_identity_keys", beside)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 1)
    assert tries == [["s:held", "s:free"], ["s:free"]] and len(ch.calls) == 2
    assert [(r["memory_key"], r["status"]) for r in out.rows] == [("s:free", "conflicted")]
    assert [key for key, _ in out.reemits] == ["s:free"]


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_summary_held_under_two_keys_is_written_under_each(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A namespace restored into itself holds one memory id under two keys: each key's
    head is written and takes its own vectors."""
    one, other = _head("m1", "s:x", ["k1", "k2"]), _head("m1", "s:y", ["k1", "k2"])
    ch = _CH()
    if postgres:

        async def _heads(org, ns, key):
            return _scan(one, other)

        async def _live(org, ns, keys):
            return {"k2"}

        monkeypatch.setattr("server.core.pg.enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "consolidated_heads", _heads)
        monkeypatch.setattr(pg_memory, "live_keys", _live)
    else:
        ch.all_answers.extend([_scan(one, other), [{"memory_key": "k2"}]])
    out = _wire(monkeypatch, one, other)
    assert await memory_repo.downgrade_consolidated_dependents("o", "ns", "k1", ch=ch) == (0, 2)
    assert [(w["memory_key"], w["status"]) for w in out.rows] == [
        ("s:x", "conflicted"),
        ("s:y", "conflicted"),
    ]
    assert [key for key, _ in out.reemits] == ["s:x", "s:y"]
