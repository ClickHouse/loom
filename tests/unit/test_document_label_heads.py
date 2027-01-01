"""`loom.document_label_heads` on `clickhouse local`: its view writes each document's rows
as `loom.documents` takes them, so `FINAL` answers the newest; `refresh` writes an
address's row again from the newest row `loom.documents` still holds after a delete there,
which no view sees, and none where it holds none, and a restore that takes itself back
leaves no head where it is cut off; the copy migration and `fill` copy the rows stored
before the view once each, and nothing once the fill's marker is there; and a user's
erasure, the rows an older build's erasure stamped, a saga that completed without the
heads' own step, a label reach's documents in the namespaces it reached, and a release of
held documents by a build without that step, found by its hold waits, leave no head of the
erased rows. Without the binary: every delete of
`loom.documents` writes the heads again, or is erasure, whose step or bound takes them
too, or says why it leaves them; no update in place rewrites a column the heads copy but
`superseded_at`; `fill` copies small namespaces together and a large one a month at a
time; and the copy migration is refused at boot past its measured bound."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from server.cli import hygiene
from server.core.schema import prechecks
from server.core.schema.migrate import _unnumbered
from server.erasure.app import hold_waits as release_waits
from server.erasure.app import label_reach, saga_steps
from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import census, stamped, steps_graph, steps_held, steps_memory
from server.erasure.store import mutations as erasure_mutations
from server.knowledge.domain import label_heads
from server.knowledge.store import document_label_heads, restore
from server.memory.app import labels
from tests.unit import clickhouse_local
from tests.unit.test_governance_removal_paths import ROOT, _sites

_LOCAL = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)
HEADS = "loom.document_label_heads"
ERASURE = "00000000-0000-0000-0000-0000000004e1"
REMOVED = "legal#0:r"
# Each row its own insert, so each version is its own part, as the writes left them.
_ROWS: tuple[tuple[str, int, str, list[str]], ...] = (
    ("doc://a", 7, "NULL", []),
    ("doc://a", 9, "now()", [REMOVED]),
    ("doc://b", 7, "NULL", []),
    ("doc://c", 7, "NULL", [REMOVED]),
)
_HEADS = (
    "SELECT source_uri, version, superseded_at IS NOT NULL AS deleted, reach_removed"
    " FROM loom.document_label_heads FINAL ORDER BY source_uri"
)


def _client(path: Path) -> clickhouse_local.KeptCH:
    return clickhouse_local.KeptCH(
        path,
        clickhouse_local.ddl("documents"),
        clickhouse_local.ddl("document_label_heads"),
        clickhouse_local.view("document_label_heads_mv"),
    )


async def _written(ch: clickhouse_local.KeptCH) -> None:
    for uri, version, gone, removed in _ROWS:
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, superseded_at,"
            f" reach_removed) VALUES ('acme', 'team', '{uri}', {version}, {gone}, {removed!r})"
        )


@_LOCAL
def test_the_view_writes_every_row_and_final_answers_the_newest(tmp_path: Path) -> None:
    async def scenario() -> list[dict[str, Any]]:
        ch = _client(tmp_path)
        await _written(ch)
        return await ch.query_all(_HEADS)

    assert asyncio.run(scenario()) == [
        {"source_uri": "doc://a", "version": 9, "deleted": 1, "reach_removed": [REMOVED]},
        {"source_uri": "doc://b", "version": 7, "deleted": 0, "reach_removed": []},
        {"source_uri": "doc://c", "version": 7, "deleted": 0, "reach_removed": [REMOVED]},
    ]


@_LOCAL
def test_a_refresh_writes_the_newest_row_left_and_none_where_none_is_left(
    tmp_path: Path,
) -> None:
    """Fails when a delete of `loom.documents` rows leaves their label heads: the newest
    row of `doc://a` and the one row of `doc://b` are deleted, and after the refresh of
    both and of an address that never held a row, `doc://a`'s head is its older row,
    `doc://b` has none, and `doc://c`, not refreshed, keeps its own."""

    async def scenario() -> tuple[list[dict[str, Any]], int]:
        ch = _client(tmp_path)
        await _written(ch)
        await ch.execute(
            "DELETE FROM loom.documents WHERE org = 'acme' AND namespace = 'team'"
            " AND ((source_uri = 'doc://a' AND version = 9) OR source_uri = 'doc://b')"
        )
        sent = await document_label_heads.refresh(
            "acme",
            "team",
            ["doc://b", "doc://a", "doc://z", "doc://a"],
            ch=ch,
        )
        return await ch.query_all(_HEADS), sent

    heads, sent = asyncio.run(scenario())
    assert heads == [
        {"source_uri": "doc://a", "version": 7, "deleted": 0, "reach_removed": []},
        {"source_uri": "doc://c", "version": 7, "deleted": 0, "reach_removed": [REMOVED]},
    ]
    assert sent == 2


def test_a_refresh_of_no_address_sends_nothing() -> None:
    class _Refused:
        async def execute(self, *_: Any, **__: Any) -> int:
            raise AssertionError("no statement")

    assert asyncio.run(document_label_heads.refresh("acme", "team", [], ch=_Refused())) == 0  # type: ignore[arg-type]


class _CutAfterDocumentsDelete:
    """`ch`, failing every statement sent after its first delete of `loom.documents`
    rows: a run cut off there."""

    def __init__(self, ch: clickhouse_local.KeptCH) -> None:
        self.ch, self.cut = ch, False

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        if self.cut:
            raise ConnectionError("cut off")
        n = await self.ch.execute(sql, params, **kw)
        self.cut = sql.startswith("DELETE FROM loom.documents ")
        return n


@_LOCAL
def test_a_restore_taking_itself_back_leaves_no_head_where_it_is_cut_off(tmp_path: Path) -> None:
    """Fails when `restore.delete_row` deletes the restored row of `loom.documents` before
    the document's label head: `doc://a`'s restored row (version 9) carries the labels of
    the older version it restored, and its row of version 7 those tightened since. A run
    cut off after the documents' delete leaves `doc://a` with no head, which keeps its
    held values out, not the restored row's, which would admit them; the run again writes
    the head of version 7."""

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ch = _client(tmp_path)
        for version, removed in ((7, [REMOVED]), (9, [])):
            await ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, version,"
                f" reach_removed) VALUES ('acme', 'team', 'doc://a', {version}, {removed!r})"
            )
        cut = cast(Any, _CutAfterDocumentsDelete(ch))
        with pytest.raises(ConnectionError):
            await restore.delete_row("acme", "team", "doc://a", 9, ch=cut)
        after_cut = await ch.query_all(_HEADS)
        await restore.delete_row("acme", "team", "doc://a", 9, ch=ch)
        return after_cut, await ch.query_all(_HEADS)

    assert asyncio.run(scenario()) == (
        [],
        [{"source_uri": "doc://a", "version": 7, "deleted": 0, "reach_removed": [REMOVED]}],
    )


# A document whose newest row the erased user wrote, one of theirs alone and another
# writer's, each row its own insert.
_WRITERS = (
    ("doc://a", 7, "u2"),
    ("doc://a", 9, "u1"),
    ("doc://b", 7, "u1"),
    ("doc://c", 7, "u2"),
)
_STORED = f"SELECT source_uri, version, user_id FROM {HEADS} ORDER BY source_uri, version"


def _stored(*rows: tuple[str, int, str]) -> list[dict[str, Any]]:
    return [{"source_uri": u, "version": v, "user_id": w} for u, v, w in rows]


async def _write(
    ch: clickhouse_local.KeptCH, rows: tuple[tuple[str, int, str], ...], gone: str = "NULL"
) -> None:
    for uri, version, user in rows:
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id,"
            f" superseded_at) VALUES ('acme', 'team', '{uri}', {version}, '{user}', {gone})"
        )


async def _merged(ch: clickhouse_local.KeptCH) -> None:
    """The heads as a merge leaves them: each document's newest row alone."""
    await ch.execute(f"OPTIMIZE TABLE {HEADS} FINAL")


