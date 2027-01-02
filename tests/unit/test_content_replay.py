"""What a content shard's restore replays from its batch logs
(server/knowledge/domain/content_replay.py), without stores: which logged batches it
replays, read whole or a page at a time, which rows a restored table lacks, the code rows
it computes again, the epoch the next holder starts above, and the heads a later user
erasure writes over a batch of unknown outcome. tests/integration/test_content_restore_pg.py
replays on ClickHouse."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain.scopes import ERASED
from server.erasure.store.census import CONTENT_MOVED
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_replay as replay
from server.knowledge.domain.access_groups import GROUP_ZERO
from server.knowledge.domain.content_batch import stored_head
from server.knowledge.store.batch_logs import Log

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 6, 1, 12, tzinfo=UTC)
DOC_A = bytes(range(16))
DOC_B = bytes(range(1, 17))
WIDE = b"w" * 16
NARROW = b"n" * 16
# A user erasure of bob, spelled as his step folds his names.
BOBS = replay.Erasure(uuid.UUID(int=1), "bob", frozenset({"bob"}))


def _head(doc: bytes, version: int, hv: int, state: str = "live", **row: Any) -> dict[str, Any]:
    """A head row as a batch logs it."""
    return cb.head_row(
        {
            "org_id": 7,
            "ns_id": 9,
            "doc_key": doc,
            "content_version": version,
            "head_version": hv,
            "state": state,
            "org": "acme",
            "namespace": "docs",
            "writer_bucket": 0,
            "source_uri": f"doc://{doc.hex()}",
            "user_id": "ann",
            "access_group": WIDE,
            "revision": 1,
            **row,
        }
    )


def _segment(doc: bytes, version: int) -> dict[str, Any]:
    return {"org_id": 7, "ns_id": 9, "doc_key": doc, "content_version": version, "chunk": 0}


def _log(
    epoch: int,
    batch: int,
    kind: str = replay.BATCH,
    prev_landed: bool = True,
    rows: dict[str, list[dict[str, Any]]] | None = None,
    written: datetime = AT,
) -> Log:
    hv = cb.head_version(epoch, batch)
    if rows is None:
        rows = {"heads": [_head(DOC_A, hv, hv)]} if kind == replay.BATCH else {}
    return Log(7, 9, "acme", 0, hv, kind, prev_landed, cb.payload(rows), written)


def _versions(found: list[replay.Batch]) -> list[int]:
    return [b.head_version for b in found]


# -- which batches ------------------------------------------------------------------------


def test_a_batch_its_next_batch_records_as_landed_is_replayed() -> None:
    found = replay.batches([_log(1, 1), _log(1, 2, prev_landed=True)])
    assert _versions(found) == [cb.head_version(1, 1), cb.head_version(1, 2)]
    assert found[0].recorded and not found[1].recorded


def test_a_batch_its_next_batch_records_as_failed_is_skipped() -> None:
    found = replay.batches([_log(1, 1), _log(1, 2, prev_landed=False)])
    assert _versions(found) == [cb.head_version(1, 2)]


def test_a_closing_record_names_its_epochs_last_batch() -> None:
    landed = replay.batches([_log(1, 1), _log(1, 1, replay.CLOSING, prev_landed=True)])
    assert _versions(landed) == [cb.head_version(1, 1)]
    assert landed[0].recorded
    failed = replay.batches([_log(1, 1), _log(1, 1, replay.CLOSING, prev_landed=False)])
    assert failed == []


def test_a_closing_rows_withdrawn_heads_are_inserted() -> None:
    hv = cb.head_version(1, 1)
    withdrawn = [_head(DOC_A, hv, hv, cb.WITHDRAWN)]
    closing = _log(1, 1, replay.CLOSING, prev_landed=False, rows={"heads": withdrawn})
    found = replay.batches([_log(1, 1), closing])
    assert len(found) == 1 and found[0].rows["heads"][0]["state"] == cb.WITHDRAWN
    assert found[0].size == len(closing.payload)


def test_a_closing_rows_heads_are_read_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a closing row's payload is read whole: its heads are read alone
    (`content_batch.heads_of`), and a table after them is not replayed."""
    hv = cb.head_version(1, 1)
    withdrawn = [_head(DOC_A, hv, hv, cb.WITHDRAWN)]
    rows = {"heads": withdrawn, "segments": [_segment(DOC_A, hv)]}
    closing = _log(1, 1, replay.CLOSING, prev_landed=False, rows=rows)
    read: list[str] = []
    heads_of = cb.heads_of

    def whole(payload: str) -> dict[str, list[dict[str, Any]]]:
        raise AssertionError("a closing row's payload was read whole")

    def heads(payload: str) -> list[dict[str, Any]]:
        read.append(payload)
        return heads_of(payload)

    monkeypatch.setattr(cb, "heads_of", heads)
    monkeypatch.setattr(cb, "rows_of", whole)
    assert [b.rows for b in replay.Reader().feed([closing])] == [{"heads": withdrawn}]
    assert read == [closing.payload]


