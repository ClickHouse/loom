"""The `pin` section of `curator.status` against a world with a row its caller's labels
hide under the same key as a row the caller reads, and the same world without the hidden
row, on clickhouse-local. A read receipt counts for the row whose version, search document
or content it names, and only when the caller reads that row and that version or
document, so the section answers the same in both."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.memory.app import curator_status, receipt_reads
from server.memory.store import curator as curator_store
from server.memory.store import receipt_reads as receipt_store
from server.memory.store.rows import reemit_version, version_over
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "team"
SHADOW = naming.shadow_of(NS)
# A removal entry the reader does not hold, and the shadow's label set it reads.
ENTRY = "elsewhere#1:exclude"
LABEL_SET = 7
SHOWN, HIDDEN = (str(uuid.UUID(int=i)) for i in (1, 2))
TEXT, OTHER_TEXT = "c" * 64, "d" * 64

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value, "
    "status, content_sha256, version, reach_removed, label_set_id"
)
_DOCUMENT_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, version, content_sha256, "
    "reach_removed, label_set_id, embedding, memory_key_embedding"
)
# A vector at the codec's declared width, which every stored document holds.
_VECTOR = "arrayWithConstant(3072, toBFloat16(0.1))"


def _reader(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _row(
    memory_id: str,
    *,
    agent: str,
    version: int,
    namespace: str = NS,
    removed: bool = False,
    label_set: int = 0,
    sha: str = TEXT,
) -> str:
    """One version of the key `k` under the identity `agent`, as a VALUES tuple of
    `_COLUMNS`."""
    reach = f"['{ENTRY}']" if removed else "[]"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', 'k', '{memory_id}', 'fact', 'v', "
        f"'active', '{sha}', {version}, {reach}, {label_set})"
    )


def _document(agent: str, version: int, *, removed: bool = False, sha: str = TEXT) -> str:
    """A search document of the key `k` under the identity `agent`, as a VALUES tuple of
    `_DOCUMENT_COLUMNS`."""
    reach = f"['{ENTRY}']" if removed else "[]"
    return (
        f"('{ORG}', '{NS}', '{agent}', '-', '-', 'k', {version}, '{sha}', {reach}, 0, "
        f"{_VECTOR}, {_VECTOR})"
    )


async def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> None:
    """A namespace whose row `SHOWN` (agent `a`, versions 10 and 11) three readers were
    served, beside a row `HIDDEN` of the same key (agent `b`, version 20) that carries a
    removal entry, which two other readers were served and which was served on three
    days; with `hidden` false the namespace never held `HIDDEN`. With `kept` the reader's
    row is a kept version of `SHOWN` in the shadow, under the same identity and memory id,
    and the shared row `SHOWN` carries the removal entry; with `hidden` false the namespace
    never held the shared row."""
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        *EMBEDDINGS,
        ddl("read_receipts"),
        ddl("memory_served_daily"),
    )
    rows, versions, receipts, served = [], [], [], []
    if kept:
        rows.append(_row(SHOWN, agent="a", version=12, namespace=SHADOW, label_set=LABEL_SET))
        versions.append(rows[-1])
        if hidden:
            rows.append(_row(SHOWN, agent="a", version=11, removed=True))
            versions += [_row(SHOWN, agent="a", version=10, removed=True), rows[-1]]
            receipts += [("r1", 10), ("r2", 11), ("r3", 11)]
            served += [(SHOWN, d) for d in range(3)]
    else:
        rows.append(_row(SHOWN, agent="a", version=11))
        versions += [_row(SHOWN, agent="a", version=10), rows[-1]]
        receipts += [("r1", 10), ("r2", 11), ("r3", 11)]
        if hidden:
            rows.append(_row(HIDDEN, agent="b", version=20, removed=True))
            versions.append(rows[-1])
            receipts += [("r4", 20), ("r5", 20)]
            served += [(HIDDEN, d) for d in range(3)]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    await ch.execute(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}")
    if receipts:
        values = ", ".join(
            f"(now(), '{ORG}', '{NS}', 'memory', 'k', {v}, 'memory.search', '{who}', '{who}')"
            for who, v in receipts
        )
        await ch.execute(
            "INSERT INTO loom.read_receipts "
            "(ts, org, namespace, kind, item_key, version, operation, actor, user_id) "
            f"VALUES {values}"
        )
    if served:
        values = ", ".join(
            f"('{ORG}', '{NS}', '{i}', 'agent', today() - {d}, 1, now())" for i, d in served
        )
        await ch.execute(f"INSERT INTO loom.memory_served_daily VALUES {values}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)


async def _store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    heads: list[str],
    versions: list[str],
    documents: list[str],
    receipts: list[tuple[str, int, str]],
) -> None:
    """A namespace that holds the live rows `heads`, the history `versions`, the search
    documents `documents` and the recall reads of `receipts` (reader, version, hash)."""
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        *EMBEDDINGS,
        ddl("read_receipts"),
    )
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(heads)}")
    await ch.execute(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}")
    if documents:
        await ch.execute(
            f"INSERT INTO loom.memory_embeddings ({_DOCUMENT_COLUMNS}) VALUES {', '.join(documents)}"
        )
    values = ", ".join(
        f"(now(), '{ORG}', '{NS}', 'memory', 'k', {v}, '{sha}', 'memory.search', '{who}', '{who}')"
        for who, v, sha in receipts
    )
    await ch.execute(
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version, "
        f"content_sha256, operation, actor, user_id) VALUES {values}"
    )
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)


async def _counted(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> list[tuple[str, int]]:
    """The readers `row_readers` counts for each row of the key `k` under `scope`."""
    _reader(monkeypatch, scope)
    rows = await receipt_reads.row_readers(
        ORG, NS, ["k"], window_days=7, min_readers=3, min_days=3, limit=5, statuses=["active"]
    )
    return sorted((str(r["id"]), int(r["readers"])) for r in rows)


def _listed(section: Any) -> list[tuple[str, int, int | None, int | None]]:
    return [(f.memory_id, f.count, f.readers, f.sessions) for f in section.listed]


async def _pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> Any:
    await _world(tmp_path / str(hidden), monkeypatch, hidden=hidden, kept=kept)
    return await curator_status._pin(ORG, NS, 20)


async def test_a_hidden_row_of_the_key_adds_none_of_its_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key's receipts all go to the one row the caller reads under it: the
    readers of the hidden row then count on the caller's row, which reads 5."""
    _reader(monkeypatch, LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}))
    with_hidden = await _pin(tmp_path, monkeypatch, hidden=True)
    without = await _pin(tmp_path, monkeypatch, hidden=False)
    assert _listed(with_hidden) == _listed(without) == [(SHOWN, 0, 3, 0)]
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)