async def _census_time(ch: clickhouse_local.KeptCH) -> datetime:
    """The census of an erasure whose steps just ran, by the store's clock: at or after
    the stamp (`ingested_at`) of every row its steps deleted, as a saga records it."""
    row = await ch.query_one("SELECT now() AS t")
    return cast(datetime, row["t"])


async def _write_at(
    ch: clickhouse_local.KeptCH, rows: tuple[tuple[str, int, str], ...], at: datetime
) -> None:
    """`_write`, each row stamped (`ingested_at`) `at`."""
    for uri, version, user in rows:
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id,"
            f" ingested_at) VALUES ('acme', 'team', '{uri}', {version}, '{user}',"
            " {at:DateTime})",
            {"at": at},
        )


async def _left_by_census(ch: clickhouse_local.KeptCH) -> datetime:
    """A namespace erasure whose documents step ran before its census, five seconds ago
    by the store's clock: the heads of `doc://a`, `doc://b` and `doc://c` are left, and
    `doc://d`, written before the census, holds its row. The census."""
    census = await _census_time(ch) - timedelta(seconds=5)
    stamp = census - timedelta(seconds=5)
    await _write_at(ch, _WRITERS, stamp)
    await _merged(ch)
    await steps_memory.delete_documents_by_namespace("acme", ["team"], ch=ch)
    await _write_at(ch, (("doc://d", 11, "u1"),), stamp)
    return census


async def _census(ch: clickhouse_local.KeptCH, scope_type: str, params: dict[str, Any]) -> int:
    """The heads' rows the erasure census counts in the scope, by its own predicates."""
    (sub,) = [s for s in census._CENSUS if s.table == HEADS]
    n = 0
    for pred in sub.counted(scope_type):
        row = await ch.query_one(
            f"SELECT count() AS n FROM {HEADS} WHERE org = {{org:String}} AND {pred}",
            {"org": "acme", **params},
        )
        n += int(row["n"])
    return n


