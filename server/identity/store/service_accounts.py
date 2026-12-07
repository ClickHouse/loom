"""Service-account queries owned by the identity store."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client


async def has_captured_credentials(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether this namespace has ever issued a captured writer credential.

    The namespace's general conflict policy stays at ``manual_review`` after
    issuance: a rollback resolver does not understand capture provenance and
    must continue to see the conservative policy. Revocation and expiry do not
    remove that rollback fence because an older replica can retain a token
    until it refreshes its revocation snapshot.
    """
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        """
        SELECT count() AS n
        FROM loom.service_accounts FINAL
        WHERE org = {org:String}
          AND has(namespaces, {ns:String})
          AND client IN ('claude-code', 'codex')
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace},
    )
    return bool(row and int(row.get("n") or 0))
