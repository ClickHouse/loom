"""The statements of `server.memory.store.decision_reviews`: no statement aliases
anything `AS memory_id` (ClickHouse would read a String where the UUID sort column
belongs), keyset parameters are typed, a decision past the record limit is named rather
than cut, an answer past the row limit goes on from the pair it was cut at, the pairs
are bound a form field at a time, and the leg's state is one committed row."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params, label_scope
from server.memory.store import decision_reviews as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

AT = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def _ids(n: int) -> list[str]:
    return sorted(str(uuid.UUID(int=i + 1)) for i in range(n))


def _row(ns: str, mid: str, n: int) -> dict[str, Any]:
    return {
        "namespace": ns,
        "mid": mid,
        "at": AT,
        "review_id": f"{mid}-{n:04d}",
        "action": "confirm",
        "via": "decision.review",
        "actor": "human:a@x",
        "participant": 0,
        "sha256_before": "s",
        "sha256_after": "s",
        "fields": [],
        "reason": "",
        "note": "",
        "withdraws": "",
    }


def _no_memory_id_alias(sql: str) -> None:
    assert not re.search(r"AS\s+memory_id\b", sql, re.I), sql


async def test_records_of_names_a_decision_past_the_limit_and_reads_its_neighbours() -> None:
    a, b, c = _ids(3)
    cap = store.MAX_RECORDS_PER_DECISION
    rows = [_row("ns", a, 0), *(_row("ns", b, i) for i in range(cap + 1)), _row("ns", c, 0)]
    ch = RecordingCH().on("FROM loom.decision_reviews", rows)
    read = await store.records_of(
        "o", [("ns", a), ("ns", b), ("ns", c), ("ns", "not-a-uuid")], ch=ch
    )
    assert read.over_cap == frozenset({b}) and read.unread(b)
    with pytest.raises(store.RecordsTooMany):
        read.get(b)
    assert [len(read.get(a)), len(read.get(c))] == [1, 1]
    (call,) = ch.calls
    _no_memory_id_alias(call.sql)
    assert "toString(memory_id) AS mid" in call.sql
    assert "(namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}" in call.sql
    assert "ORDER BY namespace, mid, at, review_id" in call.sql
    assert "LIMIT {per_decision_plus_one:UInt32} BY namespace, mid" in call.sql
    assert call.params["pairs"] == [("ns", a), ("ns", b), ("ns", c)]
    assert call.params["per_decision_plus_one"] == cap + 1


async def test_an_answer_past_the_row_limit_goes_on_from_the_pair_it_was_cut_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "MAX_RECORDS_READ", 5)
    ids = _ids(5)
    every = [_row("ns", m, i) for m in ids for i in range(2)]

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked = set(params["pairs"])
        return [r for r in every if (r["namespace"], r["mid"]) in asked][: params["read_plus_one"]]

    ch = RecordingCH().on("FROM loom.decision_reviews", answer)
    read = await store.records_of("o", [("ns", m) for m in ids], ch=ch)
    assert [len(read.get(m)) for m in ids] == [2, 2, 2, 2, 2]
    # Each answer is cut inside its third decision, read again by the next statement.
    assert [c.params["pairs"] for c in ch.calls] == [
        [("ns", m) for m in ids],
        [("ns", m) for m in ids[2:]],
        [("ns", m) for m in ids[4:]],
    ]
    assert ch.calls[0].params["read_plus_one"] == 6


async def test_records_of_binds_the_pairs_a_form_field_at_a_time() -> None:
    # 2,500 decisions of one namespace render past one form field as a single list.
    wanted = [("policies", m) for m in _ids(2_500)]
    assert not ch_params.fits(wanted)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [_row(ns, mid, 0) for ns, mid in params["pairs"]]

    ch = RecordingCH().on("FROM loom.decision_reviews", answer)
    read = await store.records_of("o", wanted, ch=ch)
    assert len(ch.calls) > 1
    assert all(ch_params.fits(c.params["pairs"]) for c in ch.calls)
    assert [p for c in ch.calls for p in c.params["pairs"]] == wanted
    assert all(len(read.get(mid)) == 1 for _, mid in wanted)


async def test_the_backfill_candidates_compare_the_raw_column() -> None:
    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    await store.attested_without_records("o", "ns", limit=10, ch=ch)
    (call,) = ch.calls
    _no_memory_id_alias(call.sql)
    assert "toString(memory_id) AS mid" in call.sql
    assert "memory_id NOT IN (SELECT memory_id FROM loom.decision_reviews" in " ".join(
        call.sql.split()
    )


async def test_the_reconcile_page_binds_a_typed_keyset() -> None:
    ch = RecordingCH().on("FROM loom.decision_reviews", [{"namespace": "ns", "mid": "m"}])
    since = datetime(2026, 1, 1)
    assert await store.reviewed_since("o", since, after=None, limit=50, ch=ch) == [("ns", "m")]
    await store.reviewed_since("o", since, after=("ns", _ids(1)[0]), limit=50, ch=ch)
    first, later = ch.calls
    _no_memory_id_alias(first.sql)
    assert "SELECT DISTINCT namespace, memory_id, toString(memory_id) AS mid" in first.sql
    assert "(namespace, memory_id) > ({after_ns:String}, {after_id:UUID})" in first.sql
    assert "toUUID(" not in first.sql and "ORDER BY namespace, memory_id" in first.sql
    assert (first.params["has_after"], first.params["after_ns"], first.params["after_id"]) == (
        0,
        "",
        store.ZERO_UUID,
    )
    assert (later.params["has_after"], later.params["after_id"]) == (1, _ids(1)[0])


async def test_the_leg_state_is_one_committed_row_read_final() -> None:
    ch = RecordingCH()
    await store.save_leg_state("o", {"after": ["ns", "m"], "pending": []}, ch=ch)
    (row,) = ch.inserted("loom.code_index_state")
    assert (row["org"], row["namespace"], row["state_key"], row["state_value"]) == (
        "o",
        "",
        "decision_review_leg",
        "",
    )
    saved = row["detail"]
    ch = RecordingCH().on("loom.code_index_state FINAL", [{"detail": saved}])
    assert await store.leg_state("o", ch=ch) == {"after": ["ns", "m"], "pending": []}
    (read,) = ch.calls
    assert "namespace = ''" in read.sql and read.params["key"] == "decision_review_leg"
    assert await store.leg_state("o", ch=RecordingCH(strict=False)) == {}
    bad = RecordingCH().on("code_index_state", [{"detail": json.dumps([1, 2])}])
    assert await store.leg_state("o", ch=bad) == {}


async def test_deletes_wait_for_every_replica() -> None:
    ch = RecordingCH()
    await store.delete_by_memory_ids("o", "ns", _ids(2), ch=ch)
    await store.delete_by_review_ids("o", "ns", _ids(1)[0], ["r1"], ch=ch)
    assert all("lightweight_deletes_sync = 2" in c.sql for c in ch.calls) and len(ch.calls) == 2


async def test_versions_by_hashes_keys_each_version_by_its_hash_as_text() -> None:
    """ClickHouse answers a FixedString hash as bytes: the version is keyed by the hex
    text the review record holds, never by the bytes' repr."""
    from server.memory.store import history
    from server.memory.store.rows import Identity

    sha = "a" * 64
    version = {
        "memory_id": "m",
        "version": 3,
        "value": "Ship on Friday.",
        "value_json": "",
        "source_class": "",
    }
    ch = RecordingCH().on(
        "FROM loom.memory_versions FINAL", [{**version, "content_sha256": sha.encode()}]
    )
    identity = Identity(org="o", namespace="ns", agent="a", user_id="-", session_id="-")
    found = await history.versions_by_hashes(identity, "k", [sha, ""], ch=ch)
    assert list(found) == [sha] and found[sha].value == "Ship on Friday."
    (call,) = ch.calls
    assert "LIMIT 1 BY content_sha256" in call.sql and call.params["hashes"] == [sha]