@_LOCAL
def test_a_user_erased_after_writing_a_documents_newest_row_leaves_no_head_of_theirs(
    tmp_path: Path,
) -> None:
    """Fails when a user's erasure leaves a label head row the user wrote: `doc://a`'s
    newest row and `doc://b`'s one row are theirs. The census counts both heads, the
    documents step deletes the rows and the heads' own step the heads, and the census
    then counts none: `doc://a` and `doc://b` have no head, and `doc://c`, another
    writer's, keeps its own."""

    async def scenario() -> tuple[int, int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _write(ch, _WRITERS)
        await _merged(ch)
        before = await _census(ch, "user_id", {"uid": "u1"})
        rows = await steps_memory.delete_documents_by_user("acme", "u1", ch=ch)
        heads = await steps_memory.delete_label_heads_by_user("acme", "u1", ch=ch)
        after = await _census(ch, "user_id", {"uid": "u1"})
        return before, rows, heads, after, await ch.query_all(_STORED)

    assert asyncio.run(scenario()) == (2, 2, 2, 0, _stored(("doc://c", 7, "u2")))


@_LOCAL
def test_a_user_who_wrote_an_older_unmerged_version_leaves_no_head_row_of_theirs(
    tmp_path: Path,
) -> None:
    """Fails when the heads' step of a user's erasure reads with `FINAL`: the user wrote
    `doc://a`'s version 5 and another writer its version 6, each its own part, which no
    merge joins. The census, which reads without `FINAL`, counts the user's row; the step
    deletes it, the census then counts none, and version 6 stays the head."""

    async def scenario() -> tuple[int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await ch.execute(
            f"ALTER TABLE {HEADS} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
        )
        await _write(ch, (("doc://a", 5, "u1"), ("doc://a", 6, "u2")))
        before = await _census(ch, "user_id", {"uid": "u1"})
        heads = await steps_memory.delete_label_heads_by_user("acme", "u1", ch=ch)
        after = await _census(ch, "user_id", {"uid": "u1"})
        return before, heads, after, await ch.query_all(_STORED)

    assert asyncio.run(scenario()) == (1, 1, 0, _stored(("doc://a", 6, "u2")))


@_LOCAL
@pytest.mark.parametrize(
    ("scope_type", "scope", "left"),
    [
        ("user_id", "u1", (("doc://b", 7, "u1"), ("doc://c", 7, "u2"))),
        ("namespace", ["team"], (("doc://b", 7, "u1"),)),
    ],
)
def test_the_rows_an_older_erasure_stamped_leave_with_their_heads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope_type: str,
    scope: Any,
    left: tuple[tuple[str, int, str], ...],
) -> None:
    """Fails when `loom erasure-re-verify --purge` leaves the label heads of the rows an
    older build's erasure stamped, which the view copied as stamped: `doc://a` (the
    user's) and `doc://c` (another writer's in the namespace) were stamped before the
    census, and `doc://b`, the user's, was written since. Each scope counts and deletes
    its stamped heads with its stamped documents and keeps `doc://b`'s."""

    async def unheld(*_: Any, **__: Any) -> str:
        return ""

    async def no_memory(*_: Any, **__: Any) -> int:
        return 0

    documents = ("loom.documents", HEADS)
    monkeypatch.setattr(stamped, "STAMPED", {t: stamped.STAMPED[t] for t in documents})
    monkeypatch.setattr(stamped, "_USER_DOCUMENT_TABLES", documents)
    monkeypatch.setattr(stamped, "_USER_STEPS", ())
    monkeypatch.setattr(steps_graph, "delete_memory_by_user", no_memory)
    monkeypatch.setattr(steps_held, "bind_held", unheld)
    cut = datetime(2026, 1, 2, 3, 4, 5)

    async def scenario() -> tuple[dict[str, int], int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        stamp = "toDateTime('2026-01-02 03:00:00')"
        await _write(ch, (("doc://a", 7, "u1"), ("doc://c", 7, "u2")), gone=stamp)
        await _write(ch, (("doc://b", 7, "u1"),))
        found = await stamped.count_stamped("acme", scope_type, scope, before=cut, ch=ch)
        await stamped.delete_stamped("acme", scope_type, scope, before=cut, ch=ch)
        again = await stamped.count_stamped("acme", scope_type, scope, before=cut, ch=ch)
        return found, sum(again.values()), await ch.query_all(_STORED)

    found, again, heads = asyncio.run(scenario())
    n = 1 if scope_type == "user_id" else 2
    assert found == {"loom.documents": n, HEADS: n}
    assert (again, heads) == (0, _stored(*left))


async def _beside(_org: str, _st: str, _scope: Any, run: Any, **_: Any) -> int:
    """`beside_holds` with no legal hold: the delete alone."""
    return int(await run())


@_LOCAL
@pytest.mark.parametrize("paged", [False, True], ids=["kept bound", "paged"])
@pytest.mark.parametrize(
    ("scope_type", "scope", "erased", "found", "left"),
    [
        (
            "user_id",
            "u1",
            steps_memory.delete_documents_by_user,
            2,
            (("doc://c", 7, "u2"), ("doc://d", 11, "u1")),
        ),
        (
            "namespace",
            ["team"],
            steps_memory.delete_documents_by_namespace,
            3,
            (("doc://d", 11, "u1"),),
        ),
    ],
)
def test_re_verify_deletes_the_heads_a_saga_completed_without_their_step_left(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scope_type: str,
    scope: Any,
    erased: Any,
    found: int,
    left: tuple[tuple[str, int, str], ...],
    paged: bool,
) -> None:
    """Fails when `loom erasure-re-verify --completed-since` passes a saga a build with no
    `document_label_heads.delete` step completed: its documents step deleted the scope's
    rows and left their heads. The check counts the heads whose rows are gone and, with
    `--resume`, deletes them, keeping the head of `doc://d`, written since the erasure,
    and in a user's scope another writer's; a saga whose steps name the heads' step is
    not checked. The delete binds the rows that stay, or, with more of them than
    `LABEL_HEADS_KEPT_MAX`, deletes the rows left a page at a time."""

    monkeypatch.setattr(saga_steps, "beside_holds", _beside)
    if paged:
        monkeypatch.setattr(steps_memory, "LABEL_HEADS_KEPT_MAX", 0)
        monkeypatch.setattr(steps_memory, "LABEL_HEADS_LEFT_PAGE", 1)
    older = {"id": ERASURE, "org": "acme", "steps_completed": ["documents.tombstone"]}
    this = {**older, "steps_completed": ["documents.tombstone", saga_steps.LABEL_HEADS_STEP]}

    async def scenario() -> tuple[int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _write(ch, _WRITERS)
        await _merged(ch)
        await erased("acme", scope, ch=ch)
        await _write(ch, (("doc://d", 11, "u1"),))
        cut = await _census_time(ch)
        counted = await hygiene._label_heads_left(ch, older, scope_type, scope, cut, resume=False)
        skipped = await hygiene._label_heads_left(ch, this, scope_type, scope, cut, resume=True)
        after = await hygiene._label_heads_left(ch, older, scope_type, scope, cut, resume=True)
        return counted, skipped, after, await ch.query_all(_STORED)

    assert asyncio.run(scenario()) == (found, 0, 0, _stored(*left))
    out = capsys.readouterr().out
    assert f"label heads an erasure without their step left: {found}\n" in out
    assert f"deleted {found}; left 0" in out


class _PageReads:
    """`ch`, counting the page reads of the paged delete of the label heads left."""

    def __init__(self, ch: clickhouse_local.KeptCH) -> None:
        self.ch, self.pages = ch, 0

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.pages += " ORDER BY k LIMIT " in sql
        return await self.ch.query_all(sql, params, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.ch, name)


@_LOCAL
@pytest.mark.parametrize("paged", [False, True], ids=["kept bound", "paged"])
def test_the_heads_left_leave_out_a_head_stamped_after_the_census_whose_row_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paged: bool
) -> None:
    """Fails when the count of the label heads a namespace erasure left, a page read of
    them or a delete of them takes a head stamped after the census: `doc://e` and
    `doc://c`, each written the second after the census and its row deleted since, hold
    no row of their document, and `doc://c`'s, at the version the erasure took, shares
    the key of the head the erasure left there. The count finds the three heads the
    erasure left; the delete, binding the rows that stay or a page at a time, takes those
    three and keeps the two, and its page reads, one key a page, list only the three."""
    if paged:
        monkeypatch.setattr(steps_memory, "LABEL_HEADS_KEPT_MAX", 0)
        monkeypatch.setattr(steps_memory, "LABEL_HEADS_LEFT_PAGE", 1)

    async def scenario() -> tuple[int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        cut = await _left_by_census(ch)
        # no merge joins `doc://c`'s two heads at version 7
        await ch.execute(
            f"ALTER TABLE {HEADS} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
        )
        late = (("doc://c", 7, "u3"), ("doc://e", 3, "u3"))
        await _write_at(ch, late, cut + timedelta(seconds=1))
        await ch.execute("DELETE FROM loom.documents WHERE source_uri IN ('doc://c', 'doc://e')")
        counted = await steps_memory.label_heads_left(
            "acme", "namespace", ["team"], before=cut, ch=ch
        )
        reads = _PageReads(ch)
        deleted = await steps_memory.delete_label_heads_left(
            "acme", "namespace", ["team"], before=cut, ch=cast(Any, reads)
        )
        return counted, deleted, reads.pages, await ch.query_all(_STORED)

    counted, deleted, pages, heads = asyncio.run(scenario())
    assert (counted, deleted, pages) == (3, 3, 4 if paged else 0)
    assert heads == _stored(("doc://c", 7, "u3"), ("doc://d", 11, "u1"), ("doc://e", 3, "u3"))


class _LandsAfterTheRead:
    """`ch`, where `doc://f`, stamped `at`, lands just after the first read."""

    def __init__(self, ch: clickhouse_local.KeptCH, at: datetime) -> None:
        self.ch, self.at, self.landed = ch, at, False

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        rows = await self.ch.query_all(sql, params, **kw)
        if not self.landed:
            self.landed = True
            await _write_at(self.ch, (("doc://f", 5, "u3"),), self.at)
        return rows

    def __getattr__(self, name: str) -> Any:
        return getattr(self.ch, name)


@_LOCAL
def test_the_delete_of_the_heads_left_keeps_a_head_stamped_after_the_census_that_lands_late(
    tmp_path: Path,
) -> None:
    """Fails when the delete of the label heads a namespace erasure left, which binds the
    keys of the heads that stay, takes the head of a document stamped after the census
    that lands after that read: `doc://f`, stamped the second after a census five seconds
    past, so before the read, lands after it with its row. A bound at the time of the
    read would take its head; the census keeps it, and the erased documents' heads go."""

    async def scenario() -> tuple[int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        cut = await _left_by_census(ch)
        late = _LandsAfterTheRead(ch, cut + timedelta(seconds=1))
        deleted = await steps_memory.delete_label_heads_left(
            "acme", "namespace", ["team"], before=cut, ch=cast(Any, late)
        )
        return deleted, await ch.query_all(_STORED)

    deleted, heads = asyncio.run(scenario())
    assert heads == _stored(("doc://d", 11, "u1"), ("doc://f", 5, "u3"))
    assert deleted == 3


@_LOCAL
def test_under_an_exclude_filter_the_paged_delete_keeps_the_held_head_and_takes_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the paged delete of the label heads a namespace erasure left, past the
    rows that stay (`doc://d`, written since) and under a legal hold's exclude filter,
    takes the held head, leaves another, or reads a page of the held head: one key a
    page, the hold keeps the document whose head comes first in key order, and the
    delete reads the two heads after it, a page each, then an empty page, and takes
    both. The recount finds the held one left."""
    monkeypatch.setattr(steps_memory, "LABEL_HEADS_KEPT_MAX", 0)
    monkeypatch.setattr(steps_memory, "LABEL_HEADS_LEFT_PAGE", 1)
    held: dict[str, Any] = {}

    async def beside(_org: str, _st: str, _scope: Any, run: Any, **_: Any) -> int:
        kept = DocFilter(mode="exclude", doc_keys=((held["address"],),), namespaces=("team",))
        with erasure_mutations.doc_filter_scope(kept):
            return int(await run())

    monkeypatch.setattr(saga_steps, "beside_holds", beside)
    older = {"id": ERASURE, "org": "acme", "steps_completed": ["documents.tombstone"]}

    async def scenario() -> tuple[int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _write(ch, _WRITERS)
        await _merged(ch)
        await steps_memory.delete_documents_by_namespace("acme", ["team"], ch=ch)
        await _write(ch, (("doc://d", 11, "u1"),))
        cut = await _census_time(ch)
        first = await ch.query_one(
            "SELECT source_uri, cityHash64(namespace, source_uri) AS address FROM"
            f" {HEADS} WHERE source_uri != 'doc://d'"
            " ORDER BY cityHash64(namespace, source_uri, version) LIMIT 1"
        )
        held.update(first)
        counted = _PageReads(ch)
        left = await hygiene._label_heads_left(
            cast(Any, counted), older, "namespace", ["team"], cut, resume=True
        )
        return left, counted.pages, await ch.query_all(_STORED)

    left, pages, heads = asyncio.run(scenario())
    assert (left, pages) == (1, 3)
    assert [h["source_uri"] for h in heads] == [held["source_uri"], "doc://d"]
    assert "deleted 2; left 1" in capsys.readouterr().out


@_LOCAL
def test_each_run_of_a_held_scopes_pages_lists_only_the_heads_it_may_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the delete of the label heads a namespace erasure left reads, in each
    run `beside_holds` makes of a held scope (outside the held namespaces, then one per
    page of its erasable documents), every head left in the scope, which costs the
    square of the scope: the namespace is held, its first page holds `doc://c` and
    `doc://d`, written since, its second `doc://a` and `doc://b`. One key a delete page:
    only the first page's run, whose rows that stay are its own `doc://d`, pages, and it
    reads its one head left and an empty page after it, where a page read without the
    filter would also read `doc://a`'s and `doc://b`'s pages."""
    monkeypatch.setattr(steps_memory, "LABEL_HEADS_KEPT_MAX", 0)
    monkeypatch.setattr(steps_memory, "LABEL_HEADS_LEFT_PAGE", 1)
    keys: dict[str, int] = {}

    async def beside(_org: str, _st: str, _scope: Any, run: Any, **_: Any) -> int:
        with erasure_mutations.doc_filter_scope(DocFilter(mode="outside", namespaces=("team",))):
            n = int(await run())
        for uris in (("doc://c", "doc://d"), ("doc://a", "doc://b")):
            page = DocFilter(
                mode="include",
                doc_keys=(tuple(keys[u] for u in uris),),
                docs=tuple(("team", u) for u in uris),
            )
            with erasure_mutations.doc_filter_scope(page):
                n += int(await run())
        return n

    monkeypatch.setattr(saga_steps, "beside_holds", beside)
    older = {"id": ERASURE, "org": "acme", "steps_completed": ["documents.tombstone"]}

    async def scenario() -> tuple[int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _write(ch, _WRITERS)
        await _merged(ch)
        await steps_memory.delete_documents_by_namespace("acme", ["team"], ch=ch)
        await _write(ch, (("doc://d", 11, "u1"),))
        cut = await _census_time(ch)
        for r in await ch.query_all(
            f"SELECT DISTINCT source_uri, cityHash64(namespace, source_uri) AS k FROM {HEADS}"
        ):
            keys[str(r["source_uri"])] = int(r["k"])
        counted = _PageReads(ch)
        left = await hygiene._label_heads_left(
            cast(Any, counted), older, "namespace", ["team"], cut, resume=True
        )
        return left, counted.pages, await ch.query_all(_STORED)

    assert asyncio.run(scenario()) == (0, 2, _stored(("doc://d", 11, "u1")))
    assert "deleted 3; left 0" in capsys.readouterr().out


# A label reach's documents in the namespaces it reached: (namespace, address, label set,
# removals), each at version 5; the reach takes `doc://a`, `doc://x` and `doc://g`'s rows.
_REACHED_ROWS: tuple[tuple[str, str, int, list[str]], ...] = (
    ("team", "doc://a", 7, []),
    ("team", "doc://b", 7, []),
    ("team", "doc://g", 9, []),
    ("shared", "doc://x", 0, [REMOVED]),
)
_REACHED_HEADS = f"SELECT namespace, source_uri FROM {HEADS} ORDER BY namespace, source_uri"


async def _reached_world(ch: clickhouse_local.KeptCH) -> None:
    for ns, uri, set_id, removed in _REACHED_ROWS:
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, label_set_id,"
            f" reach_removed) VALUES ('acme', '{ns}', '{uri}', 5, {set_id}, {removed!r})"
        )


@_LOCAL
def test_the_document_steps_a_label_reach_takes_a_document_whole_with_take_its_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document steps a label reach runs for the documents of another
    namespace it takes whole (`hold_waits.run_page`, from `label_reach._erase_whole`) leave
    their heads or take another document's: the heads' step is one of the release's
    document steps, and under the page's include filter it deletes the heads of `doc://a`
    and `doc://g` in `team` and keeps `doc://b`'s and `shared`'s `doc://x`'s."""
    real = saga_steps.authority_steps
    ran: list[str] = []

    async def skipped(_org: str, _scope: Any) -> int:
        return 0

    def heads_alone(steps: Any) -> list[tuple[str, Any]]:
        live = [(n, f if n == saga_steps.LABEL_HEADS_STEP else skipped) for n, f in real(steps)]
        ran.extend(n for n, _ in live if n in saga_steps.DOCUMENT_STEPS)
        return live

    monkeypatch.setattr(saga_steps, "authority_steps", heads_alone)
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", skipped)

    async def scenario() -> list[dict[str, Any]]:
        ch = _client(tmp_path)
        monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
        await _reached_world(ch)
        keys = {
            str(r["source_uri"]): int(r["k"])
            for r in await ch.query_all(
                f"SELECT DISTINCT source_uri, cityHash64(namespace, source_uri) AS k FROM {HEADS}"
                " WHERE namespace = 'team'"
            )
        }
        page = ("doc://a", "doc://g")
        f = DocFilter(
            mode="include",
            doc_keys=(tuple(keys[u] for u in page),),
            docs=tuple(("team", u) for u in page),
        )
        await release_waits._document_steps("acme", "team", f, erasure_id=ERASURE, user_id="")
        return await ch.query_all(_REACHED_HEADS)

    heads = asyncio.run(scenario())
    assert saga_steps.LABEL_HEADS_STEP in ran
    assert heads == [
        {"namespace": "shared", "source_uri": "doc://x"},
        {"namespace": "team", "source_uri": "doc://b"},
    ]


@_LOCAL
@pytest.mark.parametrize("plan", ["org", {"team": [7]}], ids=["org", "scoped"])
def test_re_verify_deletes_the_heads_a_label_reach_left_in_the_namespaces_it_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plan: Any,
) -> None:
    """Fails when `loom erasure-re-verify --completed-since` passes a namespace saga of
    `legal` whose steps name `label_reached.erase` and the heads' own step, as one a build
    without the heads' step started and this build finished: that build's label reach
    took `team`'s `doc://a` (label set 7) and `shared`'s `doc://x` (a removal naming
    `legal`) whole, and left their heads. The check finds the reach again at the
    erasure's incarnation, counts the heads of the reached rows whose row is gone and,
    with `--resume`, deletes them. It keeps `doc://b`'s head, of set 7, whose row stays;
    `doc://g`'s, whose row is gone but whose set 9 the reach did not reach; and under a
    plan that admits nothing in `shared`, `doc://x`'s. A saga whose steps name no label
    reach reads no reach."""
    monkeypatch.setattr(saga_steps, "beside_holds", _beside)
    at = datetime(2026, 12, 3, 9, 30, 5)
    asked: list[tuple[str, list[str], int]] = []

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        asked.append((org, list(names), before))
        return {"shared": labels.Reached((), (REMOVED,)), "team": labels.Reached((7,), ())}

    monkeypatch.setattr(labels, "label_reached_rows", reached)
    steps = ["documents.tombstone", saga_steps.LABEL_HEADS_STEP]
    plain = {"id": ERASURE, "org": "acme", "steps_completed": steps, "detail": ""}
    row = {
        **plain,
        "steps_completed": [*steps, label_reach.STEP],
        "detail": json.dumps({label_reach.PLAN_KEY: plan}),
    }

    async def scenario() -> tuple[int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _reached_world(ch)
        # the label reach, by a build without the heads' step, and another delete at `doc://g`
        await ch.execute(
            "DELETE FROM loom.documents WHERE source_uri IN ('doc://a', 'doc://g', 'doc://x')"
        )
        cut = await _census_time(ch)
        legal = ["legal"]
        with erasure_mutations.recorded_scope(at):
            none = await hygiene._label_heads_left(ch, plain, "namespace", legal, cut, resume=True)
            counted = await hygiene._label_heads_left(
                ch, row, "namespace", legal, cut, resume=False
            )
            after = await hygiene._label_heads_left(ch, row, "namespace", legal, cut, resume=True)
        return none, counted, after, await ch.query_all(_REACHED_HEADS)

    none, counted, after, heads = asyncio.run(scenario())
    found = 2 if plan == "org" else 1
    assert (none, counted, after) == (0, found, 0)
    assert asked == [("acme", ["legal"], label_reach.incarnation_at(at.timestamp()))] * 2
    kept = [("team", "doc://b"), ("team", "doc://g")]
    if plan != "org":
        kept.insert(0, ("shared", "doc://x"))
    assert heads == [{"namespace": ns, "source_uri": u} for ns, u in kept]
    out = capsys.readouterr().out
    assert "label heads a label reach in team left: 1\n" in out
    assert ("label heads a label reach in shared left: 1\n" in out) == (plan == "org")
    assert "label heads a label reach in team left: deleted 1; left 0" in out


@_LOCAL
def test_re_verify_takes_no_head_of_a_label_set_the_reachs_plan_does_not_admit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom erasure-re-verify --completed-since` takes a head the label reach's
    step would not: the reach reaches label sets 7 and 9 in `team` and the plan admits set
    7 alone, so the step took `doc://a` (set 7) whole and left `doc://g` (set 9), whose row
    another delete took. The check counts and deletes `doc://a`'s head and keeps
    `doc://g`'s, as it keeps `doc://b`'s, whose row stays, and `shared`'s `doc://x`'s,
    which the reach does not reach."""
    monkeypatch.setattr(saga_steps, "beside_holds", _beside)

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        return {"team": labels.Reached((7, 9), ())}

    monkeypatch.setattr(labels, "label_reached_rows", reached)
    row = {
        "id": ERASURE,
        "org": "acme",
        "steps_completed": ["documents.tombstone", saga_steps.LABEL_HEADS_STEP, label_reach.STEP],
        "detail": json.dumps({label_reach.PLAN_KEY: {"team": [7]}}),
    }

    async def scenario() -> tuple[int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _reached_world(ch)
        await ch.execute(
            "DELETE FROM loom.documents WHERE source_uri IN ('doc://a', 'doc://g', 'doc://x')"
        )
        cut = await _census_time(ch)
        legal = ["legal"]
        with erasure_mutations.recorded_scope(datetime(2026, 12, 3, 9, 30, 5)):
            counted = await hygiene._label_heads_left(
                ch, row, "namespace", legal, cut, resume=False
            )
            after = await hygiene._label_heads_left(ch, row, "namespace", legal, cut, resume=True)
        return counted, after, await ch.query_all(_REACHED_HEADS)

    counted, after, heads = asyncio.run(scenario())
    assert (counted, after) == (1, 0)
    kept = [("shared", "doc://x"), ("team", "doc://b"), ("team", "doc://g")]
    assert heads == [{"namespace": ns, "source_uri": u} for ns, u in kept]


_SINCE = datetime(2026, 1, 2, 3, 4, 5)
_AFTER, _BEFORE = "'2026-01-02 04:00:00'", "'2026-01-02 02:00:00'"
_RELEASE_USER = "00000000-0000-0000-0000-0000000004e2"
_RELEASE_NS = "00000000-0000-0000-0000-0000000004e3"


async def _wait(
    ch: clickhouse_local.KeptCH,
    erasure_id: str,
    namespace: str,
    uri: str,
    scope_type: str,
    *,
    user_id: str = "-",
    state: str = "done",
    finished: str = _AFTER,
    org: str = "acme",
) -> None:
    """A hold wait of `uri`, its release finished at `finished` (`done`) or not yet."""
    at = "NULL" if state == "waiting" else finished
    await ch.execute(
        "INSERT INTO loom.erasure_hold_waits (org, namespace, erasure_id, source_uri, scope_type,"
        f" user_id, state, finished_at, version) VALUES ('{org}', '{namespace}', '{erasure_id}',"
        f" '{uri}', '{scope_type}', '{user_id}', '{state}', {at}, 1)"
    )


@_LOCAL
def test_re_verify_deletes_the_heads_a_release_left_after_its_ledger_row_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom erasure-re-verify --completed-since` finds the label heads a
    release of held documents left by its saga's ledger row, which expires 90 days after
    the request while a hold outlasts it: the ledger holds no row, and the hold waits are
    what is left. A build without the heads' step released a user's `doc://a` and
    `doc://b` in `team`, deleting the user's rows and leaving their heads, and a
    namespace erasure's `doc://x` and `doc://v` in `other`, whose `doc://v` was written
    again since. The check counts the heads whose rows are gone and, with `--resume`,
    deletes them, merges held off. It keeps another writer's heads at the user's
    addresses: at `doc://a` and at `doc://b`'s version 7, which the user wrote too, by
    their rows, and at `doc://b`'s version 5, whose row is gone, by the user's filter;
    the head of `doc://x` in a third namespace, whose row stays, by the namespace's
    filter; `doc://v`'s new head; and the heads of a wait released before the time
    (`doc://z`) and of one still waiting (`doc://w`)."""
    monkeypatch.setattr(saga_steps, "beside_holds", _beside)

    async def gauges(**_: Any) -> dict[str, int]:
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    monkeypatch.setattr("server.erasure.store.health.integrity_counts", gauges)
    args = argparse.Namespace(
        purge=False, completed_since=_SINCE, skip_external=False, org="", id=None,
        orphan_graph=False, resume=False,
    )  # fmt: skip
    stored = (
        f"SELECT namespace, source_uri, version, user_id FROM {HEADS}"
        " ORDER BY namespace, source_uri, version"
    )

    async def scenario() -> tuple[int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        ch.create(
            clickhouse_local.ddl("erasure_requests"), clickhouse_local.ddl("erasure_hold_waits")
        )
        for table in (HEADS, "loom.documents"):
            await ch.execute(
                f"ALTER TABLE {table} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
            )
        await _write(ch, (*_WRITERS, ("doc://b", 7, "u2")))
        # Another writer's head at a user's address whose row is gone.
        await ch.execute(
            f"INSERT INTO {HEADS} (org, namespace, source_uri, version, user_id)"
            " VALUES ('acme', 'team', 'doc://b', 5, 'u2')"
        )
        for ns, uri in (
            ("other", "doc://x"),
            ("other", "doc://v"),
            ("other", "doc://z"),
            ("other", "doc://w"),
            ("third", "doc://x"),
        ):
            await ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id)"
                f" VALUES ('acme', '{ns}', '{uri}', 7, 'u3')"
            )
        for uri in ("doc://a", "doc://b"):
            await _wait(ch, _RELEASE_USER, "team", uri, "user_id", user_id="u1")
        for uri in ("doc://x", "doc://v"):
            await _wait(ch, _RELEASE_NS, "other", uri, "namespace")
        await _wait(ch, _RELEASE_NS, "other", "doc://z", "namespace", finished=_BEFORE)
        await _wait(ch, _RELEASE_NS, "other", "doc://w", "namespace", state="waiting")
        # the releases, by a build without the heads' step
        await ch.execute(
            "DELETE FROM loom.documents WHERE (namespace = 'team' AND user_id = 'u1'"
            " AND source_uri IN ('doc://a', 'doc://b')) OR (namespace = 'other'"
            " AND source_uri IN ('doc://x', 'doc://v', 'doc://z'))"
        )
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id)"
            " VALUES ('acme', 'other', 'doc://v', 8, 'u3')"
        )
        counted = await hygiene._re_verify_run(ch, args)
        args.resume = True
        resumed = await hygiene._re_verify_run(ch, args)
        return counted, resumed, await ch.query_all(stored)

    counted, resumed, heads = asyncio.run(scenario())
    assert (counted, resumed) == (1, 0)
    assert heads == [
        {"namespace": ns, "source_uri": u, "version": v, "user_id": w}
        for ns, u, v, w in (
            ("other", "doc://v", 8, "u3"),
            ("other", "doc://w", 7, "u3"),
            ("other", "doc://z", 7, "u3"),
            ("team", "doc://a", 7, "u2"),
            ("team", "doc://b", 5, "u2"),
            ("team", "doc://b", 7, "u2"),
            ("team", "doc://c", 7, "u2"),
            ("third", "doc://x", 7, "u3"),
        )
    ]
    out = capsys.readouterr().out
    assert f"{_RELEASE_NS} acme/other: label heads a release left: 2\n" in out
    assert f"{_RELEASE_USER} acme/team (a user's): label heads a release left: 2\n" in out
    assert out.count("label heads a release left: deleted 2; left 0") == 2


@_LOCAL
@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_hold_placed_since_a_release_keeps_the_heads_of_its_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the delete of the label heads a release left takes a head of a document
    a legal hold now covers, under the erasure's own hold filter: a namespace erasure's
    release of `doc://k` and `doc://x` deleted their rows, `doc://k` was written again
    and a hold placed on it since. The check counts both old heads, deletes `doc://x`'s,
    keeps `doc://k`'s beside the hold and counts it left; the new head stays."""

    async def gauges(**_: Any) -> dict[str, int]:
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    monkeypatch.setattr("server.erasure.store.health.integrity_counts", gauges)
    args = argparse.Namespace(
        purge=False, completed_since=_SINCE, skip_external=False, org="acme", id=None,
        orphan_graph=False, resume=True,
    )  # fmt: skip

    async def scenario() -> tuple[int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        tables = ("erasure_requests", "erasure_hold_waits", "legal_holds", "knowledge_mirrors")
        ch.create(*(clickhouse_local.ddl(t) for t in (*tables, "chunk_terms", "blob_uploads")))
        for uri in ("doc://k", "doc://x"):
            await ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id)"
                f" VALUES ('acme', 'other', '{uri}', 7, 'u3')"
            )
            await _wait(ch, _RELEASE_NS, "other", uri, "namespace")
        await ch.execute("DELETE FROM loom.documents WHERE namespace = 'other'")
        await ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, user_id)"
            " VALUES ('acme', 'other', 'doc://k', 8, 'u3')"
        )
        await ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets,"
            " placed_by, placed_at, version) VALUES ('acme', 'other', 3, 'active', 'M',"
            " [('document', 'doc://k', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
        left = await hygiene._re_verify_run(ch, args)
        return left, await ch.query_all(
            f"SELECT source_uri, version FROM {HEADS} ORDER BY source_uri, version"
        )

    left, heads = asyncio.run(scenario())
    assert (left, heads) == (1, _held(("doc://k", 7), ("doc://k", 8)))
    assert "acme/other: label heads a release left: deleted 1; left 1" in capsys.readouterr().out


