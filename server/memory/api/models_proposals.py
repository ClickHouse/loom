"""Fact proposals: list them with their graded
evidence, and accept or reject them.

A proposal is written with `memory.set(proposed=true)`; the read path serves
it only under `include_proposed`. `memory.proposals` answers "which facts are
on trial and how are they doing": each row carries the graded runs that
relied on it (from `run.grade`), the self-reported usage counters, and what
the namespace owner's policy thresholds say (`ready`). `memory.proposal_decide`
requires an administrator; acceptance requires an authenticated human independent
of the proposer. An automatic policy may reject, but cannot accept.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from server.memory.domain.proposal_policy import ProposalPolicy


class MemoryProposalsInput(BaseModel):
    org: str
    namespace: str
    # Narrow the listing: a key prefix (`lesson_`), any-match tags.
    prefix: str = Field(default="", max_length=256)
    # Only proposals carrying any of these tags; empty = no tag filter.
    tags: list[str] = Field(default_factory=list, max_length=20)
    # `ready` keeps only proposals the policy thresholds would decide now
    # (accept or reject); "" lists every proposal.
    only: Literal["", "ready"] = ""
    # At most this many proposals returned, newest first.
    limit: int = Field(default=50, ge=1, le=500)
    # Answer only `total`, the exact number of pending proposals that match prefix and
    # tags, with no proposal, graded count or policy read; default off.
    count_only: bool = False

    @model_validator(mode="after")
    def _count_has_no_verdict(self) -> MemoryProposalsInput:
        if self.count_only and self.only:
            raise ValueError("count_only counts every pending proposal; leave `only` empty")
        return self


class MemoryProposal(BaseModel):
    memory_key: str
    memory_id: str
    content_sha256: str = ""
    agent: str = ""
    memory_type: str = ""
    # The first 400 characters of the value; "" for a high row, read by key (memory.get).
    value_preview: str = ""
    # Sensitivity tier ('' | low | medium | high).
    sensitivity: str = ""
    tags: list[str] = Field(default_factory=list)
    created_at: str = ""
    # Graded runs that relied on it (run.complete memories_used + run.grade).
    graded_passes: int = 0
    graded_fails: int = 0
    last_graded_at: str = ""
    # Self-reported usage (run.complete / memory.outcome counters).
    used_count: int = 0
    harm_count: int = 0
    # What the namespace policy thresholds say now: accept / reject / "".
    ready: Literal["", "accept", "reject"] = ""
    # A contradiction recorded on trial (surfaced when accepted).
    conflict_with: list[str] = Field(default_factory=list)


class MemoryProposalsOutput(BaseModel):
    # The proposals in scope, newest first, with graded counts and `ready`.
    proposals: list[MemoryProposal] = Field(default_factory=list)
    # Proposals in scope before `only` and `limit`, up to the scan cap; exact with
    # `count_only`.
    total: int = 0
    # The namespace's proposal policy: `mode` (manual / auto) and thresholds.
    policy: ProposalPolicy = Field(default_factory=ProposalPolicy)


class MemoryProposalDecideInput(BaseModel):
    org: str
    namespace: str
    # Keys of the proposals to decide; a key that is not a proposal is left as is
    # and reported.
    memory_keys: list[str] = Field(min_length=1, max_length=500)
    # `accept` makes each proposal live (`active`, or `conflicted` when contradicted
    # on trial); `reject` sets it `rejected`.
    decision: Literal["accept", "reject"]
    # Acceptance binds the content the reviewer saw, one canonical hash per key.
    approved_sha256: dict[str, str] = Field(default_factory=dict, max_length=500)
    # Why; stored as the rejection reason on `reject` ("proposal rejected" when empty).
    reason: str = Field(default="", max_length=512)


class MemoryProposalDecision(BaseModel):
    memory_key: str
    decided: bool
    # The row's status after the call ('' = no such key).
    status: str = ""
    reason: str = ""


class MemoryProposalDecideOutput(BaseModel):
    # How many keys were decided.
    decided: int = 0
    # One entry per key: decided or not, its status after, and why not.
    results: list[MemoryProposalDecision] = Field(default_factory=list)
