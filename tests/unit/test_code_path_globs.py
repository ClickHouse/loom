"""A branch's `embed_exclude` globs as one RE2 expression read as the ingest reads them."""

from __future__ import annotations

import re

import pytest

from server.code.app.index.denylist import _pattern_hits
from server.code.domain.index.path_globs import embed_exclude_re2

PATTERNS = [
    "test_*.py",
    "tests/",
    "*.md",
    "docs/*",
    "src/*/gen_?.go",
    "[!a]*.txt",
    "pkg/[ab]c.py",
    "*_test.go",
    "vendor/",
    "a+b(c).py",
    "x[",
    "?",
    "[]]x",
]
PATHS = [
    "test_a.py",
    "pkg/test_a.py",
    "pkg/sub/test_b.py",
    "tests/x.py",
    "a/tests/x.py",
    "atests/x.py",
    "README.md",
    "docs/a/b.md",
    "docs/x",
    "src/a/gen_1.go",
    "src/a/b/gen_1.go",
    "b.txt",
    "a.txt",
    "d/a.txt",
    "d/b.txt",
    "pkg/ac.py",
    "pkg/cc.py",
    "x/y_test.go",
    "lib/vendor/z.c",
    "a+b(c).py",
    "q/a+b(c).py",
    "x[",
    "y",
    "d/y",
    "]x",
    "test_a.pyc",
]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_the_expression_names_the_paths_the_ingest_excludes(pattern: str) -> None:
    rule = re.compile(embed_exclude_re2([pattern]))
    for path in PATHS:
        assert bool(rule.search(path)) == _pattern_hits(path, pattern), (pattern, path)


def test_several_globs_are_one_expression_and_none_is_empty() -> None:
    rule = re.compile(embed_exclude_re2(["tests/", "*.md"]))
    assert rule.search("a/tests/x.py") and rule.search("README.md")
    assert not rule.search("src/a.py")
    assert embed_exclude_re2([]) == ""
