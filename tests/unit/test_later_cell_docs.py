"""The pages and messages about a later cell's attach say what the build does: a later
cell attaches once the first serves, the routers go first, and the capacity step for the
first cell is a limit with headroom, never a close (docs/architecture/cells.md, "A later
cell's attach")."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Every page and module that described a later cell as never attached.
_NAMED = (
    "docs/architecture/cells.md",
    "docs/operations/cell-administration.md",
    "docs/operations/cell-update.md",
    "docs/operations/cell-attach.md",
    "server/cli/cell_attach.py",
    "server/cli/cell_each_http.py",
    "server/cli/cell_update_run.py",
    "server/router/cell_admin.py",
    "server/router/directory.py",
    "server/router/app.py",
)


def _text(path: str) -> str:
    return re.sub(r"\s+", " ", (ROOT / path).read_text())


def test_no_page_or_message_says_a_later_cell_is_never_attached() -> None:
    old = re.compile(
        r"stays `?attaching`?|attaches the first cell only|no later cell is attached"
        r"|later cell is not attached|no attach places|stays prepared",
        re.IGNORECASE,
    )
    found = {path: old.findall(_text(path)) for path in _NAMED}
    assert {path: hits for path, hits in found.items() if hits} == {}


def test_the_pages_say_to_attach_a_later_cell_after_every_router_replica() -> None:
    attach = _text("docs/operations/cell-attach.md")
    assert "Every `loom router serve` replica runs the release that attaches a later cell" in (
        attach
    )
    rolling = _text("docs/architecture/cells.md").split("## Rolling upgrades", 1)[1]
    rolling = rolling.split("\n## ", 1)[0]
    assert "attach a later cell only once every `loom router serve` replica" in rolling


def test_the_first_cell_is_limited_with_headroom_and_clickhouse_only_names_its_limit() -> None:
    budget = _text("docs/operations/postgres.md")
    assert "never close it: limit it with headroom" in budget
    capacity = _text("docs/architecture/failure-and-recovery.md")
    assert "limited with headroom, never closed" in capacity
    assert (
        "the move to the Postgres authority, which lands with `loom authority migrate "
        "--apply`, not available in this build" in capacity
    )
    status = _text("docs/architecture/authority-migration.md")
    assert "| `--apply` (freeze, fence, delta, switch) and `--abort` | no |" in re.sub(
        r" {2,}", " ", status
    )
