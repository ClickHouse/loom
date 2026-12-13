"""`code.read` with `prefix` and `count_only`: the scope's estimated tokens per child
directory, costed as a bundle costs a whole file, and whether it fits whole."""

from __future__ import annotations

import itertools
import math
import re
from pathlib import PurePosixPath

import pytest

from server.code.domain import bundle, units
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.units import CHARS_PER_TOKEN, rate_table
from tests.unit.test_code_read_bundle import World, install

NAMES = [
    "a.py",
    "A.PY",
    "Makefile",
    ".bashrc",
    ".env.local",
    "archive.tar.gz",
    "file.",
    "...",
    "..a",
    "a..b",
    "x.YAML",
    "y.yml",
    "q.sql",
    "run.sh",
    "notes.md",
    "data.json",
    "lib.rs",
    "main.go",
    "weird.p y",
    "ünïcode.py",
    "名前.ts",
    "trailing.dots..",
    "no_ext",
    "dir.d/file",
    "dir.d/file.py",
    ".hidden/.x",
    ".hidden/x.sql",
    "a/b/c/d.e.f.sh",
    "tab\t.py",
    "new\nline.md",
]


def test_the_rate_table_is_the_extension_map() -> None:
    exts, rates = rate_table()
    assert exts == sorted(units._KIND_BY_EXT)
    assert dict(zip(exts, rates, strict=True)) == {
        ext: CHARS_PER_TOKEN[kind] for ext, kind in units._KIND_BY_EXT.items()
    }


@pytest.mark.parametrize("name", NAMES)
def test_the_extension_pattern_reads_what_kind_of_path_reads(name: str) -> None:
    for path in (name, f"src/pkg/{name}"):
        found = re.search(bundle.EXT_RE, path)
        assert (found.group(1) if found else "") == PurePosixPath(path).suffix.lstrip(".")


def _sql_cost(path: str, size_bytes: int) -> int:
    """`prefix_token_counts`'s per-file formula, step by step, with its parameters."""
    exts, rates = rate_table()
    found = re.search(bundle.EXT_RE, path)
    ext = (found.group(1) if found else "").lower()
    rate = dict(zip(exts, rates, strict=True)).get(ext, CHARS_PER_TOKEN["default"])
    return math.ceil(size_bytes * bundle.ESCAPE / rate) + (len(path) + bundle.HEADER_CHARS) // 4 + 1


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("size", [0, 1, 37, 4_096, 1_000_003])
def test_a_files_estimate_is_the_statements_formula(name: str, size: int) -> None:
    path = f"src/{name}"
    assert bundle.file_cost_estimate(path, size) == _sql_cost(path, size)


def _scope(world: World, children: int, files_each: int, size: int, root: str = "s/") -> None:
    for c in range(children):
        for i in range(files_each):
            world.add(f"{root}c{c:03}/f{i}.py", "x" * (size - 1) + "\n")
    world.add(f"{root}top.py", "x = 1\n")
    world.add(f"{root}expected.txt", "out\n", lang=REFERENCE_LANG)


def test_counts_sum_the_scope_by_child(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _scope(world, 3, 4, 500)
    env = install(monkeypatch, world)
    out = env.call(prefix="s/", count_only=True)
    assert out.bundle is None and out.counts is not None
    counts = out.counts
    assert counts.files == 13
    each = bundle.file_cost_estimate("s/c000/f0.py", 500)
    top = bundle.file_cost_estimate("s/top.py", 6)
    assert counts.total_tokens == 12 * each + top
    assert [(c.dir, c.files) for c in counts.children] == [
        ("s/c000/", 4),
        ("s/c001/", 4),
        ("s/c002/", 4),
        ("s/", 1),
    ]
    assert counts.children_more == 0 and counts.budget == 16_000 and counts.fits
    assert env.traces[-1]["route"] == "prefix_count"


def test_children_past_the_reply_are_counted_in_children_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    for c in range(250):
        world.add(f"r/{'d' * 180}{c:03}/f.py", "x = 1\n")
    env = install(monkeypatch, world)
    out = env.call(mcp=True, prefix="r/", count_only=True)
    assert out.counts is not None
    shown = len(out.counts.children)
    assert shown <= bundle.CHILDREN_MAX
    assert out.counts.children_more == 250 - shown > 0


def test_fits_says_whether_the_bundle_is_every_file_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for size, fits in ((2_000, True), (9_000, False)):
        world = World()
        _scope(world, 2, 3, size)
        env = install(monkeypatch, world)
        counts = env.call(prefix="s/", count_only=True, token_budget=12_000).counts
        assert counts is not None and counts.fits is fits
        out = env.call(prefix="s/", token_budget=12_000)
        assert out.bundle is not None
        whole = all(f.mode == "full" for f in out.bundle.files) and not out.bundle.left_out_count
        assert whole is fits


def test_a_count_is_cached_apart_from_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _scope(world, 1, 1, 100)
    env = install(monkeypatch, world)
    env.call(prefix="s/", count_only=True)
    env.call(prefix="s/", count_only=True)
    assert env.traces[-1]["args"]["cached"] is True
    out = env.call(prefix="s/")
    assert out.bundle is not None and out.counts is None


@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize(
    ("root", "sizes"),
    [
        ("s/", range(1_200, 2_400, 23)),
        # A summary of every file whole longer than SUMMARY_PLAN_CHARS: the reserve both
        # sides take grows with it. A step of 3 bytes is under a token a file.
        ("p" * 497 + "/", range(400, 1_900, 3)),
    ],
)
def test_fits_agrees_with_the_bundle_at_the_edge(
    monkeypatch: pytest.MonkeyPatch, mcp: bool, root: str, sizes: range
) -> None:
    # The files are lines of ASCII "x", which escape within the estimate's 1.08.
    answers = set()
    for size in sizes:
        world = World()
        _scope(world, 2, 3, size, root)
        env = install(monkeypatch, world)
        counts = env.call(mcp=mcp, prefix=root, count_only=True, token_budget=4_000).counts
        out = env.call(mcp=mcp, prefix=root, token_budget=4_000)
        assert counts is not None and out.bundle is not None
        whole = all(f.mode == "full" for f in out.bundle.files) and not out.bundle.left_out_count
        assert whole is counts.fits, size
        answers.add(whole)
    assert answers == {True, False}


def test_a_scope_past_2000_files_never_fits(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    # Empty files with three-character names: 31 tokens each, 2,001 within 64,000.
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for a, b, c in itertools.islice(itertools.product(alphabet, repeat=3), 2_001):
        world.add(f"{a}{b}{c}", "")
    env = install(monkeypatch, world)
    counts = env.call(prefix="", count_only=True, token_budget=64_000).counts
    assert counts is not None and counts.files == 2_001
    assert counts.total_tokens < 63_000 and counts.fits is False
    out = env.call(prefix="", token_budget=64_000)
    assert out.bundle is not None and out.bundle.files == []
