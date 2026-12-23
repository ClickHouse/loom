"""Per-namespace RBAC grants client.

A JWT's role applies uniformly to every namespace it covers. Grants
elevate one subject on one specific (org, namespace) without re-minting
the token — useful for the "invite Alice as Maintainer on this datapack"
workflow.

Roles map: viewer = read-only, writer = read+write, admin = read+write+promote.

Grants are additive — they can only elevate, never restrict. A JWT
already carrying ADMIN keeps ADMIN regardless of grants.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from loom.errors import LoomError

if TYPE_CHECKING:
    from loom.agent import Agent

GrantRole = Literal["viewer", "writer", "admin"]


class GrantsClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    async def create(
        self,
        subject: str,
        role: GrantRole,
        *,
        granted_by: str = "admin",
        replace: bool = False,
        dry_run: bool = False,
        preview_sha256: str = "",
    ) -> dict[str, Any]:
        """Grant `subject` `role` on this client's bound namespace.

        Re-creating at the same role or a higher one is fine. A role BELOW the
        subject's current active grant is refused with 409
        ``GRANT_WOULD_DOWNGRADE`` unless ``replace=True`` — the table replaces
        on (org, namespace, subject), so the default protects an admin from
        being lowered by an onboarding script that meant to add a viewer.
        `granted_by` is honoured only with auth off; under auth the server
        stamps the caller.

        A grant of a collection to ``public`` (viewer only) takes two calls:
        ``dry_run=True`` answers what it opens as ``preview``, and the same
        call with ``preview_sha256=preview["preview_sha256"]`` grants it.
        """
        body: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "subject": subject,
            "role": role,
            "granted_by": granted_by,
            "replace": replace,
        }
        if dry_run:
            body["dry_run"] = True
        if preview_sha256:
            body["preview_sha256"] = preview_sha256
        return await self._agent.transport.post("/v1/grants.create", body)

    async def list(self, *, limit: int = 100, max_pages: int = 100) -> list[dict[str, Any]]:
        """Read every live grant, one person per row and `limit` people per page.

        Raise `LoomError` if `max_pages` is exceeded or the server cannot page.
        Use `agent.client.grants.list` to read a single page.
        """
        body: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "limit": limit,
        }
        rows: list[dict[str, Any]] = []
        for _ in range(max_pages):
            page = await self._agent.transport.post("/v1/grants.list", body)
            if "truncated" not in page or "cursor" in (page.get("ignored_args") or ()):
                raise LoomError("this server does not page grants.list; its list may be partial")
            rows.extend(page.get("rows", []))
            if not page["truncated"]:
                return rows
            if not page.get("next_cursor"):
                raise LoomError("grants.list said more grants follow but gave no next_cursor")
            body = {**body, "cursor": page["next_cursor"]}
        raise LoomError(f"grants.list has more than {max_pages} pages of {limit}; raise max_pages")

    async def revoke(self, subject: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Revoke `subject`'s grant on this namespace. Idempotent: returns
        `revoked=False` if there was nothing to revoke. `dry_run` changes nothing and,
        for `everyone` or `public`, lists each place the caller reads whose rows the
        revoke would withhold (`withheld`)."""
        body: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "subject": subject,
        }
        if dry_run:
            body["dry_run"] = True
        return await self._agent.transport.post("/v1/grants.revoke", body)
