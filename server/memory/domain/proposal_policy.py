"""The namespace owner's proposal policy: its shape and its stored form."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from server.core.input_bounds import ClosedModel


class TeamPromotion(ClosedModel):
    """Publish eligible team copies on a passing grade. Omit to keep review manual."""

    key_prefix: str = Field(min_length=2, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*/$")
    topic: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    min_passes: int = Field(default=2, ge=2, le=1000, strict=True)
    min_contributors: int = Field(default=1, ge=1, le=6, strict=True)

    @field_validator("topic")
    @classmethod
    def _separate_topic(cls, value: str) -> str:
        if value in ("share-with-team", "auto-publish"):
            raise ValueError("Choose a topic distinct from the sharing tags")
        return value


class ProposalPolicy(BaseModel):
    """The namespace owner's rule for proposals (stored as JSON on
    `loom.namespaces.proposal_policy`; '' = the defaults, manual)."""

    # `auto`: `run.grade` rejects a proposal once its failed graded runs reach
    # `reject_after_fails`. Publishing copies requires a separate opt-in.
    mode: Literal["manual", "auto"] = "manual"
    # Mark ready for human approval once this many graded runs passed ...
    min_passes: int = Field(default=2, ge=1, le=1000)
    # ... and no more than this many failed.
    max_fails: int = Field(default=0, ge=0, le=1000)
    # Reject once this many failed (0 = never reject on counts).
    reject_after_fails: int = Field(default=0, ge=0, le=1000)
    promotion: TeamPromotion | None = Field(
        default=None,
        description=(
            "An administrator's opt-in to publish eligible tagged copies "
            "on a grade, off by default."
        ),
    )


def parse_policy(raw: Any) -> ProposalPolicy:
    """Read stored rejection thresholds independently of an unknown publication rule."""
    if isinstance(raw, ProposalPolicy):
        return raw
    if isinstance(raw, dict):
        data = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return ProposalPolicy()
        try:
            data = json.loads(text)
        except ValueError:
            return ProposalPolicy()
    if isinstance(data, dict) and data.get("promotion") is not None:
        try:
            rule: TeamPromotion | None = TeamPromotion.model_validate(data["promotion"])
        except ValidationError:
            rule = None
        data = {**data, "promotion": rule}
    try:
        return ProposalPolicy.model_validate(data or {})
    except ValidationError:
        return ProposalPolicy()


def serialize_policy(policy: ProposalPolicy | None) -> str:
    """'' for the defaults, so an unset policy stores nothing."""
    if policy is None or policy == ProposalPolicy():
        return ""
    return policy.model_dump_json()
