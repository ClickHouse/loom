"""`loom.document_label_heads` on `clickhouse local`: its view writes each document's rows
as `loom.documents` takes them, so `FINAL` answers the newest; `refresh` writes an
address's row again from the newest row `loom.documents` still holds after a delete there,
which no view sees, and none where it holds none; and a user's erasure, the rows an older
build's erasure stamped and a saga that completed without the heads' own step leave no
head of the erased rows. Without the binary: every delete of `loom.documents` refreshes
the heads, or is erasure, whose step or bound takes them too, or says why it leaves them."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.cli import hygiene
from server.erasure.app import saga_steps
from server.erasure.store import census, stamped, steps_graph, steps_held, steps_memory
from server.knowledge.store import document_label_heads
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


@_LOCAL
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
) -> None:
    """Fails when `loom erasure-re-verify --completed-since` passes a saga a build with no
    `document_label_heads.delete` step completed: its documents step deleted the scope's
    rows and left their heads. The check counts the heads whose rows are gone and, with
    `--resume`, deletes them, keeping the head of `doc://d`, written since the erasure,
    and in a user's scope another writer's; a saga whose steps name the heads' step is
    not checked."""

    async def beside(_org: str, _st: str, _scope: Any, run: Any, **_: Any) -> int:
        return int(await run())

    monkeypatch.setattr(saga_steps, "beside_holds", beside)
    older = {"id": ERASURE, "org": "acme", "steps_completed": ["documents.tombstone"]}
    this = {**older, "steps_completed": ["documents.tombstone", saga_steps.LABEL_HEADS_STEP]}

    async def scenario() -> tuple[int, int, int, list[dict[str, Any]]]:
        ch = _client(tmp_path)
        await _write(ch, _WRITERS)
        await _merged(ch)
        await erased("acme", scope, ch=ch)
        await _write(ch, (("doc://d", 11, "u1"),))
        counted = await hygiene._label_heads_left(ch, older, scope_type, scope, resume=False)
        skipped = await hygiene._label_heads_left(ch, this, scope_type, scope, resume=True)
        after = await hygiene._label_heads_left(ch, older, scope_type, scope, resume=True)
        return counted, skipped, after, await ch.query_all(_STORED)

    assert asyncio.run(scenario()) == (found, 0, 0, _stored(*left))
    out = capsys.readouterr().out
    assert f"label heads an erasure without their step left: {found}\n" in out
    assert f"deleted {found}; left 0" in out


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


def _refreshes(site: str) -> bool:
    """Whether a site's function calls `document_label_heads.refresh`."""
    module, name = site.split(":")
    tree = ast.parse((ROOT / (module.replace(".", "/") + ".py")).read_text())
    (fn,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    ]
    return any(
        isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr == "refresh"
        and isinstance(c.func.value, ast.Name)
        and c.func.value.id == "document_label_heads"
        for c in ast.walk(fn)
    )


def test_every_delete_of_the_documents_refreshes_the_heads_or_says_why_not() -> None:
    """Fails when a function that deletes or rewrites `loom.documents` rows neither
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
