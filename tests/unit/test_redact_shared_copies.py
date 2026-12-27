"""memory.redact reaches a shared copy of the text it scrubs: the loom.shared versions
promoted from the key whose value is that text, and their search rows."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import namespace_write_marks
from server.core.hashing import sha256_value
from server.memory.app import curation
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.redaction_lineage import (
    REDACTED_VALUE,
    Version,
    copy_texts_to_scrub,
)
from server.memory.store import redaction
from server.memory.store.history import HistoryTarget
from server.memory.store.redaction import SharedCopy
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, SHARED, VECTOR, KeptCH, ddl

SECRET = {"note": "the vault code is 4417"}
SOURCE = promotion_source("acme", "shop", "a", "-", "-", "k")


def _target(value: Any = SECRET, served: Any = None) -> HistoryTarget:
    return HistoryTarget(
        namespace="shop",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        version=7,
        org="acme",
        memory_id="33333333-3333-3333-3333-333333333333",
        content_sha256=sha256_value(value),
        copy_sha256s=frozenset({sha256_value(value), sha256_value(served or value)}),
        text_sha256=sha256_value(value),
    )


def _head(value: Any, served: Any = None) -> SimpleNamespace:
    return SimpleNamespace(content_sha256=sha256_value(value), value=served or value)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"read": [], "scrubbed": [], "bumps": []}
    copies = [
        SharedCopy("k", 4, 6, json.dumps(SECRET)),
        SharedCopy("renamed", 5, 0, json.dumps(SECRET)),
        SharedCopy("old", 2, 0, REDACTED_VALUE),
        SharedCopy("k", 6, 0, json.dumps({"note": "x"})),
    ]

    async def shared_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        seen["read"].append((org, namespace, source))
        return copies

    async def scrub(org: str, namespace: str, source: str, scrubbed: Any) -> None:
        seen["scrubbed"].append(
            (source, sorted((c.memory_key, c.version, c.next_shared_version) for c in scrubbed))
        )

    async def bump(org: str, namespace: str, plane: str) -> None:
        seen["bumps"].append((org, namespace, plane))

    monkeypatch.setattr(memory_repo, "shared_copies", shared_copies)
    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    return seen


async def _scrub(value: Any = SECRET, head: Any = None) -> set[str]:
    return await curation._scrub_shared_copies("acme", _target(value), head)


async def test_the_copies_holding_the_text_are_scrubbed(calls: dict[str, Any]) -> None:
    # A copy an earlier run scrubbed is the redact's too: its search rows and caches.
    assert await _scrub() == {"k", "old", "renamed"}
    assert calls["read"] == [("acme", "shop", SOURCE)]
    assert calls["scrubbed"] == [(SOURCE, [("k", 4, 6), ("old", 2, 0), ("renamed", 5, 0)])]
    assert calls["bumps"] == [("acme", "shop", "memory")]


async def test_a_live_head_holding_the_text_keeps_its_copies(calls: dict[str, Any]) -> None:
    assert await _scrub(head=_head(SECRET)) == set()
    assert calls == {"read": [], "scrubbed": [], "bumps": []}


# ClickHouse serves an object without its null members, and a promotion copies the served value.
WITH_NULL = {**SECRET, "owner": None}


async def test_a_copy_of_the_served_value_is_scrubbed(calls: dict[str, Any]) -> None:
    target = _target(WITH_NULL, served=SECRET)
    head = _head({"note": "rotated"})
    assert await curation._scrub_shared_copies("acme", target, head) == {"k", "old", "renamed"}


async def test_a_live_head_serving_the_text_keeps_its_copies(calls: dict[str, Any]) -> None:
    head = _head(WITH_NULL, served=SECRET)
    assert await curation._scrub_shared_copies("acme", _target(SECRET), head) == set()
    assert calls["scrubbed"] == []


@pytest.mark.parametrize(
    ("head", "scrubbed"),
    [
        (_head(SECRET), ["full"]),
        (_head(WITH_NULL), []),
        (_head(WITH_NULL, served=SECRET), []),
        (_head({"note": "rotated"}), ["full", "reduced"]),
        (None, ["full", "reduced"]),
    ],
    ids=["the reduced text", "the full text", "both", "another text", "no head"],
)
async def test_a_live_head_keeps_only_the_copies_whose_text_it_holds(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch, head: Any, scrubbed: list[str]
) -> None:
    """Fails when a head that holds one form of the text keeps the copies of every form: the
    full copy holds a member the head does not."""
    copies = [
        SharedCopy("full", 3, 0, json.dumps(WITH_NULL)),
        SharedCopy("reduced", 4, 0, json.dumps(SECRET)),
    ]

    async def shared_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        return copies

    monkeypatch.setattr(memory_repo, "shared_copies", shared_copies)
    target = _target(WITH_NULL, served=SECRET)
    assert await curation._scrub_shared_copies("acme", target, head) == set(scrubbed)
    assert [key for _, rows in calls["scrubbed"] for key, _, _ in rows] == scrubbed


@pytest.mark.parametrize("held", [False, True], ids=["another text", "the redacted text"])
async def test_a_live_head_nested_past_the_parser_decides_the_copies(
    calls: dict[str, Any], held: bool
) -> None:
    """Fails when the scrub raises on a live head or a copy whose text the parser refuses for
    its depth, which every read serves as the text."""
    deep = "[" * 100_000 + "]" * 100_000
    head = SimpleNamespace(content_sha256=sha256_value(deep), value=deep, value_text=deep)
    target = _target(deep if held else SECRET)
    scrubbed = set() if held else {"k", "old", "renamed"}
    assert await curation._scrub_shared_copies("acme", target, head) == scrubbed


async def test_a_copy_nested_past_the_parser_is_scrubbed(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the scrub raises on such a copy, or matches it by another hash than the
    redacted version's."""
    deep = "[" * 100_000 + "]" * 100_000

    async def shared_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        return [SharedCopy("deep", 3, 0, deep), SharedCopy("other", 4, 0, json.dumps(SECRET))]

    monkeypatch.setattr(memory_repo, "shared_copies", shared_copies)
    assert await _scrub(deep, _head({"note": "rotated"})) == {"deep"}


