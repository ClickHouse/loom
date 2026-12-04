"""An invitation to a namespace: a link that gives whoever opens it, once, a role there.

The link carries a random secret; Loom keeps only its SHA-256 (`invite_id`), so a row
read out of storage is not a working link. An invitation is open until it is
accepted, cancelled or `expires_at` passes.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlencode

from server.core.datetimes import as_aware_utc

InviteState = Literal["open", "accepted", "cancelled"]

# How long a link stays open.
TTL_S = 7 * 86400


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def invite_id(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def link_path(org: str, namespace: str, secret: str) -> str:
    """The dashboard page that accepts it, Namespaces in your org. All of it is the
    fragment, which a browser never sends to a server or puts in a Referer."""
    return "/spaces#" + urlencode({"invite": secret, "org": org, "namespace": namespace})


@dataclass(frozen=True)
class Invite:
    org: str
    namespace: str
    invite_id: str
    email: str
    role: str
    created_by: str
    created_at: datetime
    expires_at: int
    state: InviteState = "open"
    accepted_by: str = ""
    changed_at: datetime | None = None

    def is_open(self, now: int) -> bool:
        return self.state == "open" and now < self.expires_at

    def settled(self, state: InviteState, by: str, at: datetime) -> Invite:
        return replace(
            self, state=state, accepted_by=by if state == "accepted" else "", changed_at=at
        )

    def row(self) -> dict[str, Any]:
        out = asdict(self)
        out["changed_at"] = self.changed_at or self.created_at
        return out

    @classmethod
    def from_row(cls, r: dict[str, Any]) -> Invite:
        state = str(r.get("state") or "open")
        return cls(
            org=str(r["org"]),
            namespace=str(r["namespace"]),
            invite_id=str(r["invite_id"]),
            email=str(r.get("email") or ""),
            role=str(r["role"]),
            created_by=str(r.get("created_by") or ""),
            created_at=as_aware_utc(r["created_at"]),
            expires_at=int(r["expires_at"]),
            state="accepted"
            if state == "accepted"
            else "cancelled"
            if state == "cancelled"
            else "open",
            accepted_by=str(r.get("accepted_by") or ""),
            changed_at=as_aware_utc(r.get("changed_at")),
        )
