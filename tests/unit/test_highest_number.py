"""The highest number a container rule reads from the stored addresses under one prefix,
run on clickhouse-local against schema.sql. A defect these fail on: a number compared as
text (9 above 10), an address of another prefix, namespace or org counted, a mirrored
copy's source suffix, or one of two, read as part of its number, and a prefix with no
document answered as zero rather than none."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from server.knowledge.domain import extraction
from server.knowledge.store import documents as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

PATTERN = r"^https://tracker\.example\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$"
PREFIX = "https://tracker.example.com/OPS/"
MIRRORED = "#11111111-2222-4333-8444-000000000001"
AGAIN = "#11111111-2222-4333-8444-000000000002"


def _seed(ch: KeptCH, rows: list[tuple[str, str, str]]) -> None:
    for org, namespace, uri in rows:
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version) "
                "VALUES ({org:String}, {ns:String}, {uri:String}, 't', [], 1)",
                {"org": org, "ns": namespace, "uri": uri},
            )
        )


def test_the_highest_number_under_a_prefix_is_compared_as_a_number(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("documents"))
    _seed(
        ch,
        [
            ("acme", "eng", f"{PREFIX}9"),
            ("acme", "eng", f"{PREFIX}10"),
            ("acme", "eng", f"{PREFIX}12{MIRRORED}"),
            ("acme", "eng", f"{PREFIX}14{MIRRORED}{AGAIN}"),
            ("acme", "eng", f"{PREFIX}notes"),
            ("acme", "eng", "https://tracker.example.com/ENG/900"),
            ("acme", "ops", f"{PREFIX}800"),
            ("other", "eng", f"{PREFIX}700"),
        ],
    )
    group = extraction.container_of(PATTERN, "https://tracker.example.com/{project}/")
    got = asyncio.run(
        store.highest_number("acme", "eng", PREFIX, PATTERN, group.number_group, ch=ch)
    )
    assert got == 14
    none = asyncio.run(
        store.highest_number(
            "acme", "eng", "https://tracker.example.com/NEW/", PATTERN, group.number_group, ch=ch
        )
    )
    assert none is None
