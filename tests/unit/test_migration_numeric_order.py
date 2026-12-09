"""Migration files run in numeric-prefix order, not lexicographic order:
`1030_x.sql` follows `950_y.sql`."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, ROUTER_MIGRATIONS_DIR
from server.core.schema.journal import (
    migration_number,
    migration_order,
    sorted_migrations,
    through_target,
)

# The ClickHouse journal's older numbers have gaps; it numbers without one from here on.
CLICKHOUSE_GAP_FREE_FROM = 148


def test_four_digit_prefix_sorts_after_three_digit() -> None:
    files = [
        Path("1030_namespace_retrieval_defaults.sql"),
        Path("220_a.sql"),
        Path("950_b.sql"),
        Path("1000_c.sql"),
    ]
    assert [p.name for p in sorted_migrations(files)] == [
        "220_a.sql",
        "950_b.sql",
        "1000_c.sql",
        "1030_namespace_retrieval_defaults.sql",
    ]


def test_same_prefix_falls_back_to_name() -> None:
    files = [Path("300_b.sql"), Path("300_a.sql")]
    assert [p.name for p in sorted_migrations(files)] == ["300_a.sql", "300_b.sql"]


def test_unprefixed_file_sorts_last() -> None:
    assert migration_order(Path("zzz.sql"))[0] > migration_order(Path("999_x.sql"))[0]


def test_tree_order_is_monotonic() -> None:
    tree = sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
    nums = [migration_order(p)[0] for p in tree]
    assert nums == sorted(nums)


def test_target_compares_numbers_not_names() -> None:
    files = sorted_migrations(
        [Path("990_a.sql"), Path("1000_b.sql"), Path("1030_c.sql"), Path("014_d.sql")]
    )
    assert [p.name for p in through_target(files, 1000)] == ["014_d.sql", "990_a.sql", "1000_b.sql"]
    assert [p.name for p in through_target(files, 14)] == ["014_d.sql"]
    assert through_target([Path("zzz.sql")], 10**6) == []


def test_migration_numbers_are_unique() -> None:
    """Numbers are claimed, not shared: two files with one number apply in the
    lexical order of their suffix, which is not the order anyone intended."""
    by_number: dict[str, set[str]] = defaultdict(set)
    for p in (Path(__file__).resolve().parents[2] / "schemas" / "migrations").glob("*.sql"):
        m = re.match(r"^(\d{3,4})_", p.name)
        assert m, f"migration without a 3- or 4-digit prefix: {p.name}"
        by_number[m.group(1)].add(p.name)
    dups = {n: sorted(fs) for n, fs in by_number.items() if len(fs) > 1}
    assert not dups, (
        f"duplicate migration numbers: {dups} — take the number after origin/main's last; "
        "of two open pull requests with one number, the one that merges second renumbers"
    )


def test_journals_number_without_gaps() -> None:
    """A file that later fills a gap sits below the last file of a build that lacks it:
    pg_migrate.plan refuses that build's boot, and a ClickHouse database that already
    ran the higher file runs the lower one after it, unlike a fresh install."""
    journals = {
        PG_MIGRATIONS_DIR: 1,
        ROUTER_MIGRATIONS_DIR: 1,
        MIGRATIONS_DIR: CLICKHOUSE_GAP_FREE_FROM,
    }
    for directory, first in journals.items():
        numbers = [migration_number(p.name) for p in sorted_migrations(directory.glob("*.sql"))]
        held = [n for n in numbers if n is None or n >= first]
        assert held == list(range(first, first + len(held))), (
            f"{directory.name} numbers {held}: take the number after origin/main's last; "
            "of two open pull requests with one number, the one that merges second renumbers"
        )
