"""A label reach on content shards (server/knowledge/app/content_erasure.py, the shard part of
`label_reached.erase`): the versions its read takes on the real `heads` table, by each
version's newest head row; the pages, batches and waits the step sends through the writers;
the namespaces it reads; the outside count and the census's count.
tests/integration/test_content_erasure_pg.py runs it on Postgres and ClickHouse.

A defect this fails on: a read that takes a version by a head row older than its newest, ends
again one an erasure ended, leaves a withdrawn version whose newest row still holds its key,
lets a withdrawn version or a copy a move took back decide whether the whole document goes,
keeps the older versions of a document whose latest version it takes or takes the latest
version of one whose latest version the plan leaves, reads a document another shard owns, or
pages past a document; a step that ends a held document's version, writes its wait outside
the writer or with another scope, writes after a flip or a restore, reads the placement for
a shard with nothing reached, or sizes a page's batches by the setting read for the page; an
outside count that counts a version the release of a held document ends; a census that
counts a held document."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import pytest

from server.core import content_directory
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    MoveHoldsWriters,
    NamespaceRestoring,
)
from server.erasure.app import label_reach
from server.knowledge.app import content_erasure as ce
from server.knowledge.app import content_holds, content_writer
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_holds import ShardHolds
from server.knowledge.store import shard_erasure, shard_holds
from server.knowledge.store.shard_erasure import Reach, ReachedDocument
from server.settings import settings
from tests.unit import clickhouse_local

ROOT = Path(__file__).resolve().parents[2]
needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")

TEAM = Directory(
    org="acme",
    namespace="team~derived",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 1, 1),),
    state="active",
    generation=3,
    writer_buckets=2,
    models=("m",),
)
SAGA = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
ENTRY = "r#5:everyone"


def _key(name: str) -> bytes:
    """A 16-byte document key a JSON row carries as the same text."""
    return name.ljust(16, "-").encode()


# -- the read, on the real table ---------------------------------------------------------


class _LocalHeads:
    """A content shard's `heads` on clickhouse-local kept under `path`, as the shard's
    client."""

    def __init__(self, path: Path) -> None:
        self.path = path
        schema = (ROOT / "schemas" / "content_schema.sql").read_text()
        table = schema.split("\nCREATE TABLE heads\n", 1)[1].split(";", 1)[0]
        ddl = "CREATE TABLE heads\n" + table.replace("{free_entries_to_lower_merges}", "0")
        clickhouse_local.run(["USE loom", ddl], "SELECT 1", path=path)
        self.head_version = 0

    def write(
        self,
        doc: str,
        version: int,
        state: str = "live",
        *,
        set_id: int = 0,
        removed: Iterable[str] = (),
        ns_id: int = 11,
        key: str = "wrapped",
    ) -> None:
        """A head row of `doc`'s `version`, newer than every row written before it, with the
        wrapped document key `key` ('' as an erasure leaves it)."""
        self.head_version += 1
        removals = ", ".join(f"'{r}'" for r in removed)
        insert = (
            "INSERT INTO heads (org_id, ns_id, doc_key, content_version, head_version, state, "
            "org, namespace, writer_bucket, source_uri, access_group, wrapped_key, "
            f"label_set_id, reach_removed) VALUES (7, {ns_id}, '{_key(doc).decode()}', "
            f"{version}, {self.head_version}, '{state}', 'acme', 'team~derived', 0, "
            f"'doc://{doc}', '{'0' * 16}', '{key}', {set_id}, [{removals}])"
        )
        clickhouse_local.run(["USE loom", insert], "SELECT 1", path=self.path)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = clickhouse_local.run(["USE loom"], sql, params, path=self.path)
        for r in rows:
            if isinstance(r.get("doc_key"), str):
                r["doc_key"] = r["doc_key"].encode()
        return rows


def _taken(found: list[ReachedDocument]) -> dict[str, tuple[int, ...]]:
    return {d.source_uri.removeprefix("doc://"): d.versions for d in found}


@needs_ch
async def test_on_the_real_table_a_document_goes_whole_or_by_its_taken_versions(
    tmp_path: Path,
) -> None:
    """Each version is judged by its newest head row, an ended one left out: a document
    whose latest version the plan takes loses every version, one whose latest version stays
    its taken versions alone, and a version an erasure ended is not ended again. A withdrawn
    version, whose batch did not land, is ended while its newest row keeps its key, and
    never decides whether the whole document goes. A removal entry reaches as a set does."""
    heads = _LocalHeads(tmp_path)
    heads.write("whole", 1)
    heads.write("whole", 2, set_id=7)
    heads.write("kept", 1, "superseded", set_id=7)
    heads.write("kept", 2)
    heads.write("removal", 1, removed=[ENTRY])
    heads.write("ended", 1, set_id=7)
    heads.write("ended", 1, "erased", set_id=7, key="")
    heads.write("withdrawn", 1, "withdrawn", set_id=7)
    # An erasure left it withdrawn, with no key.
    heads.write("withdrawn-ended", 1, set_id=7)
    heads.write("withdrawn-ended", 1, "withdrawn", set_id=7)
    heads.write("withdrawn-ended", 1, "withdrawn", set_id=7, key="")
    # A withdrawn latest version leaves the live one the document's latest.
    heads.write("withdrawn-latest", 1)
    heads.write("withdrawn-latest", 2, "withdrawn", set_id=7)
    # Ended with the rest when the latest version is taken.
    heads.write("withdrawn-older", 1, "withdrawn")
    heads.write("withdrawn-older", 2, set_id=7)
    # Its erased latest version leaves the older one as the latest.
    heads.write("erased-head", 1, "superseded", set_id=7)
    heads.write("erased-head", 2, "erased")
    # Relabelled since: its newest head row carries another label.
    heads.write("relabelled", 1, set_id=7)
    heads.write("relabelled", 1, set_id=8)
    # Outside the plan: set 9 is reached and not admitted.
    heads.write("outside-latest", 1, set_id=7)
    heads.write("outside-latest", 2, set_id=9)
    heads.write("outside-older", 1, set_id=9)
    heads.write("outside-older", 2, set_id=7)
    heads.write("elsewhere", 1, set_id=7, ns_id=12)

    every = Reach((7, 9), (ENTRY,), None)
    found = await shard_erasure.label_reached(heads, 7, 11, every, 100)  # type: ignore[arg-type]
    assert _taken(found) == {
        "erased-head": (1,),
        "kept": (1,),
        "outside-latest": (1, 2),
        "outside-older": (1, 2),
        "removal": (1,),
        "whole": (1, 2),
        "withdrawn": (1,),
        "withdrawn-latest": (2,),
        "withdrawn-older": (1, 2),
    }
    assert [d.doc_key for d in found] == sorted(d.doc_key for d in found)

    scoped = Reach((7, 9), (ENTRY,), (7, 0))
    found = await shard_erasure.label_reached(heads, 7, 11, scoped, 100)  # type: ignore[arg-type]
    assert _taken(found) == {
        "erased-head": (1,),
        "kept": (1,),
        "outside-latest": (1,),
        "outside-older": (1, 2),
        "removal": (1,),
        "whole": (1, 2),
        "withdrawn": (1,),
        "withdrawn-latest": (2,),
        "withdrawn-older": (1, 2),
    }
    # The versions the plan leaves: set 9's, less those a held document's wait ends.
    count = shard_erasure.count_outside
    assert await count(heads, 7, 11, scoped) == 2  # type: ignore[arg-type]
    leaving = {_key("outside-latest"): (1, 2)}
    assert await count(heads, 7, 11, scoped, leaving=leaving) == 1  # type: ignore[arg-type]


@needs_ch
async def test_on_the_real_table_a_taken_back_copy_never_decides_the_document(
    tmp_path: Path,
) -> None:
    """A document is judged by its latest version that is neither withdrawn nor taken back,
    as the cell judges it: a move's take-back deletes its copy's row there. A reached copy
    ends either way, as its rows stay on the shard."""
    heads = _LocalHeads(tmp_path)
    # A reached copy over a version the reach leaves: the copy alone ends.
    heads.write("a", 1, "superseded")
    heads.write("a", 2, set_id=7)
    heads.write("a", 2, "taken_back", set_id=7)
    # A copy over a reached version: the document goes whole.
    heads.write("b", 1, "superseded", set_id=7)
    heads.write("b", 2)
    heads.write("b", 2, "taken_back")
    # No other version to decide: the taken ones alone.
    heads.write("only", 1, set_id=7)
    heads.write("only", 1, "taken_back", set_id=7)
    # A version written after the take-back decides.
    heads.write("again", 1, "superseded", set_id=7)
    heads.write("again", 2, set_id=7)
    heads.write("again", 2, "taken_back", set_id=7)
    heads.write("again", 3)

    every = Reach((7,), (), None)
    found = await shard_erasure.label_reached(heads, 7, 11, every, 100)  # type: ignore[arg-type]
    assert _taken(found) == {"a": (2,), "b": (1, 2), "only": (1,), "again": (1, 2)}
    # Set 7 reached and not admitted: a copy the plan leaves stays on the shard, counted.
    outside = Reach((7,), (), (0,))
    assert await shard_erasure.label_reached(heads, 7, 11, outside, 100) == []  # type: ignore[arg-type]
    assert await shard_erasure.count_outside(heads, 7, 11, outside) == 5  # type: ignore[arg-type]


@needs_ch
async def test_on_the_real_table_the_read_pages_by_document_and_keeps_to_the_keys_owned(
    tmp_path: Path,
) -> None:
    heads = _LocalHeads(tmp_path)
    for doc in ("a", "b", "c"):
        heads.write(doc, 1, set_id=7)
        heads.write(doc, 2, set_id=7)
    reach = Reach((7,), (), None)
    read = shard_erasure.label_reached
    first = await read(heads, 7, 11, reach, 2)  # type: ignore[arg-type]
    assert _taken(first) == {"a": (1, 2), "b": (1, 2)}
    after = first[-1].doc_key
    assert _taken(await read(heads, 7, 11, reach, 2, after=after)) == {"c": (1, 2)}  # type: ignore[arg-type]
    # The keys whose first 8 bytes fall in the range the shard owns of the namespace.
    b8 = int.from_bytes(_key("b")[:8], "big")
    owned = {11: (b8, b8)}
    assert _taken(await read(heads, 7, 11, reach, 9, owned=owned)) == {"b": (1, 2)}  # type: ignore[arg-type]


# -- the step, over fakes ------------------------------------------------------------------


class _Shards:
    def __init__(self) -> None:
        self.entries = [TEAM]
        self.pages: dict[str, list[list[ReachedDocument]]] = {}
        self.asked: list[tuple[Any, ...]] = []
        self.named: dict[bytes, tuple[int, ...]] = {}
        self.sent: list[list[cb.Entry]] = []
        self.holds = 0
        # The rows the directory holds once a page's read returns, when they change.
        self.after_read: list[Directory] | None = None
        self.directory_reads = 0


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> _Shards:
    f = _Shards()

    async def org_entries(_org: str, names: Any = None) -> list[Directory]:
        f.directory_reads += 1
        return [e for e in f.entries if names is None or e.namespace in names]

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def read(entry: Directory) -> content_holds.Holds:
        if f.holds < 0:
            raise content_holds.unreadable(entry.namespace)
        tags = tuple(("source:s", h) for h in range(1, f.holds + 1))
        return content_holds.Holds(
            entry.namespace, tuple(range(1, f.holds + 1)), ShardHolds(tags=tags)
        )

    async def label_reached(
        c: str, org_id: int, ns_id: int, reach: Reach, limit: int, **kw: Any
    ) -> list[ReachedDocument]:
        f.asked.append((c, org_id, ns_id, reach, limit, kw["after"], kw["owned"]))
        if f.after_read is not None:
            f.entries = f.after_read
        pages = f.pages.get(c, [])
        return pages.pop(0) if pages else []

    async def named(c: str, org_id: int, ns_id: int, holds: Any, keys: Any) -> dict[bytes, Any]:
        if holds.empty():
            return {}
        return {k: f.named[k] for k in keys if k in f.named}

    async def submit(entry: Directory, entries: Any) -> list[None]:
        f.sent.append(list(entries))
        return [None] * len(entries)

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_holds, "read", read)
    monkeypatch.setattr(shard_erasure, "label_reached", label_reached)
    monkeypatch.setattr(shard_holds, "named", named)
    monkeypatch.setattr(content_writer, "submit", submit)
    return f


def _doc(name: str, *versions: int) -> ReachedDocument:
    return ReachedDocument(_key(name), f"doc://{name}", versions)


async def test_a_label_reach_ends_each_pages_versions_through_the_writers_in_batches(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`content_label_reach_page_documents` documents a page, each page past the last
    document of the one before; the versions go to the writers
    `content_erasure_page_versions` a batch, as `erased` heads of an erasure step."""
    monkeypatch.setattr(settings, "content_label_reach_page_documents", 2)
    monkeypatch.setattr(settings, "content_erasure_page_versions", 3)
    shards.pages["shard1"] = [[_doc("a", 1, 2), _doc("b", 4)], [_doc("c", 5)]]
    ended, held = await ce.end_label_reached_on_shards(TEAM, [7], [ENTRY], [7], saga=SAGA)
    assert (ended, held) == (4, {})
    reach = Reach((7,), (ENTRY,), (7,))
    assert shards.asked == [
        ("shard1", 7, 11, reach, 2, None, {}),
        ("shard1", 7, 11, reach, 2, _key("b"), {}),
    ]
    assert [
        [(e.op, e.source_uri, e.content_version, e.erasure) for e in b] for b in shards.sent
    ] == [
        [
            (cb.Op.ERASE, "doc://a", 1, True),
            (cb.Op.ERASE, "doc://a", 2, True),
            (cb.Op.ERASE, "doc://b", 4, True),
        ],
        [(cb.Op.ERASE, "doc://c", 5, True)],
    ]