async def test_a_shadow_decision_whose_id_is_no_uuid_is_left_out_of_the_version_test() -> None:
    """A decision stored in a derived shadow whose id is no UUID has no records, and is
    left out of the test of the records against the versions the caller reads too: bound as
    `Array(UUID)`, one such id would fail the statement for the page's every shadow row."""
    (good,) = _ids(1)
    ch = RecordingCH().on("FROM loom.decision_reviews", [_row("n~derived", good, 0)])
    apart = [
        store.Apart("n~derived", "bot", "-", "-", "k1", good, 7),
        store.Apart("n~derived", "bot", "-", "-", "k2", "not-a-uuid", 7),
    ]
    read = await store.records_of(
        "o", [("n~derived", good), ("n~derived", "not-a-uuid")], ch=ch, apart=apart
    )
    (call,) = ch.calls
    assert "FROM loom.memory_versions FINAL" in call.sql
    assert call.params["ids"] == [good]
    assert call.params["keys"] == [("n~derived", "bot", "-", "-", "k1")]
    assert call.params["apart_pairs"] == [("n~derived", good)]
    assert call.params["served"] == [("n~derived", "bot", "-", "-", "k1", good, 7)]
    assert [r.review_id for r in read.get(good)] == [f"{good}-0000"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_records_of_versions_the_caller_does_not_read_count_toward_no_cap(
    tmp_path: Path,
) -> None:
    """A decision stored in a derived shadow holding more records than one fold reads, each
    made on a version of its key the caller does not read, and one made on the version it
    was served: the decision is not over the cap and its one readable record is read, on
    clickhouse-local. Fails when the records are tested against the versions after the
    statement, whose cap counts them all."""
    (mid,) = _ids(1)
    kept = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_reviews"))
    ident = {"namespace": "n~derived", "agent": "bot", "memory_key": "k"}

    def made_on(version: int, n: int) -> dict[str, Any]:
        return store.record_row(
            "o",
            ident,
            mid,
            at=AT + timedelta(milliseconds=n),
            review_id=f"r{n:04d}",
            action="confirm",
            via="decision.review",
            actor=f"human:p{n}@x",
            sha_before="s" * 64,
            sha_after="s" * 64,
            reviewed_version=version,
        )

    hidden = [made_on(4, n) for n in range(store.MAX_RECORDS_PER_DECISION + 1)]
    await store.insert_records([*hidden, made_on(9, 9999)], ch=kept)
    apart = [store.Apart("n~derived", "bot", "-", "-", "k", mid, 9)]
    read = await store.records_of("o", [("n~derived", mid)], ch=kept, apart=apart)
    assert not read.unread(mid)
    assert [r.review_id for r in read.get(mid)] == ["r9999"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_on_a_version_an_open_request_names_folds_only_where_it_was_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller holds an open publication request for version 9 of a decision stored in
    a derived shadow, under a label set they do not read, and was served version 10: a
    record made on version 9 does not fold, and one made on version 10 does, on
    clickhouse-local. Fails when the version test renders the request's version as a read
    of the live heads does, which lets in the record on version 9."""
    (mid,) = _ids(1)
    sha = "a" * 64
    kept = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_reviews"))
    for version, label in ((9, 9), (10, 7)):
        await kept.execute(
            "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, memory_type, value, version, content_sha256, "
            "label_set_id, input_namespaces) VALUES ('o', 'n~derived', 'bot', '-', '-', "
            f"'k', '{mid}', 'decision', '\"v\"', {version}, '{sha}', {label}, ['r1#0'])"
        )
    scope = label_scope.LabelScope(
        targets=("n",),
        shadows={"n~derived": (7,)},
        loaded={"n~derived": frozenset({7, 9})},
        requested={"n~derived": (label_scope.RequestedRow(mid, 9, sha, "n"),)},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    ident = {"namespace": "n~derived", "agent": "bot", "memory_key": "k"}

    def made_on(version: int) -> dict[str, Any]:
        return store.record_row(
            "o",
            ident,
            mid,
            at=AT + timedelta(milliseconds=version),
            review_id=f"r{version}",
            action="confirm",
            via="decision.review",
            actor=f"human:p{version}@x",
            sha_before=sha,
            sha_after=sha,
            reviewed_version=version,
        )

    await store.insert_records([made_on(9), made_on(10)], ch=kept)
    apart = [store.Apart("n~derived", "bot", "-", "-", "k", mid, 10)]
    read = await store.records_of("o", [("n~derived", mid)], ch=kept, apart=apart)
    assert [r.review_id for r in read.get(mid)] == ["r10"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_of_another_row_key_of_the_id_folds_for_no_row_at_its_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision stored in a derived shadow, its shared row key served version 5 and
    holding version 4 under a set the caller reads, beside a person's own row key of the
    same id (their kept version), whose records were made on versions 4 and 5 too: only the
    shared row key's records fold, on clickhouse-local. Fails when a record is matched on
    its name, id and version alone, which folds the person's records for the shared row
    wherever the two row keys hold the same version number."""
    (mid,) = _ids(1)
    kept = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_reviews"))
    await kept.execute(
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, memory_type, value, version, label_set_id, input_namespaces) "
        f"VALUES ('o', 'n~derived', 'bot', '-', '-', 'k', '{mid}', 'decision', '\"v\"', 4, 7,"
        " ['r1#0'])"
    )

    def made_on(user_id: str, version: int) -> dict[str, Any]:
        ident = {"namespace": "n~derived", "agent": "bot", "user_id": user_id, "memory_key": "k"}
        return store.record_row(
            "o",
            ident,
            mid,
            at=AT + timedelta(milliseconds=version),
            review_id=f"{user_id}-{version}",
            action="confirm",
            via="decision.review",
            actor="human:ana@x",
            sha_before="s" * 64,
            sha_after="s" * 64,
            reviewed_version=version,
        )

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    rows = [made_on(user, version) for user in ("-", "ana@x") for version in (4, 5)]
    await store.insert_records(rows, ch=kept)
    apart = [store.Apart("n~derived", "bot", "-", "-", "k", mid, 5)]
    read = await store.records_of("o", [("n~derived", mid)], ch=kept, apart=apart)
    assert sorted(r.review_id for r in read.get(mid)) == ["--4", "--5"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_record_on_the_caller_s_own_version_of_an_own_rows_set_folds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision stored in a derived shadow, served at version 10 under a set the caller
    reads, holds version 9, which the caller wrote, and version 8, which another writer
    wrote, both under a set the caller reads on their own rows alone
    (`LabelScope.own_only`): the records made on versions 9 and 10 fold, and the one made
    on version 8 does not, on clickhouse-local. Fails when the version test names no
    table, which renders no own-row term and leaves out the record on version 9 too."""
    (mid,) = _ids(1)
    kept = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_reviews"))
    for version, label, actor in ((8, 13, "sa:other"), (9, 13, "sa:me"), (10, 7, "sa:other")):
        await kept.execute(
            "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, memory_type, value, version, label_set_id, actor, "
            "input_namespaces) VALUES ('o', 'n~derived', 'bot', '-', '-', 'k', "
            f"'{mid}', 'decision', '\"v\"', {version}, {label}, '{actor}', ['r1#0'])"
        )
    scope = label_scope.LabelScope(
        targets=("n",),
        org="o",
        shadows={"n~derived": (7,)},
        own_only={"n~derived": frozenset({13})},
        own_actor="sa:me",
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    ident = {"namespace": "n~derived", "agent": "bot", "memory_key": "k"}

    def made_on(version: int) -> dict[str, Any]:
        return store.record_row(
            "o",
            ident,
            mid,
            at=AT + timedelta(milliseconds=version),
            review_id=f"r{version}",
            action="confirm",
            via="decision.review",
            actor=f"human:p{version}@x",
            sha_before="s" * 64,
            sha_after="s" * 64,
            reviewed_version=version,
        )

    await store.insert_records([made_on(v) for v in (8, 9, 10)], ch=kept)
    apart = [store.Apart("n~derived", "bot", "-", "-", "k", mid, 10)]
    read = await store.records_of("o", [("n~derived", mid)], ch=kept, apart=apart)
    assert [r.review_id for r in read.get(mid)] == ["r9", "r10"]
