"""memory.redact reaches a shared copy of the text it scrubs: the loom.shared versions
promoted from the key whose value is that text, and their search rows."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import namespace_write_marks
from server.core.hashing import sha256_value
from server.memory.app import curation
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.redaction_lineage import REDACTED_VALUE, Version
from server.memory.store import redaction
from server.memory.store.history import HistoryTarget
from server.memory.store.redaction import SharedCopy
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, SHARED, VECTOR, KeptCH, ddl

SECRET = {"note": "the vault code is 4417"}
SOURCE = promotion_source("acme", "shop", "a", "-", "-", "k")


def _target(value: Any = SECRET) -> HistoryTarget:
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
    )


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

    async def scrub(
        org: str, namespace: str, source: str, scrubbed: Any, *, apply: bool
    ) -> dict[str, int]:
        if apply:
            seen["scrubbed"].append(
                (source, sorted((c.memory_key, c.version, c.next_shared_version) for c in scrubbed))
            )
        return {"loom.shared": sum(c.value != REDACTED_VALUE for c in scrubbed)}

    async def newest(org: str, namespace: str, keys: Any) -> dict[str, int]:
        return {k: max(c.version for c in copies if c.memory_key == k) for k in keys}

    async def bump(org: str, namespace: str, plane: str) -> None:
        seen["bumps"].append((org, namespace, plane))

    monkeypatch.setattr(memory_repo, "shared_copies", shared_copies)
    monkeypatch.setattr(memory_repo, "newest_shared_versions", newest)
    monkeypatch.setattr(memory_repo, "scrub_shared_copies", scrub)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    return seen


async def _scrub(value: Any = SECRET, head: Any = None, *, apply: bool = True) -> set[str]:
    _, keys = await _held_and_keys(_target(value), head, apply=apply)
    return keys


async def _held_and_keys(
    t: HistoryTarget, head: Any = None, *, apply: bool = True
) -> tuple[bool, set[str]]:
    key = ("acme", t.namespace, t.agent, t.user_id, t.session_id, t.memory_key)
    return await curation._scrub_shared_copies(key, t.content_sha256, head, apply=apply)


async def test_the_copies_holding_the_text_are_scrubbed(calls: dict[str, Any]) -> None:
    # A copy an earlier run scrubbed is the redact's too: its search rows and caches.
    assert await _scrub() == {"k", "old", "renamed"}
    assert calls["read"] == [("acme", "shop", SOURCE)]
    assert calls["scrubbed"] == [(SOURCE, [("k", 4, 6), ("old", 2, 0), ("renamed", 5, 0)])]
    assert calls["bumps"] == [("acme", "shop", "memory")]


async def test_a_count_reads_the_copies_and_writes_nothing(calls: dict[str, Any]) -> None:
    # `loom restore-carry apply`'s dry run: whether a copy holds the text, and the keys.
    assert await _held_and_keys(_target(), apply=False) == (True, {"k", "old", "renamed"})
    assert calls["read"] == [("acme", "shop", SOURCE)]
    assert calls["scrubbed"] == [] and calls["bumps"] == []
    # Only a copy an earlier run scrubbed: none holds the text.
    assert await _held_and_keys(_target({"note": "never promoted"}), apply=False) == (
        False,
        {"old"},
    )


async def test_a_live_head_holding_the_text_keeps_its_copies(calls: dict[str, Any]) -> None:
    assert await _scrub(head=SimpleNamespace(content_sha256=sha256_value(SECRET))) == set()
    assert calls == {"read": [], "scrubbed": [], "bumps": []}


async def test_a_text_never_promoted_reaches_only_copies_already_scrubbed(
    calls: dict[str, Any],
) -> None:
    assert await _scrub({"note": "never promoted"}) == {"old"}
    assert calls["scrubbed"] == [(SOURCE, [("old", 2, 0)])]


@pytest.mark.parametrize(
    ("promoted_by", "kept", "goes"),
    [(5, None, True), (4, None, False), (5, {("renamed", 5)}, False)],
)
async def test_a_restored_copy_of_the_text_on_a_key_the_record_names_none_of_goes_by_its_stamp(
    calls: dict[str, Any], promoted_by: int, kept: set[tuple[str, int]] | None, goes: bool
) -> None:
    """`loom restore-carry`, of a record that names the store's scrubbed copies of `k`
    alone: a copy of the text on a key it names none of has no named copy to be above,
    so its version stamp tells. It goes within `promoted_by`, the redaction's time and the
    clocks' bound, as the backup may have taken it before the redaction, and stays past it
    or when the record names it as one the store holds unscrubbed (`kept`)."""
    key = ("acme", "shop", "a", "-", "-", "k")
    await curation._scrub_shared_copies(
        key,
        sha256_value(SECRET),
        None,
        restored=True,
        carried=[("k", 4, 6)],
        promoted_by=promoted_by,
        kept=kept,
    )
    ((_, scrubbed),) = calls["scrubbed"]
    assert ("k", 4, 6) in scrubbed
    assert (("renamed", 5, 0) in scrubbed) == goes


async def test_no_copy_rewrites_nothing(
    calls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_copies(org: str, namespace: str, source: str) -> list[SharedCopy]:
        return []

    monkeypatch.setattr(memory_repo, "shared_copies", no_copies)
    assert await _scrub() == set()
    assert calls["scrubbed"] == [] and calls["bumps"] == []


# The tables a scrub writes, and the memory index state its purge request writes. No merge
# folds a key's search rows into the newest before a test's scrub finds them: a setting, as
# `SYSTEM STOP MERGES` ends with its local process.
TABLES = (
    *SHARED,
    *EMBEDDINGS,
    ddl("memory_vector_state"),
    *(
        f"ALTER TABLE loom.{t} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
        for t in ("shared", "memory_embeddings")
    ),
)


def _shared(key: str, version: int, value: str, source: str = SOURCE, demoted: bool = False) -> str:
    gone = "now()" if demoted else "NULL"
    return (
        "INSERT INTO loom.shared (org, namespace, memory_key, value, memory_type, confidence,"
        " promoted_from, promotion_event, promoted_by, reversible_until, tombstoned_at, version)"
        f" VALUES ('acme', 'shop', '{key}', '{value}', 'semantic', 1, ['{source}'],"
        f" generateUUIDv4(), 'sa:p', now(), {gone}, {version})"
    )


def _vector(
    key: str,
    version: int,
    *,
    stub: bool = False,
    retired: bool = False,
    value: str = "secret",
    excerpt: str = "",
) -> str:
    vec = "[" + ",".join(["0"] * 3072) + "]" if stub else VECTOR  # a stub is all zeros
    excerpt = excerpt or build_excerpt(json.dumps(value), memory_key="k")
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, content_sha256, embedding_model,"
        " embedding, memory_key_embedding, embedding_dim, tombstoned_at, version) VALUES ('acme',"
        f" 'shop', '_shared', '-', '-', '{key}', 'semantic', 'shared', '{excerpt}',"
        f" '{sha256_value(value)}', 'm', {vec}, {VECTOR},"
        f" {0 if stub else 3072}, {'now()' if retired else 'NULL'}, {version})"
    )


async def _run(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    return (await _held_and_keys(_target()))[1]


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
async def test_a_promotion_of_the_marker_keeps_its_own_search_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that holds the marker is an earlier scrub's or a promotion of that text as the
    key's own, and its search rows say which: a row that serves the marker alone is a
    promotion's and stays, with the embedding worker's fill and a demote's retired row above
    it. A row of any other text goes, and so does one of the marker below the key's last
    copy, which that copy replaced."""
    secret, marker = json.dumps(SECRET), json.loads(REDACTED_VALUE)
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("k", 1, secret),
        _vector("k", 1),
        _shared("k", 5, REDACTED_VALUE),
        _vector("k", 5, stub=True, value=marker),
        _shared("filled", 2, REDACTED_VALUE),
        _vector("filled", 3, value=marker),
        _shared("demoted", 2, REDACTED_VALUE),
        _vector("demoted", 2, value=marker),
        _shared("demoted", 3, REDACTED_VALUE, demoted=True),
        _vector("demoted", 3, retired=True, value=marker),
        _shared("replaced", 2, REDACTED_VALUE),
        _vector("replaced", 2, value=marker),
        _shared("replaced", 4, secret),
        _vector("replaced", 4),
        _shared("quoted", 2, REDACTED_VALUE),
        _vector("quoted", 2, excerpt=f"{REDACTED_VALUE} hid the code (#k)"),
    )
    for _ in range(2):  # a repeat finds nothing more to purge
        assert await _run(ch, monkeypatch) == {"k", "filled", "demoted", "replaced", "quoted"}
        assert await _vectors(ch) == [("demoted", 3), ("filled", 3), ("k", 5)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_promotion_of_the_marker_from_a_long_key_keeps_its_search_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy's search excerpt ends with its source's key, whole, and the clip cuts the value
    to make room: from a key of 1,185 characters on, a promotion of the marker serves only
    part of it, down to none. Its row stays all the same, and one of another text cut as
    short goes, though its hash is the marker's."""
    marker = json.loads(REDACTED_VALUE)
    lengths = (1, 1184, 1185, 1190, 1196, 1300)
    excerpts = {n: build_excerpt(REDACTED_VALUE, memory_key="s" * n) for n in lengths}
    whole = {n: e.startswith(REDACTED_VALUE) for n, e in excerpts.items()}
    assert whole == {1: True, 1184: True, 1185: False, 1190: False, 1196: False, 1300: False}
    assert excerpts[1300].startswith(" (#s")
    rows = [
        sql
        for n, excerpt in excerpts.items()
        for sql in (
            _shared(f"from-{n:04}", 2, REDACTED_VALUE),
            _vector(f"from-{n:04}", 2, value=marker, excerpt=excerpt),
        )
    ]
    other = build_excerpt(json.dumps("[RED vault code 4417"), memory_key="s" * 1185)
    ch = KeptCH(
        tmp_path,
        *TABLES,
        *rows,
        _shared("other", 2, REDACTED_VALUE),
        _vector("other", 2, value=marker, excerpt=other),
    )
    kept = [(f"from-{n:04}", 2) for n in lengths]
    assert await _run(ch, monkeypatch) == {"other", *(k for k, _ in kept)}
    assert await _vectors(ch) == kept


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_carried_copy_the_copy_lacks_keeps_the_row_of_the_version_it_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom restore-carry`: the backup holds a promotion of the key, and the store promoted
    the redacted text over it afterwards. The restored copy serves that promotion, so its
    search row stays, and the rows of the version the copy lacks go. Of a key the copy
    holds no shared version of, every row below goes with it, as in the store."""
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("s1", 3, json.dumps({"note": "promoted before the backup"}), source=other),
        _vector("s1", 3),
        _vector("s1", 9),  # the backup copied the search rows after the later promotion
        _vector("s2", 3),
        _vector("s2", 9),
    )
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    held, keys = await curation._scrub_shared_copies(
        ("acme", "shop", "a", "-", "-", "k"),
        sha256_value(SECRET),
        None,
        restored=True,
        carried=[("s1", 9, 0), ("s2", 9, 0)],
    )
    assert (held, keys) == (True, {"s1", "s2"})
    assert await _vectors(ch) == [("s1", 3)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("later", [SECRET, json.loads(REDACTED_VALUE)], ids=["text", "marker"])
@pytest.mark.parametrize("in_history", [False, True], ids=["in neither table", "in the history"])
async def test_a_copy_that_serves_an_earlier_version_loses_every_row_of_the_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: Any, in_history: bool
) -> None:
    """`loom restore-carry`: the backup took `loom.shared` before a promotion the store
    scrubbed, or before one of the marker itself, and the search rows after it. What the
    restored copy serves is what `loom.shared` holds, whether or not the backup took
    `loom.shared_versions` late enough to hold the later version: the earlier version's
    search row stays, and one of the later version, the marker's too, would hide it. Of a
    key `loom.shared` holds no version of, nothing is served and every row goes."""
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("s1", 3, json.dumps({"note": "promoted before the backup"}), source=other),
        _vector("s1", 3, value="promoted before the backup"),
        _vector("s1", 9, value=later),
        _vector("s2", 3),
        _vector("s2", 9, value=later),
        *([_shared("s1", 9, json.dumps(later)), _shared("s2", 9, json.dumps(later))] * in_history),
        "DELETE FROM loom.shared WHERE version = 9",
    )
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    for held in (True, False):  # a repeat finds nothing more to purge
        assert await curation._scrub_shared_copies(
            ("acme", "shop", "a", "-", "-", "k"),
            sha256_value(SECRET),
            None,
            restored=True,
            carried=[("s1", 9, 0), ("s2", 9, 0)],
        ) == (held, {"s1", "s2"})
        assert await _vectors(ch) == [("s1", 3)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_copy_an_earlier_entry_scrubbed_keeps_a_later_promotion_s_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom restore-carry` in a copy whose backup took the shared table before a later
    promotion of the key and the search rows after it: an earlier entry scrubbed the
    copy, and a later entry of the key, of another text, finds it by its marker. Under
    the store's next shared version (`bounds`) the later promotion's search row stays;
    the copy's own bound, none, would purge it too."""
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("s1", 3, REDACTED_VALUE),
        _vector("s1", 3),  # the earlier entry's purge was cut off
        _vector("s1", 5),  # the later promotion's, which the store kept
    )
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    key = ("acme", "shop", "a", "-", "-", "k")
    other = sha256_value({"note": "another text"})
    held, keys = await curation._scrub_shared_copies(
        key, other, None, restored=True, bounds=[("s1", 3, 5)]
    )
    assert (held, keys) == (True, {"s1"})
    assert await _vectors(ch) == [("s1", 5)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_carried_copy_keeps_a_promotion_the_copy_holds_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom restore-carry` run again in a copy that served since its first apply: a
    promotion of a carried copy's key since then is live text the record knows nothing of
    (its next shared version none), and its search row stays under the copy's own
    successor, for a copy the copy holds and for one it holds no row of alike. Where the
    record's successor is the earlier, a promotion the copy lacks, its row stays too."""
    other = promotion_source("acme", "shop", "b", "-", "-", "k")
    fresh = json.dumps({"note": "promoted since"})
    ch = KeptCH(
        tmp_path,
        *TABLES,
        _shared("s1", 3, REDACTED_VALUE),  # the first apply scrubbed it
        _vector("s1", 3),  # ... and its purge was cut off
        _shared("s1", 7, fresh, source=other),
        _vector("s1", 7),
        _vector("s2", 2),  # a carried copy's search row, of a copy the copy holds no row of
        _shared("s2", 8, fresh, source=other),
        _vector("s2", 8),
        _vector("s3", 2),
        _vector("s3", 5),  # the store's next promotion, whose shared row the copy lacks
        _shared("s3", 8, fresh, source=other),
        _vector("s3", 8),
    )
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)

    async def bump(org: str, namespace: str, plane: str) -> None:
        pass

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    key = ("acme", "shop", "a", "-", "-", "k")
    held, keys = await curation._scrub_shared_copies(
        key,
        sha256_value(SECRET),
        None,
        restored=True,
        carried=[("s2", 2, 0), ("s3", 2, 5)],
        bounds=[("s1", 3, 0)],
    )
    assert (held, keys) == (True, {"s1", "s2", "s3"})
    assert await _vectors(ch) == [("s1", 7), ("s2", 8), ("s3", 5), ("s3", 8)]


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


@pytest.mark.parametrize(
    "live_sha, scrubbed",
    [("sha-of-v8", "sha-of-v7"), ("sha-of-v7", "")],
    ids=["a later version is live", "the redacted text is still live"],
)
async def test_a_redaction_scrubs_the_head_holding_its_copy_and_republishes_every_copy(
    monkeypatch: pytest.MonkeyPatch, live_sha: str, scrubbed: str
) -> None:
    """In the redaction's transaction, after its scrub of the memory's jobs (which a job
    carrying a copy is indexed under): the head whose row is the redacted version's copy
    is scrubbed, unless the key's live head still holds that text, as ClickHouse's scrub
    spares it then, and every head the key's entry names gets a job."""
    from server.memory.store import pg_memory, pg_shared

    calls: list[tuple[Any, ...]] = []

    async def redact(conn: Any, org: str, entry: str, sha: str, value: str) -> int:
        calls.append((conn, org, entry, sha, value))
        return 1

    monkeypatch.setattr(pg_shared, "redact", redact)
    key = ("acme", "shop", "a", "-", "-", "k")
    versions = [Version(7, "sha-of-v7"), Version(8, "sha-of-v8")]
    await pg_memory._redact_shared("conn", key, versions, 7, live_sha)
    assert calls == [("conn", "acme", SOURCE, scrubbed, REDACTED_VALUE)]


@pytest.mark.parametrize(
    "text, actor, embedded",
    [
        (json.loads(REDACTED_VALUE), "sa:p", True),
        (SECRET, "sa:p", False),
        (json.loads(REDACTED_VALUE), "process:boot-copy", False),
    ],
    ids=["a promotion of the marker", "a scrubbed copy", "a scrubbed copy the boot copied"],
)
def test_a_job_built_from_a_head_that_holds_the_marker_embeds_only_a_promotion_of_it(
    text: Any, actor: str, embedded: bool
) -> None:
    """A redaction gives each head of the key a new job, and drops the one that carried its
    vector. A scrubbed head has nothing to embed and keeps the hash of the text it held; a
    promotion of the marker as the key's own text has the marker's hash, and its job
    carries the stub, so its search row is written. A head the first Postgres boot copied
    hashes the value it found, so a copy scrubbed before then has the marker's hash too: the
    boot's actor tells it."""
    from server.memory.domain.sealed_memory import seal_row
    from server.memory.store import pg_shared

    content_key = bytes(32)
    row = {
        "memory_key": "k",
        "memory_type": "semantic",
        "value": REDACTED_VALUE,
        "promoted_from": [SOURCE],
        "version": 7,
        "confidence": 1.0,
        "tombstoned_at": None,
    }
    head = {
        "namespace": "shop",
        "memory_key": "k",
        "memory_id": "33333333-3333-3333-3333-333333333333",
        "row": seal_row(pg_shared.encode_row(row), content_key),
        "content_key": content_key,
        "content_sha256": sha256_value(text),
        "source_class": "",
        "actor": actor,
        "sources": {},
    }
    payload = pg_shared.head_job("acme", head).payload
    (parts,) = payload["memories"]["shop"].values()
    assert ("vector" in parts[head["memory_id"]]) is embedded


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

    shared: list[tuple[str, str, str]] = []

    async def redact(conn: Any, org: str, entry: str, sha: str, value: str) -> int:
        shared.append((org, entry, sha))
        return 1

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(jobs, "scrub_memory", scrub_memory)
    monkeypatch.setattr(pg_shared, "redact", redact)
    await pg_memory.redact(
        ("acme", "shop", "a", "-", "-", "k"),
        "33333333-3333-3333-3333-333333333333",
        7,
        when=datetime(2026, 1, 1, tzinfo=UTC),
        reason_blob="r",
        head=None,
        delivered=[Version(7, "sha-of-v7"), Version(8, "sha-of-v8")],
        profiles=[],
    )
    assert shared == [("acme", SOURCE, "sha-of-v7")]


def test_the_redaction_scrubs_the_memorys_jobs_before_it_reaches_the_shared_heads() -> None:
    import inspect

    from server.memory.store import pg_memory

    source = inspect.getsource(pg_memory.redact)
    assert source.index("jobs.scrub_memory(") < source.index("_redact_shared(")