@_LOCAL
def test_the_released_waits_are_the_done_rows_of_document_scopes_since(tmp_path: Path) -> None:
    """Fails when `released_since` takes a wait by anything but its release finishing at
    or after the time in a scope whose release deletes document rows, or when its pages
    skip or repeat a row: of `acme`'s waits, `doc://a`, `doc://b` and a label reach's
    `doc://g` finished since, `doc://c` before, `doc://d` still waits and `doc://e` is a
    speaker's; `other`'s `doc://f` finished since."""
    from server.erasure.store import hold_waits as waits_store

    async def scenario() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("erasure_hold_waits"))
        await _wait(ch, _RELEASE_USER, "team", "doc://a", "user_id", user_id="u1")
        await _wait(ch, _RELEASE_NS, "team", "doc://b", "namespace_list")
        await _wait(ch, _RELEASE_NS, "team", "doc://c", "namespace", finished=_BEFORE)
        await _wait(ch, _RELEASE_NS, "team", "doc://d", "namespace", state="waiting")
        await _wait(ch, _RELEASE_NS, "team", "doc://e", "speaker")
        await _wait(ch, _RELEASE_NS, "team", "doc://f", "namespace", org="other")
        await _wait(ch, _RELEASE_NS, "team", "doc://g", label_reach.WAIT_SCOPE)
        paged: list[tuple[str, str]] = []
        after = None
        while True:
            page = await waits_store.released_since(_SINCE, after=after, limit=1, ch=ch)
            if not page:
                break
            paged += [(str(r["org"]), str(r["source_uri"])) for r in page]
            r = page[-1]
            after = (str(r["org"]), str(r["namespace"]), str(r["erasure_id"]), str(r["source_uri"]))
        of_acme = await waits_store.released_since(_SINCE, org="acme", limit=10, ch=ch)
        return paged, [(str(r["org"]), str(r["source_uri"])) for r in of_acme]

    paged, of_acme = asyncio.run(scenario())
    assert paged == [
        ("acme", "doc://a"),
        ("acme", "doc://b"),
        ("acme", "doc://g"),
        ("other", "doc://f"),
    ]
    assert of_acme == [("acme", "doc://a"), ("acme", "doc://b"), ("acme", "doc://g")]


