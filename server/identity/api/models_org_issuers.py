"""org.issuers.set / org.issuers.get / org.issuers.delete: wire models.

An org's admin registers the org's own end-user token issuer: a service in front of Loom
that signs a short-lived token per request for one of the org's users.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

_ORG = "The org whose issuers these are: the caller's own."
_ISSUER = "The `iss` its tokens carry, compared exactly."


class OrgIssuersSetInput(BaseModel):
    """A field left out keeps its stored value on a change, or takes its default on a create."""

    org: str = Field(description=_ORG)
    issuer: str = Field(min_length=1, max_length=2048, description=_ISSUER)
    jwks_url: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description=(
            "Where its signing keys are published (an https JWKS URL at a public host); "
            "required to create."
        ),
    )
    audiences: list[Annotated[str, Field(min_length=1, max_length=512)]] | None = Field(
        default=None,
        max_length=20,
        description=(
            "The `aud` values its tokens may carry; empty takes the deployment's audience, "
            "the default."
        ),
    )
    enabled: bool | None = Field(
        default=None,
        description="Whether its tokens are accepted; default true.",
    )


class OrgIssuer(BaseModel):
    issuer: str = Field(description=_ISSUER)
    jwks_url: str = Field(description="Where its signing keys are published.")
    audiences: list[str] = Field(
        description="The `aud` values its tokens may carry; empty takes the deployment's."
    )
    enabled: bool = Field(description="Whether its tokens are accepted.")
    version: int = Field(description="Raised by every change.")


class OrgIssuersOutput(BaseModel):
    org: str = Field(description="The org the issuers belong to.")
    issuers: list[OrgIssuer] = Field(description="The org's issuers.")
    takes_effect_within_s: float = Field(
        description="Seconds within which a change reaches every process."
    )


class OrgIssuersGetInput(BaseModel):
    org: str = Field(description=_ORG)


class OrgIssuersDeleteInput(BaseModel):
    org: str = Field(description=_ORG)
    issuer: str = Field(min_length=1, max_length=2048, description=_ISSUER)


class OrgIssuersDeleteOutput(BaseModel):
    deleted: bool = Field(description="Whether the issuer was there.")
    takes_effect_within_s: float = Field(
        description="Seconds within which every process stops accepting its tokens."
    )
