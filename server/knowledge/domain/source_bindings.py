"""ClickHouse predicates for native source account bindings."""

from __future__ import annotations

# Inventory and restore must notice a damaged worker row even if only one marker survived.
WORKER_HISTORY = "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"


def source_account_match(kind: str) -> tuple[str, str]:
    """Match an exact native owner binding, never a worker row; callers supply the
    organization and owner predicates."""
    return (
        f"credential_mode = 'connected' AND source_kind = {{kind:String}} AND NOT {WORKER_HISTORY}",
        kind,
    )