async def test_the_placeholder_of_a_row_with_no_hash_names_no_text(calls: dict[str, Any]) -> None:
    """Fails when two rows written before hashes count as one text: a live head of another
    text keeps the copies, and the lookup reads every such version of the key as a copy's."""
    from server.memory.store import history

    class Unread:
        async def query_all(self, sql: str, params: Any) -> Any:
            raise AssertionError("no version is looked for by a placeholder")

    target = replace(_target(SECRET), content_sha256="0")
    assert await history._rendered_sha256s(target, Unread()) == frozenset()
    head = _head({"note": "rotated"})
    head.content_sha256 = "0"
    assert await curation._scrub_shared_copies("acme", target, head) == {"k", "old", "renamed"}


@pytest.mark.parametrize("journal", [False, True], ids=["clickhouse", "journal"])
@pytest.mark.parametrize("recorded", [WITH_NULL, SECRET], ids=["as written", "verified there"])
async def test_a_target_names_every_form_a_copy_of_its_text_can_have(
    monkeypatch: pytest.MonkeyPatch, journal: bool, recorded: Any
) -> None:
    """Fails when a lookup leaves out a form of the text: Postgres serves, and promotes, it
    as stored, ClickHouse as its JSON column renders it, and a version verified on
    ClickHouse records the hash of that rendering. The journal's row holds the column as it
    was written, so the rendering is that of the key's versions ClickHouse holds."""
    from server.core import pg
    from server.memory.store import history, pg_memory

    stored = {
        "org": "acme",
        "namespace": "shop",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "content_sha256": sha256_value(recorded),
        "value": json.dumps(WITH_NULL),
    }
    delivered = stored | {"value_json": json.dumps(SECRET)}

    class Ch:
        async def query_one(self, sql: str, params: Any) -> dict[str, Any]:
            return delivered

        async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
            assert params["sha"] == stored["content_sha256"]
            return [delivered]

    async def history_target(org: str, memory_id: str, version: int) -> dict[str, Any]:
        return stored | {"value_json": json.dumps(WITH_NULL)}

    monkeypatch.setattr(pg, "enabled", lambda: journal)
    monkeypatch.setattr(pg_memory, "history_target", history_target)
    target = await history.find_history_target("acme", "m", 7, ch=Ch())  # type: ignore[arg-type]
    assert target is not None
    assert target.content_sha256 == sha256_value(recorded)
    assert target.copy_sha256s == {sha256_value(WITH_NULL), sha256_value(SECRET)}
    assert target.text_sha256 == sha256_value(WITH_NULL)


async def test_a_repeat_under_a_live_head_of_the_marker_text_still_scrubs(
    calls: dict[str, Any],
) -> None:
    """Fails when a redacted version's marker counts as its text: a live head that a writer
    set to that same string would keep the copies."""
    r = {"org": "acme", "namespace": "shop", "agent": "a", "user_id": "-", "session_id": "-"}
    r |= {"memory_key": "k", "content_sha256": sha256_value(SECRET), "value": REDACTED_VALUE}
    target = HistoryTarget.from_row(r | {"redacted_at": "2026-01-01 00:00:00"})
    assert target.copy_sha256s == frozenset()
    head = _head(REDACTED_VALUE)
    assert await curation._scrub_shared_copies("acme", target, head) == {"k", "old", "renamed"}