# The deletes of `loom.documents` rows that write no label head again, each with why the
# heads hold no row the label term would misjudge.
_NOT_REFRESHED = {
    "server.erasure.store.stamped:delete_stamped": (
        "deletes the scope's head rows stamped by the same census time (`STAMPED`)"
    ),
    "server.erasure.store.stamped:_delete_user_stamped": "the same, for a user's rows",
    "server.erasure.store.steps_labels:delete_version_documents": (
        "deletes only versions older than each document's newest (`label_reach`), which"
        " the newest's head row replaces"
    ),
    "server.erasure.store.steps_living_documents:scrub_document_people": (
        "rewrites the people columns in place, none of which the head copies"
    ),
    "server.erasure.store.steps_memory:erase_blobs_by_user": (
        "stamps `blob_erased_at` in place, which the head does not copy"
    ),
    "server.erasure.store.steps_memory:stamp_blobs_erased": "the same",
    "server.erasure.store.steps_memory:supersede_replaced_by_user": (
        "stamps `superseded_at` in place on another writer's rows, which the label term"
        " does not read"
    ),
    "server.erasure.store.steps_memory:delete_documents_by_namespace": (
        "the documents step: the heads' own step runs after it"
    ),
    "server.erasure.store.steps_memory:delete_documents_by_user": "the same, for a user's rows",
}


