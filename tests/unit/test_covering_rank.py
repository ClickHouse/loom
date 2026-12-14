"""How `knowledge.covering` ranks sections: one row per section by its nearest anchor,
rows nearest first, and why the file hook leaves a row out."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain import covering_rank
from server.knowledge.domain.covering_rank import Candidate


def _cand(**over: Any) -> Candidate:
    row: dict[str, Any] = {
        "namespace": "docs",
        "source_uri": "notes/billing.md",
        "section_key": "k1",
        "section_path": ["Billing"],
        "section_sha256": "s" * 64,
        "anchor_key": "a1",
        "channel": "frontmatter",
        "kind": "symbol",
        "declared": "#Invoice.total",
        "path": "src/billing/invoice.py",
        "qualified_name": "billing.invoice.Invoice.total",
        "start_line": 10,
        "end_line": 20,
        "state": "fresh",
        "glob_class": "",
        "glob_rank": 0,
        "tracks": 1,
        "cited_names": [],
    }
    return Candidate.of(row | over)


def test_one_row_per_section_keeps_its_nearest_anchor() -> None:
    """Fails when a section three anchors match yields more than one row, or the row keeps
    a farther anchor than the symbol one."""
    glob = _cand(anchor_key="g", kind="glob", path="src/", glob_class="subtree", glob_rank=200)
    file = _cand(anchor_key="f", kind="file", qualified_name="", cited_names=["Invoice"])
    symbol = _cand(anchor_key="s", channel="automatic")
    other = _cand(section_key="k2", anchor_key="o", kind="file", qualified_name="")
    best = covering_rank.best_per_section([glob, file, symbol, other])
    assert sorted((c.section_key, c.anchor_key, c.rank_class) for c in best) == [
        ("k1", "s", "symbol"),
        ("k2", "o", "file"),
    ]


def test_anchor_order_inside_a_class() -> None:
    """Fails when, between two globs, the shorter literal prefix wins, or between two
    anchors of one kind the less deliberate channel wins."""
    near = _cand(anchor_key="z", kind="glob", path="src/billing/", glob_rank=767)
    far = _cand(anchor_key="a", kind="glob", path="src/", glob_rank=255)
    assert covering_rank.best_per_section([far, near]) == [near]
    inline = _cand(anchor_key="z", channel="inline")
    automatic = _cand(anchor_key="a", channel="automatic")
    frontmatter = _cand(anchor_key="b", channel="frontmatter")
    assert covering_rank.best_per_section([automatic, frontmatter, inline]) == [inline]


def _order(**over: Any) -> tuple[Any, ...]:
    fields: dict[str, Any] = {
        "rank_class": "symbol",
        "glob_rank": 0,
        "marked": False,
        "section_key": "k",
        "title": "T",
        "namespace": "docs",
        "source_uri": "a.md",
        "section_path": ["H"],
        "ordinal": 1,
    }
    return covering_rank.row_order(**(fields | over))


def test_rows_order_symbol_file_glob_then_nearer_globs_then_marked_then_section_then_title() -> (
    None
):
    """Fails when any tier of the order is skipped or swapped: class, glob rank, marked,
    section before document level, title (case-folded), then the address."""
    rows = {
        "symbol": _order(),
        "file marked": _order(rank_class="file", marked=True),
        "file": _order(rank_class="file"),
        "near glob": _order(rank_class="glob", glob_rank=767),
        "far glob marked": _order(rank_class="glob", glob_rank=255, marked=True),
        "far glob": _order(rank_class="glob", glob_rank=255),
        "far glob document": _order(rank_class="glob", glob_rank=255, section_key=""),
    }
    assert sorted(rows, key=lambda k: rows[k]) == list(rows)
    titles = {
        "alpha": _order(title="alpha"),
        "Beta": _order(title="Beta"),
        "beta b.md": _order(title="beta", source_uri="b.md"),
        "beta c.md": _order(title="beta", source_uri="c.md"),
    }
    assert sorted(titles, key=lambda k: titles[k]) == ["alpha", "Beta", "beta b.md", "beta c.md"]
    # the preamble is a section: it comes before the document level
    assert _order(section_key="^", section_path=[]) < _order(section_key="", section_path=[])


def _why(**over: Any) -> str:
    fields: dict[str, Any] = {
        "namespace": "col-other",
        "hook_scope": {"code-acme-app", "team"},
        "own_repository_document": True,
        "repo_path": ".claude/rules/sql.md",
        "client": "",
        "kind": "glob",
        "anchor_path": "",
    }
    return covering_rank.not_in_hook(**(fields | over))


def test_not_in_hook_precedence() -> None:
    """Fails when a reason that holds is answered before one listed above it: a row outside
    the hook scope says so first, then a file the host loads, then a glob with no prefix."""
    assert _why() == "not_taken_up"
    assert _why(namespace="team") == "host_loaded"
    assert _why(namespace="team", repo_path="docs/specs/auth.md") == "glob_without_prefix"
    assert _why(namespace="team", repo_path="docs/a.md", anchor_path="src/") == ""
    assert _why(namespace="team", repo_path="docs/a.md", kind="file") == ""


def test_host_loaded_needs_this_repositorys_document() -> None:
    """Fails when a rules file of another repository, or of none, is left out of the
    hook: only the checkout the session runs in is loaded by the host."""
    assert _why(namespace="team", own_repository_document=False, anchor_path="src/") == ""


@pytest.mark.parametrize(
    ("client", "path", "loaded"),
    [
        ("claude-code", "CLAUDE.md", True),
        ("claude-code", "AGENTS.md", False),
        ("codex", "AGENTS.md", True),
        ("codex", "CLAUDE.md", False),
        ("", "AGENTS.md", True),
        ("", "CLAUDE.local.md", True),
    ],
)
def test_host_loaded_follows_the_client(client: str, path: str, loaded: bool) -> None:
    """Fails when a file one client loads is left out of another client's hook, or an
    unknown client keeps a file either client loads."""
    why = _why(namespace="team", client=client, repo_path=path, kind="file", anchor_path=path)
    assert (why == "host_loaded") is loaded


def test_enclosing_names_nearest_first() -> None:
    """Fails when a containing name is missed (`.` or `::`), the order is not nearest
    first, or more than four are answered."""
    assert covering_rank.enclosing("pkg.Invoice.total") == ["pkg.Invoice", "pkg"]
    assert covering_rank.enclosing("auth::token::verify") == ["auth::token", "auth"]
    assert covering_rank.enclosing("verify") == []
    assert covering_rank.enclosing("a.b.c.d.e.f") == ["a.b.c.d.e", "a.b.c.d", "a.b.c", "a.b"]