async def test_a_text_never_promoted_reaches_only_copies_already_scrubbed(
    calls: dict[str, Any],
) -> None:
    assert await _scrub({"note": "never promoted"}) == {"old"}
    assert calls["scrubbed"] == [(SOURCE, [("old", 2, 0)])]


async def test_no_copy_rewrites_nothing(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        return []

    monkeypatch.setattr(memory_repo, "shared_copies", no_copies)
    assert await _scrub() == set()
    assert calls["scrubbed"] == [] and calls["bumps"] == []


# The tables a scrub writes, and the memory index state its purge request writes.
TABLES = (*SHARED, *EMBEDDINGS, ddl("memory_vector_state"))


def _shared(key: str, version: int, value: str, source: str = SOURCE, demoted: bool = False) -> str:
    gone = "now()" if demoted else "NULL"
    return (
        "INSERT INTO loom.shared (org, namespace, memory_key, value, memory_type, confidence,"
        " promoted_from, promotion_event, promoted_by, reversible_until, tombstoned_at, version)"
        f" VALUES ('acme', 'shop', '{key}', '{value}', 'semantic', 1, ['{source}'],"
        f" generateUUIDv4(), 'sa:p', now(), {gone}, {version})"
    )


def _vector(key: str, version: int, *, stub: bool = False, retired: bool = False) -> str:
    vec = "[" + ",".join(["0"] * 3072) + "]" if stub else VECTOR  # a stub is all zeros
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding_model, embedding,"
        f" memory_key_embedding, embedding_dim, tombstoned_at, version) VALUES ('acme', 'shop',"
        f" '_shared', '-', '-', '{key}', 'semantic', 'shared', 'secret', 'm', {vec}, {VECTOR},"
        f" {0 if stub else 3072}, {'now()' if retired else 'NULL'}, {version})"
    )


