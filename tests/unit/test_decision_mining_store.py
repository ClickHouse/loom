"""`loom.decision_mining`'s statements (`server.knowledge.store.decision_mining`): the shape
each one sends, and what it answers on clickhouse-local against the table as
schemas/schema.sql defines it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.knowledge.domain.mining import NOT_SELECTED, QUEUED_SPENT
from server.knowledge.domain.sources import LIVE_CARDS_ACTOR, REPO_DOCUMENTS_ACTOR, SOURCE_ACTORS
from server.knowledge.store import decision_mining as store
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store.decision_mining import MiningRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.schema_ddl import column_names

ORG = "acme"
A = "00000000-0000-4000-8000-00000000000a"
B = "00000000-0000-4000-8000-00000000000b"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _row(source_id: str, uri: str, said: int, **kw: object) -> MiningRow:
    """A pending row of `source_id` said `said` hours after T0, ripe then."""
    at = T0 + timedelta(hours=said)
    fields: dict[str, object] = {
        "namespace": "docs",
        "source_id": source_id,
        "doc_namespace": "docs",
        "source_uri": uri,
        "revision": "r1",
        "origin": "document",
        "said_at": at,
        "ripe_at": at,
        "state": "pending",
        "version": 1,
        **kw,
    }
    return MiningRow(**fields)  # type: ignore[arg-type]


def test_the_table_keeps_no_ttl_and_no_text() -> None:
    """A row leaves with its document or its namespace, never by age; it holds the
    document's address, never its words."""
    table = ddl("decision_mining")
    assert not re.search(r"\bTTL\b", table) and "content" not in table


def test_a_read_of_no_key_or_source_sends_nothing() -> None:
    ch = RecordingCH()
    assert asyncio.run(store.rows_of(ORG, [], ch=ch)) == {}
    assert asyncio.run(store.ripe_batch(ORG, [], T0, 20, ch=ch)) == []
    assert asyncio.run(store.counts(ORG, [], ch=ch)) == {}
    assert asyncio.run(store.held_counts([], ch=ch)) == (0, 0)
    asyncio.run(store.write(ORG, [], ch=ch))
    asyncio.run(store.forget(ORG, "docs", [], ch=ch))
    asyncio.run(store.ask_compare(ORG, "docs", [], 1, ch=ch))
    assert ch.calls == []


def test_the_ripe_rows_of_every_source_are_one_statement() -> None:
    ch = RecordingCH().on("FROM loom.decision_mining FINAL", [])
    asyncio.run(store.ripe_batch(ORG, [A, B, A], T0, 20, ch=ch))
    [sent] = ch.statements()
    assert "LIMIT {per:UInt32} BY source_id" in sent.sql
    assert "ORDER BY source_id, tries > 0 DESC, said_at DESC" in sent.sql
    assert (sent.params["ids"], sent.params["per"], sent.params["all"]) == ([A, B], 20, 40)


def test_the_held_counts_of_every_org_are_one_statement() -> None:
    ch = RecordingCH().on("FROM loom.decision_mining FINAL", [{"notice": 2, "no_entry": 1}])
    keys = [("globex", B), (ORG, A), (ORG, A)]
    assert asyncio.run(store.held_counts(keys, ch=ch)) == (2, 1)
    [sent] = ch.statements()
    assert "(org, source_id) IN {keys:Array(Tuple(String, UUID))}" in sent.sql
    assert sent.params == {"keys": [("acme", A), ("globex", B)]}


