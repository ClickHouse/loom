"""ClickHouse predicates that tell worker source rows from native ones."""

from __future__ import annotations

# Inventory and restore must notice a damaged worker row even if only one marker survived.
WORKER_HISTORY = "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"

# Matches a native connected row bound to `{kind:String}`, never a worker row; callers
# add the organization and owner predicates.
NATIVE_ACCOUNT_BINDING = (
    f"credential_mode = 'connected' AND source_kind = {{kind:String}} AND NOT {WORKER_HISTORY}"
)


def worker_owner_rows(before: int | None) -> str:
    """Matches every raw worker row one `(org, owner_subject)` owns, bound to
    `{org:String}` and `{owner:String}`, in any namespace; with `before` (unix seconds,
    bound to `{before:Int64}`), only registrations made earlier. A registration's
    `created_at` is carried to each of its versions, so its later rewrites match too."""
    registered = "" if before is None else " AND toUnixTimestamp(created_at) < {before:Int64}"
    owner = "org = {org:String} AND owner_subject = {owner:String}"
    return f"{owner} AND {WORKER_HISTORY}{registered}"