async def _run(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    return await curation._scrub_shared_copies("acme", _target(), None)


async def _vectors(ch: KeptCH) -> list[tuple[str, int]]:
    rows = await ch.query_all(
        "SELECT memory_key, version FROM loom.memory_embeddings ORDER BY memory_key, version"
    )
    return [(r["memory_key"], int(r["version"])) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_another_sources_copy_of_the_key_keeps_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's stub, the vector the embedding worker filled in above it and a demote's
    retired vector go; another source's later copy of the key keeps its row; a retry
    purges a row a cut-off run left."""
    secret = json.dumps(SECRET)
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("k", 1, secret),
        _vector("k", 1, stub=True),  # a failed inline embed
        _vector("k", 2),  # ... the worker's vector above it
        _shared("k", 5, secret, source=other),
        _vector("k", 5),
        _shared("renamed", 3, REDACTED_VALUE),  # scrubbed by an earlier run
        _vector("renamed", 3),  # ... whose purge was cut off
        _shared("renamed", 4, REDACTED_VALUE, demoted=True),
        _vector("renamed", 4, retired=True),  # the demote's retired vector
    )
    assert await _run(ch, monkeypatch) == {"k", "renamed"}
    shared = await ch.query_all(
        "SELECT memory_key, version, value FROM loom.shared ORDER BY memory_key, version"
    )
    assert [(r["memory_key"], int(r["version"]), r["value"]) for r in shared] == [
        ("k", 1, REDACTED_VALUE),
        ("k", 5, secret),
        ("renamed", 3, REDACTED_VALUE),
        ("renamed", 4, REDACTED_VALUE),
    ]
    history = await ch.query_all(
        "SELECT memory_key, version, value FROM loom.shared_versions FINAL"
        " ORDER BY memory_key, version"
    )
    # The history holds what the table holds: the scrub reached the same rows of each.
    assert history == shared
    assert await _vectors(ch) == [("k", 5)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_older_shared_row_of_the_key_does_not_resurface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vector below the newest copy's, which the copy replaced, goes with it, so `FINAL`
    serves no older text of the key, and so does the embedding worker's fill of the
    copy's stub."""
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("k", 1, json.dumps({"note": "older text"}), source=other),
        _vector("k", 1),
        _shared("k", 5, json.dumps(SECRET)),
        _vector("k", 5, stub=True),
        _vector("k", 6),
    )
    assert await _run(ch, monkeypatch) == {"k"}
    assert await _vectors(ch) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_copy_followed_by_its_own_demote_loses_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's stub, the worker's fill above it and the demote's retired vector all go:
    the demote is the key's newest shared version."""
    secret = json.dumps(SECRET)
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("k", 1, secret),
        _vector("k", 1, stub=True),
        _vector("k", 2),
        _shared("k", 3, secret, demoted=True),
        _vector("k", 3, retired=True),
    )
    assert await _run(ch, monkeypatch) == {"k"}
    assert await _vectors(ch) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_copy_merged_away_under_a_later_promotion_is_scrubbed_in_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom.shared` keeps one version per key once merged: a copy a later promotion
    replaced is gone from it and stays in the history of shared copies, where the redact
    finds it and scrubs it. Fails when the redact reads `loom.shared` alone."""
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("k", 1, json.dumps(SECRET)),
        _shared("k", 5, json.dumps({"note": "later text"}), source=other),
        "OPTIMIZE TABLE loom.shared FINAL",
    )
    assert await _run(ch, monkeypatch) == {"k"}
    kept = await ch.query_all("SELECT version FROM loom.shared")
    assert [int(r["version"]) for r in kept] == [5]
    history = await ch.query_all(
        "SELECT version, value FROM loom.shared_versions FINAL ORDER BY version"
    )
    assert [(int(r["version"]), r["value"]) for r in history] == [
        (1, REDACTED_VALUE),
        (5, json.dumps({"note": "later text"})),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_key_whose_copies_are_all_scrubbed_gets_no_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun with nothing left to rewrite counts, and issues no statement."""
    ch = KeptCH(tmp_path, *SHARED, *EMBEDDINGS, _shared("k", 1, REDACTED_VALUE))
    issued: list[str] = []
    execute = ch.execute

    async def recording(sql: str, params: Any = None, **kw: Any) -> None:
        issued.append(sql)
        await execute(sql, params, **kw)

    monkeypatch.setattr(ch, "execute", recording)
    assert await _run(ch, monkeypatch) == {"k"}
    assert issued == []


# -- under the Postgres authority: the shared heads -------------------------------------


V7, SERVED_V7, V8 = (sha256_value(v) for v in ("v7", "v7 as served", "v8"))


@pytest.mark.parametrize(
    "live_sha, scrubbed",
    [(V8, sorted([SERVED_V7, V7])), (V7, []), (SERVED_V7, [V7])],
    ids=["a later version is live", "the text is still live", "the served value is still live"],
)
async def test_a_redaction_scrubs_the_head_holding_its_copy_and_republishes_every_copy(
    monkeypatch: pytest.MonkeyPatch, live_sha: str, scrubbed: list[str]
) -> None:
    """In the redaction's transaction, after its scrub of the memory's jobs (which a job
    carrying a copy is indexed under): the head whose row is the redacted version's copy
    is scrubbed, unless the key's live head still holds the text of that copy, as
    ClickHouse's scrub spares it then, and every head the key's entry names gets a job."""
    from server.memory.store import pg_memory, pg_shared

    calls: list[tuple[Any, ...]] = []

    async def redact(conn: Any, org: str, entry: str, texts: list[str], value: str) -> int:
        calls.append((conn, org, entry, texts, value))
        return 1

    monkeypatch.setattr(pg_shared, "redact", redact)
    key = ("acme", "shop", "a", "-", "-", "k")
    texts = copy_texts_to_scrub({V7, SERVED_V7}, V7, {live_sha})
    await pg_memory._redact_shared("conn", key, texts)
    assert calls == [("conn", "acme", SOURCE, scrubbed, REDACTED_VALUE)]


async def test_a_redacted_version_only_clickhouse_holds_scrubs_its_shared_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version older than the journal's horizon is only in `delivered`, ClickHouse's
    versions: the shared heads' scrub still gets its text's hash, so the job built from the
    head does not publish the redacted text over ClickHouse's scrub."""
    from server.core import jobs, pg
    from server.memory.store import pg_memory, pg_shared

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []  # no head, and the journal holds no version of the key

        async def execute(self, sql: str, *args: Any) -> None:
            return None

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Conn]:
        yield Conn()

    async def scrub_memory(*_: Any) -> list[float]:
        return []

    shared: list[tuple[str, str, list[str]]] = []

    async def redact(conn: Any, org: str, entry: str, texts: list[str], value: str) -> int:
        shared.append((org, entry, texts))
        return 1

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(jobs, "scrub_memory", scrub_memory)
    monkeypatch.setattr(pg_shared, "redact", redact)
    recorded, rendered = sha256_value(WITH_NULL), sha256_value(SECRET)
    await pg_memory.redact(
        ("acme", "shop", "a", "-", "-", "k"),
        "33333333-3333-3333-3333-333333333333",
        7,
        when=datetime(2026, 1, 1, tzinfo=UTC),
        reason_blob="r",
        head=None,
        delivered=[Version(7, recorded), Version(8, sha256_value("rotated"))],
        profiles=[],
        copy_sha256s=frozenset({rendered}),
    )
    assert shared == [("acme", SOURCE, sorted([recorded, rendered]))]


def test_the_redaction_scrubs_the_memorys_jobs_before_it_reaches_the_shared_heads() -> None:
    import inspect

    from server.memory.store import pg_memory

    source = inspect.getsource(pg_memory.redact)
    assert source.index("jobs.scrub_memory(") < source.index("_redact_shared(")