def test_the_held_counts_of_more_keys_than_a_field_carries_are_added_up() -> None:
    """Fails when every org's keys are bound in one parameter, which ClickHouse refuses
    past its form field's size, so the counts of a large deployment are never read."""
    from server.core.ch_params import FIELD_BYTES, rendered_width

    ch = RecordingCH().on("FROM loom.decision_mining FINAL", [{"notice": 2, "no_entry": 1}])
    keys = [(f"org-{n:05d}", A) for n in range(3 * FIELD_BYTES // rendered_width(("org", A)))]
    notice, no_entry = asyncio.run(store.held_counts(keys, ch=ch))
    sent = ch.statements()
    assert len(sent) > 1 and (notice, no_entry) == (2 * len(sent), len(sent))
    assert [k for s in sent for k in s.params["keys"]] == keys
    assert all(rendered_width(s.params["keys"]) <= FIELD_BYTES for s in sent)


def test_a_forget_is_a_lightweight_delete_by_address() -> None:
    ch = RecordingCH()
    asyncio.run(store.forget(ORG, "docs", ["u2", "u1", "u2"], ch=ch))
    [sent] = ch.statements(kind="execute")
    assert sent.sql.startswith("DELETE FROM loom.decision_mining WHERE")
    assert sent.params == {"org": ORG, "ns": "docs", "uris": ["u1", "u2"]}


def test_a_write_sends_the_whole_row() -> None:
    """Fails when a write leaves out a column of the table: under FINAL the new version
    would serve that column's DEFAULT in place of the value the row held."""
    ch = RecordingCH()
    asyncio.run(store.write(ORG, [_row(A, "u1", 0)], ch=ch))
    [row] = ch.inserted("decision_mining")
    assert row["org"] == ORG and row["source_uri"] == "u1" and row["state"] == "pending"
    assert set(row) == set(column_names("decision_mining", materialized=False))


def test_a_rewrite_selects_the_stored_row_whole() -> None:
    """`queue_ripe` and `reopen` write stored rows again in one statement each: it selects
    every column of the newest version and replaces the ones it changes, so it carries
    the rest, a column a later migration adds included."""
    ch = RecordingCH()
    asyncio.run(store.queue_ripe(ORG, A, T0, QUEUED_SPENT, 2, ch=ch))
    asyncio.run(store.reopen(ORG, A, [NOT_SELECTED], 2, ch=ch))
    queued, reopened = ch.statements(kind="execute")
    for sent, replaced in (
        (queued, "'queued' AS state, {reason:String} AS reason"),
        (reopened, "'pending' AS state, '' AS reason"),
    ):
        assert sent.sql.startswith(
            f"INSERT INTO loom.decision_mining SELECT * REPLACE ({replaced}, "
            "greatest(version + 1, {v:UInt64}) AS version) "
            "FROM (SELECT * FROM loom.decision_mining FINAL WHERE org = {org:String} "
        )


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("decision_mining"))


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_rewritten_row_keeps_every_column_it_does_not_change(kept: KeptCH) -> None:
    """Fails when `queue_ripe` or `reopen` stores a row again without a value it held."""
    held: dict[str, object] = {
        "tries": 2,
        "waits": 3,
        "mined_revision": "r0",
        "mined_at": T0 + timedelta(hours=2),
        "spent_usd": 0.25,
    }
    ripe = _row(A, "u1", 0, **held)
    skipped = _row(A, "u2", 1, state="skipped", reason=NOT_SELECTED, **held)
    asyncio.run(store.write(ORG, [ripe, skipped], ch=kept))
    asyncio.run(store.queue_ripe(ORG, A, T0, QUEUED_SPENT, 5, ch=kept))
    asyncio.run(store.reopen(ORG, A, [NOT_SELECTED], 5, ch=kept))
    found = asyncio.run(store.rows_of(ORG, [ripe.key, skipped.key], ch=kept))
    queued = _row(A, "u1", 0, state="queued", reason=QUEUED_SPENT, version=5, **held)
    assert found == {ripe.key: queued, skipped.key: _row(A, "u2", 1, version=5, **held)}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_ripe_rows_come_newest_said_first_per_source(kept: KeptCH) -> None:
    rows = [_row(A, f"a{i}", i) for i in range(4)] + [_row(B, f"b{i}", i) for i in range(2)]
    # Not ripe yet, settled, or another org's: none is chosen.
    rows += [
        _row(A, "later", 9, ripe_at=T0 + timedelta(days=1)),
        _row(A, "done", 8, state="mined"),
        _row(B, "given-up", 8, state="failed"),
    ]
    asyncio.run(store.write(ORG, rows, ch=kept))
    asyncio.run(store.write("other", [_row(A, "theirs", 7)], ch=kept))
    now = T0 + timedelta(hours=12)
    chosen = asyncio.run(store.ripe_batch(ORG, [A, B], now, 3, ch=kept))
    assert [(r.source_id, r.source_uri) for r in chosen] == [
        (A, "a3"),
        (A, "a2"),
        (A, "a1"),
        (B, "b1"),
        (B, "b0"),
    ]
    # A newer version of a row replaces it.
    asyncio.run(store.write(ORG, [_row(A, "a3", 3, state="mined", version=2)], ch=kept))
    chosen = asyncio.run(store.ripe_batch(ORG, [A], now, 3, ch=kept))
    assert [r.source_uri for r in chosen] == ["a2", "a1", "a0"]
    # A row with a failed try comes first, waiting since or not, so a row that ran out of
    # read time after a late start gets the most of a pass.
    waited = _row(A, "a0", 0, state="waiting", reason="over_cap", tries=1, version=2)
    asyncio.run(store.write(ORG, [waited], ch=kept))
    chosen = asyncio.run(store.ripe_batch(ORG, [A], now, 3, ch=kept))
    assert [r.source_uri for r in chosen] == ["a0", "a2", "a1"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_rows_are_read_by_key_counted_and_forgotten(kept: KeptCH) -> None:
    mined_at = T0 + timedelta(hours=2)
    rows = [
        _row(A, "u1", 0),
        _row(A, "u2", 1, state="mined", mined_revision="r1", mined_at=mined_at),
        _row(A, "u3", 2, state="waiting", reason="pending_notice", version=2),
        _row(A, "u4", 3, state="waiting", reason="no_entry"),
        _row(A, "u5", 1, state="waiting", reason="not_searchable"),
        _row(B, "u1", 0, state="failed", reason="not_run", tries=3),
    ]
    asyncio.run(store.write(ORG, rows, ch=kept))
    found = asyncio.run(store.rows_of(ORG, [(A, "docs", "u2"), (B, "docs", "u1")], ch=kept))
    assert found[(A, "docs", "u2")].mined_at == mined_at
    assert found[(B, "docs", "u1")].tries == 3 and len(found) == 2
    counts = asyncio.run(store.counts(ORG, [A, B], ch=kept))
    # A held chat document is counted as held, never as pending.
    assert counts[A] == store.Counts(
        pending=2, mined=1, failed=0, last_mined_at=mined_at, reason="pending_notice"
    )
    assert (counts[B].failed, counts[B].reason, counts[B].pending) == (1, "not_run", 0)
    asyncio.run(
        store.write("other", [_row(A, "u9", 0, state="waiting", reason="no_entry")], ch=kept)
    )
    # Every org's held documents in one read: only the sources named, by org.
    assert asyncio.run(store.held_counts([(ORG, A), (ORG, B), ("other", A)], ch=kept)) == (1, 2)
    assert asyncio.run(store.held_counts([(ORG, B)], ch=kept)) == (0, 0)
    # A forget takes the address in the namespace, whichever source holds it.
    asyncio.run(store.forget(ORG, "docs", ["u1"], ch=kept))
    left = asyncio.run(store.rows_of(ORG, [r.key for r in rows], ch=kept))
    assert sorted(left) == [(A, "docs", u) for u in ("u2", "u3", "u4", "u5")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_ask_adds_its_keys_to_the_mined_or_open_rows_of_its_documents(kept: KeptCH) -> None:
    """Fails when an ask to compare decisions again misses a mined or open row of the
    namespace's documents, reaches another namespace's, a skipped or a given-up row, or
    another document, keeps a key twice, or changes any other column but the state of a
    mined row, which turns pending."""
    mined_at = T0 + timedelta(hours=2)
    mined = {"state": "mined", "mined_revision": "r1", "mined_at": mined_at}
    rows = [
        _row(A, "u1", 0, **mined),
        _row(A, "u2", 1, state="waiting", reason="not_searchable", waits=2),
        _row(A, "u3", 2, state="failed", reason="not_run", tries=3),
        _row(A, "u4", 3, state="skipped", reason="excluded"),
        _row(B, "u5", 4, namespace="other", **mined),
        _row(A, "u6", 5, **mined),
    ]
    asyncio.run(store.write(ORG, rows, ch=kept))
    asks = [("docs", u, "decision:a") for u in ("u1", "u2", "u3", "u4", "u5")]
    asks.append(("docs", "u1", "decision:b"))
    asyncio.run(store.ask_compare(ORG, "docs", asks, 5, ch=kept))
    asyncio.run(store.ask_compare(ORG, "docs", [("docs", "u1", "decision:a")], 5, ch=kept))
    found = asyncio.run(store.rows_of(ORG, [r.key for r in rows], ch=kept))
    u1 = found[(A, "docs", "u1")]
    assert u1 == dataclasses.replace(
        rows[0], state="pending", compare_keys=("decision:a", "decision:b"), version=u1.version
    )
    assert u1.version > 2
    u2 = found[(A, "docs", "u2")]
    assert u2 == dataclasses.replace(rows[1], compare_keys=("decision:a",), version=u2.version)
    for r in rows[2:]:
        assert found[r.key] == r


_CHUNK_TABLES = ("SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions"))


def _doc(ns: str, uri: str, version: int, *, author: str = "", gone: bool = False) -> str:
    meta = json.dumps({"source_revision": f"r{version}", "text_sha256": "ab"})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        f" version, revision, actor, author_kind, content_sha256, superseded_at) VALUES"
        f" ('{ORG}', '{ns}', '{uri}', 'x', ['source:drive'], '{meta}', {version}, {version},"
        f" 'worker:a', '{author}', 'h{version}', {'now()' if gone else 'NULL'})"
    )


def _chunk(uri: str, version: int) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version,"
        f" embedding_model, embedding_dim, embedding, tags) VALUES ('{ORG}', 'docs', '{uri}', 0,"
        f" 'x', {version}, 'm', 3072, arrayWithConstant(3072, toBFloat16(0)), ['source:drive'])"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_scan_and_the_heads_read_what_mining_needs() -> None:
    """The scan reads the mining homes' rows past a version, oldest first; a head says
    whether the document is removed and whether its chunks are live."""
    ch = LocalCH(
        ddl("documents"),
        *_CHUNK_TABLES,
        _doc("docs", "u1", 1, author="bot"),
        _doc("docs", "u2", 2),
        _doc("docs", "u3", 3, gone=True),
        _doc("elsewhere", "u4", 4),
        _chunk("u1", 1),
    )
    found = asyncio.run(documents.written_since(ORG, 1, limit=10, namespaces=["docs"], ch=ch))
    assert found == [("docs", "u2", 2), ("docs", "u3", 3)]
    assert len(asyncio.run(documents.written_since(ORG, 0, limit=10, ch=ch))) == 4
    heads = asyncio.run(
        documents.mining_heads(ORG, "docs", ["u1", "u2", "u3"], searchable=True, ch=ch)
    )
    by_uri = {h["source_uri"]: h for h in heads}
    assert {u: (h["gone"], h["searchable"]) for u, h in by_uri.items()} == {
        "u1": (False, True),
        "u2": (False, False),
        "u3": (True, False),
    }
    one = by_uri["u1"]
    assert (one["author_kind"], one["source_revision"], one["text_sha256"]) == ("bot", "r1", "ab")
    assert (one["revision"], one["tags"], one["actor"]) == (1, ["source:drive"], "worker:a")
    assert one["content_sha256"] == "h1"


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_thread_was_last_said_at_its_last_timed_turn(tmp_path: Path) -> None:
    def turns(uri: str, said: str) -> str:
        return (
            "INSERT INTO loom.discussion_turns (org, namespace, source_uri, revision, doc_id,"
            f" kind, item_type, time_precision, turn_said_at) VALUES ('{ORG}', 'docs', '{uri}',"
            f" 1, generateUUIDv4(), 'chat', 'slack_thread', 'second', {said})"
        )

    ch = KeptCH(
        tmp_path,
        ddl("discussion_turns"),
        turns(
            "t1",
            "[toDateTime64('2026-12-01 09:00:00', 3, 'UTC'), NULL,"
            " toDateTime64('2026-12-01 11:00:00', 3, 'UTC')]",
        ),
        turns("t2", "[NULL]"),
    )
    keys = [("docs", "t1", 1), ("docs", "t2", 1), ("docs", "t3", 1)]
    assert asyncio.run(discussion_turns.last_said(ORG, keys, ch=ch)) == {
        ("docs", "t1", 1): T0 + timedelta(hours=2)
    }


def test_the_homes_of_uploads_ids_are_one_keyed_statement() -> None:
    ch = RecordingCH().on("FROM loom.decision_mining", [{"sid": A, "ns": "docs"}])
    assert asyncio.run(store.namespaces_of(ORG, [B, A, B], ch=ch)) == {A: "docs"}
    [sent] = ch.statements()
    assert "source_id IN {ids:Array(UUID)}" in sent.sql and "FINAL" not in sent.sql
    assert sent.params == {"org": ORG, "ids": [A, B]}
    assert asyncio.run(store.namespaces_of(ORG, [], ch=RecordingCH())) == {}


def _upload(
    uri: str, tags: str, *, ns: str = "docs", gone: bool = False, actor: str = "human:ana"
) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, actor, version,"
        f" superseded_at) VALUES ('{ORG}', '{ns}', '{uri}', 'x', {tags}, '{actor}', 1,"
        f" {'now()' if gone else 'NULL'})"
    )


