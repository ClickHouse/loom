"""org.set_identity_source / org.identity_source: wire models.

An org admin designates one assigned source of the org, with its identity stream on, as the
org's identity source. Its turns load the org's directory: each group's members flattened
through the groups it holds, which a source declaring `group_evidence: org` reads for its
group entries, and each person's other addresses as verified aliases.
"""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from pydantic import BaseModel, Field, PrivateAttr, model_validator

# A field adds its clause to the same sentence: the reference tables keep only the first.
_NAMESPACE = "The collection the source is registered in"
_NAME = "The source's name"


class SourceName(NamedTuple):
    """A source of the org by its namespace and its name."""

    namespace: str
    name: str


class OrgSetIdentitySourceInput(BaseModel):
    """Designate the org's identity source, or clear the designation with `clear`.

    A designation replaces any other. A clear retires every membership, directory alias and
    person the source loaded before it answers; a replace keeps them until the new source's
    first complete turn."""

    org: str = Field(description="The org: the caller's own.")
    namespace: str = Field("", max_length=256, description=_NAMESPACE + "; not sent with clear.")
    name: str = Field("", max_length=64, description=_NAME + "; not sent with clear.")
    clear: bool = Field(False, description="Clear the designation instead.")
    # Not on the wire: the source the call designated, None for a clear, each source whose
    # designation it ended, and whether it changed the designation, for its audit row. Unset
    # until the handler wrote them: a subject read before that raises.
    _written: tuple[SourceName | None, tuple[SourceName, ...], bool] = PrivateAttr()

    @model_validator(mode="after")
    def _one_of(self) -> OrgSetIdentitySourceInput:
        if self.clear and (self.namespace or self.name):
            raise ValueError("clear is sent without namespace and name")
        if not self.clear and not (self.namespace and self.name):
            raise ValueError("send namespace and name, or clear")
        return self


class OrgIdentitySourceInput(BaseModel):
    """Read the org's identity source and its last complete identity turn.

    The answer names the designated source, when its last complete identity turn started,
    and that turn's counts."""

    org: str = Field(description="The org: the caller's own.")


class OrgIdentitySourceOutput(BaseModel):
    org: str
    namespace: str | None = Field(
        default=None, description=_NAMESPACE + "; null when none is designated."
    )
    name: str | None = Field(default=None, description=_NAME + "; null when none is designated.")
    last_complete_turn_at: datetime | None = Field(
        default=None,
        description="When the source's last complete identity turn under the org's key started "
        "(UTC), the time the org's memberships were read; null before the first since it was "
        "designated, and when none is designated.",
    )
    kept_out: int | None = Field(
        default=None,
        description="Addresses of the directory's people the last complete turn held out "
        "because an erasure or a keep-out entry holds them; null when none is designated.",
    )
    depth_cut: int | None = Field(
        default=None,
        description="Edges between groups held by groups that the last complete turn cut "
        "past knowledge_identity_nesting_max_depth, each counted once, so members reached "
        "only through one are not members; null when none is designated.",
    )
    cycle_cut: int | None = Field(
        default=None,
        description="Edges back into a cycle of groups held by groups that the last "
        "complete turn cut, one for each cycle it broke; null when none is designated.",
    )
