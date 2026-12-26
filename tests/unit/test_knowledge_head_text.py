"""Under the Postgres authority a document head holds no text (storage-authority.md,
"Knowledge documents"): what it keeps, the one read path of the text
(`document_text.text_at`), the reads that settle a head whose text is gone, the published
copies' partitions, the reconcile's steps for heads past the restore horizon, and that
the ClickHouse authority's reads send what they sent before."""

from __future__ import annotations

import ast
import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.seal import SEALED
from server.knowledge.domain import document_heads
from server.knowledge.domain.document_heads import HEAD_FIELDS, TEXT_FIELDS, TEXT_KEYS, slim_head
from server.knowledge.domain.sealed_documents import (
    CONTENT_BYTES,
    LISTED,
    seal_document,
    text_bytes,
)
from server.knowledge.store import document_text, documents, pg_documents
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
KEY = bytes(range(32))
URI = "kb://plan.md"


def _row(**over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": "n",
        "source_uri": URI,
        "doc_id": "d1",
        "title": "Plan",
        "content": "The quarterly plan.",
        "description": "Our plan",
        "hidden_json": "[]",
        "hidden_visible": ["p1"],
        "hidden_reviewed": [],
        "change_note": "rewrote it",
        "version": 7,
        "revision": 2,
        "content_sha256": "c" * 64,
        "access_json": '{"readers": ["human:ana@example.com"]}',
        "author_kind": "human",
    }
    return {**row, **over}


# --- what a head keeps -----------------------------------------------------------------


def test_the_head_and_the_text_split_the_document_columns() -> None:
    """Fails when a `loom.documents` column is neither kept by a head nor named as text,
    or is both: a new text column would land in Postgres unseen."""
    from server.core import label_scope

    head, text = set(HEAD_FIELDS), set(TEXT_FIELDS)
    assert not head & text
    assert set(documents.DOCUMENT_COLUMNS) <= head | text
    assert head - set(documents.DOCUMENT_COLUMNS) <= set(label_scope.HEAD_COLUMNS)
    # The metadata a head serves stays in it.
    assert {"access_json", "author_kind", "revision", "content_sha256"} <= head


@pytest.mark.parametrize("sealed", [False, True])
def test_a_slim_head_keeps_every_field_but_the_text_and_the_texts_size(sealed: bool) -> None:
    row = _row(content={"$loom_base64": "YQBi"}) if not sealed else _row()
    stored = seal_document(row, KEY) if sealed else row
    head = slim_head(stored)
    assert not set(TEXT_KEYS) & set(head)
    assert head == {
        **{k: v for k, v in row.items() if k not in TEXT_FIELDS},
        CONTENT_BYTES: text_bytes(row["content"]),
    }
    assert slim_head(head) == head


def test_the_boot_walk_takes_a_head_holding_text_and_no_ciphertext() -> None:
    plain = document_heads.HEADS.plain
    assert plain.endswith(f"AND NOT t.row ? '{SEALED}'")
    for key in (*TEXT_FIELDS, LISTED):
        assert f"'{key}'" in plain.split(" AND NOT ")[0]
    assert document_heads.HEADS.seal(_row(), KEY) == slim_head(_row())


def test_a_head_read_refuses_a_text_column() -> None:
    for column in ("content", "description", "content_preview", "hidden_json"):
        with pytest.raises(ValueError, match="a head holds no text"):
            asyncio.run(pg_documents.heads("o", "n", [URI], columns=("version", column)))


# --- no read of a head's text ----------------------------------------------------------