def test_a_dead_writers_last_batch_is_replayed_with_its_outcome_unknown() -> None:
    found = replay.batches([_log(1, 1), _log(1, 2)])
    assert not found[-1].recorded
    assert replay.unknown_since(found) == AT
    assert replay.unknown_since(found[:1]) is None


def test_a_batch_of_the_next_epoch_records_nothing_of_the_last() -> None:
    # The take that started epoch 2 wrote no closing row: epoch 1's last batch is unknown.
    found = replay.batches([_log(1, 1), _log(2, 1)])
    assert [b.recorded for b in found] == [False, False]


def test_a_batch_above_its_epochs_lowest_closing_row_is_skipped() -> None:
    # Batch 3 landed its log past the holder's lease, after the next take closed the epoch.
    logs = [_log(1, 1), _log(1, 2), _log(1, 2, replay.CLOSING), _log(1, 3)]
    assert _versions(replay.batches(logs)) == [cb.head_version(1, 1), cb.head_version(1, 2)]


# Every kind of row and record, across three epochs: refused, landed, closed, withdrawn,
# above a closing row, unknown at an epoch's end and at the log's end.
_MIXED = [
    _log(1, 1),
    _log(1, 2, prev_landed=False),
    _log(1, 3),
    _log(1, 3, replay.CLOSING),
    _log(2, 1),
    _log(2, 2),
    _log(
        2,
        2,
        replay.CLOSING,
        prev_landed=False,
        rows={"heads": [_head(DOC_B, 5, cb.head_version(2, 2), cb.WITHDRAWN)]},
    ),
    _log(2, 3),
    _log(3, 1),
    _log(4, 1),
    _log(4, 2),
]


@pytest.mark.parametrize("size", [1, 2, 3, 5, len(_MIXED)])
def test_a_log_read_a_page_at_a_time_replays_as_read_whole(size: int) -> None:
    # A page can end on a batch row whose record is the next page's first row.
    reader = replay.Reader()
    found: list[replay.Batch] = []
    for i in range(0, len(_MIXED), size):
        found += reader.feed(_MIXED[i : i + size])
    found += reader.end()
    assert found == replay.batches(_MIXED)
    assert [(b.head_version, b.recorded) for b in found] == [
        (cb.head_version(1, 2), True),
        (cb.head_version(1, 3), True),
        (cb.head_version(2, 1), True),
        (cb.head_version(2, 2), True),
        (cb.head_version(3, 1), False),
        (cb.head_version(4, 1), True),
        (cb.head_version(4, 2), False),
    ]
    assert reader.end() == []


