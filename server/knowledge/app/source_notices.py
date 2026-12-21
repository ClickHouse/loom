"""The notice a source's write needs a person to have given first: a slack source's to the
members of each channel it reads, a recording source read by scope's to the people whose
meetings it reads. The notice names the namespace by its title; a write the caller attests
is refused when the title cannot be read, since its audit row records which notice was
given (`notice_sha256`), and an empty one names none. A dry run passes the check and
answers the notice itself.
"""

from __future__ import annotations

import logging

from server.core.errors import BackendUnavailableError, BadConfigError
from server.core.hashing import sha256_text
from server.knowledge.domain import recording_scope
from server.knowledge.domain.recording_scope import RecordingScope

log = logging.getLogger("loom.knowledge.sources")

NOTICE_REQUIRED = (
    "A recording source that reads more than listed meetings needs a person to confirm that "
    "the notice in detail.notice was given to the people whose meetings it reads: tick the "
    "notice in the dashboard, or run the command again with --participants-notified "
    "(config.participants_notified: true over the API)."
)


async def namespace_title(org: str, namespace: str) -> str | None:
    """The namespace's title as a notice names it; None when it could not be read."""
    # Imported here: server.identity.app.namespace imports server.knowledge.app.sources.
    from server.identity.app.namespace import namespace_title as title_of

    try:
        return await title_of(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread title answers no notice, never a guessed one
        log.warning("source notice of %s: the namespace title was not read: %s", namespace, e)
        return None


async def attested_title(org: str, namespace: str, attested: bool) -> str | None:
    """The namespace title a notice names. A write the caller attests is refused, before
    it writes, when the title was not read: its audit row records which notice was given,
    and an empty one names none."""
    title = await namespace_title(org, namespace)
    if title is None and attested:
        raise BackendUnavailableError(
            "the namespace title was not read, so the notice could not be built and nothing "
            "was written; retry"
        )
    return title


def notice_sha256(notice: str) -> str:
    """The SHA-256 of a notice as a confirmation or an audit row stores it; '' for a notice
    not built, which none names."""
    return sha256_text(notice) if notice else ""


def notice_required(notice: str, *, message: str, reason: str) -> BadConfigError:
    """The refusal of a write that needs `notice` given first: BAD_CONFIG `reason`, with the
    notice in `detail.notice`."""
    return BadConfigError(message, reason=reason, notice=notice)


def require_notified(
    notice: str, *, attested: bool, dry_run: bool, message: str, reason: str
) -> None:
    """`notice_required` for a write that is not attested; a dry run passes, since it
    answers the notice itself."""
    if not (attested or dry_run):
        raise notice_required(notice, message=message, reason=reason)


async def recording_notice(org: str, namespace: str, rs: RecordingScope, *, attested: bool) -> str:
    """The notice a recording source of `rs` needs; '' for an ids scope, and for a notice
    whose namespace title was not read (an attested write refuses then)."""
    if rs.scope == "ids":
        return ""
    title = await attested_title(org, namespace, attested)
    return "" if title is None else recording_scope.notice_text(rs, namespace_title=title)


__all__ = [
    "NOTICE_REQUIRED",
    "attested_title",
    "namespace_title",
    "notice_required",
    "notice_sha256",
    "recording_notice",
    "require_notified",
]
