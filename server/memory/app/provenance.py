"""The writing principal a memory row is stamped with: the request's token,
else the enclosing pipeline stage's actor. It reads the request's auth
context, so it lives in app; the source-class rules and the pipeline actor
are server.memory.domain.provenance."""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.memory.domain import trust
from server.memory.domain.provenance import pipeline_actor_var, source_class_for

if TYPE_CHECKING:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.store import MemoryRow


def writer_actor(fallback: str = "") -> str:
    """The writing principal as `kind:subject`, kind from the token; then the
    pipeline actor of the enclosing stage (`pipeline_actor`); then `fallback`."""
    # Lazy: server.auth.context pulls in authz → operations → handlers, and
    # the handlers import this module at load time.
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        return pipeline_actor_var.get() or fallback or ""
    subject = str(getattr(auth, "subject", "") or "")
    if not subject:
        return pipeline_actor_var.get() or fallback or ""
    return trust.actor_for(subject, is_service_account=bool(auth.is_service_account))


def acting_actor() -> str:
    """`writer_actor()`, else who acts for the single user of a server only this machine
    reaches (`server.auth.single_user`): the person, `human:you`, on the user's own call
    over HTTP from this machine (`deciding_actor`); the user's agent, `process:you`, on
    any other call, as a token that stands for no person writes as `process:<subject>`.
    The name a correction, a copy and a copy rule's proposals are recorded under.
    Ordinary row stamps keep `writer_actor`."""
    from server.auth.single_user import single_user_subject

    actor = deciding_actor()
    if actor:
        return actor
    you = single_user_subject()
    return trust.actor_for(you, is_service_account=True) if you else ""


def deciding_actor() -> str:
    """`writer_actor()`, else the single user deciding from the HTTP op transport of a
    server only this machine reaches (`human:you`,
    `server.auth.single_user.single_user_person`): the name a decision on content (a
    skill's publish, reject or archive, a proposal's or a candidate's decision) is
    recorded under. A call without a token over MCP or from another host is no person,
    and its decision names no one, as before."""
    from server.auth.single_user import single_user_person

    actor = writer_actor()
    if actor:
        return actor
    you = single_user_person()
    return trust.actor_for(you, is_service_account=False) if you else ""


def label_actor() -> str:
    """The principal an agent's usage label (`used`, `evidence`, `harm`) is stamped
    with: the token's actor, '-' with no auth. Never '', which marks the server's own
    usage events, so a caller's retraction never reaches them. Case-folded
    (`trust.fold_principal`): a subject is one principal in any case, so
    `run.retract_credit` and a user erasure match the spellings, folded the same way,
    exactly and through the `actor` index."""
    return trust.fold_principal(writer_actor() or "-")


def set_source_class(input: MemorySetInput) -> str:
    """The source class a `memory.set` commit stamps: from the op and its source trace,
    the server's own trace (`MemorySetInput._trace`) standing in for the caller's; the
    body may only downgrade it to derived, external or imported."""
    return source_class_for(
        default="asserted",
        requested=input.source_class,
        source_trace=input._trace or input.source_trace,
    )


def revision_authorship(existing: MemoryRow, pipeline: bool) -> dict[str, str]:
    """The `actor` of a revision of `existing`, and the `source_class` of a pipeline's.

    A caller's version is the reviser's, not the original writer's, and keeps the row's
    class. A pipeline's stays its writer's row (a member still revises and deletes the
    rule they wrote) and is never promoted: what its writer asserted becomes `derived`,
    since the text is no longer what they stated, and every other class is kept, so an
    `external` row stays on probation."""
    if not pipeline:
        return {"actor": writer_actor(fallback=existing.actor)}
    source_class = "derived" if existing.source_class == "asserted" else existing.source_class
    return {"actor": str(existing.actor or ""), "source_class": str(source_class or "")}
