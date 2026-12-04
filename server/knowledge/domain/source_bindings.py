"""ClickHouse predicates that tell worker source rows from native ones."""

from __future__ import annotations

# Inventory and restore must notice a damaged worker row even if only one marker survived.
WORKER_HISTORY = "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"

# Matches a native connected row bound to `{kind:String}`, never a worker row; callers
# add the organization and owner predicates.
NATIVE_ACCOUNT_BINDING = (
    f"credential_mode = 'connected' AND source_kind = {{kind:String}} AND NOT {WORKER_HISTORY}"
)
