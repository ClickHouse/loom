"""A rolling ClickHouse upgrade's mixed pair (`dev/clickhouse_mixed_pair.sh`): ch-1 on the
oldest release Loom runs on and ch-2 on the release CI tests, both pinned to ch-1's line
with `compatibility` and given the upgrade guide's `join_algorithm` list. What Loom writes
through either replica (memories with their quantized embeddings, a document's
text-indexed chunks, a lightweight update's patch part and a merge of the chunks) reads
the same on the other: every table of the backup groups holds the same rows on both, a
search through the other finds the document, and a read there returns the patched values.
After ch-1 restarts on ch-2's release the rows are unchanged and `loom upgrade window
--from <ch-1's old release>` keeps the pin. Skips without LOOM_CH_HOST_B, which
`dev/clickhouse_mixed_pair.sh up` exports."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli.upgrade_check import line_of
from server.core.backup_groups import GROUPS, tables_of
from tests.integration._eventually import wait_until
from tests.integration._replica_shapes import ReplicaStack
from tests.integration._required_receipts import AGENT, token
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

pytestmark = [
    pytest.mark.replicated_ch,
    pytest.mark.destructive,
    pytest.mark.lite_differs("a replica pair on two ClickHouse releases; Lite is one node"),
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST_B"),
        reason='needs the mixed pair: eval "$(dev/clickhouse_mixed_pair.sh up)"',
    ),
]

ROOT = Path(__file__).resolve().parents[2]
_BOOT_S = 900.0
_SYNC_S = 120.0
# The table a merge runs on: the text-indexed chunks.
_MERGED = "loom.chunks"
# The tables the writes land in, which the roll must leave as they were.
_WRITTEN = ("loom.memory", "loom.memory_embeddings", "loom.documents", _MERGED)


@dataclass(frozen=True)
class Written:
    org: str
    namespace: str
    uri: str  # the document's


def _version(stack: ReplicaStack, i: int) -> str:
    [(version,)] = stack.query(i, "SELECT version()")
    return str(version)


def _tables(stack: ReplicaStack) -> list[str]:
    """Every table of the backup groups, as `loom.<name>`."""
    existing = [
        f"loom.{name}"
        for (name,) in stack.query(
            0,
            "SELECT name FROM system.tables WHERE database = {db:String}"
            " AND startsWith(engine, 'Replicated') AND endsWith(engine, 'MergeTree')",
            db=stack.database,
        )
    ]
    return [t for group in GROUPS for t in tables_of(group, existing)]


def _digest(stack: ReplicaStack, i: int, table: str) -> tuple[Any, ...]:
    """A table's rows and their hash on replica `i`, once its queue is applied."""
    stack.command(i, f"SYSTEM SYNC REPLICA {table}")
    [row] = stack.query(i, f"SELECT count(), sum(cityHash64(*)) FROM {table}")
    return tuple(row)


def _same_rows(stack: ReplicaStack, tables: list[str]) -> None:
    """Wait until both replicas held the same rows in every table. Both servers keep
    writing, so a table is read on one replica and then at once on the other, and again
    only while the two reads differ."""
    differ: dict[str, list[tuple[Any, ...]]] = {t: [] for t in tables}

    def settled() -> bool:
        for table in list(differ):
            differ[table] = [_digest(stack, i, table) for i in (0, 1)]
            if differ[table][0] == differ[table][1]:
                del differ[table]
        return not differ

    try:
        wait_until(
            settled,
            max_wait=_SYNC_S,
            interval=2.0,
            description="both replicas hold the same rows",
        )
    except AssertionError as e:
        read = {t: rows for t, rows in differ.items() if rows}
        unread = sorted(differ.keys() - read.keys())
        raise AssertionError(f"{e}; tables that differ: {read}; never read: {unread}") from None


def _patch_parts(stack: ReplicaStack, i: int) -> set[str]:
    """The active patch parts of `loom.memory` on replica `i`."""
    return {
        str(name)
        for (name,) in stack.query(
            i,
            "SELECT name FROM system.parts WHERE database = {db:String} AND table = 'memory'"
            " AND active AND startsWith(name, 'patch-')",
            db=stack.database,
        )
    }


