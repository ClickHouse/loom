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


async def capture_origin_for_write() -> str:
    """Enable captured-row provenance only after each live replica reports support."""
    from server.core import instances
    from server.core.ch import get_client
    from server.settings import settings

    if settings.deployment:
        try:
            live = await instances.read_live(get_client())
        except Exception as e:  # noqa: BLE001 — unknown replica versions disable capture provenance
            log.warning("captured memory provenance disabled: replica versions unavailable: %s", e)
            return ""
        if not live or any(
            not str(row.get("instance_id") or "").startswith(
                instances.CAPTURED_CONFLICT_PROVENANCE_MARKER
            )
            for row in live
        ):
            return ""
    return capture_origin()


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


def label_actor() -> str:
    """The principal an agent's usage label (`used`, `evidence`, `harm`) is stamped
    with: the token's actor, '-' with no auth. Never '', which marks the server's own
    usage events, so a caller's retraction never reaches them. Case-folded
    (`trust.fold_principal`): a subject is one principal in any case, so
    `run.retract_credit` and a user erasure match the spellings, folded the same way,
    exactly and through the `actor` index."""
    return trust.fold_principal(writer_actor() or "-")
