"""A symbol no index holds: the 404 of the graph ops, and the names near it."""

from __future__ import annotations

from server.code.app.symbol.resolve import near_misses
from server.code.store.index import CodeRepo
from server.core.errors import NotFoundError
from server.observability import degradations

NEAR_NAMES = 5
# not a setting: the rows read to answer `NEAR_NAMES` names; overloads share a name, so
# more rows are read than names are answered
_NEAR_ROWS = 25


class SymbolNotFoundError(NotFoundError):
    """404 — a name or a symbol id that resolves to no definition of (org, namespace).
    What was asked for stays on the error and out of its body: MCP answers it with the
    names near it, HTTP with the 404 alone. `detail` follows the name in the message."""

    def __init__(
        self, org: str, namespace: str, *, name: str = "", symbol_id: str = "", detail: str = ""
    ) -> None:
        super().__init__(f"symbol not found: {name or symbol_id}{detail}")
        self.org = org
        self.namespace = namespace
        self.name = name
        self.symbol_id = symbol_id
        self.detail = detail


async def near_names(org: str, namespace: str, name: str) -> list[str]:
    """The qualified names near `name`, at most `NEAR_NAMES`. None, and no read, for a
    blank name, which every row of the namespace would match; none where the read fails,
    since the answer stands without them."""
    if not (name := name.strip()):
        return []
    try:
        near = await near_misses(CodeRepo(), org, namespace, name, fallback=name, limit=_NEAR_ROWS)
    except Exception as e:  # noqa: BLE001 — a failed suggestion must not fail the answer
        degradations.partial("code_index", "near_names_unread", e)
        return []
    return list(dict.fromkeys(row["qualified_name"] for row in near))[:NEAR_NAMES]