def _write(stack: ReplicaStack, i: int, url: str, label: str) -> Written:
    """Through replica `i` and the server `url` on it: memories, a document, a patch part
    on the memories, and a merge of the chunks."""
    org, namespace = unique_org(label), f"team-{uuid.uuid4().hex[:6]}"
    writer = token(org, namespace, f"sa:writer-{uuid.uuid4().hex[:6]}", role="writer")
    word = f"zephyr{uuid.uuid4().hex[:8]}"
    uri = f"https://docs.example.com/{label}/{uuid.uuid4().hex[:8]}"
    headers = {"Authorization": f"Bearer {writer}"}
    at = {"org": org, "namespace": namespace}
    with httpx.Client(base_url=url, headers=headers, timeout=60.0) as c:
        for n in range(3):
            r = c.post(
                "/v1/memory.set",
                json={
                    **at,
                    "agent": AGENT,
                    "memory_key": f"fact/{n}",
                    "value": f"{word} {n}",
                    "labels": [],  # a bot's write declares its derivation
                    "wait_for_verdict": True,
                },
            )
            assert r.status_code == 200, r.text[:300]
        r = c.post(
            "/v1/knowledge.add",
            json={
                **at,
                "source_uri": uri,
                "title": "Rollout notes",
                "content": f"The {word} rollout drains each replica before its restart.",
            },
        )
        assert r.status_code == 200, r.text[:300]
    # Lightweight updates on whatever the pin resets, and no merge on this replica folds
    # the patch away before it is seen.
    before = _patch_parts(stack, i)
    stack.command(i, "SYSTEM STOP MERGES loom.memory")
    try:
        stack.command(
            i,
            "UPDATE loom.memory SET retention_days = 7 WHERE org = {org:String}"
            " SETTINGS enable_lightweight_update = 1",
            org=org,
        )
        assert _patch_parts(stack, i) - before, "the lightweight update wrote no patch part"
    finally:
        stack.command(i, "SYSTEM START MERGES loom.memory")
    stack.command(i, f"OPTIMIZE TABLE {_MERGED} FINAL")
    return Written(org, namespace, uri)


def _read(stack: ReplicaStack, i: int, url: str, w: Written) -> None:
    """Through replica `i` and the server `url` on it: the document is found and the
    memories hold their patched stamp."""
    reader = token(w.org, w.namespace, f"sa:reader-{uuid.uuid4().hex[:6]}")
    with httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {reader}"}, timeout=60.0
    ) as c:
        r = c.post(
            "/v1/knowledge.search",
            json={
                "org": w.org,
                "namespace": w.namespace,
                "query": "rollout drains each replica",
                "namespace_scope": "this",
            },
        )
    assert r.status_code == 200, r.text[:300]
    assert w.uri in {h["source_uri"] for h in r.json()["results"]}
    stamps = stack.query(
        i,
        "SELECT DISTINCT retention_days FROM loom.memory WHERE org = {org:String}"
        " SETTINGS apply_patch_parts = 1",
        org=w.org,
    )
    assert stamps == [(7,)]


def _rows_of(stack: ReplicaStack, i: int, orgs: list[str]) -> dict[str, tuple[Any, ...]]:
    """The written tables' rows of `orgs` and their hash on replica `i`."""
    return {
        table: stack.query(
            i,
            f"SELECT count(), sum(cityHash64(*)) FROM {table} WHERE org IN {{orgs:Array(String)}}",
            orgs=orgs,
        )[0]
        for table in _WRITTEN
    }


@pytest.fixture(scope="module")
def pair(two_replica_shape: ReplicaStack) -> Iterator[tuple[ReplicaStack, str, str]]:
    """The stack, its server on ch-1, and another on ch-2."""
    stack = two_replica_shape
    if line_of(_version(stack, 0)) == line_of(_version(stack, 1)):
        # The floor's minor is the latest release's. The nightly runs with no skip allowed,
        # so this fails it until a later line is released: no roll Loom supports is tested.
        pytest.skip("both replicas run one release line: there is no roll to test")
    env = {**stack.env, "LOOM_CH_PORT": str(stack.ports[1])}
    with loom_server("mixed-b", env, ready_timeout=_BOOT_S) as url_b:
        yield stack, stack.url, url_b


def test_each_replica_reads_what_the_other_release_wrote_and_the_roll_keeps_it(
    pair: tuple[ReplicaStack, str, str],
) -> None:
    """Fails when a part, a text index, a quantized column or a patch part one release
    wrote reads otherwise on the other, or after the roll, or when `loom upgrade window`
    does not keep the pin inside the window."""
    stack, url_a, url_b = pair
    rolled_from = _version(stack, 0)
    tables = _tables(stack)
    assert set(_WRITTEN) <= set(tables)

    from_b = _write(stack, 1, url_b, "mixed-b")
    _same_rows(stack, tables)
    _read(stack, 0, url_a, from_b)

    from_a = _write(stack, 0, url_a, "mixed-a")
    _same_rows(stack, tables)
    _read(stack, 1, url_b, from_a)
    orgs = [from_a.org, from_b.org]
    before = _rows_of(stack, 0, orgs)
    assert all(count for count, _ in before.values()), before

    subprocess.run(
        ["bash", str(ROOT / "dev" / "clickhouse_mixed_pair.sh"), "roll"],
        check=True,
        capture_output=True,
        timeout=300,
    )
    wait_until(lambda: stack.answers(0), max_wait=120, interval=1, description="ch-1 rolled")
    assert _version(stack, 0) == _version(stack, 1)
    _same_rows(stack, tables)
    assert _rows_of(stack, 0, orgs) == before
    _read(stack, 0, url_a, from_b)

    window = subprocess.run(
        [sys.executable, "-m", "server.cli", "upgrade", "window", "--from", rolled_from],
        cwd=ROOT,
        env={**os.environ, **stack.env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert window.returncode == 0, window.stdout + window.stderr[-2000:]
    assert f"keep compatibility = '{line_of(rolled_from)}'" in window.stdout