def test_a_pages_batches_are_parsed_one_at_a_time_as_they_are_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: list[str] = []
    rows_of = cb.rows_of

    def counted(payload: str) -> dict[str, list[dict[str, Any]]]:
        parsed.append(payload)
        return rows_of(payload)

    monkeypatch.setattr(cb, "rows_of", counted)
    found = replay.Reader().feed(_MIXED)
    assert parsed == []
    # Only the batch taken is parsed: the second row, which the third records as landed.
    assert next(found).head_version == cb.head_version(1, 2)
    assert parsed == [_MIXED[1].payload]
    assert len(list(found)) == 5


def test_term_df_and_metering_are_not_replayed() -> None:
    hv = cb.head_version(1, 1)
    rows = {
        "heads": [_head(DOC_A, hv, hv)],
        "term_df": [{"org_id": 7, "term": 1}],
        "metering": [{"org_id": 7, "ns_id": 9, "metric": "unembedded_chunks:m", "value": 2}],
    }
    found = replay.batches([_log(1, 1, rows=rows), _log(1, 1, replay.CLOSING)])
    assert set(found[0].rows) == {"heads"}


def test_a_logged_batch_comes_back_as_inserted() -> None:
    hv = cb.head_version(1, 1)
    group = uuid.uuid4()
    rows = {
        "segments": [_segment(DOC_A, hv)],
        "sync_entries": [{"org_id": 7, "ns_id": 9, "source_id": group, "entry": "x"}],
    }
    logged = _log(1, 1, rows=rows)
    found = replay.batches([logged, _log(1, 1, replay.CLOSING)])
    assert found[0].rows["segments"][0]["doc_key"] == DOC_A
    assert found[0].rows["sync_entries"][0]["source_id"] == group
    # A replay's page is measured by the logged payload.
    assert found[0].size == len(logged.payload) > 0


def test_a_logged_batchs_pair_rows_come_back_as_inserted_and_replay_by_their_key() -> None:
    hv = cb.head_version(1, 1)
    posting = {"org_id": 7, "ns_id": 9, "term": 3, "level": 1, "doc_key8": 99}
    posting |= {"content_version": hv, "chunk": 0, "term_count": 2, "hidden_passage": 0}
    pair = {**posting, "term": 4}
    rows = {"postings": [posting], "pair_postings": [pair], "heads": [_head(DOC_A, hv, hv)]}
    found = replay.batches([_log(1, 1, rows=rows), _log(1, 1, replay.CLOSING)])
    assert found[0].rows["pair_postings"] == [pair]
    pairs = replay.TABLES["pair_postings"]
    assert replay.candidates(pairs, found) == [pair]
    assert replay.missing(pairs, [pair], {replay.present_key(pairs, posting)}) == [pair]
    assert replay.missing(pairs, [pair], {replay.present_key(pairs, pair)}) == []


# -- what a restored table lacks ----------------------------------------------------------


def _schema_keys() -> dict[str, tuple[str, ...]]:
    text = (ROOT / "schemas/content_schema.sql").read_text()
    keys: dict[str, tuple[str, ...]] = {}
    for m in re.finditer(r"CREATE TABLE (\w+)\n\((.*?)\nORDER BY \(([^)]*)\)", text, re.S):
        keys[m[1]] = tuple(c.strip() for c in m[3].split(","))
    return keys


def test_each_replayed_tables_key_is_its_sort_key() -> None:
    keys = _schema_keys()
    for table in replay.TABLES.values():
        assert table.key == keys[table.name], table.name


def test_every_table_a_batch_logs_is_replayed_or_named() -> None:
    logged = set(cb.INSERT_ORDER) - cb.NOT_LOGGED
    assert logged == set(replay.TABLES) | replay.NOT_REPLAYED


def test_every_per_document_table_a_shard_holds_is_carried_and_replayed() -> None:
    """Each cell table whose rows of a content document move to its shard is one a batch
    carries, with the version columns the writer fills in, and replays by its key."""
    assert set(cb.PER_DOCUMENT) == set(CONTENT_MOVED)
    for table in cb.PER_DOCUMENT:
        assert cb.CARRIED[table] == ("doc_key", "content_version"), table
        assert table in replay.TABLES and table in cb.BEFORE_HEADS, table


