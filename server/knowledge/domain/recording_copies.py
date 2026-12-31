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

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.knowledge.domain.marks import WORKER_ACTOR
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

# The revision suffix of a copy read from a meeting transcript.
MEETING_REVISION = "#meeting"
SUMMARY_FORMAT = "meeting_summary"
SUMMARY_SEGMENT, TRANSCRIPT_SEGMENT = "meeting_summary", "recordings"
# Who writes a summary's `derived_from` edges with no one's choice in it: the sync, and the
# anchor worker, which only observes an edge's source again. Any other actor of an edge's
# newest version is taken for a choice of the summary's sources. It can also be an erasure, or
# whoever wrote the transcript, whose write observes the edge: both leave the edges as they are.
LINK_PASSES = (SYNC_WORKER_ACTOR, WORKER_ACTOR)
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


def meeting_id_metadata(meeting_id: str) -> dict[str, str]:
    """A copy's `source_meeting_id`: the store's meeting number alone, so none for an id of
    any other form."""
    numeric = meeting_id.isascii() and meeting_id.isdigit()
    return {"source_meeting_id": meeting_id} if numeric else {}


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


def link_settled(
    edges: Iterable[Mapping[str, Any]],
    transcript: tuple[str, str],
    revision: int,
    *,
    recent: bool,
) -> bool:
    """Whether a summary built from `revision` of `transcript` (namespace, address) is to
    keep the `derived_from` edges it has, `edges` being the newest version of each, ended
    ones included: one links that revision or a later one, where a person's confirm moves
    it; one links another source, which the sync never sends; someone else wrote or ended
    one (LINK_PASSES), a choice that stays also where the sync's later write of the summary
    failed to replace it; or none is live and the text is not `recent`, so the purge may
    have taken one a person ended. `store.summaries_unlinked` decides the same in SQL."""
    behind = False
    for e in edges:
        if e["actor"] not in LINK_PASSES:
            return True
        if e["tombstoned_at"] is not None:
            continue
        if (e["target_namespace"], e["target_uri"]) != transcript:
            return True
        if int(e["target_revision"]) >= revision:
            return True
        behind = True
    return not (behind or recent)


def orphaned(copies: Sequence[Mapping[str, str]], skip: Collection[str]) -> list[str]:
    """The addresses of the summaries among a source's live `copies` whose transcript
    address holds none of them, in address order. `skip`: addresses a turn wrote or
    retired since it read `copies`, left to a later look, a summary's or its transcript's."""
    live = {d["source_uri"] for d in copies}
    return sorted(
        uri
        for d in copies
        if d["ingested_format"] == SUMMARY_FORMAT
        and (uri := d["source_uri"]) not in skip
        and (transcript := transcript_address(uri)) not in live
        and transcript not in skip
    )


def moved(copies: Sequence[Mapping[str, str]], skip: Collection[str]) -> list[dict[str, str]]:
    """The summaries among a source's live `copies` built from another revision of their
    transcript (`transcript_revision`) than its live copy's, as `store.summaries_moved`
    answers them (the transcript's address and live revision beside each), in address
    order. `skip` as in `orphaned`."""
    revisions = {d["source_uri"]: d["revision"] for d in copies}
    found = []
    for d in copies:
        if d["ingested_format"] != SUMMARY_FORMAT:
            continue
        uri = d["source_uri"]
        transcript = transcript_address(uri) or ""
        live = revisions.get(transcript)
        if (
            live not in (None, d["transcript_revision"])
            and uri not in skip
            and transcript not in skip
        ):
            found.append({"source_uri": uri, "transcript_uri": transcript, "revision": str(live)})
    return sorted(found, key=lambda m: m["source_uri"])


__all__ = [
    "LINK_PASSES",
    "MEETING_REVISION",
    "SUMMARY_CHARS",
    "SUMMARY_FORMAT",
    "SUMMARY_SEGMENT",
    "TRANSCRIPT_SEGMENT",
    "clean",
    "link_settled",
    "meeting_id_metadata",
    "moved",
    "orphaned",
    "summary_address",
    "summary_revision",
    "transcript_address",
]
