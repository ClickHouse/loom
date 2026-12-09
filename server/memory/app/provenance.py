"""The writing principal a memory row is stamped with: the request's token,
else the enclosing pipeline stage's actor. It reads the request's auth
context, so it lives in app; the source-class rules and the pipeline actor
are server.memory.domain.provenance."""

from __future__ import annotations

import logging

from server.memory.domain import trust
from server.memory.domain.provenance import pipeline_actor_var

log = logging.getLogger(__name__)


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


def capture_origin() -> str:
    """The integration origin bound to the verified token; request fields never set it."""
    from server.auth.context import current_auth

    auth = current_auth()
    origin = str(getattr(auth, "capture_origin", "") or "") if auth is not None else ""
    return origin if origin in {"claude-code", "codex"} else ""


async def require_capture_resolver_support() -> None:
    """Refuse captured memory writes until every live resolver reports support."""
    from server.core import instances
    from server.core.ch import get_client
    from server.core.errors import BackendUnavailableError
    from server.settings import settings

    if settings.deployment:
        try:
            live = await instances.read_live(get_client())
        except Exception as e:  # unknown ClickHouse state must refuse captured writes
            log.warning("captured memory provenance disabled: replica versions unavailable: %s", e)
            raise BackendUnavailableError(
                "captured memory writes are paused until resolver support is known; retry",
                retry_after_s=5,
            ) from e
        if not live or any(
            not str(row.get("instance_id") or "").startswith(
                instances.CAPTURED_CONFLICT_PROVENANCE_MARKER
            )
            for row in live
        ):
            raise BackendUnavailableError(
                "captured memory writes are paused while an unsupported resolver is live; retry",
                retry_after_s=5,
            )


async def capture_origin_for_write() -> str:
    """Return signed provenance only when each live replica's resolver reports support."""
    origin = capture_origin()
    if origin:
        await require_capture_resolver_support()
    return origin


def revision_capture_origin(
    existing_sha256: str, new_sha256: str, *, origin: str | None = None
) -> str | None:
    """Use the verified writer origin for changed content; maintenance-only copies keep
    the row's stored origin through the version builder."""
    return (
        (origin if origin is not None else capture_origin())
        if existing_sha256 != new_sha256
        else None
    )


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