def test_a_per_document_tables_sealed_columns_hold_the_text_a_seal_gives() -> None:
    """The writer seals each `*_enc` column of a per-document row into the text
    `content_seal.seal` gives, so each such column of the schema is a String."""
    text = (ROOT / "schemas/content_schema.sql").read_text()
    for m in re.finditer(r"CREATE TABLE (\w+)\n\((.*?)\n\)\nENGINE", text, re.S):
        if m[1] in cb.PER_DOCUMENT:
            for column in re.findall(r"`(\w+)`", m[2]):
                sealed = column.endswith(cb.SEALED_SUFFIX)
                assert not sealed or re.search(rf"`{column}` String", m[2]), column


def test_a_per_document_table_replaced_by_version_gets_every_logged_row() -> None:
    """The table keeps each key's row of the highest `version`, whatever the order the rows
    arrive in: a later batch's lower version goes in beside the higher one, which stays."""
    table = replay.TABLES["document_parses"]
    higher = {"org_id": 7, "ns_id": 9, "doc_key": DOC_A, "version": 5, "parser": "new"}
    lower = {**higher, "version": 3, "parser": "old"}
    batches = [
        replay.Batch(1, {"document_parses": [higher]}),
        replay.Batch(2, {table.name: [lower]}),
    ]
    rows = replay.candidates(table, batches)
    assert rows == [higher, lower]
    assert replay.missing(table, rows, set()) == [higher, lower]


def test_a_mark_events_row_is_found_by_its_day() -> None:
    table = replay.TABLES["document_mark_events"]
    row = {
        "org_id": 7,
        "ns_id": 9,
        "repo_id": "r",
        "day": date(2026, 1, 2),
        "doc_key": DOC_A,
        "mark_id": uuid.UUID(int=1),
    }
    assert replay.present_key(table, row).split(",")[3] == b"2026-01-02".hex().upper()
    assert replay.missing(table, [row], {replay.present_key(table, row)}) == []


def test_a_merge_tree_row_is_inserted_only_when_its_key_is_missing() -> None:
    table = replay.TABLES["segments"]
    held, missing = _segment(DOC_A, 5), _segment(DOC_B, 5)
    present = {replay.present_key(table, held)}
    assert replay.missing(table, [held, missing, dict(missing)], present) == [missing]


def test_a_head_is_inserted_only_when_its_key_and_head_version_are_missing() -> None:
    table = replay.TABLES["heads"]
    held = _head(DOC_A, 5, 10)
    newer = _head(DOC_A, 5, 11, "deleted")
    present = {replay.present_key(table, held)}
    assert replay.missing(table, [held, newer], present) == [newer]


def test_a_table_versioned_by_insert_time_gets_each_keys_newest_logged_row() -> None:
    table = replay.TABLES["hold_waits"]
    old = {"org_id": 7, "ns_id": 9, "hold": 1, "erasure": 2, "doc_key": DOC_A, "done": 0}
    done = {**old, "done": 1}
    other = {**old, "doc_key": DOC_B}
    batches = [
        replay.Batch(1, {"hold_waits": [old, other]}),
        replay.Batch(2, {"hold_waits": [done]}),
    ]
    rows = replay.candidates(table, batches)
    assert rows == [other, done]
    # Each goes in, a copy the backup holds or a run started again inserted included: the
    # one inserted last replaces them.
    assert replay.missing(table, rows, set()) == [other, done]


