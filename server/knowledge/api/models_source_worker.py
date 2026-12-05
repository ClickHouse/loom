"""Wire models of `knowledge.source.worker.*`: the two ops a worker subject opens and
closes one turn of one assigned document source with. No model carries a credential, and
no validation error echoes an input: a claim is a bearer secret for one turn."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from server.knowledge.domain.source_worker_schedule import MAX_CHECKPOINT_BYTES

_PRIVATE = ConfigDict(hide_input_in_errors=True)


class KnowledgeSourceWorkerClaimInput(BaseModel):
    """Ask for one turn of one document source assigned to the calling worker subject.
    Only a service account calling as itself is answered with a turn; any other caller,
    and a subject no source is assigned to, is answered `none`. The answer names the
    source due longest whose reader and profile digest the call lists, with a `claim`
    that proves the turn to `knowledge.source.worker.commit` until the turn ends: by its
    last commit, by its age, or by any rewrite of the source's registration."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    readers: list[str] = Field(
        ...,
        min_length=1,
        max_length=16,
        description="The readers this worker runs, 1-16 names; a source of another reader "
        "is not offered.",
    )
    profile_digests: list[str] = Field(
        ...,
        min_length=1,
        max_length=64,
        description="The SHA-256 digests of the reader profiles this worker holds, 1-64; a "
        "source approved on another profile is not offered.",
    )


class KnowledgeSourceWorkerItem(BaseModel):
    # The account host's opaque id of one document, or of the one container of a `listed`
    # source.
    id: str


class KnowledgeSourceWorkerTurn(BaseModel):
    """The source a claimed turn syncs, as its assignment registered it."""

    # The namespace the source's copies live in, and its name there.
    namespace: str
    name: str
    # The registration's id.
    source_id: str
    # The reader to run, the host's id of the connection and that connection's generation.
    reader: str
    ref: str
    generation: int
    # The approved reader profile's SHA-256.
    profile_digest: str
    # `selected`: the items are the documents; `listed`: the one item is a container.
    selection: str
    # Whether a turn that is not `full` asks the container only for what changed.
    changed_since: bool
    items: list[KnowledgeSourceWorkerItem] = Field(default_factory=list)
    # Whether this turn lists everything: asked for, owed by age, or the registration
    # changed.
    full: bool
    # The cursor the worker's last commit stored for this registration; '' = none.
    checkpoint: str = ""
    # Documents the source may still keep.
    remaining_documents: int = 0


class KnowledgeSourceWorkerAttention(BaseModel):
    """A source assigned to the caller that no turn starts on until a person acts."""

    namespace: str
    name: str
    # `needs_reconnect`, `blocked` or `revoked`.
    status: str
    # The error code a `blocked` source ended on; '' for another status.
    reason: str = ""


class KnowledgeSourceWorkerClaimOutput(BaseModel):
    # `claimed`: a turn is the caller's; `none`: nothing to do now.
    status: str
    # With `none`: seconds until the caller's next source is due, 15 at least and the
    # deployment's sync interval at most.
    retry_after_s: int = 0
    # With `claimed`: the turn's proof, sent with every commit. A secret of the turn.
    claim: str = ""
    # With `claimed`: seconds until the turn ends by its age.
    turn_ends_in_s: int = 0
    # With `claimed`: the source to sync.
    source: KnowledgeSourceWorkerTurn | None = None
    # With `none`: up to 8 of the caller's sources that wait for a person.
    attention: list[KnowledgeSourceWorkerAttention] = Field(default_factory=list)


class KnowledgeSourceWorkerCounts(BaseModel):
    """What a turn did so far, in documents."""

    model_config = _PRIVATE

    listed: int = Field(default=0, ge=0, description="Documents the listing returned.")
    uploaded: int = Field(default=0, ge=0, description="Documents written: new or changed.")
    unchanged: int = Field(default=0, ge=0, description="Documents already stored as listed.")
    too_large: int = Field(default=0, ge=0, description="Documents over the size a copy may have.")
    failed: int = Field(default=0, ge=0, description="Documents the worker could not read or send.")
    over_cap: int = Field(
        default=0, ge=0, description="Documents not imported: the source is at its limit."
    )
    over_budget: int = Field(
        default=0,
        ge=0,
        description="Documents not imported: the namespace's document budget is spent.",
    )


class KnowledgeSourceWorkerCommitInput(BaseModel):
    """Record a claimed turn's progress, and with `done` its outcome, which ends the
    turn. The claim must still be current: 409 CLAIM_LOST once the turn ran past its
    bound, the source's registration was rewritten, or for any caller but the source's
    worker subject, and nothing is written. A commit whose `seq` is not above the turn's
    last one changes nothing and answers `ok`, so a retry is safe."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    seq: int = Field(..., ge=1, description="This commit's number in the turn, from 1, rising.")
    checkpoint: str = Field(
        "",
        max_length=MAX_CHECKPOINT_BYTES,
        description=f"The worker's cursor, at most {MAX_CHECKPOINT_BYTES} bytes; the next "
        "claim of this registration returns it.",
    )
    # What the turn did so far, in documents.
    counts: KnowledgeSourceWorkerCounts = Field(default_factory=KnowledgeSourceWorkerCounts)
    done: bool = Field(False, description="End the turn with this commit.")
    listing: Literal["complete", "partial"] = Field(
        "partial",
        description="With `done`: `complete` when the listing reached its end, `partial` "
        "when more is left for the next turn.",
    )
    error: str = Field(
        "",
        max_length=32,
        description="With `done`: why the turn failed, one of reconnect_required, "
        "tool_not_allowed, server_off, mapping_changed, rate_limited, upstream_unavailable, "
        "timeout, protocol, internal, access_revoked; '' when it did not.",
    )


class KnowledgeSourceWorkerCommitOutput(BaseModel):
    # `ok`: recorded, or already recorded by an earlier commit of the turn.
    status: str
    # After `done`: seconds until the source's next turn is due; 0 otherwise.
    next_due_s: int = 0
    # The registration's id.
    source_id: str = ""