# A statement's read of a text key from a stored row (`row -> 'content'`, `row->>'enc'`, an
# f-string's `row -> '{SEALED}'`), or of a head's whole row as a selected column.
_TEXT_READ = re.compile(
    r"row\s*->>?\s*'(?:"
    + "|".join(re.escape(k) for k in TEXT_KEYS)
    + r"|\{SEALED\}|\{LISTED\})'"
    + r"|(?:SELECT|,)\s*h\.row\s*(?:,|AS\b|FROM\b)"
)
# The reads of a head's whole row, each with why it serves no text.
_WHOLE_ROW_READS = {
    # The upgrade's one-time copy reads the text it removes, to keep it as a published copy.
    ("server/knowledge/store/pg_documents.py", "copy_texts"),
    # A tombstone past the restore horizon, owed again with every text column blanked.
    ("server/knowledge/store/pg_documents.py", "hold_tombstones"),
    # The title fields alone are projected from the selected row.
    ("server/knowledge/store/source_documents.py", "title_projection"),
}


def _part(value: ast.expr) -> str:
    if isinstance(value, ast.FormattedValue):
        return "{" + ast.unparse(value.value) + "}"
    return str(value.value) if isinstance(value, ast.Constant) else ""


def _statements(fn: ast.AST) -> str:
    """The text of every string in `fn`, an f-string's parts joined with each `{name}`."""
    inside = {id(v) for n in ast.walk(fn) if isinstance(n, ast.JoinedStr) for v in n.values}
    parts = []
    for node in ast.walk(fn):
        if isinstance(node, ast.JoinedStr):
            parts.append("".join(_part(v) for v in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in inside:
                parts.append(node.value)
    return " ".join(parts)


def head_text_reads(root: Path) -> set[tuple[str, str]]:
    """(file, function) of each function whose statements name `loom.knowledge_heads` and
    read a text key from a stored row, or a head's whole row."""
    found = set()
    for path in sorted((root / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            sql = _statements(fn)
            if "knowledge_heads" in sql and _TEXT_READ.search(sql):
                found.add((str(path.relative_to(root)), fn.name))
    return found


def test_no_statement_reads_text_from_a_head_row() -> None:
    """Fails on any read of a text key (`TEXT_KEYS`) from `loom.knowledge_heads.row`, or of
    the whole row but where it serves no text: a head holds none, and the text is read
    where it is published (`text_at`)."""
    assert head_text_reads(ROOT) == _WHOLE_ROW_READS


def test_the_head_text_scan_finds_a_seeded_read(tmp_path: Path) -> None:
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "m.py").write_text(
        "async def a(conn):\n"
        "    await conn.fetch(\"SELECT h.row->>'content' FROM loom.knowledge_heads h\")\n"
        "async def b(conn):\n"
        "    await conn.fetch(f\"SELECT h.row -> '{SEALED}' FROM loom.knowledge_heads h\")\n"
        "async def c(conn):\n"
        '    await conn.fetch("SELECT h.source_uri, h.row FROM loom.knowledge_heads h")\n'
        "async def d(conn):\n"
        "    await conn.fetch(\"SELECT h.row ->> 'title', h.row - $1::text[] AS row \"\n"
        '                     "FROM loom.knowledge_heads h")\n'
        "async def e(conn):\n"
        "    await conn.fetch(\"SELECT d.row -> 'enc' FROM loom.knowledge_deliveries d\")\n"
    )
    assert head_text_reads(tmp_path) == {("server/m.py", f) for f in ("a", "b", "c")}


def test_only_the_text_read_and_a_claimed_delivery_open_a_document() -> None:
    """The sealed text is opened where it is read: `text_at`'s delivery read, and a
    claimed delivery's row (`Delivery.document`)."""
    openers = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
                if names & {"open_document", "open_listed"}:
                    openers.add((str(path.relative_to(ROOT)), fn.name))
    assert openers == {
        ("server/knowledge/store/document_text.py", "_delivered"),
        ("server/knowledge/store/pg_documents.py", "document"),
    }


# --- the text read ---------------------------------------------------------------------


class _Fetch:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def __call__(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return self.rows


def test_an_owed_head_is_read_from_its_delivery_and_sends_clickhouse_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = "é" * 109 + "aé"  # cut inside a character at the preview's 220 bytes
    stored = seal_document(_row(content=content), KEY)
    fetch = _Fetch([{"source_uri": URI, "row": stored, "content_key": KEY}])
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = RecordingCH()
    got = asyncio.run(
        document_text.text_at(
            "o", "n", {URI: (7, True)}, columns=("content", "content_preview"), ch=ch
        )
    )
    assert got == {
        URI: {
            "content": content,
            "content_preview": content.encode()[:220].decode(errors="replace"),
        }
    }
    assert ch.calls == []
    [(sql, args)] = fetch.calls
    assert "loom.knowledge_deliveries" in sql and "knowledge_heads" not in sql
    assert args[2:] == ([URI], [7], [SEALED])


def test_a_head_that_owes_nothing_is_read_from_clickhouse_at_its_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_pg(*a: Any) -> Any:
        raise AssertionError("a head that owes nothing sends Postgres nothing")

    monkeypatch.setattr(pg, "fetch", no_pg)
    ch = RecordingCH().on("LIMIT 1 BY source_uri", [{"source_uri": URI, "description": "D"}])
    got = asyncio.run(
        document_text.text_at("o", "n", {URI: (7, False)}, columns=("description",), ch=ch)
    )
    assert got == {URI: {"description": "D"}}
    [statement] = ch.calls
    assert "FINAL" not in statement.sql
    assert statement.params["at"] == [(URI, 7)]


def test_a_miss_is_read_again_with_sequential_consistency() -> None:
    from server.core.ch import sequential_reads_active

    seen: list[bool] = []

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(sequential_reads_active())
        return [{"source_uri": URI, "content": "C"}] if seen[-1] else []

    ch = RecordingCH().on("LIMIT 1 BY source_uri", read)
    got = asyncio.run(
        document_text.text_at("o", "n", {URI: (7, False)}, columns=("content",), ch=ch)
    )
    assert got == {URI: {"content": "C"}}
    assert seen == [False, True]


def test_the_text_read_refuses_a_column_that_is_no_text() -> None:
    with pytest.raises(ValueError, match="not a text column"):
        asyncio.run(document_text.text_at("o", "n", {URI: (7, False)}, columns=("title",)))


# --- a head whose text a read left out -------------------------------------------------


def test_a_head_that_owes_nothing_and_lost_its_text_is_left_out_and_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head that owes ClickHouse nothing, whose version's row the text read does not
    find, reads as not live, and the read sends no Postgres write: no read deletes or
    moves a head."""
    from server.core import label_scope

    async def heads(org: str, namespace: str, uris: list[str], *, columns: Any) -> Any:
        return {URI: pg_documents.Head({"source_uri": URI, "version": 7}, owed=False)}

    async def admits(*args: Any) -> bool:
        return True

    async def no_text(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    def sent(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a document read sends no Postgres write")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", sent)
    monkeypatch.setattr(pg, "execute", sent)
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(label_scope, "admits_row", admits)
    monkeypatch.setattr(document_text, "text_at", no_text)
    assert asyncio.run(documents.section_slice("o", "n", URI, 0, 4)) is None


def test_a_head_follows_clickhouses_newest_row_or_is_dropped_where_it_holds_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reconcile's move of a head: ClickHouse's newest row of each source, read with
    sequential consistency, which the head follows; a head of a source ClickHouse holds
    no row of is dropped, and counted only where the drop deleted it."""
    from server.core.ch import sequential_reads_active

    seen: list[bool] = []
    drops: list[Any] = []
    follows: list[Any] = []

    async def read(org: str, ns: str, uris: list[str], *args: Any) -> list[dict[str, Any]]:
        seen.append(sequential_reads_active())
        return [{"source_uri": "kept", "version": 9}]

    async def drop_unbacked(org: str, namespace: str, uri: str, version: int) -> bool:
        drops.append((uri, version))
        return uri == "gone"

    async def follow_clickhouse(org: str, namespace: str, rows: dict[str, Any]) -> set[str]:
        follows.append(rows)
        return set(rows)

    monkeypatch.setattr(documents, "_read", read)
    monkeypatch.setattr(pg_documents, "drop_unbacked", drop_unbacked)
    monkeypatch.setattr(pg_documents, "follow_clickhouse", follow_clickhouse)
    read_at = {"kept": 4, "gone": 3, "moved": 2}
    assert asyncio.run(documents.follow_newest("o", "n", read_at, None)) == ({"kept"}, {"gone"})
    assert seen == [True]
    assert drops == [("gone", 3), ("moved", 2)]
    assert follows == [{"kept": (4, {"source_uri": "kept", "version": 9})}]


# --- the ClickHouse authority ----------------------------------------------------------


# What each read sends ClickHouse under the ClickHouse authority, as `statement_shape`
# digests: the statements it sent before heads held no text.
_CLICKHOUSE_READS = {
    "get_one": ["sql:2e3d8db794b1"],
    "get_many_by_uris": ["sql:2e3d8db794b1"],
    "section_slice": ["sql:f450a2df2640"],
    "list_projection": ["sql:1bfa0f90f0b7"],
    "contents": ["sql:0af0a02422d4"],
}


def test_the_clickhouse_authoritys_reads_send_what_they_sent_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the Postgres authority off, each read sends ClickHouse the statements it sent
    before heads held no text, and no head or text read runs: no new statement, wait or
    lock."""
    from server.core.ch_statement_text import statement_shape
    from server.knowledge.store import source_documents

    async def refused(*a: Any, **k: Any) -> Any:
        raise AssertionError("the ClickHouse authority reads no head and no text read runs")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchrow", "fetchval", "execute"):
        monkeypatch.setattr(pg, name, refused)
    monkeypatch.setattr(pg_documents, "heads", refused)
    monkeypatch.setattr(document_text, "text_at", refused)
    ch = RecordingCH(strict=False)
    ch.install(monkeypatch, "server.knowledge.store.source_documents")
    reads = {
        "get_one": lambda: documents.get_one("o", "n", URI, ch=ch),
        "get_many_by_uris": lambda: documents.get_many_by_uris("o", "n", [URI, "kb://b"], ch=ch),
        "section_slice": lambda: documents.section_slice("o", "n", URI, 0, 4, ch=ch),
        "list_projection": lambda: source_documents.list_projection("o", "n", URI, 7, 2),
        "contents": lambda: source_documents.contents("o", "n", URI, 7, 2),
    }
    sent = {}
    for name, read in reads.items():
        before = len(ch.calls)
        assert not asyncio.run(read())
        sent[name] = [statement_shape(c.sql) for c in ch.calls[before:]]
    assert sent == _CLICKHOUSE_READS


# --- the published copies' partitions --------------------------------------------------


def _partitions(now: datetime, tables: set[str]) -> Any:
    from server.core import hourly_partitions

    return hourly_partitions.Partitions(now, tables, set(tables))


@pytest.mark.parametrize("adopted, past", [(True, True), (False, True), (True, False)])
def test_the_retention_pass_adds_the_hours_due_and_drops_those_past_the_horizon(
    monkeypatch: pytest.MonkeyPatch, adopted: bool, past: bool
) -> None:
    """A pass drops the partitions past the horizon once the process adopted the overrides,
    and with none past opens no session for the drops."""
    from server.core import hourly_partitions, settings_overrides
    from server.knowledge.workers import pg_retention_sweep
    from server.observability import pg_pipeline

    now = datetime(2027, 1, 10, 12, 30, tzinfo=UTC)
    old = hourly_partitions.partition_name(pg_documents.PUBLISHED, now - timedelta(days=5))
    kept = hourly_partitions.partition_name(pg_documents.PUBLISHED, now - timedelta(hours=1))
    added: list[str] = []
    dropped: list[list[str]] = []
    gauge: list[float] = []

    async def existing(table: str) -> Any:
        assert table == "knowledge_published"
        return _partitions(now, {old, kept} if past else {kept})

    async def add_partition(table: str, hour: datetime) -> bool:
        added.append(hourly_partitions.partition_name(table, hour))
        return True

    async def drop_partitions(table: str, names: list[str]) -> tuple[int, str]:
        dropped.append(list(names))
        return len(names), ""

    monkeypatch.setattr(hourly_partitions, "existing", existing)
    monkeypatch.setattr(hourly_partitions, "add_partition", add_partition)
    monkeypatch.setattr(hourly_partitions, "drop_partitions", drop_partitions)
    monkeypatch.setattr(settings_overrides, "adopted", lambda: adopted)
    monkeypatch.setattr(pg_retention_sweep, "effective_horizon_minutes", lambda: 24 * 60)
    monkeypatch.setattr(pg_pipeline, "set_published_ahead", gauge.append)
    asyncio.run(pg_retention_sweep.keep_partitions())
    assert len(added) == 49 and kept not in added
    assert dropped == ([[old]] if adopted and past else [])
    assert gauge == [(now.replace(minute=0) + timedelta(hours=49) - now).total_seconds()]


def test_a_partition_error_leaves_the_sweeps_to_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.knowledge.workers import pg_retention_sweep
    from server.workers import pg_sweep

    ran: list[str] = []

    async def down() -> None:
        raise ConnectionError("partitions unread")

    async def run_worker(worker: str, *a: Any, **k: Any) -> Any:
        ran.append(worker)

    monkeypatch.setattr(pg_retention_sweep, "keep_partitions", down)
    monkeypatch.setattr(pg_sweep, "run_worker", run_worker)
    asyncio.run(pg_retention_sweep.run_pass())
    assert ran == [pg_retention_sweep.WORKER]
    assert "published copies partitions not kept" in caplog.text


# --- the one-time copy and the reconcile -----------------------------------------------


def test_the_text_copy_runs_after_the_heads_copies_and_before_the_boot_seal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step follows the copies of the document heads, and the boot seals the heads only
    once every one-time step ran: the seal's walk finds no head the step has not read."""
    from server import boot
    from server.core import content_keys
    from server.identity.app import transfers_boot
    from server.knowledge.app import (
        latch_boot,
        saved_boot,
        source_states_boot,
        suites_boot,
        threads_boot,
    )
    from server.memory.app import offloads_boot

    steps = list(boot.MODE_STEPS)
    assert steps.index("texts_copied:knowledge_published") == (
        steps.index("heads_copied:document_uploaders") + 1
    )
    ran: list[str] = []

    async def nothing(ch: Any) -> None:
        pass

    async def one_time_steps(ch: Any) -> list[str]:
        ran.append("one-time steps")
        return []

    async def seal(tables: Any) -> None:
        assert document_heads.HEADS in tables
        ran.append("seal")

    for module in (suites_boot, threads_boot, saved_boot, offloads_boot):
        monkeypatch.setattr(module, "copy_at_boot", nothing)
    monkeypatch.setattr(source_states_boot, "copy_at_boot", nothing)
    monkeypatch.setattr(latch_boot, "copy_at_boot", nothing)
    monkeypatch.setattr(transfers_boot, "carry_at_boot", nothing)
    monkeypatch.setattr(boot, "carry_moved_queues", one_time_steps)
    monkeypatch.setattr(content_keys, "seal_at_boot", seal)
    asyncio.run(boot.carry_clickhouse_only_rows(None))
    assert ran == ["one-time steps", "seal"]


def _uncovered(uri: str, deleted: bool) -> pg_documents.Uncovered:
    return pg_documents.Uncovered("o", "n", uri, 3, "human:ana@example.com", deleted)


def test_a_head_is_past_the_horizon_only_where_clickhouse_holds_an_older_row_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head no hold covers, behind ClickHouse or committed since the point, is listed
    only where a sequential read finds no row of its source at or above its version: one
    the restored backup holds at its version or a newer one is left, its text and all. The
    head of a purged document is left too. A head in both lists is listed once."""
    from server.core.ch import sequential_reads_active
    from server.knowledge.app import restore_reconcile

    uris = ("b", "a", "at", "older", "newer", "purged")

    async def since(after: datetime) -> list[pg_documents.Uncovered]:
        return [_uncovered(u, u == "a" or u == "at") for u in uris]

    seen: list[bool] = []

    def newest(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(sequential_reads_active())
        assert params["keys"] == [("o", "n", u) for u in sorted(uris)]
        return [
            {"org": "o", "namespace": "n", "source_uri": u, "v": v}
            for u, v in (("at", 3), ("older", 2), ("newer", 4))
        ]

    asked: list[Any] = []

    async def purged_heads(ch: Any, keys: list[Any]) -> set[Any]:
        asked.append(keys)
        return {("o", "n", "purged")}

    ch = RecordingCH().on("max(version) AS v FROM loom.documents", newest)
    monkeypatch.setattr(pg_documents, "uncovered_since", since)
    monkeypatch.setattr(restore_reconcile, "purged_heads", purged_heads)
    behind = [_uncovered("b", False)]
    past = asyncio.run(restore_reconcile.past_horizon(datetime.now(UTC), behind, ch))
    assert [h.source_uri for h in past] == ["a", "b", "older"]
    assert seen == [True]
    assert asked == [[("o", "n", u) for u in ("a", "b", "older", "purged")]]


def test_past_the_horizon_a_head_written_above_the_version_a_purged_record_holds_is_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two heads no hold covers, of which ClickHouse holds no row, each at the address of
    a `purged` privacy removal record: the one written above the version its record holds
    is kept and listed as any other head past the horizon, and the one at or below that
    version, the purged document's, is left."""
    from server.knowledge.app import restore_reconcile
    from server.knowledge.app.removal_audit import address_sha256
    from server.knowledge.store import document_removals

    one, two = "doc://made-up/one", "doc://made-up/two"
    at = datetime(2027, 1, 10, tzinfo=UTC)
    records = [(one, "d-1", 5, at), (two, "d-2", 9, at)]

    async def since(after: datetime) -> list[pg_documents.Uncovered]:
        return [
            pg_documents.Uncovered("o", "n", u, 7, "human:ana@example.com", False)
            for u in (one, two)
        ]

    async def purges(keys: list[Any], *, ch: Any) -> list[Any]:
        assert sorted(keys) == sorted(("o", "n", address_sha256(u)) for u in (one, two))
        return [("o", "n", address_sha256(u), *record) for u, *record in records]

    async def purged_heads(org: str, namespace: str, purged: Any) -> dict[str, Any]:
        assert (org, namespace, sorted(purged)) == ("o", "n", records)
        return {one: (7, False, False), two: (7, True, False)}

    ch = RecordingCH().on("max(version) AS v FROM loom.documents", [])
    monkeypatch.setattr(pg_documents, "uncovered_since", since)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(pg_documents, "purged_heads", purged_heads)
    past = asyncio.run(restore_reconcile.past_horizon(at, [], ch))
    assert [h.source_uri for h in past] == [one]
    # ClickHouse is asked once, for the heads the holds leave: neither head is `timed`.
    assert len(ch.calls) == 1


def test_a_deleted_head_past_the_horizon_is_held_and_a_live_one_follows_or_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the horizon a deleted head is held and a live one follows ClickHouse's row of
    its source or is dropped where it holds none; the run counts the three apart."""
    from server.knowledge.app import restore_reconcile

    held: list[Any] = []
    followed: list[Any] = []

    async def hold_tombstones(org: str, namespace: str, gone: dict[str, int]) -> int:
        held.append(gone)
        return len(gone)

    async def follow_newest(
        org: str, namespace: str, live: dict[str, int], ch: Any
    ) -> tuple[set[str], set[str]]:
        followed.append(live)
        return {"b"}, {"c"}

    monkeypatch.setattr(pg_documents, "hold_tombstones", hold_tombstones)
    monkeypatch.setattr(documents, "follow_newest", follow_newest)
    past = [_uncovered("a", True), _uncovered("b", False), _uncovered("c", False)]
    settled = asyncio.run(restore_reconcile.settle_past_horizon(past, None))
    assert settled == restore_reconcile.Settled(held=1, followed=1, dropped=1)
    assert held == [{"a": 3}] and followed == [{"b": 3, "c": 3}]


def test_past_the_horizon_the_heads_are_settled_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when every head of a namespace past the horizon goes to one hold or one
    follow: over more heads than a page, each page of deleted heads is held, and each page
    of live ones followed, on its own."""
    from server.knowledge.app import restore_reconcile

    held: list[list[str]] = []
    followed: list[list[str]] = []

    async def hold_tombstones(org: str, namespace: str, gone: dict[str, int]) -> int:
        held.append(sorted(gone))
        return len(gone)

    async def follow_newest(
        org: str, namespace: str, live: dict[str, int], ch: Any
    ) -> tuple[set[str], set[str]]:
        followed.append(sorted(live))
        return set(live), set()

    monkeypatch.setattr(pg_documents, "hold_tombstones", hold_tombstones)
    monkeypatch.setattr(documents, "follow_newest", follow_newest)
    gone = [f"kb://gone{i}.md" for i in range(3)]
    live = [f"kb://live{i}.md" for i in range(5)]
    past = [_uncovered(u, True) for u in gone] + [_uncovered(u, False) for u in live]
    settled = asyncio.run(restore_reconcile.settle_past_horizon(past, None, page=2))
    assert held == [gone[:2], gone[2:]]
    assert followed == [live[:2], live[2:4], live[4:]]
    assert settled == restore_reconcile.Settled(held=3, followed=5, dropped=0)


def test_a_held_tombstone_blanks_every_text_column_and_keeps_the_heads_metadata() -> None:
    """Fails when a tombstone held past the restore horizon keeps a text column, or blanks
    a column its head keeps, such as the quoted pages' URLs and ranges."""
    assert set(pg_documents._NO_TEXT) == set(TEXT_FIELDS)
    assert "unfurl_json" in HEAD_FIELDS
    assert not any(pg_documents._NO_TEXT.values())


@pytest.mark.parametrize("apply", [False, True])
def test_after_a_postgres_restore_a_head_behind_clickhouse_follows_it(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """One scan of the rows written since the point; a head behind its row follows it,
    owed or not, and one at it is left. The dry run leaves the head of a purged document
    out of its count: an applied run deletes it before this step, and reads no removal
    record here. A namespace with no head behind is asked for none."""
    from server.knowledge.app import restore_reconcile

    after = datetime(2027, 1, 10, tzinfo=UTC)
    newest = [
        {"org": "o", "namespace": ns, "source_uri": u, "v": v}
        for ns, u, v in (("m", "level", 5), ("n", "behind", 9), ("n", "level", 5), ("n", "owed", 9))
    ]
    ch = RecordingCH().on("FROM loom.documents WHERE version >=", newest)
    moved: list[Any] = []
    asked: list[Any] = []

    async def heads(org: str, namespace: str, uris: list[str], *, columns: Any) -> Any:
        assert columns == ("version",)
        stored = {
            "behind": pg_documents.Head({"version": 4}, owed=False),
            "level": pg_documents.Head({"version": 5}, owed=False),
            "owed": pg_documents.Head({"version": 4}, owed=True),
        }
        return {uri: stored[uri] for uri in uris}

    async def follow_newest(
        org: str, namespace: str, read: dict[str, int], c: Any
    ) -> tuple[set[str], set[str]]:
        moved.append(read)
        return set(read), set()

    async def purged_heads(c: Any, keys: list[Any]) -> set[Any]:
        asked.append(keys)
        return {("o", "n", "owed")}

    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(documents, "follow_newest", follow_newest)
    monkeypatch.setattr(restore_reconcile, "purged_heads", purged_heads)
    found = asyncio.run(restore_reconcile.documents_ahead(after, ch, apply=apply))
    assert found == restore_reconcile.Ahead(followed=2 if apply else 1, dropped=0)
    assert moved == ([{"behind": 4, "owed": 4}] if apply else [])
    assert asked == ([] if apply else [[("o", "n", "behind"), ("o", "n", "owed")]])
    [statement] = ch.calls
    assert statement.params == {"since": 1_799_539_200_000_000_000}


def _ahead(
    monkeypatch: pytest.MonkeyPatch, uris: list[str], dropped: set[str]
) -> tuple[RecordingCH, list[list[str]], list[list[str]], list[list[Any]]]:
    """ClickHouse holds a row of each of `uris` newer than its head, and has lost the rows
    of `dropped` by the time a head follows it; no document is purged. Returns the fake
    ClickHouse, then the heads, follow and purged-head calls, each as the list it read."""
    from server.knowledge.app import restore_reconcile

    asked: list[list[str]] = []
    followed: list[list[str]] = []
    purged: list[list[Any]] = []

    async def heads(org: str, namespace: str, read: Any, *, columns: Any) -> Any:
        asked.append(list(read))
        return {uri: pg_documents.Head({"version": 4}, owed=False) for uri in read}

    async def follow_newest(
        org: str, namespace: str, read: dict[str, int], c: Any
    ) -> tuple[set[str], set[str]]:
        followed.append(sorted(read))
        return set(read) - dropped, set(read) & dropped

    async def purged_heads(c: Any, keys: list[Any]) -> set[Any]:
        purged.append(keys)
        return set()

    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(documents, "follow_newest", follow_newest)
    monkeypatch.setattr(restore_reconcile, "purged_heads", purged_heads)
    rows = [{"org": "o", "namespace": "n", "source_uri": u, "v": 9} for u in uris]
    ch = RecordingCH().on("FROM loom.documents WHERE version >=", rows)
    return ch, asked, followed, purged


@pytest.mark.parametrize("apply", [False, True])
def test_after_a_postgres_restore_the_heads_are_read_a_page_of_sources_at_a_time(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """Fails when every source a namespace changed past the point goes to one heads read:
    over more sources than a page, each page is read, and followed or, in the dry run,
    checked for purged documents, on its own."""
    from server.knowledge.app import restore_reconcile

    uris = [f"kb://{i}.md" for i in range(5)]
    ch, asked, followed, purged = _ahead(monkeypatch, uris, set())
    after = datetime(2027, 1, 10, tzinfo=UTC)
    found = asyncio.run(restore_reconcile.documents_ahead(after, ch, apply=apply, page=2))
    pages = [uris[:2], uris[2:4], uris[4:]]
    assert asked == pages
    assert followed == (pages if apply else [])
    assert purged == ([] if apply else [[("o", "n", u) for u in page] for page in pages])
    assert found == restore_reconcile.Ahead(followed=5, dropped=0)


def test_after_a_postgres_restore_a_head_whose_row_clickhouse_lost_is_counted_as_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the applied run leaves out of its counts a head it dropped: an erasure
    deleted ClickHouse's row of its source between the scan and the whole read."""
    from server.knowledge.app import restore_reconcile

    ch = _ahead(monkeypatch, ["kb://gone.md", "kb://kept.md"], {"kb://gone.md"})[0]
    after = datetime(2027, 1, 10, tzinfo=UTC)
    found = asyncio.run(restore_reconcile.documents_ahead(after, ch, apply=True))
    assert found == restore_reconcile.Ahead(followed=1, dropped=1)


def test_a_delivery_keeps_the_text_its_head_leaves_out() -> None:
    """A commit seals one stored row into its delivery and stores it slim as its head: the
    claimed delivery opens to every text column the head drops, and both hold the rest."""
    stored = seal_document(pg_documents.encode_row(_row()), KEY)
    claimed = pg_documents.Delivery("o", "n", URI, 7, stored, 1, 1, 0, KEY)
    document, head = claimed.document(), slim_head(stored)
    assert {c: document[c] for c in TEXT_FIELDS} == {c: _row()[c] for c in TEXT_FIELDS}
    assert not set(TEXT_KEYS) & set(head)
    assert {c: v for c, v in head.items() if c != CONTENT_BYTES} == {
        c: v for c, v in document.items() if c not in TEXT_FIELDS
    }