def test_the_uploads_backfill_leaves_out_the_writers_of_their_own_documents() -> None:
    """Fails when a page of uploads may hold a repository's Markdown file or a live
    source's schema card, which carry no `source:` tag."""
    from server.knowledge.store import sources

    ch = RecordingCH().on("FROM loom.documents", [{"source_uri": "b.pdf"}])
    assert asyncio.run(sources.upload_addresses(ORG, "docs", "a.vtt", 2, ch=ch)) == ["b.pdf"]
    [sent] = ch.statements()
    assert "actor NOT IN {owners:Array(String)}" in sent.sql
    assert sent.params["owners"] == list(SOURCE_ACTORS)
    assert REPO_DOCUMENTS_ACTOR in SOURCE_ACTORS and LIVE_CARDS_ACTOR in SOURCE_ACTORS


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_uploads_backfill_pages_the_live_documents_no_source_wrote() -> None:
    from server.knowledge.store import sources

    ch = LocalCH(
        ddl("documents"),
        _upload("a.vtt", "[]"),
        _upload("b.pdf", "['meeting', 'q3']"),
        _upload("c.vtt", "['meeting']"),
        _upload("copy", "['source:drive']"),
        _upload("card", "[]", actor=LIVE_CARDS_ACTOR),
        _upload("readme.md", "['source-kind:repo_file', 'repo:r1']", actor=REPO_DOCUMENTS_ACTOR),
        _upload("gone.vtt", "[]", gone=True),
        _upload("theirs.vtt", "[]", ns="elsewhere"),
    )
    first = asyncio.run(sources.upload_addresses(ORG, "docs", "", 2, ch=ch))
    assert first == ["a.vtt", "b.pdf"]
    assert asyncio.run(sources.upload_addresses(ORG, "docs", first[-1], 2, ch=ch)) == ["c.vtt"]
