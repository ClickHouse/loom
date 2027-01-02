"""admin.users — org-wide membership view for an org admin.

Surfaces every subject that has held a namespace grant or owned a
namespace, with their (namespace, role) pairs and last-active time.
Admin-only: this enumerates the org's users, but for the memberships of the
restricted namespaces the caller may not read.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from server.identity.api.models_aliases import PersonAlias


class AdminUsersInput(BaseModel):
    org: str
    namespace: str | None = None
    # Also list the subjects of the service-account form (`sa:…`); off, they are left out.
    include_service_accounts: bool = False
    # Users per page, in subject order; 1 to 1,000.
    limit: int = Field(default=200, ge=1, le=1000)
    # Resume after the previous page with the same filters; unset for the first page.
    cursor: str | None = None


class UserNamespaceGrant(BaseModel):
    namespace: str
    role: str
    is_owner: bool
    granted_at: datetime | None = None
    # Role queued via an unapproved elevation request; `role` is current.
    pending_role: str | None = None


class UserSummary(BaseModel):
    subject: str
    # Empty for a service account, for a person who has not given one, where only a
    # namespace the caller may not read holds it, and where the contacts are withheld
    # (`identity: contacts_unread`).
    contact_email: str
    grants: list[UserNamespaceGrant]
    # Named in the deployment's platform-admin list by its subject, or by a verified email
    # on a namespace it owns that the caller may read. False where only a namespace the
    # caller may not read holds that email, and where the contacts are withheld
    # (`identity: contacts_unread`).
    is_platform_admin: bool
    # Holds a live org admin row of this org: an owner claim it redeemed, or an org admin or
    # platform admin made it one. A member of the org sign-in connection's admin group is an
    # org admin at its sign-in and is not marked. None where the deployment keeps no org
    # admin rows (Postgres with no router), where none can be made.
    is_org_admin: bool | None = False
    last_active: datetime | None = None
    # Signs in with a password on a namespace it owns that the caller may read; false where
    # the contacts are withheld (`identity: contacts_unread`).
    has_password_auth: bool = False
    # True for a subject of the service-account form (`sa:…`). False with evidence of a
    # person the caller may read: a contact email or a password on a namespace it owns, the
    # namespace Loom provisions for a person's token (`personal-…`), or an audit row a
    # person's token wrote (as for `last_active`). None without evidence either way, as for
    # a person granted before their first call, or where such a row was the only evidence
    # and the last activity is withheld, or the contacts are (`identity: contacts_unread`,
    # which withholds both).
    is_service_account: bool | None = None
    # The person's email aliases, pending and verified, by address; listed on the row of
    # the person's login handle.
    aliases: list[PersonAlias] = []


class AdminUsersOutput(BaseModel):
    # The page of users in subject order, each with its grants and owned namespaces,
    # without those of a restricted namespace the caller may not read.
    users: list[UserSummary]
    # Users matching the filters across every page.
    total: int
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None
    # True when more users follow this page (`next_cursor` is set).
    truncated: bool = False
    # Grants on this page with an unapproved elevation request.
    total_pending_elevations: int = 0
    # Users on this page whose last activity (`last_active`) is in the last 7 days; null
    # where the page's last activity is withheld (`identity: last_active_unread`).
    total_active_last_7d: int | None = 0
    # The configured platform-admin identities, sorted; empty unless the caller is a
    # platform admin (or auth is off).
    platform_admins_configured: list[str]
    # The org's live org admins, counted across all pages: `org.admin.remove` refuses the
    # last one. None where org admins are not kept, or the page lists no user.
    org_admin_count: int | None = None