async def test_a_kept_version_takes_none_of_the_shared_rows_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's kept version shares its identity and memory id with the shared row
    its labels hide. Fails when a receipt is credited by key or by id alone: the shared
    row's readers then count on the kept version, which is listed for them."""
    _reader(
        monkeypatch,
        LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (LABEL_SET,)}),
    )
    with_hidden = await _pin(tmp_path, monkeypatch, hidden=True, kept=True)
    without = await _pin(tmp_path, monkeypatch, hidden=False, kept=True)
    assert _listed(with_hidden) == _listed(without) == []
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)


async def test_a_reader_of_every_row_counts_each_row_by_its_own_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two rows the caller reads hold one key: each counts the receipts that name one of
    its versions, an older version included, and neither counts the other's. Fails when a
    key two rows hold counts for neither: `SHOWN` is then no candidate."""
    _reader(monkeypatch, LabelScope(targets=(NS,)))
    section = await _pin(tmp_path, monkeypatch, hidden=True)
    # The other row's two readers on one day are under the breadth rule: not counted.
    assert _listed(section) == [(HIDDEN, 3, None, None), (SHOWN, 0, 3, 0)]


UNHELD = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})


async def test_a_version_the_caller_may_not_read_adds_none_of_its_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller reads `SHOWN` at its head, and not its older version, which carried a
    removal entry the caller does not hold, nor that version's search document, written at
    its version and not yet merged away. Fails when every version or search document of a
    row the caller reads counts: the older version's reader then joins the row's three."""
    head = _row(SHOWN, agent="a", version=11)
    await _store(
        tmp_path,
        monkeypatch,
        heads=[head],
        versions=[_row(SHOWN, agent="a", version=10, removed=True), head],
        documents=[_document("a", 10, removed=True)],
        receipts=[("r1", 10, ""), ("r2", 11, ""), ("r3", 11, ""), ("r4", 11, "")],
    )
    assert await _counted(monkeypatch, UNHELD) == [(SHOWN, 3)]
    # A reader of every version counts all four.
    assert await _counted(monkeypatch, LabelScope(targets=(NS,))) == [(SHOWN, 4)]