def _heads_call(node: ast.AST) -> str | None:
    """The name of the `document_label_heads` function `node` calls, if it calls one."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "document_label_heads"
    ):
        return node.func.attr
    return None


def _refreshes(site: str) -> bool:
    """Whether a site's function writes the heads again: calls `document_label_heads`'s
    `refresh`, or its `clear` before the statement that deletes `loom.documents` rows and
    its `rewrite` after it, so that a run cut off between them leaves no head of a row
    gone."""
    module, name = site.split(":")
    tree = ast.parse((ROOT / (module.replace(".", "/") + ".py")).read_text())
    (fn,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    ]
    called = [
        (n.lineno, _heads_call(n))
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and _heads_call(n)
    ]
    if any(c == "refresh" for _, c in called):
        return True
    deletes = [
        n.lineno
        for n in ast.walk(fn)
        if isinstance(n, (ast.Constant, ast.JoinedStr))
        and "DELETE FROM loom.documents " in ast.unparse(n)
    ]
    if not deletes:
        return False
    return any(c == "clear" and at < min(deletes) for at, c in called) and any(
        c == "rewrite" and at > max(deletes) for at, c in called
    )


def test_every_delete_of_the_documents_refreshes_the_heads_or_says_why_not() -> None:
    """Fails when a function that deletes `loom.documents` rows neither
    writes the label heads again nor names its reason here, or when a reason names a
    function that no longer does either."""
    sites = {s for s, found in _sites().items() if "loom.documents" in found.targets}
    unrefreshed = {s for s in sites if not _refreshes(s)}
    assert unrefreshed and unrefreshed != sites
    assert sorted(unrefreshed - set(_NOT_REFRESHED)) == []
    assert sorted(set(_NOT_REFRESHED) - unrefreshed) == []
    for steps in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        names = [step[0] for step in steps]
        heads = names.index(saga_steps.LABEL_HEADS_STEP)
        assert names[heads - 1] == saga_steps.DOCUMENTS_TOMBSTONE_STEP


# The columns a head copies that an update in place of `loom.documents` rewrites, each with
# why the head row holds no answer the update changes.
_REWRITTEN_IN_PLACE = {
    "superseded_at": (
        "a user erasure's supersede of the versions the user's replaced; the label term"
        " does not read it"
    ),
}
_UPDATE = re.compile(r"(?:ALTER TABLE loom\.documents UPDATE|UPDATE loom\.documents SET) ")


def _assigned(head: str) -> tuple[set[str], bool]:
    """The columns a statement head of the corpus assigns, and whether the head holds its
    whole assignment list: the corpus keeps the first 200 characters."""
    body = _UPDATE.split(head, maxsplit=1)[1]
    depth, end = 0, None
    for i, c in enumerate(body):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth == 0 and body.startswith(" WHERE ", i):
            end = i
            break
    parts, part, depth = [], "", 0
    for c in body[:end]:
        depth += {"(": 1, ")": -1}.get(c, 0)
        if c == "," and depth == 0:
            parts.append(part)
            part = ""
        else:
            part += c
    parts.append(part)
    columns = {p.split("=", 1)[0].strip() for p in parts if "=" in p}
    return columns, end is not None


def _scrub_statements() -> list[str]:
    """The statements the people scrub of `loom.documents` sends, rendered as the corpus
    renders them, masked."""
    from server.core.ch_statement_text import masked_statement
    from server.erasure.store import steps_living_documents as living
    from tests.analyzer import corpus
    from tests.analyzer.cases import erasure as erasure_cases
    from tests.analyzer.cases._common import ORG

    async def drive(ch: Any, _: dict[str, Any]) -> None:
        await living.scrub_document_people(ORG, ["alice"], ch=ch)

    case = corpus.Case("scrub", living.__name__, drive, {}, rows=erasure_cases._ROWS)
    run = asyncio.run(corpus.run_case(case))
    return [m for m in (masked_statement(r.sql) for r in run.rendered) if _UPDATE.search(m)]


def test_no_update_in_place_of_the_documents_rewrites_a_column_a_head_copies_but_one() -> None:
    """Fails when a statement of the corpus (`tests/analyzer/shapes.txt`) rewrites in
    place a column of `loom.documents` a label head copies (`label_heads.COLUMNS`) other
    than `superseded_at`: no view sees an update, so the head keeps the old value, which
    for a label column fails open. A head the corpus cut off before its `WHERE` is the
    first 200 characters of a statement of the people scrub, whose columns are read from
    the whole statement."""
    copied = {c.strip() for c in label_heads.COLUMNS.split(",")}
    lines = (ROOT / "tests" / "analyzer" / "shapes.txt").read_text().splitlines()
    heads = [line.split("\t", 1)[1] for line in lines if line and not line.startswith("#")]
    updates = [h for h in heads if _UPDATE.search(h)]
    assert updates
    scrubs = _scrub_statements()
    assert scrubs
    rewritten: set[str] = set()
    for head in updates:
        columns, whole = _assigned(head)
        if not whole:
            whole_statements = [s for s in scrubs if s[:200].rstrip() == head]
            assert whole_statements, f"cut off, and no statement of the people scrub: {head}"
            for full in whole_statements:
                columns, whole = _assigned(full)
                assert whole and columns, full
                rewritten |= columns & copied
        else:
            rewritten |= columns & copied
    assert rewritten == set(_REWRITTEN_IN_PLACE)


def _migration(name: str) -> Path:
    """The migration file of this name less its number, which the merge tool sets."""
    return next((ROOT / "schemas" / "migrations").glob(f"*_{name}"))


_HELD = f"SELECT source_uri, version FROM {HEADS} WHERE org != '' ORDER BY source_uri, version"


def _held(*rows: tuple[str, int]) -> list[dict[str, Any]]:
    return [{"source_uri": u, "version": v} for u, v in rows]


@_LOCAL
def test_the_copy_migration_copies_each_head_once_and_nothing_once_marked(
    tmp_path: Path,
) -> None:
    """Fails when the copy migration, which the runner reruns after a cut-off run, copies
    a row the table holds at its version or a later one, or anything once the fill's
    marker is there. The rows of `_ROWS` are stored before the view; the copy takes each
    document's newest, merges held off. A rerun copies nothing, `doc://a`'s version 7
    neither; after `doc://b`'s row is lost and `doc://a` written again through the view, a
    rerun copies `doc://b`'s alone. With the marker, a rerun copies nothing more."""
    sql = clickhouse_local.migration(_migration("document_label_heads_copy.sql").name)
    assert len(sql) == 1

    def run(*setup: str, sql: str = _HELD) -> list[dict[str, Any]]:
        return clickhouse_local.run(list(setup), sql, path=tmp_path)

    run(
        clickhouse_local.ddl("documents"),
        *(
            "INSERT INTO loom.documents (org, namespace, source_uri, version, superseded_at,"
            f" reach_removed) VALUES ('acme', 'team', '{uri}', {version}, {gone}, {removed!r})"
            for uri, version, gone, removed in _ROWS
        ),
        sql="SELECT 1",
    )
    run(
        *clickhouse_local.migration(_migration("document_label_heads.sql").name),
        f"ALTER TABLE {HEADS} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1",
    )
    # One insert block, which the table's engine merges as it writes it: `doc://a`'s
    # version 9 alone, and its version 7, which a rerun would copy again by its own key.
    every = (("doc://a", 9), ("doc://b", 7), ("doc://c", 7))
    assert run(*sql) == _held(*every)
    assert run(*sql) == _held(*every)
    lost_and_written = run(
        f"DELETE FROM {HEADS} WHERE source_uri = 'doc://b'",
        "INSERT INTO loom.documents (org, namespace, source_uri, version)"
        " VALUES ('acme', 'team', 'doc://a', 11)",
        *sql,
    )
    assert lost_and_written == _held(
        ("doc://a", 9), ("doc://a", 11), ("doc://b", 7), ("doc://c", 7)
    )
    marked = run(
        f"INSERT INTO {HEADS} (org, namespace, source_uri, version)"
        f" VALUES ('', '', '{prechecks.LABEL_HEADS_COPIED}', 0)",
        f"DELETE FROM {HEADS} WHERE source_uri = 'doc://c'",
        *sql,
    )
    assert marked == _held(("doc://a", 9), ("doc://a", 11), ("doc://b", 7))