def test_a_presence_read_filters_by_a_prefix_of_the_key_after_the_ids() -> None:
    for table in replay.TABLES.values():
        if table.rule in (replay.KEY, replay.HEAD):
            after = [c for c in table.key if c not in ("org_id", "ns_id")]
            assert tuple(after[: len(table.lead)]) == table.lead, table.name
            assert table.lead_type, table.name
        else:
            assert table.lead == (), table.name
    postings = replay.TABLES["postings"]
    row = {"term": 3, "level": 1, "doc_key8": 99, "content_version": 5, "chunk": 0}
    assert postings.lead_of(row) == (3, 1, 99)
    assert replay.TABLES["heads"].lead_of({"doc_key": DOC_A}) == DOC_A


def test_principal_bitmaps_go_in_whole() -> None:
    table = replay.TABLES["access_principal_groups"]
    row = {"org_id": 7, "ns_id": 9, "principal": b"p" * 16, "source": uuid.uuid4()}
    assert replay.missing(table, [row, row], set()) == [row, row]


def test_queue_rows_go_in_whole_with_the_time_the_writer_queued_them() -> None:
    # The key holds `ins_time`, so a logged row is the row the backup may hold: the table
    # folds the two, and no presence read is needed.
    table = replay.TABLES["embed_queue"]
    queued = datetime(2026, 6, 1, 12, 0, 0, 123000)
    row = {"org_id": 7, "ns_id": 9, "doc_key": DOC_A, "content_version": 5, "chunk": 0}
    rows = [{**row, "model": m, "ins_time": queued} for m in ("a", "b")]
    found = replay.batches([_log(1, 1, rows={"embed_queue": rows}), _log(1, 1, replay.CLOSING)])
    assert replay.candidates(table, found) == rows
    assert replay.missing(table, rows, set()) == rows


def test_a_presence_reads_leads_are_sorted_a_slice_a_call_each_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the leads are sorted in one call, which held the GIL for 0.4 s over a
    batch's postings, or when the merged slices are out of order or repeat a lead."""
    table = replay.TABLES["postings"]
    terms = [5, 3, 9, 1, 3, 8, 2, 7, 5, 6, 4]
    rows = [{"term": t, "level": 0, "doc_key8": 1} for t in terms]
    sizes: list[int] = []

    def sorting(values: list[Any]) -> list[Any]:
        sizes.append(len(values))
        return sorted(values)

    monkeypatch.setattr(replay, "_SORT_SLICE", 3)
    monkeypatch.setattr(replay, "sorted", sorting, raising=False)
    assert replay.leads(table, rows) == [(t, 0, 1) for t in sorted(set(terms))]
    assert sizes == [3, 3, 3]
    assert replay.leads(table, []) == []


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (b"\x00\xab", "00AB"),
        ("ab", "6162"),
        (12, "3132"),
        (uuid.UUID(int=1), str(uuid.UUID(int=1)).encode().hex().upper()),
    ],
)
def test_a_key_reads_as_its_presence_read_returns_it(value: Any, text: str) -> None:
    # `hex(toString(column))`: a FixedString's bytes, a number's or UUID's text.
    table = replay.Table("t", ("k",), replay.KEY, ("k",), "String")
    assert replay.present_key(table, {"k": value}) == text


# -- code rows and epochs -----------------------------------------------------------------


def test_a_version_a_replayed_head_moved_to_another_group_is_coded_again() -> None:
    before = _head(DOC_A, 5, cb.head_version(1, 1))
    narrowed = _head(DOC_A, 5, cb.head_version(1, 2), access_group=NARROW)
    new = _head(DOC_B, 6, cb.head_version(1, 2))
    found = [replay.Batch(narrowed["head_version"], {"heads": [narrowed, new]})]
    heads = [stored_head(r) for r in (before, narrowed, new)]
    recoded = replay.recoded(found, heads)
    assert recoded == {(DOC_A, 5)}
    assert replay.coded_again(recoded, heads) == {(DOC_A, 5): NARROW}


