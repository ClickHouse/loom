"""Every read that shows a code link's state shows it with the marks cleared that a "still
true" answered.

A module that shows a memory's code takes its links from `code_link_reads.standing` (or
`code_change.standing`); one that follows places takes the stored rows. The state is a
plain field of both, so only this census tells a new reader that skips the clearing."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

_MEMORY = Path(__file__).resolve().parents[2] / "server" / "memory"

# The functions that read a link's state after `standing`, by module.
_AFTER_STANDING = {
    "code_grounding": {"_annotate_stale_code_memories"},
    "code_link_reads": {"annotate_hits", "_hidden", "guidance_link_state", "served_link"},
    "code_plane_reads": {"_as_trunk_has_it", "_lesson_state"},
    "code_state": {"_states"},
    "for_file": {"_read_own", "_rows_for"},
    "path_lessons": {"_source_lesson"},
}
# Those that read the state as stored: the link pass, what plans a rename or lists the
# links still to make, and a filter of the links made at all.
_STORED = {
    "code_link_policy": {"_followed", "_revise", "apply_policies"},
    "code_link_recheck": {"_edited", "_write_covered"},
    "code_link_rehash": {"_file_rehashed", "_owes", "_rehashed"},
    "code_links": {"_built_at"},
    "code_plane_reads": {"lessons_for_symbol"},
    "code_renames": {"_relinked", "planned", "revise"},
    "code_unlinked": {"unlinked"},
}
# The heads a decision's review records are projected on: no link is read for them.
_NO_LINKS = {"decision_reviews"}


def _state_reads(tree: ast.Module) -> Iterator[str]:
    """The top-level definition around each `x["state"]` read or `x.get("state")`."""
    for top in tree.body:
        for node in ast.walk(top):
            match node:
                case (
                    ast.Subscript(slice=ast.Constant(value="state"), ctx=ast.Load())
                    | ast.Call(
                        func=ast.Attribute(attr="get"), args=[ast.Constant(value="state"), *_]
                    )
                ):
                    yield getattr(top, "name", "<module>")


def test_each_reader_of_a_link_state_is_listed() -> None:
    """A new entry goes under `_AFTER_STANDING` once its links come from `standing`."""
    found: dict[str, set[str]] = {}
    for path in (_MEMORY / "app").rglob("*.py"):
        source = path.read_text()
        if any(name in source for name in ("code_link_reads", "code_links", "code_change")):
            if reads := set(_state_reads(ast.parse(source))):
                found[path.stem] = reads
    listed = {
        name: _AFTER_STANDING.get(name, set()) | _STORED.get(name, set())
        for name in _AFTER_STANDING.keys() | _STORED.keys()
    }
    assert found == listed


def test_each_statement_that_reads_an_attestation_reads_the_last_confirmation() -> None:
    """A head read without `confirmed_at` shows the marks a "still true" cleared."""
    short, seen = [], 0
    for path in _MEMORY.rglob("*.py"):
        if path.stem in _NO_LINKS:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.JoinedStr | ast.Constant):
                text = ast.unparse(node)
                if all(word in text for word in ("SELECT", "verified_sha256", "verified_at")):
                    seen += 1
                    if "confirmed_at" not in text:
                        short.append(f"{path.stem}:{node.lineno}")
    assert seen and short == []