@_LOCAL
@pytest.mark.parametrize(
    ("limit", "batches"), [(None, 1), (3, 3)], ids=["whole namespaces", "a month at a time"]
)
def test_the_fill_copies_each_row_once_then_marks_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int | None, batches: int
) -> None:
    """Fails when `fill` (`loom document-label-heads-fill`) leaves a row stored before the
    view uncopied, copies a row the table holds at its version or a later one, or ends
    without the marker the copy migration reads: rows of two months, one copied already,
    and `doc://a`'s later version in the later month, copied with another org's
    namespace of the same name and another namespace of the same org in one statement
    or, with the first namespace past the batch bound, a month at a time. Each of those
    holds a `doc://b` below the version the first holds at that address, which a batch's
    address hash without the org or the namespace would leave out. A second run copies
    nothing."""
    if limit is not None:
        monkeypatch.setattr(document_label_heads, "FILL_BATCH_ROWS", limit)
    months = (
        ("acme", "team", "doc://a", 7, "2026-01-05"),
        ("acme", "team", "doc://b", 7, "2026-01-06"),
        ("acme", "team", "doc://a", 9, "2026-02-05"),
        ("acme", "team", "doc://c", 7, "2026-02-06"),
        ("acme", "team2", "doc://b", 5, "2026-01-06"),
        ("other", "team", "doc://a", 5, "2026-01-05"),
        ("other", "team", "doc://b", 5, "2026-01-06"),
    )
    held = (
        f"SELECT org, namespace, source_uri, version FROM {HEADS} WHERE org != ''"
        " ORDER BY org, namespace, source_uri, version"
    )
    said: list[str] = []

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        ch = _client(tmp_path)
        await ch.execute(
            f"ALTER TABLE {HEADS} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
        )
        for org, ns, uri, version, day in months:
            await ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, version, ingested_at)"
                f" VALUES ('{org}', '{ns}', '{uri}', {version}, toDateTime('{day} 00:00:00'))"
            )
        # The view's rows of all but acme's `doc://b` in `team` lost: as the rows stored
        # before it.
        await ch.execute(
            f"DELETE FROM {HEADS} WHERE NOT (org = 'acme' AND namespace = 'team'"
            " AND source_uri = 'doc://b')"
        )
        await document_label_heads.fill(ch, progress=said.append)
        first = await ch.query_all(held)
        await document_label_heads.fill(ch, progress=said.append)
        marker = await ch.query_one(
            f"SELECT count() AS n FROM {HEADS} WHERE org = '' AND namespace = ''"
            " AND source_uri = {c:String}",
            {"c": prechecks.LABEL_HEADS_COPIED},
        )
        return first, await ch.query_all(held), int(marker["n"])

    first, second, marked = asyncio.run(scenario())
    # One statement writes one block, in which the engine keeps `doc://a`'s version 9 alone.
    older = (("acme", "team", "doc://a", 7),) if batches > 1 else ()
    every = [
        {"org": o, "namespace": ns, "source_uri": u, "version": v}
        for o, ns, u, v in (
            *older,
            ("acme", "team", "doc://a", 9),
            ("acme", "team", "doc://b", 7),
            ("acme", "team", "doc://c", 7),
            ("acme", "team2", "doc://b", 5),
            ("other", "team", "doc://a", 5),
            ("other", "team", "doc://b", 5),
        )
    ]
    assert (first, second) == (every, every)
    assert marked >= 1
    assert said == [f"{k}/{batches} batches" for k in range(1, batches + 1)] * 2


