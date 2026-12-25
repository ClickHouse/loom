"""The coding-agent plugins' automatic reads (`lib/automatic-reads.mjs`): every op a hook
of the Claude Code plugin, the Codex plugin or the shared code hook posts carries the
`automatic_per_item` setting as `include_per_item`, but the rendered blocks and the ops
that answer no content. The lists the transport reads are checked here against the
server's census of content ops and against every op the hook sources post."""

from __future__ import annotations

import re
from pathlib import Path

from server.operations.content import CENSUS, CensusClass
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.session_content_senders import javascript_sites

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("claude-code-plugin", "codex-plugin", "code-hook")
LISTS = ROOT / "integrations" / "claude-code-plugin" / "lib" / "automatic-reads.mjs"


def _listed(name: str) -> set[str]:
    """The op names of the `new Set([...])` that `lib/automatic-reads.mjs` exports as `name`."""
    text = LISTS.read_text(encoding="utf-8")
    match = re.search(rf"export const {name} = new Set\(\[(.*?)\]\);", text, re.S)
    assert match, f"{name} is not a Set literal in {LISTS.name}"
    return set(re.findall(r'"([a-z_.]+)"', match.group(1)))


def _posted() -> dict[str, set[str]]:
    """Each op a hook or library source of the three packages posts by name, with the
    files that post it."""
    posted: dict[str, set[str]] = {}
    for package in PACKAGES:
        for part in ("hooks", "lib"):
            for path in sorted((ROOT / "integrations" / package / part).rglob("*.mjs")):
                rel = path.relative_to(ROOT).as_posix()
                for site in javascript_sites(path.read_text(encoding="utf-8"), rel):
                    if site.op != "<dynamic>":
                        posted.setdefault(site.op, set()).add(rel)
    return posted


def test_the_rendered_blocks_are_the_census_rendered_ops() -> None:
    rendered = {op for op, cls in CENSUS.items() if cls is CensusClass.RENDERED}
    assert _listed("RENDERED_BLOCKS") == rendered


def test_an_op_listed_without_the_field_answers_no_content() -> None:
    no_field = _listed("NO_FIELD")
    assert sorted(no_field - set(OPERATIONS_BY_NAME)) == [], "NO_FIELD names ops the server lacks"
    assert sorted(no_field & set(CENSUS)) == [], (
        "a content op takes include_per_item: an automatic read of it must carry the setting"
    )


def test_every_op_a_hook_posts_is_classified() -> None:
    posted = _posted()
    assert {"context.pack", "memory.for_file", "session.brief_list", "memory.list"} <= set(posted)
    no_field = _listed("NO_FIELD")
    unclassified = {
        op: sorted(files) for op, files in posted.items() if op not in CENSUS and op not in no_field
    }
    assert unclassified == {}, (
        "Ops the hooks post that are neither content ops (which carry include_per_item) nor "
        "listed in NO_FIELD of integrations/claude-code-plugin/lib/automatic-reads.mjs"
    )


def test_every_content_op_a_hook_posts_carries_the_setting() -> None:
    no_field, rendered = _listed("NO_FIELD"), _listed("RENDERED_BLOCKS")
    reads = {op for op in _posted() if op in CENSUS}
    assert sorted(reads & no_field) == []
    assert reads - rendered, "the hooks post content reads"
    assert {op for op in reads if CENSUS[op] is CensusClass.RENDERED} <= rendered
