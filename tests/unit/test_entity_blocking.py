"""Two names the resolver may join share a blocking key, so a new name finds its
candidates by key."""

from __future__ import annotations

import random

import pytest

from server.memory.app.entity_resolution import _MIN_FUZZY_SCORE, entity_similarity
from server.memory.domain.entity_blocking import (
    matched,
    name_keys,
    prefix_range,
    query_keys,
    token_keys,
)
from server.memory.domain.graph_quality import canonical_entity_text, identifier_kind


def _found(new: str, stored: str) -> bool:
    filed = [(k.kind, k.key, k.clen, stored) for k in name_keys(stored)]
    return stored in matched(query_keys(new), filed)


# A change to these keys changes which stored names a new name can join: the names keyed
# before it must be keyed again.
@pytest.mark.parametrize(
    ("name", "keys"),
    [
        ("go", [("c", "go", 2), ("w", "go", 2)]),
        (
            "northwind ai",
            [
                ("c", "northwindai", 12),
                ("p", "north", 11),
                ("s", "indai", 11),
                ("q", "north", 12),
                ("r", "nd ai", 12),
                ("w", "northwind ai", 12),
                ("t", "northwind", 12),
                ("t", "ai", 12),
            ],
        ),
        (
            "src/app/x.py",
            [
                ("c", "srcappxpy", 12),
                ("i", "file:src/app/x.py", 12),
                ("x", "app/x.py", 12),
                ("w", "src/app/x.py", 12),
                ("t", "src", 12),
                ("t", "app", 12),
                ("t", "x", 12),
                ("t", "py", 12),
            ],
        ),
        (
            "paymentserror",
            [
                ("c", "paymentserror", 13),
                ("i", "error:paymentserror", 13),
                ("e", "paymentserror", 13),
                ("w", "paymentserror", 13),
            ],
        ),
    ],
)
def test_name_keys(name: str, keys: list[tuple[str, str, int]]) -> None:
    assert [tuple(k) for k in name_keys(name)] == keys


def _one_edit(rng: random.Random, name: str) -> str:
    at = rng.randrange(len(name) + 1)
    letter = rng.choice("abcdefghijklmnopqrstuvwxyz ")
    match rng.randrange(3):
        case 0:
            return name[:at] + letter + name[at:]
        case 1:
            return name[: max(at - 1, 0)] + name[at:]
        case _:
            return name[: max(at - 1, 0)] + letter + name[at:]


def test_every_one_edit_pair_the_fuzzy_gate_passes_shares_a_key() -> None:
    rng = random.Random(3513)
    passed = 0
    for _ in range(20_000):
        stored = "".join(rng.choices("abcdefghijklmnopqrstuvwxyz  -", k=rng.randrange(8, 41)))
        new = _one_edit(rng, stored)
        # Both canonical as drawn: canonicalizing can take more than one character away.
        if canonical_entity_text(stored) != stored or canonical_entity_text(new) != new:
            continue
        if new == stored or identifier_kind(stored) or identifier_kind(new):
            continue
        if entity_similarity(new, stored) >= _MIN_FUZZY_SCORE:
            passed += 1
            assert _found(new, stored), (new, stored)
            assert _found(stored, new), (stored, new)
    assert passed > 1000


@pytest.mark.parametrize(
    ("new", "stored"),
    [
        ("Northwind AI", "northwind-ai"),  # one compact form
        ("server/x.py:9", "a/server/x.py"),  # a line of the file under a diff prefix
        ("a/server/x.py", "server/x.py"),  # the file under a diff prefix finds it
        ("components/x.tsx", "src/components/x.tsx"),  # the file under a longer root
        ("src/components/x.tsx", "components/x.tsx"),  # the longer root finds the shorter
        ("src/app/utils", "app/utils"),  # a shorter root that is no file, by its name
        ("src/app/x.py:470", "src/app/x.py"),  # a line of the file
        ("payments-error", "paymentserror"),  # error names apart only in separators
        ("server/memory/app/entity_resolution.py", "server/memory/app/entity_res"),  # a cut
    ],
)
def test_a_new_name_finds_another_spelling_of_itself(new: str, stored: str) -> None:
    assert _found(canonical_entity_text(new), canonical_entity_text(stored))


def test_a_cut_file_name_reads_the_longer_files_by_range() -> None:
    assert prefix_range("server/memory/app/entity_res") == "file:server/memory/app/entity_res"
    assert prefix_range("a/src/app/entity_res") == "file:src/app/entity_res"
    # A whole file name, a name with no path and a URL continue no file.
    assert prefix_range("src/app/x.py") is None
    assert prefix_range("billing") is None
    assert prefix_range("https://example.com/docs") is None


def test_token_keys_are_the_name_then_each_part() -> None:
    assert token_keys("src/app/x.py") == ["src/app/x.py", "src", "app", "x", "py"]
    assert token_keys("billing") == ["billing"]