async def test_a_label_reach_reads_the_batch_setting_before_each_batch(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page's batches all take the size read for the page: a live change, such
    as a lower size for a writer that refuses big batches, would wait for the next page."""
    monkeypatch.setattr(settings, "content_erasure_page_versions", 2)
    shards.pages["shard1"] = [[_doc("a", 1, 2, 3, 4, 5)]]
    sent = content_writer.submit

    async def submit(entry: Directory, entries: Sequence[cb.Entry]) -> list[cb.Refusal | None]:
        monkeypatch.setattr(settings, "content_erasure_page_versions", 3)
        return await sent(entry, entries)

    monkeypatch.setattr(content_writer, "submit", submit)
    assert await ce.end_label_reached_on_shards(TEAM, [7], [], None) == (5, {})
    assert [[e.content_version for e in b] for b in shards.sent] == [[1, 2], [3, 4, 5]]


async def test_a_label_reach_skips_a_held_document_with_a_wait_per_hold_naming_its_versions(
    shards: _Shards,
) -> None:
    """The waits go first, as a carry of the held document through its writer, so the batch
    log a restore replays holds them, each of the label reach's scope and naming the
    versions the shard's release ends (`content_erasure.finish_waits`)."""
    shards.holds = 2
    shards.named = {_key("held"): (1, 2)}
    shards.pages["shard1"] = [[_doc("held", 3, 4), _doc("free", 1)]]
    ended, held = await ce.end_label_reached_on_shards(TEAM, [7], [], None, saga=SAGA)
    assert (ended, held) == (1, {_key("held"): (3, 4)})
    [[carry], [end]] = shards.sent
    assert (carry.op, carry.source_uri, carry.content_version) == (cb.Op.CARRY, "doc://held", 3)
    waits = carry.rows["hold_waits"]
    assert [(w["hold"], str(w["erasure"]), w["done"]) for w in waits] == [
        (1, SAGA, 0),
        (2, SAGA, 0),
    ]
    assert {(w["scope_type"], tuple(w["versions"]), w["user_id"]) for w in waits} == {
        (label_reach.WAIT_SCOPE, (3, 4), "-")
    }
    assert label_reach.WAIT_SCOPE in content_holds.SHARD_SCOPES
    assert (end.op, end.source_uri, end.content_version) == (cb.Op.ERASE, "doc://free", 1)


async def test_a_label_reach_reads_on_each_shard_the_documents_its_buckets_there_hold(
    shards: _Shards,
) -> None:
    spread = Directory(
        **{
            **TEAM.__dict__,
            "writer_buckets": 4,
            "shards": (ShardRange(0, 1, 1), ShardRange(2, 3, 2)),
        }
    )
    shards.entries = [spread]
    assert await ce.end_label_reached_on_shards(spread, [7], [], None) == (0, {})
    assert [(c, owned) for c, *_rest, owned in shards.asked] == [
        ("shard1", {11: content_directory.bucket_keys(0, 1, 4)}),
        ("shard2", {11: content_directory.bucket_keys(2, 3, 4)}),
    ]
    # Nothing reached on either shard: no placement read and nothing sent.
    assert (shards.directory_reads, shards.sent) == (0, [])


async def test_a_label_reach_page_after_a_flip_or_a_restore_or_under_a_move_writes_nothing(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page writes only to the placement it read: a flip since the read fails the step, a
    restore since fails it without counting the attempt, and so do writers a move holds."""
    shards.pages["shard1"] = [[_doc("a", 1)]]
    flipped = Directory(**{**TEAM.__dict__, "shards": (ShardRange(0, 1, 2),), "generation": 4})
    shards.after_read = [flipped]
    with pytest.raises(BackendUnavailableError) as moved:
        await ce.end_label_reached_on_shards(TEAM, [7], [], None)
    assert moved.value.extra["reason"] == "namespace_moved"
    shards.pages["shard1"] = [[_doc("a", 1)]]
    shards.after_read = [Directory(**{**TEAM.__dict__, "state": "restoring"})]
    with pytest.raises(NamespaceRestoring):
        await ce.end_label_reached_on_shards(TEAM, [7], [], None)
    assert shards.sent == []

    async def held(_entry: Directory, _entries: Any) -> list[None]:
        raise WriterStarting(30)

    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})
    shards.pages["shard1"] = [[_doc("a", 1)]]
    shards.after_read = [moving]
    monkeypatch.setattr(content_writer, "submit", held)
    with pytest.raises(MoveHoldsWriters):
        await ce.end_label_reached_on_shards(TEAM, [7], [], None)


async def test_the_namespaces_a_label_reach_reads_leave_a_dropped_one_and_wait_out_a_restore(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropping = Directory(**{**TEAM.__dict__, "namespace": "gone", "ns_id": 9, "state": "dropping"})
    shards.entries = [TEAM, dropping]
    assert await ce.label_reach_placed("acme", ["team~derived", "gone", "cell-only"]) == {
        "team~derived": TEAM
    }
    shards.entries = [Directory(**{**TEAM.__dict__, "state": "restoring"})]
    with pytest.raises(NamespaceRestoring):
        await ce.label_reach_placed("acme", ["team~derived"])

    async def unread(*_a: Any) -> list[Directory]:
        raise AssertionError("no namespace, no read")

    monkeypatch.setattr(content_directory, "org_entries", unread)
    assert await ce.label_reach_placed("acme", []) == {}


async def test_the_outside_count_leaves_what_each_shards_held_documents_waits_end(
    monkeypatch: pytest.MonkeyPatch, shards: _Shards
) -> None:
    spread = Directory(
        **{
            **TEAM.__dict__,
            "writer_buckets": 4,
            "shards": (ShardRange(0, 1, 1), ShardRange(2, 3, 2)),
        }
    )
    counted: list[tuple[Any, ...]] = []

    async def count_outside(c: str, org_id: int, ns_id: int, reach: Reach, **kw: Any) -> int:
        counted.append((c, reach, kw["leaving"], kw["owned"]))
        return 3

    monkeypatch.setattr(shard_erasure, "count_outside", count_outside)
    low, high = bytes(16), b"\xff" * 16
    held = {low: (1,), high: (2, 3)}
    assert await ce.outside_on_shards(spread, [7, 9], [], [7], held=held) == 6
    reach = Reach((7, 9), (), (7,))
    assert [(c, r, leaving) for c, r, leaving, _owned in counted] == [
        ("shard1", reach, {low: (1,)}),
        ("shard2", reach, {high: (2, 3)}),
    ]
    # A plan that admits every set leaves nothing.
    counted.clear()
    assert await ce.outside_on_shards(spread, [7], [], None, held={}) == 0
    assert counted == []


async def test_the_census_counts_the_versions_left_at_documents_no_hold_names(
    shards: _Shards,
) -> None:
    shards.holds = 1
    shards.named = {_key("held"): (1,)}
    shards.pages["shard1"] = [[_doc("held", 3, 4), _doc("late", 1, 2)]]
    assert await ce.left_on_shards(TEAM, [7], [], None) == 2
    assert shards.sent == []
    # Holds that cannot be read hold everything: the census fails and runs again.
    shards.holds = -1
    with pytest.raises(HoldsUnreadableError):
        await ce.left_on_shards(TEAM, [7], [], None)
