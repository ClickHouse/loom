"""org.set_public_grants / org.public_grants — wire models.

An org admin turns the org's grants to `public` on (or back off): while off, which is
the default, an op that adds a grant to `public` is refused (`grants.create`,
`code.repo.set_access` adding it), a repository list that keeps a stored `public` is
accepted, an operator entry's `public` is stored, and every public grant stored opens
nothing until the switch is on again.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.arguments import PerItemInput


class OrgSetPublicGrantsInput(PerItemInput, AudienceInput):
    org: str
    # True turns the org's public grants on; false turns them off, which keeps every
    # public grant stored and serves none.
    enabled: bool
    # A note on why, kept with the setting; at most 500 characters.
    reason: str = Field(default="", max_length=500)


class OrgPublicGrantsInput(PerItemInput, AudienceInput):
    org: str


class OrgPublicGrantsOutput(AudienceEcho):
    org: str
    # Whether the org's grants to `public` open anything; false when it was never set.
    enabled: bool
    # The note given with the last change; "" when none.
    reason: Annotated[str, CONTENT] = ""
    # Who made the last change; "" when it was never set.
    updated_by: str = ""
    # When the setting last changed (UTC), None when it was never set.
    updated_at: datetime | None = None
    # How many of the org's collections hold a stored live grant to `public`, whether or not
    # the switch serves it; null when they could not be counted.
    collections: int | None = None
    # How many of the org's repositories name `public` in their stored audience grants,
    # whether or not the switch serves them, a restricted repository's too; null when they
    # could not be counted.
    repositories: int | None = None
