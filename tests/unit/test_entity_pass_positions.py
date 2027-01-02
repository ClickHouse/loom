"""The entity suggestion pass's watermark names no entity. Each window position ends in a
hash of what it last read, not the address or key itself: the mentions window at
`(version, hash of the address)`, the records window at `(version, kind, hash of the key)`
and the check at `(kind, hash of the ends)`, so no erasure has a stored name to reach. A
window that stops inside the rows of one version reads on from the hash, each row once.
Each position is read on its own, so a bad check position costs a lap of the check and no
window, and a position an earlier build stored with an address or key in its place reads
as hash 0, so the window reads that version again rather than skip a row. The windows run
on clickhouse-local over the production tables."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import entity_link_reads
from server.memory.app import entity_suggest_pass as sp
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.item_link_rows import ORG, insert
from tests.unit.test_entity_resolution_worker import World, _record

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

UPTO = 10**18
SPEC = EntitySpec(key_pattern="[a-z][a-z0-9 -]{1,62}")
T0 = datetime(2026, 12, 1)
# the watermark's store calls themselves, before a world's fakes replace them
WRITE, READ = pairs_store.write_watermark, pairs_store.read_watermark


async def test_the_mentions_window_reads_on_past_a_hash_inside_one_version(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)
    names = [f"entity:service/name {i}" for i in range(7)]
    await insert(
        ch,
        "loom.item_links",
        [item_link_rows.link(f"kb://docs/{i}.md", n, ns="eng") for i, n in enumerate(names)],
    )
    read: list[str] = []
    at = (0, 0)
    for _ in range(5):
        page = await entity_link_reads.mention_forms_since(
            ORG, "eng", at, upto=UPTO, limit=3, ch=ch
        )
        if not page:
            break
        assert [(f.version, f.hash) for f in page] == sorted((f.version, f.hash) for f in page)
        read += [f.address for f in page]
        at = (page[-1].version, page[-1].hash)
    assert sorted(read) == sorted(names)


def _record_row(key: str, *, kind: str = "service", version: int = 7) -> dict[str, Any]:
    r = ek.record_input(ORG, kind, SPEC, key=key, names=[key])
    return records_store.record_row(
        ORG,
        "eng",
        kind,
        "catalog:services",
        r,
        actor="process:entity-import",
        source_class="external",
        first_seen=T0,
        now=T0,
        version=version,
        digest="d",
    )


async def test_the_records_window_reads_on_past_a_hash_inside_one_version(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("entity_records"))
    keys = [f"svc-{i}" for i in range(7)]
    await insert(
        ch,
        "loom.entity_records",
        [
            *(_record_row(k) for k in keys),
            _record_row("team-a", kind="team"),
            _record_row("old", version=3),
        ],
    )
    read: list[tuple[str, str]] = []
    at: tuple[int, str, int] = (5, "", 0)
    for _ in range(5):
        page = await records_store.changed_since(ORG, "eng", at, upto=UPTO, limit=3, ch=ch)  # type: ignore[arg-type]
        if not page:
            break
        positions = [(r.version, r.kind, h) for r, h in page]
        assert positions == sorted(positions)
        read += [(r.kind, r.key) for r, _ in page]
        at = positions[-1]
    assert sorted(read) == sorted([*(("service", k) for k in keys), ("team", "team-a")])


# Fails when the watermark stores the address of the last mention, the key of the last
# record or the ends of the last suggestion checked: the pass's state row would keep a
# person's name where no person erasure reaches it.
async def test_the_watermark_a_pass_writes_names_no_entity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(monkeypatch)
    world.records += [
        _record("ada-lovelace", "Ada Lovelace", version=10),
        _record("lovelace", "ada-lovelace", version=11),
    ]
    world.mentions.append(("eng", "entity:service/ada lovelace", 5))
    monkeypatch.setattr(sp, "RECHECK_PAGE", 1)  # so the check keeps a position
    assert (await sp.namespace_pass(None, ORG, "eng")).opened == 3  # type: ignore[arg-type]
    mark = world.marks["eng"]
    assert mark.recheck != ("", 0) and mark.links[0] == 5 and mark.records[0] == 11

    ch = KeptCH(tmp_path, ddl("code_index_state"))
    await WRITE(ORG, "eng", mark, ch=ch)  # type: ignore[arg-type]
    [row] = await ch.query_all("SELECT detail FROM loom.code_index_state FINAL")
    stored = str(row["detail"])
    names = {"ada", "lovelace", "entity:"}
    assert not [n for n in names if n in stored.lower()], stored
    assert await READ(ORG, "eng", ch=ch) == mark  # type: ignore[arg-type]


async def _read(detail: str) -> pairs_store.Watermark:
    ch = RecordingCH().on(pairs_store.READ_WATERMARK, [{"detail": detail}])
    return await pairs_store.read_watermark(ORG, "eng", ch=ch)  # type: ignore[arg-type]


async def test_a_row_an_earlier_build_wrote_reads_each_version_again_and_a_check_from_the_start() -> (
    None
):
    """An earlier build stored the last address and key and no check position: the windows
    read the rows of those versions again, and the check starts a lap."""
    detail = json.dumps(
        {"links": [5, "entity:service/billing api"], "records": [11, "service", "billing-v2"]}
    )
    assert await _read(detail) == pairs_store.Watermark((5, 0), (11, "service", 0), ("", 0))


@pytest.mark.parametrize("recheck", ["garbage", [1], ["service", "x", 3], ["service", -1], None])
async def test_a_check_position_this_build_cannot_read_restarts_the_check_alone(
    recheck: Any,
) -> None:
    detail = json.dumps({"links": [5, 123], "records": [11, "service", 456], "recheck": recheck})
    assert await _read(detail) == pairs_store.Watermark((5, 123), (11, "service", 456), ("", 0))


async def test_a_row_this_build_cannot_read_at_all_reads_as_zeros() -> None:
    assert await _read("not json") == pairs_store.Watermark()
    assert await _read("[1, 2]") == pairs_store.Watermark()