def test_a_head_above_the_batch_does_not_hide_its_group_change() -> None:
    # The backup, or a later page, holds a newer head of the version: the batch is judged
    # against the heads below it alone.
    before = _head(DOC_A, 5, cb.head_version(1, 1))
    narrowed = _head(DOC_A, 5, cb.head_version(1, 2), access_group=NARROW)
    later = _head(DOC_A, 5, cb.head_version(1, 3), access_group=NARROW, title="t")
    found = [replay.Batch(narrowed["head_version"], {"heads": [narrowed]})]
    heads = [stored_head(r) for r in (before, narrowed, later)]
    assert replay.recoded(found, heads) == {(DOC_A, 5)}


def test_a_version_ended_after_its_narrowing_is_not_coded_again() -> None:
    before = _head(DOC_A, 5, cb.head_version(1, 1))
    narrowed = _head(DOC_A, 5, cb.head_version(1, 2), access_group=NARROW)
    erased = _head(DOC_A, 5, cb.head_version(1, 3), "erased", access_group=GROUP_ZERO)
    found = [replay.Batch(narrowed["head_version"], {"heads": [narrowed]})]
    heads = [stored_head(r) for r in (before, narrowed, erased)]
    assert replay.coded_again(replay.recoded(found, heads), heads) == {}


def test_the_top_epoch_is_the_highest_replayed_heads() -> None:
    found = replay.batches([_log(3, 1), _log(4, 1), _log(4, 1, replay.CLOSING)])
    assert replay.top_epoch(found) == 4
    assert replay.top_epoch([]) == 0


# -- a user erasure after a batch of unknown outcome --------------------------------------


def test_an_erased_users_version_of_an_unknown_batch_is_ended() -> None:
    hv = cb.head_version(1, 2)
    theirs = _head(DOC_A, hv, hv, user_id="bob", title="secret")
    found = replay.batches([_log(1, 2, rows={"heads": [theirs]})])
    at = cb.head_version(2, 0)
    heads = replay.erasure_heads(found, [BOBS], at)
    assert len(heads) == 1
    ended, by = heads[0]
    assert (ended["state"], ended["head_version"], ended["title"]) == ("erased", at, "")
    assert ended["access_group"] == GROUP_ZERO and ended["user_id"] == "-"
    assert cb.version_of(ended) == (DOC_A, hv)
    assert by == [BOBS]


def test_an_erased_person_named_on_an_unknown_batch_is_scrubbed() -> None:
    hv = cb.head_version(1, 2)
    named = _head(DOC_A, hv, hv, published_by="human:Bob", protected_by="human:ann")
    found = replay.batches([_log(1, 2, rows={"heads": [named]})])
    # Cy's erasure spells no one the head names: it does not reach the version.
    cys = replay.Erasure(uuid.UUID(int=2), "cy", frozenset({"cy"}))
    ((head, by),) = replay.erasure_heads(found, [BOBS, cys], cb.head_version(2, 0))
    assert head["state"] == "live"
    assert (head["published_by"], head["protected_by"]) == (ERASED, "human:ann")
    assert by == [BOBS]


def test_a_batch_a_record_names_gets_no_erasure_head() -> None:
    hv = cb.head_version(1, 1)
    theirs = _head(DOC_A, hv, hv, user_id="bob")
    found = replay.batches([_log(1, 1, rows={"heads": [theirs]}), _log(1, 1, replay.CLOSING)])
    assert replay.erasure_heads(found, [BOBS], cb.head_version(2, 0)) == []


def test_another_users_version_of_an_unknown_batch_is_kept() -> None:
    found = replay.batches([_log(1, 2)])
    assert replay.erasure_heads(found, [BOBS], cb.head_version(2, 0)) == []


def test_unknown_since_is_the_earliest_unknown_batchs_log_time() -> None:
    early = replay.batches([_log(1, 1, written=AT - timedelta(minutes=5))])
    late = replay.batches([_log(1, 1, written=AT)])
    assert replay.unknown_since([*late, *early]) == AT - timedelta(minutes=5)
