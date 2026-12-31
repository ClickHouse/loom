"""The statement of `docs/architecture/copy-rules.md` that counts the copies a person
removed, run as the page holds it on clickhouse-local over seeded history rows: a label's
move of a key between a destination and its derived shadow is not a removal, and both
names count under the destination's.

Skips without the `clickhouse` binary (tests/unit/clickhouse_local.py).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.core.naming import shadow_of
from server.memory.domain.labels import SUPERSEDED_TRACE
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

_PAGE = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "copy-rules.md"
_HEADING = "## Counting copies a person removed\n"
_TEAM = "team"


def _statement() -> str:
    """The one `sql` block of the page's section, without its trailing newline."""
    section = _PAGE.read_text().split(_HEADING, 1)[1].split("\n## ", 1)[0]
    (sql,) = re.findall(r"```sql\n(.*?)```", section, re.S)
    return str(sql).strip()


def _version(namespace: str, key: str, version: int, second: int, trace: str, *, gone: bool) -> str:
    """One history row of a copy: `second` past a fixed minute is its `updated_at`, and
    of its tombstone too when `gone`."""
    at = f"toDateTime('2026-01-01 00:00:00') + {second}"
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, value, version, updated_at, source_trace, tombstoned_at,"
        " cross_promoted_from_memory_id)"
        f" SELECT 'acme', '{namespace}', '-', '-', '-', '{key}', generateUUIDv4(), 'v',"
        f" {version}, {at}, '{trace}', {at if gone else 'NULL'}, generateUUIDv4()"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_label_supersede_is_no_removal_and_the_shadow_counts_under_its_destination() -> None:
    """Fails when the tombstone a labelled copy leaves on the key's version under the other
    name is counted as a person's removal, or when the shadow is a namespace row of its
    own. A person's delete, which blanks the trace, still counts under either name."""
    shadow = shadow_of(_TEAM)
    seed = [
        ddl("memory_versions"),
        # A rule's copy moved into the shadow by a later labelled copy of the same key.
        _version(_TEAM, "moved", 1, 0, "copy_rule:r@1", gone=False),
        _version(shadow, "moved", 1, 4, "copy_rule:r@1", gone=False),
        _version(_TEAM, "moved", 2, 5, SUPERSEDED_TRACE, gone=True),
        # A rule's copy a person deleted from the destination.
        _version(_TEAM, "deleted", 1, 0, "copy_rule:r@1", gone=False),
        _version(_TEAM, "deleted", 2, 9, "", gone=True),
        # A hand copy a person deleted from the shadow.
        _version(shadow, "hand", 1, 0, "", gone=False),
        _version(shadow, "hand", 2, 9, "", gone=True),
    ]
    rows = run(seed, _statement(), {"org": "acme"})
    counts = [
        (
            r["namespace"],
            *(int(r[c]) for c in ("live_copies", "removed_copies", "removed_rule_copies")),
        )
        for r in rows
    ]
    assert counts == [(_TEAM, 1, 2, 1)]