def _place(org: str, namespace: str, month: int, n: int) -> dict[str, Any]:
    return {"org": org, "namespace": namespace, "month": month, "n": n}


def test_the_fill_groups_small_namespaces_and_splits_a_large_one_by_month() -> None:
    """Fails when a statement of `fill` takes more rows than the bound where a namespace
    holds no more, more pairs than one parameter carries, or a large namespace other than
    a month at a time: `a` and `b` (4 rows together) share one, `c` would pass 5, `big`
    (7 rows) goes a month at a time, and another org's `d` joins `c`."""
    places = [
        _place("acme", "a", 202601, 1),
        _place("acme", "a", 202602, 1),
        _place("acme", "b", 202601, 2),
        _place("acme", "big", 202601, 3),
        _place("acme", "big", 202602, 4),
        _place("acme", "c", 202602, 2),
        _place("other", "d", 202601, 1),
    ]
    FB = document_label_heads.FillBatch
    assert document_label_heads.fill_batches(places, limit=5) == [
        FB([("acme", "a"), ("acme", "b")], None, 4),
        FB([("acme", "big")], 202601, 3),
        FB([("acme", "big")], 202602, 4),
        FB([("acme", "c"), ("other", "d")], None, 3),
    ]
    wide = ["a" * 40_000, "b" * 40_000]
    apart = document_label_heads.fill_batches(
        [_place("acme", ns, 202601, 1) for ns in wide], limit=5
    )
    assert [b.spaces for b in apart] == [[("acme", wide[0])], [("acme", wide[1])]]


class _Server:
    """The migration client's `query`: whether the heads table exists, the fill's marker,
    and the rows part metadata counts."""

    def __init__(self, *, table: bool, marked: int, rows: int) -> None:
        self.answers: dict[str, list[tuple[Any, ...]]] = {
            "system.tables": [("document_label_heads",)] if table else []
        }
        self.answers["source_uri = {c:String}"] = [(marked,)]
        self.answers["system.parts"] = [(rows,)]
        self.asked: list[str] = []

    def query(self, sql: str, parameters: Any = None) -> Any:
        self.asked.append(sql)
        rows = next(v for k, v in self.answers.items() if k in sql)
        return type("R", (), {"result_rows": rows})()


def _check(server: _Server) -> None:
    prechecks.PRECHECKS[_unnumbered(_migration("document_label_heads_copy.sql").name)](
        cast(Any, server)
    )


def test_the_copy_is_refused_at_boot_past_its_bound_until_the_fill_marked_it() -> None:
    """Fails when the copy migration runs at boot on more rows than it copies inside its
    `max_execution_time`, or is refused once `loom document-label-heads-fill` wrote its
    marker: the refusal names the command and its rate."""
    over = prechecks.LABEL_HEADS_COPY_MAX_ROWS + 1
    with pytest.raises(RuntimeError) as refused:
        _check(_Server(table=True, marked=0, rows=over))
    message = str(refused.value)
    assert f"{over:,} document rows are too many to copy at boot" in message
    assert "run loom document-label-heads-fill (resumable; about" in message
    assert f"{prechecks.LABEL_HEADS_FILL_MIN_PER_100M} min per 100M rows" in message
    _check(_Server(table=True, marked=0, rows=prechecks.LABEL_HEADS_COPY_MAX_ROWS))
    marked = _Server(table=True, marked=1, rows=10**12)
    _check(marked)
    assert not any("system.parts" in sql for sql in marked.asked)
    assert "max_execution_time = 240" in _migration("document_label_heads_copy.sql").read_text()
