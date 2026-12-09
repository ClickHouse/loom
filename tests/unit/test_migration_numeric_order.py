"""Migration files run in numeric-prefix order, not lexicographic order:
`1030_x.sql` follows `950_y.sql`."""

from __future__ import annotations

from pathlib import Path

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, ROUTER_MIGRATIONS_DIR
from server.core.schema.journal import (
    migration_number,
    migration_order,
    sorted_migrations,
    through_target,
)

# The free numbers in the ClickHouse journal's older files. Nothing takes them; a baseline
# squash that removes files adds their numbers here.
CLICKHOUSE_OLD_GAPS = {
    1,
    *range(3, 16),
    *range(46, 54),
    74,
    75,
    116,
    125,
    126,
    127,
    129,
    131,
    136,
    143,
    145,
    146,
    147,
}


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


def test_journals_number_without_gaps() -> None:
    """A file that later takes a free number sits below the last file of a build that
    lacks it: pg_migrate.plan refuses that build's boot, and a ClickHouse database that
    already ran the higher files runs it after them, unlike a fresh install. Two files
    with one number apply in the lexical order of their suffixes, which nobody intended."""
    journals = {
        PG_MIGRATIONS_DIR: {0},
        ROUTER_MIGRATIONS_DIR: {0},
        MIGRATIONS_DIR: CLICKHOUSE_OLD_GAPS,
    }
    for directory, old_gaps in journals.items():
        numbers = []
        for p in directory.glob("*.sql"):
            n = migration_number(p.name)
            assert n is not None, f"migration without a number prefix: {p.name}"
            numbers.append(n)
        repeated = sorted({n for n in numbers if numbers.count(n) > 1})
        gaps = set(range(max(numbers))) - set(numbers)
        assert not repeated and gaps == old_gaps, (
            f"{directory.name} repeats {repeated}, leaves free {sorted(gaps - old_gaps)}, "
            f"fills {sorted(old_gaps - gaps)}: take the number after origin/main's last; "
            "of two open pull requests with one number, the one that merges second renumbers"
        )
