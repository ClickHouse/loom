"""ClickHouse predicates that tell worker source rows from native ones."""

from __future__ import annotations

# Inventory and restore must notice a damaged worker row even if only one marker survived.
WORKER_HISTORY = "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"

# An exact native owner binding (`{kind:String}` the native kind), never a worker row;
# callers supply the organization and owner predicates.
NATIVE_ACCOUNT_BINDING = (
    f"credential_mode = 'connected' AND source_kind = {{kind:String}} AND NOT {WORKER_HISTORY}"
)