async def test_the_versions_of_a_deleted_row_count_for_no_row_written_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity `a` held the key under another memory id, deleted before `SHOWN` was
    written there; its version stays in the history, and its search document gave way to
    `SHOWN`'s. Fails when a version counts under the live row's identity and key whatever
    its memory id: the deleted row's three readers then join `SHOWN`'s."""
    earlier = _row(str(uuid.UUID(int=3)), agent="a", version=5, sha=OTHER_TEXT)
    head = _row(SHOWN, agent="a", version=11)
    await _store(
        tmp_path,
        monkeypatch,
        heads=[earlier, head],
        versions=[earlier, head],
        documents=[_document("a", 11)],
        receipts=[
            *((who, 11, "") for who in ("r1", "r2", "r3")),
            *((who, 5, "") for who in ("r4", "r5", "r6")),
        ],
    )
    assert await _counted(monkeypatch, LabelScope(targets=(NS,))) == [(SHOWN, 3)]


async def test_a_search_hit_after_a_metadata_copy_counts_for_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search hit names its row's search document. The entity extractor's copy re-emits
    the document one above the version it read (`reemit_version`) and lifts the row over
    its head (`version_over`), so the document sits at a version the history never holds.
    Fails when a receipt is matched by the row's versions alone: the three readers of the
    copied document then count for no row. The hidden row's document carries the removal
    entry, and its readers count for neither row."""
    written, hidden_written = 1_000, 2_000
    head = _row(SHOWN, agent="a", version=version_over(written))
    hidden = _row(HIDDEN, agent="b", version=hidden_written, removed=True, sha=OTHER_TEXT)
    document = reemit_version({"version": written})
    hidden_document = reemit_version({"version": hidden_written})
    await _store(
        tmp_path,
        monkeypatch,
        heads=[head, hidden],
        versions=[_row(SHOWN, agent="a", version=written), head, hidden],
        documents=[
            _document("a", written),
            _document("a", document),
            _document("b", hidden_document, removed=True, sha=OTHER_TEXT),
        ],
        receipts=[
            *((who, document, "") for who in ("r1", "r2", "r3")),
            *((who, hidden_document, "") for who in ("r4", "r5", "r6")),
        ],
    )
    assert await _counted(monkeypatch, UNHELD) == [(SHOWN, 3)]
    assert await _counted(monkeypatch, LabelScope(targets=(NS,))) == [(SHOWN, 3), (HIDDEN, 3)]


async def test_a_receipt_matched_by_its_content_hash_counts_for_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that held the row and its search document at two versions names version 0
    and the content hash, and a hit of the key's shared copy names the copy's version,
    which no table here holds, and the hash of its text. Fails when receipts are matched by
    version alone: none of the three counts. A receipt of the hidden row's text counts for
    it alone, and one that names neither a version nor a hash counts for no row."""
    shown = _row(SHOWN, agent="a", version=11)
    hidden = _row(HIDDEN, agent="b", version=20, removed=True, sha=OTHER_TEXT)
    await _store(
        tmp_path,
        monkeypatch,
        heads=[shown, hidden],
        versions=[shown, hidden],
        documents=[],
        receipts=[
            ("r1", 0, TEXT),
            ("r2", 0, TEXT),
            ("r3", 777, TEXT),
            *((who, 0, OTHER_TEXT) for who in ("r4", "r5", "r6")),
            ("r7", 0, ""),
        ],
    )
    assert await _counted(monkeypatch, UNHELD) == [(SHOWN, 3)]
    assert await _counted(monkeypatch, LabelScope(targets=(NS,))) == [(SHOWN, 3), (HIDDEN, 3)]
