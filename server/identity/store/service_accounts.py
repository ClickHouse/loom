"""Service-account queries owned by the identity store."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client


async def has_live_capture_credentials(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether a valid captured writer token can still write to this namespace."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        """
        SELECT count() AS n
        FROM loom.service_accounts FINAL
        WHERE org = {org:String}
          AND has(namespaces, {ns:String})
          AND client IN ('claude-code', 'codex')
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > now())
        """,
        params={"org": org, "ns": namespace},
    )
    return bool(row and int(row.get("n") or 0))
