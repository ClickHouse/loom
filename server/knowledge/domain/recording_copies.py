"""The copies a `recording` source writes beside its cloud transcripts: a meeting transcript
of an instance with no cloud transcript, and the meeting store's summary of a meeting.
Pure: no I/O.

A meeting transcript's copy has its instance's start with MEETING_REVISION as its revision,
so a cloud transcript of the same instance, whose revision is its start alone, replaces
it. A summary lives at its transcript's address with the last path segment
`meeting_summary` in place of `recordings` (`summary_address`), and is stored with
`ingested_format` SUMMARY_FORMAT.
"""

from __future__ import annotations

from datetime import UTC, datetime

# The revision suffix of a copy read from a meeting transcript.
MEETING_REVISION = "#meeting"
SUMMARY_FORMAT = "meeting_summary"
SUMMARY_SEGMENT, TRANSCRIPT_SEGMENT = "meeting_summary", "recordings"
SUMMARY_CHARS = 200_000  # not a setting: a summary longer than this is cut at a paragraph


def _swapped(uri: str, last: str, into: str) -> str | None:
    """`uri` with its last path segment `last` replaced by `into`, the part from a `#` on
    kept as it is; None when its last segment is not `last`."""
    base, mark, rest = uri.partition("#")
    head, slash, tail = base.rpartition("/")
    if not slash or tail != last:
        return None
    return f"{head}/{into}{mark}{rest}"


def summary_address(transcript_uri: str) -> str | None:
    """The summary's address of a recording transcript's (`…/recordings`, also as
    `<address>#<suffix>`); None for any other address."""
    return _swapped(transcript_uri, TRANSCRIPT_SEGMENT, SUMMARY_SEGMENT)


def transcript_address(summary_uri: str) -> str | None:
    """The transcript's address of a summary's; None for any other address."""
    return _swapped(summary_uri, SUMMARY_SEGMENT, TRANSCRIPT_SEGMENT)


def summary_revision(at: datetime) -> str:
    """A summary copy's revision: its change time, to the second."""
    return at.astimezone(UTC).replace(microsecond=0).isoformat()


def clean(markdown: str) -> str:
    """A summary's text as it is stored: trimmed, and past SUMMARY_CHARS cut at the last
    paragraph break within them (at the bound when there is none)."""
    text = markdown.strip()
    if len(text) <= SUMMARY_CHARS:
        return text
    cut = text.rfind("\n\n", 0, SUMMARY_CHARS)
    return text[: cut if cut > 0 else SUMMARY_CHARS].rstrip()


__all__ = [
    "MEETING_REVISION",
    "SUMMARY_CHARS",
    "SUMMARY_FORMAT",
    "SUMMARY_SEGMENT",
    "TRANSCRIPT_SEGMENT",
    "clean",
    "summary_address",
    "summary_revision",
    "transcript_address",
]
