"""docs/guides/identifier-search.md against the script both clients give: the guide's
loop is `loom.erasure.search_commands` for its forms, byte for byte, so it carries the
same paging arguments (`next_cursor` for namespace.list and knowledge.grep, `offset`
advanced by `rows_read` until `truncated` is false for memory.list)."""

from __future__ import annotations

import re
from pathlib import Path

from loom.erasure import search_commands

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "guides" / "identifier-search.md"


def test_the_guides_loop_is_the_script_the_clients_give() -> None:
    """Fails when the script changes and the guide still shows the old loop, or the
    guide's loop drops an argument the script sends."""
    blocks = re.findall(r"```sh\n(.*?)```", GUIDE.read_text(encoding="utf-8"), re.DOTALL)
    assert blocks == [search_commands(["ana@acme.com", "Ana Ruiz"])]
