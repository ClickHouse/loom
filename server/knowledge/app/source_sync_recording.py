"""One sync turn of a Zoom `recording` source: transcripts, and with `transcribe` on a
meeting's audio handed to transcription.

The shared pass owns bounds, waits and state. A source of listed meetings (an `ids` scope)
lists their ended instances by stable API address and start time; a source read by scope
finds them by dated listings of its users (`recording_discovery`), at the same addresses.
An unchanged stored revision is skipped. Unfinished transcripts are retried until
SETTLE_S after the meeting's start, then on completed full listings or a full sync
request. Off-host transcript links are refused.

A full listing of an ids scope covers ZOOM_LISTING_DAYS; incremental listings reach
SETTLE_S before the stamp. A recording no longer listed is never retired, unless
follow-the-store is on: then Loom asks Zoom about each stored transcript and removes those
Zoom deleted (`store_check`, governance), and a turn records for removal the stored
copies, transcript and summary, of an instance whose meeting transcript the store
answers deleted or trashed, and on a full listing by scope, of each meeting in a listed
user's trash (`record_store_deleted`). An inaccessible meeting fails the turn while other
ids can be written. Rate limits and refused credentials stop the turn.

An instance is described before its transcript is read (`ZoomDiscussionSource`): its
topic, its share link and its past participants when the token holds a participants
scope; a dated listing already carries the first two. Every completed transcript file is
read, and a meeting stopped and started is one document whose turns name their own file.
An instance with no cloud transcript file is read from its meeting transcript instead,
unless the source reads cloud transcripts alone (`transcripts: cloud`), the token holds no
meeting-transcript scope or a process older than the option still runs; such a copy's
revision is its start with `#meeting`, so a cloud transcript listed later replaces it. A
new instance is titled by its topic. A copy is created at the meeting's start and
modified when its last transcript file completed, or when the store made its meeting
transcript. With `summaries` on, the store's summary of each meeting whose transcript is
stored is copied beside it (`recording_summaries`).
With `transcribe` on, a settled meeting that still has no transcript is handed to a
transcription job by its audio (else video) file (`media_sources`), whose copy carries the
revision `stt:<start>`, with no summary beside it, until the store's own transcript
replaces it.

A source whose audience is each meeting's attendees runs its turn in the namespace's
mirror (`source_sync_mirror.in_mirror`): each copy is stored at its address with the
source's suffix (`sources.stored_uri`) and written with an access list of the meeting's
host, its participants with an email and the source's groups (`kinds.recording.access`).
A turn that opened the store on the source's credential then brings every stored copy's
groups to the source's and records the listing row with its start, which lets the copies
be read, unless a refusal stopped the source (`_vouch`).

A source's recording links follow its controls. Reads stop serving them the moment they
are off; the turn then blanks the stored links before it opens the store (`_links_off_leg`),
and with links on adds them to the maps written without one (`_links_on_leg`). The sync
state's `links` says whether the on walk finished (`applied`), where it stands (`cursor`)
and whether any link may be stored (`stored`), which is written before any link is.

Stored Meet configs stay intact and report retirement before provider access.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

from server.clients import recording
from server.core import instances
from server.core.ch import own_write_reads, sequential_reads
from server.core.errors import (
    ChecksRequiredError,
    QuotaExceededError,
    SecretRefusedError,
    ValidationError,
)
from server.knowledge.app import (
    discussion_writes,
    document_removals,
    extractors,
    media_sources,
    recording_summaries,
    source_controls,
    source_gate,
    source_sync_mirror,
    store_check,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import access_list, failures, media, recording_scope
from server.knowledge.domain.discussion import (
    DiscussionItem,
    ItemMeta,
    Participant,
    TurnMap,
    normalize_name,
)
from server.knowledge.domain.extract.artifact import Coverage
from server.knowledge.domain.kinds import recording as recording_kind
from server.knowledge.domain.media import MediaSourceRef, TranscribedBy
from server.knowledge.domain.recording_copies import (
    MEETING_REVISION,
    meeting_id_metadata,
    summary_address,
    transcript_address,
)
from server.knowledge.domain.source_controls import ControlsUnreadable
from server.knowledge.domain.sources import (
    KnowledgeSource,
    home,
    json_object,
    mirror_uri_suffix,
    recording_mirrored,
    source_key,
    source_tag,
    stored_uri,
)
from server.knowledge.domain.store_check import follow_change_id
from server.knowledge.domain.transcript_upload import TranscriptUpload
from server.knowledge.domain.transcripts import (
    MergedTranscript,
    merge_transcript_files,
    parse_time,
    parse_vtt,
    recording_turn_map,
)
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store import sources as source_store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger("loom.knowledge.source_sync")
# Bound full listings; older documents stay when an instance is no longer listed.
ZOOM_LISTING_DAYS = 30  # not a setting: the full listing's history window
TOPIC_CHARS = 200  # not a setting: a topic's bound in a title and a turn map
NAME_CHARS = 200  # not a setting: a participant's name's bound in a turn map
# Maps one statement of the off leg blanks: 10,000 links in 20 batches in one pass.
LINK_BLANK_BATCH = 500  # not a setting: a bound on one statement
LINK_FETCHES_PER_TURN = 20  # not a setting: the store's request quota one turn spends on links
# The turn statuses that mean the store refuses more requests this turn.
_STORE_STOPPED = ("rate_limited", "credential_invalid")
# The sync-state key naming the full listing `store_deleted` counts from (`_store_deleted`).
_STORE_DELETED_IN = "store_deleted_in"
# What `gone` answers for each `recording.recording_state`; None for any other.
_GONE = {"deleted": True, "not_found": True, "present": False, "no_transcript": False}
# The statuses after which a mirrored turn records no listing: each stops the source until
# an admin acts (its credential, the account's user bound), and its copies lapse with it.
_NO_VOUCH = ("credential_invalid", "too_many_users")
# The key of a mirrored turn's own state holding the digest of the groups every stored
# copy's list names, '' while some list may name others (`_vouch`).
GROUPS_VOUCHED = "groups_vouched"


@dataclass(frozen=True, slots=True)
class MediaFile:
    """A recording file a transcriber can take: its id within the instance, its store
    type (a key of `recording.MEDIA_FILE_TYPES`) and its size when the store gave one."""

    file_id: str
    file_type: str
    size: int | None


class NoTranscript(Exception):
    """The store has no finished transcript for this recording (yet); `no_data` when it
    says none will come. `media`: the instance's recording files a transcriber can take,
    preferred first, which a source that transcribes hands to a job once it settled, and
    `topic` its recording's topic, which a title rule judges before that."""

    def __init__(
        self,
        item_id: str = "",
        *,
        no_data: bool = False,
        media: tuple[MediaFile, ...] = (),
        topic: str = "",
    ) -> None:
        super().__init__(item_id)
        self.no_data = no_data
        self.media = media
        self.topic = topic


class MeetingTranscriptGone(NoTranscript):
    """The meeting transcript of an instance with no cloud transcript was deleted, or is in
    the store's trash: given up, and never read again at that revision."""


class TranscriptOffHost(Exception):
    """The recording's transcript link is not on the store's own hosts, so the
    token is never sent to it."""


class ParticipantsUnreadable(Exception):
    """A participants read that got no answer (a 5xx, a timeout, a body that does not
    decode): the instance waits, and is never written as having no participants."""


@dataclass(frozen=True)
class Session:
    provider: str
    # Kept out of repr, so a logged or raised session never shows the token.
    token: str = field(repr=False)
    scopes: frozenset[str] = frozenset()

    @property
    def participants_readable(self) -> bool:
        """Whether the token holds a scope that reads past participants."""
        return bool(self.scopes & recording.PARTICIPANT_SCOPES)


@dataclass(frozen=True, slots=True)
class ZoomRecording:
    """What an instance's recording says of itself before its transcript is read."""

    topic: str  # whitespace collapsed, control characters removed, at most TOPIC_CHARS
    share_url: str  # as the store gave it; stored only through `recording.zoom_share_link`
    files: tuple[Mapping[str, Any], ...]  # its completed transcript files, in listing order
    participants: tuple[Participant, ...]  # deduplicated; () when unknown
    # The `user_key` of the user whose listing found it; '' for a listed meeting id.
    host_key: str = ""
    # The meeting transcript read in place of cloud transcript files; None with files.
    meeting: recording.Ready | None = None
    # Who reads its copy, for a source whose audience is each meeting's attendees; None
    # for one every reader of the namespace reads.
    access: access_list.AccessList | None = None


def _provider_error(provider: object) -> str:
    if provider == "meet":
        return "Meet recording sync is retired; use gdrive for exported transcript documents"
    return "unsupported recording provider; only zoom is supported"


async def open_session(provider: str, credential: str) -> Session:
    """A store session from the credential; recording.CredentialRefused when refused."""
    if provider != "zoom":
        raise recording.VendorError(_provider_error(provider))
    got = await recording.zoom_token(credential)
    return Session(provider, got.token, got.scopes)


class ParticipantsState(NamedTuple):
    """Whether the credential reads past meetings' participants, and the scope it lacks
    when it does not: what probe, check, list and inspect answer as `participants` and
    `missing_scope`."""

    state: Literal["available", "unavailable"]
    missing_scope: str


def participants_state(session: Session) -> ParticipantsState:
    """The credential's participant reads, from its scopes alone."""
    if session.participants_readable:
        return ParticipantsState("available", "")
    return ParticipantsState("unavailable", recording.PARTICIPANTS_SCOPE_NAMED)


def missing_scopes(
    scopes: frozenset[str], rs: recording_scope.RecordingScope
) -> list[dict[str, str]]:
    """Each option of `rs` the credential's `scopes` cannot serve, as `{feature, scope}`
    with the first scope it lacks: `meeting_transcripts` with `transcripts: all`, and
    `summaries` with `summaries` on (a source read by scope also lists them). The
    participant scope is `participants_state`'s."""
    wanted: list[tuple[str, tuple[str, ...]]] = []
    if rs.transcripts == "all":
        wanted.append(("meeting_transcripts", recording.MEETING_TRANSCRIPT_SCOPES))
    if rs.summaries:
        wanted.append(("summaries", recording.SUMMARY_SCOPES))
        if rs.scope != "ids":
            wanted.append(("summaries", recording.SUMMARY_LIST_SCOPES))
    missing: dict[str, str] = {}
    for feature, feature_scopes in wanted:
        if feature not in missing and (scope := recording.lacking(scopes, feature_scopes)):
            missing[feature] = scope
    return [{"feature": f, "scope": scope} for f, scope in missing.items()]


def _since(stamp: str) -> str:
    """`stamp` less SETTLE_S, as the stores write times; '' for a full listing."""
    seen = parse_time(stamp) if stamp else None
    if seen is None:
        return ""
    settle = timedelta(seconds=recording_scope.SETTLE_S)
    return (seen - settle).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(stamp: str) -> str:
    """`2026-01-02 10:00 UTC` from an RFC 3339 time."""
    seen = parse_time(stamp)
    return seen.strftime("%Y-%m-%d %H:%M UTC") if seen is not None else stamp


async def list_recordings(
    session: Session, ids: list[str], *, stamp: str = ""
) -> tuple[list[dict[str, Any]], list[str]]:
    """The recordings of every configured id, every one (no `stamp`) or those since
    the stamp, and the errors of the ids the account cannot see or read
    (`<what>: http_404`, `<what>: http_403`). Any other failure raises: the
    listing is the turn's."""
    if session.provider != "zoom":
        raise recording.VendorError(_provider_error(session.provider))
    since = _since(stamp)
    items: list[dict[str, Any]] = []
    lost: list[str] = []
    for one in ids:
        try:
            items.extend(await _zoom_listing(session.token, one, since))
        except recording.NotFound as e:
            lost.append(str(e))
        except recording.CredentialRefused as e:
            # A 403 on one id is that meeting lost to the account, not a
            # refused credential: the token exchange said the credential holds, and
            # the other ids are still read.
            if e.status != 403:
                raise
            lost.append(str(e))
    # An instance listed under multiple configured ids is handled once.
    unique: dict[str, dict[str, Any]] = {}
    for f in items:
        unique.setdefault(f["id"], f)
    return list(unique.values()), lost


async def _zoom_listing(token: str, meeting_id: str, since: str) -> list[dict[str, Any]]:
    if not since:
        oldest = datetime.now(UTC) - timedelta(days=ZOOM_LISTING_DAYS)
        since = oldest.strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for instance in await recording.zoom_instances(token, meeting_id):
        uuid = str(instance.get("uuid") or "")
        started = str(instance.get("start_time") or "")
        if not recording.valid_uuid(uuid) or started < since:
            continue
        out.append(listing_item(uuid, meeting_id, started))
    return out


def listing_item(
    uuid: str,
    meeting_id: str,
    started: str,
    *,
    described: Mapping[str, Any] | None = None,
    host_key: str = "",
) -> dict[str, Any]:
    """A listed meeting instance as the pass handles it: its id, address and revision
    (its start), and `start` apart from the revision. A dated listing's entry carries what
    it `described` of the instance (topic, share link, files), which `describe` reads with
    no request, and the `user_key` of the user it was listed for; with no completed
    transcript file among them its revision is its start with MEETING_REVISION, so a later
    listing that shows the files reads it as changed."""
    item: dict[str, Any] = {
        "id": uuid,
        "name": f"Meeting {meeting_id} {_day(started)}",
        "modifiedTime": started,
        "start": started,
        "uri": f"https://api.zoom.us/v2/meetings/{recording.uuid_path(uuid)}/recordings",
        "meeting_id": meeting_id,
    }
    if described is not None:
        item |= {"recording": dict(described), "host_key": host_key}
        if not _transcript_files(described):
            item["modifiedTime"] = started + MEETING_REVISION
    return item


def listing_meta(f: Mapping[str, Any]) -> ItemMeta:
    """What a listed meeting instance says of itself before its transcript is read: its
    start is its item time. A listing names no participant."""
    when = parse_time(str(f.get("start") or ""))
    return ItemMeta(
        item_id=str(f["id"]),
        address=str(f["uri"]),
        item_type="meeting_transcript",
        item_time=when,
        title=str(f.get("name") or ""),
        meeting_id=str(f.get("meeting_id") or ""),
        starts_at=when,
    )


def _topic(raw: object) -> str:
    """A meeting's topic as Loom keeps it: whitespace collapsed, control characters
    removed, at most TOPIC_CHARS."""
    spaced = " ".join(str(raw or "").split())  # a tab or a line break is a space
    text = "".join(c for c in spaced if not unicodedata.category(c).startswith("C"))
    return " ".join(text.split())[:TOPIC_CHARS]


def _transcript_files(found: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """A recording's completed transcript files, in listing order."""
    return [
        f
        for f in (found or {}).get("recording_files") or []
        if isinstance(f, dict)
        and f.get("file_type") == "TRANSCRIPT"
        and f.get("status", "completed") == "completed"
    ]


def has_transcript(found: Mapping[str, Any] | None) -> bool:
    """Whether a recording (a dated listing's entry, or the store's answer for one
    instance) holds a completed transcript file, so none of its media is transcribed."""
    return bool(_transcript_files(found))


def media_files(found: Mapping[str, Any] | None) -> tuple[MediaFile, ...]:
    """A recording's completed files a transcriber can take, audio before video, each type
    in listing order."""
    files = [
        f
        for f in (found or {}).get("recording_files") or []
        if isinstance(f, dict)
        and f.get("file_type") in recording.MEDIA_FILE_TYPES
        and f.get("status", "completed") == "completed"
        and f.get("id")
    ]
    order = list(recording.MEDIA_FILE_TYPES)
    files.sort(key=lambda f: order.index(f["file_type"]))
    return tuple(MediaFile(str(f["id"]), str(f["file_type"]), _size(f)) for f in files)


def _size(f: Mapping[str, Any]) -> int | None:
    size = f.get("file_size")
    return size if type(size) is int and size >= 0 else None


def meeting_title(topic: str, start: datetime) -> str:
    """A new instance's title: its topic and start."""
    return f"{topic} · {start:%Y-%m-%d %H:%M} UTC"


def _attended(meta: ItemMeta, people: Sequence[Participant], known: bool) -> ItemMeta:
    """`meta` with the instance's participants, as a participant rule reads them."""
    return replace(
        meta,
        participant_emails=tuple(sorted({p.email for p in people if p.email})),
        participant_names=tuple(p.name for p in people),
        participants_known=known,
    )


def _participants_of(rows: Sequence[Mapping[str, Any]]) -> tuple[Participant, ...]:
    """The store's participant rows as people: an email lower-cased, deduplicated by
    email, else by name (`normalize_name`), the first row that carries the store's user id
    kept, else the first row; a row with neither is dropped. An email is verified only on
    a row that carries the store's user id, an account the store authenticated; any other
    row's email is unattested."""
    people: dict[tuple[str, str], Participant] = {}
    for row in rows:
        name = str(row.get("name") or "").strip()[:NAME_CHARS]
        email = str(row.get("user_email") or "").strip().lower()
        user_id = str(row.get("id") or "")
        key = ("email", email) if email else ("name", normalize_name(name))
        if key[1] and (key not in people or (user_id and not people[key].store_id)):
            people[key] = Participant(name, email, user_id, email_verified=bool(email and user_id))
    return tuple(people.values())


def _uuid_of(address: str) -> str | None:
    """The instance uuid of a stored recording's address; None for any other address."""
    parts = urlsplit(address).path.split("/")
    if len(parts) < 2 or parts[-1] != "recordings":
        return None
    uuid = parts[-2]
    # `uuid_path` encodes a uuid twice when it starts with `/` or holds `//`; a uuid
    # holds no `%`, so decoding until none is left gives it back.
    for _ in range(2):
        if "%" in uuid:
            uuid = unquote(uuid)
    return uuid if recording.valid_uuid(uuid) else None


class ZoomDiscussionSource:
    """The discussion contract (`discussion.DiscussionSource`) for a Zoom source: the
    listing, then per instance `describe` (topic, share link, participants), `download`
    (every completed transcript file) and `render` (the text and its turn map)."""

    def __init__(
        self,
        src: KnowledgeSource,
        session: Session,
        *,
        recording_links: bool,
        fleet_reads_options: bool,
        follows_store: bool = False,
        scope: recording_scope.RecordingScope | None = None,
    ) -> None:
        self.src = src
        self.session = session
        self.recording_links = recording_links
        # While the source follows the store (off once a re-read finds it turned off), the
        # addresses of the instances the store answered deleted or trashed this turn, until
        # `record_store_deleted` records them, and how many meetings it recorded.
        self.follows_store = follows_store
        self.deleted_to_record: set[str] = set()
        self.store_deleted_count = 0
        # The source's options, `scope` when the caller parsed them already; a config this
        # build does not read (one the turn backfill reads a stored transcript of) takes the
        # defaults.
        self.scope = (
            scope
            or recording_scope.stored_or_none(src.config)
            or recording_scope.RecordingScope("zoom")
        )
        # The options the credential cannot serve, each with the scope it lacks: such an
        # option asks the store nothing. Neither asks it anything either while a process
        # older than their marker runs (`fleet_reads_options` False, `machines.fleet_at`):
        # its store check would ask about a meeting transcript's copy or a summary as about
        # a cloud transcript, and find it missing.
        self.missing_scopes = missing_scopes(session.scopes, self.scope)
        lacking = {m["feature"] for m in self.missing_scopes}
        self.meeting_transcripts = (
            fleet_reads_options
            and self.scope.transcripts == "all"
            and "meeting_transcripts" not in lacking
        )
        self.summaries = fleet_reads_options and self.scope.summaries and "summaries" not in lacking
        self.listed: dict[str, dict[str, Any]] = {}  # the listing's raw items, by id
        self.lost: list[str] = []  # the configured ids the account cannot read
        self.files_skipped = 0  # instances written from their first file alone
        # The copies of an attendees audience written whose participants the store did not
        # answer: their lists name the host and the groups alone.
        self.participants_unknown = 0
        # The map each instance written this turn was rendered from, before the speaker
        # suppression and the opt-out relabel, until its summary step (`summary_step`).
        self.written_maps: dict[str, TurnMap] = {}
        # The access list each instance written this turn for a source whose audience is
        # each meeting's attendees was written with, until its summary step.
        self.written_access: dict[str, access_list.AccessList] = {}
        # The full listing the turn belongs to, None outside one, and the instances whose
        # summary was judged with nothing to write in it, each at what it was judged on
        # (`judge_in`).
        self.judged_in: str | None = None
        self.judged: dict[str, str] = {}

    def judge_in(self, detail: Mapping[str, Any], listing: str | None) -> None:
        """Start the turn in `listing`, the full listing it belongs to (None for a turn
        outside one), with the instances judged in it (`recording_summaries.judged_of`)."""
        self.judged_in = listing
        self.judged = recording_summaries.judged_of(detail, listing)

    async def list_items(self, since: datetime | None) -> list[ItemMeta]:
        """Every listed instance (all of ZOOM_LISTING_DAYS when `since` is None, else
        since `since` less SETTLE_S), as its listing describes it."""
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if since else ""
        ids = list(self.src.config.get("ids") or [])
        items, self.lost = await list_recordings(self.session, ids, stamp=stamp)
        items = [{**f, "uri": stored_uri(self.src, f["uri"])} for f in items]
        self.listed = {f["id"]: f for f in items}
        return [listing_meta(f) for f in items]

    async def describe(self, meta: ItemMeta) -> tuple[ItemMeta, ZoomRecording]:
        """The instance's recording: its topic and participants on its meta (the
        listing's title kept), its share link and its transcript files, or its meeting
        transcript when it has no completed transcript file (`_meeting_transcript`)."""
        listed = self.listed.get(meta.item_id, {})
        found = listed.get("recording")
        if found is None:
            found = await recording.zoom_recording(self.session.token, meta.item_id)
        found = found or {}
        files = _transcript_files(found)
        meeting = None if files else await self._meeting_transcript(meta.item_id, found)
        topic = _topic(found.get("topic") or (meeting.topic if meeting is not None else ""))
        people, known = await self.participants(meta.item_id)
        described = _attended(replace(meta, topic=topic), people, known)
        host = str(listed.get("host_email") or "")
        at = datetime.now(UTC)
        access = recording_kind.access(host, people, self.scope, at, known=known)
        return described, ZoomRecording(
            topic,
            str(found.get("share_url") or ""),
            tuple(files),
            people,
            host_key=str(listed.get("host_key") or ""),
            meeting=meeting,
            access=access,
        )

    async def _meeting_transcript(self, uuid: str, found: Mapping[str, Any]) -> recording.Ready:
        """The meeting transcript of an instance with no completed cloud transcript file,
        whose recording is `found`. With no request, NoTranscript when the source reads
        cloud transcripts alone, the token holds no meeting-transcript scope (probe, check,
        list and inspect name the scope) or a process older than the option runs; else
        NoTranscript while the store makes it, and MeetingTranscriptGone when it was
        deleted or trashed. The store saying it has none sets `no_data` only for an
        instance with no cloud recording: a cloud recording still processing may yet list
        a transcript file. Each NoTranscript carries the recording's media files and
        topic."""
        files, topic = media_files(found), _topic(found.get("topic"))
        if not self.meeting_transcripts:
            raise NoTranscript(uuid, media=files, topic=topic)
        match await recording.meeting_transcript(self.session.token, uuid):
            case recording.Ready() as ready:
                return ready
            case recording.Gone():
                raise MeetingTranscriptGone(uuid)
            case recording.NoData():
                no_data = not found.get("recording_files")
                raise NoTranscript(uuid, no_data=no_data, media=files, topic=topic)
            case _:
                raise NoTranscript(uuid, media=files, topic=topic)

    async def people(self, uuid: str) -> tuple[Participant, ...]:
        """The instance's participants as the store gives them now (`participants`)."""
        return (await self.participants(uuid))[0]

    async def participants(self, uuid: str) -> tuple[tuple[Participant, ...], bool]:
        """The instance's participants and whether the store has participant data for
        this credential. A refusal (a 4xx other than 401 and 429: a plan or an age the
        store does not report) is none known; a rate limit and a 401 raise for the
        turn; no answer raises ParticipantsUnreadable."""
        if not self.session.participants_readable:
            return (), False
        try:
            rows = await recording.zoom_participants(self.session.token, uuid)
        except recording.RateLimited:
            raise
        except recording.VendorError as e:
            if e.status == 401:
                raise
            if e.refused:  # the status decides; no body is kept
                return (), False
            raise ParticipantsUnreadable(sync.client_error(e)) from None
        return _participants_of(rows), True

    async def download(self, rec: ZoomRecording) -> tuple[str, ...]:
        """Each transcript file's text, in listing order (a meeting transcript is one
        file), under one size bound shared by the files: TooLarge when the first alone
        passes it; a later file past it ends the downloads with the files read so far.
        TranscriptOffHost before any download when a file's link is off the store's
        hosts."""
        if rec.meeting is not None:
            urls = [rec.meeting.url]
        else:
            urls = [str(f.get("download_url") or "") for f in rec.files]
        if not all(recording.zoom_download_allowed(url) for url in urls):
            raise TranscriptOffHost()
        left = int(settings.knowledge_source_sync_max_file_bytes)
        texts: list[str] = []
        for url in urls:
            if left <= 0:
                break
            try:
                text = await recording.zoom_download(self.session.token, url, max_bytes=left)
            except recording.TooLarge:
                if not texts:
                    raise
                break
            texts.append(text)
            left -= len(text.encode())
        return tuple(texts)

    def render(
        self, meta: ItemMeta, rec: ZoomRecording, texts: Sequence[str], *, new: bool
    ) -> DiscussionItem:
        """The instance's document from its downloaded `texts`, with no I/O: the
        transcript and its turn map (the link only with recording links on), titled by
        its topic and start when it is `new`, else by its listing name. Its metadata
        names the meeting id alone. NoTranscript for a transcript with no spoken text."""
        if rec.meeting is not None:  # one file, timed from the meeting's start
            merged = merge_transcript_files([(meta.starts_at, parse_vtt(texts[0]))])
        else:
            merged = self._merged(rec, texts)
        if not any(e.text for e in merged.entries):
            raise NoTranscript(meta.item_id)
        link = recording.zoom_share_link(rec.share_url) if self.recording_links else ""
        text, turn_map = recording_turn_map(
            merged.entries,
            recording_start=merged.recording_start,
            item_time=meta.item_time,
            topic=rec.topic,
            participants=rec.participants,
            recording_link=link,
            files=merged.files,
            file_shifts_ms=merged.shifts_ms,
        )
        # A changed title would mark the decisions citing a stored instance changed: only
        # a new one takes its topic (`titled_anew`).
        title = meta.title
        if new and rec.topic and meta.item_time is not None:
            title = meeting_title(rec.topic, meta.item_time)
        metadata = meeting_id_metadata(meta.meeting_id)
        if rec.host_key:
            metadata["source_host_key"] = rec.host_key
        return DiscussionItem(meta, title, text, turn_map, metadata)

    def _merged(self, rec: ZoomRecording, texts: Sequence[str]) -> MergedTranscript:
        """Every file's cues on the first file's timeline, when every file was read and
        names its recording start; else the first file alone, counted skipped."""
        starts = [parse_time(str(f.get("recording_start") or "")) for f in rec.files]
        if len(rec.files) > 1 and (len(texts) < len(rec.files) or None in starts):
            self.files_skipped += 1
            return merge_transcript_files([(starts[0], parse_vtt(texts[0]))])
        return merge_transcript_files(
            [(start, parse_vtt(text)) for start, text in zip(starts, texts, strict=True)]
        )

    async def fetch(self, meta: ItemMeta, *, new: bool = True) -> DiscussionItem:
        """`describe`, `download`, then `render`."""
        described, rec = await self.describe(meta)
        return self.render(described, rec, await self.download(rec), new=new)

    async def gone(self, address: str) -> bool | None:
        """True when the store answers that the stored instance's recording is deleted or
        in the trash (`recording.recording_answer`: a 404 with code 3301, or its files
        marked deleted); False when it answers with the recording; None when it cannot
        tell."""
        uuid = _uuid_of(address)
        if uuid is None:
            return None
        source = source_key(self.src.org, self.src.namespace, self.src.name)
        try:
            answer = await recording.recording_state(self.session.token, uuid, source=source)
        except recording.VendorError:
            return None
        return _GONE.get(answer)


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """List the source's recordings and write the transcripts not stored yet; with
    recording links off, first blank every stored link, and with them on, mark them
    stored before any is written and add them to maps written without one. A source read
    by scope walks its users' dated listings (`recording_discovery`). A source whose
    audience is each meeting's attendees runs in the namespace's mirror, from its own
    state and stamp there, and vouches for its copies' lists at the end (`_vouch`);
    `state` is then the namespace row, which holds only its request."""
    if not recording_mirrored(src):
        detail = json_object(state.get("detail", ""))
        return (await _turn(src, detail, state.get("state_value", ""), run))[0]
    async with source_sync_mirror.in_mirror(src, state) as (src, detail, stamp):
        started = datetime.now(UTC)
        vouched = await _vouched_or_cleared(src, detail)
        result, rs = await _turn(src, detail, stamp, run)
        result.mirror = src.mirror
        # Charge or hold dependency failures first, so the listing's note leads the error
        # they set.
        await sync.resolve_uncharged(src, result)
        # A turn that opened the store on the source's credential vouches for its start,
        # whatever cut it short after (the store's rate limit, one listing's failure).
        if rs is not None and result.status not in _NO_VOUCH:
            await _vouch(src, rs.audience_groups, started, result, vouched)
    return result


def _groups_digest(groups: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(groups).encode()).hexdigest()


async def _vouched_or_cleared(src: KnowledgeSource, detail: Mapping[str, Any]) -> str:
    """The digest of the groups every stored copy's list names, from the turn's own state
    `detail`; '' when no rewrite of every list vouches for them. One that is not of the
    source's groups now is cleared in the stored state before the turn writes a copy with
    them, so a turn that ends or raises before its rewrite leaves no digest that the
    lists it wrote contradict."""
    vouched = str(detail.get(GROUPS_VOUCHED) or "")
    rs = recording_scope.stored_or_none(src.config)
    if vouched and rs is not None and vouched != _groups_digest(rs.audience_groups):
        await source_sync_mirror.save_own_detail(src, {GROUPS_VOUCHED: ""})
        return ""
    return vouched


async def _vouch(
    src: KnowledgeSource,
    groups: tuple[str, ...],
    started: datetime,
    result: sync.TurnResult,
    vouched: str,
) -> None:
    """Bring every stored copy's groups to the source's `groups`, then record the listing
    that lets the copies be read, vouched at `started`. A copy's emails are its meeting's
    attendees, read when the copy is written, which no later read changes: the groups are
    the one part of its list that can go stale, so a listing never vouches for a group the
    source no longer names. The copies are read only when `vouched`, the digest of the
    groups the last rewrite of every list left (`_vouched_or_cleared`), is not of `groups`:
    otherwise every list names them already, those this turn wrote included. A list left
    unwritten, or a publication owed, holds the listing back
    (`source_sync_mirror.write_listing`), and the note that says why comes ahead of the
    turn's error and its other notes (`source_sync_mirror.lead`)."""
    digest = _groups_digest(groups)
    if vouched == digest:
        await source_sync_mirror.write_listing(src, None, result, owed="", vouched=started)
        return
    # A head whose row ClickHouse does not have yet is not among the copies read, so one
    # owed then leaves the listing vouching for a list not brought up to date.
    owed = await documents.publications_owed(src.org, src.mirror, mirror_uri_suffix(src.source_id))
    with sequential_reads():  # a replica behind the last turn would show an older list
        copies = await source_store.every_copy(src.org, *home(src))
    all_written = True
    batch_size = source_sync_mirror.REWRITE_BATCH
    for start in range(0, len(copies), batch_size):
        pass_context.check_stop()  # write_lists checks only for a batch it writes
        held = {c["source_uri"]: c["access_json"] for c in copies[start : start + batch_size]}
        held |= await documents.committed_lists(src.org, src.mirror, list(held))
        changed: dict[str, access_list.AccessList] = {}
        for uri, raw in held.items():
            stored = access_list.from_json(raw)
            # An unread list admits nobody, and keeps admitting nobody.
            fixed = stored if stored.unread else replace(stored, groups=groups)
            if fixed != stored:  # replace() spells the groups as every list does
                changed[uri] = fixed
        if unwritten := await source_sync_mirror.write_lists(src, changed):
            # A listing must not vouch for a list it could not write; later batches go on.
            source_sync_mirror.lead(result, source_sync_mirror.unwritten_note(unwritten))
            all_written = False
    if all_written:
        if not owed:  # every copy was read, and its list names the groups now
            result.kind_state[GROUPS_VOUCHED] = digest
        await source_sync_mirror.write_listing(src, None, result, owed=owed, vouched=started)


async def _turn(
    src: KnowledgeSource, detail: dict[str, Any], stamp: str, run: sync.Pass
) -> tuple[sync.TurnResult, recording_scope.RecordingScope | None]:
    """The turn on the sync state `detail` and the stamp of an ids scope's last listing,
    and the source's scope once the turn opened the store on its credential (None when it
    did not)."""
    result = sync.TurnResult()
    provider = src.config.get("provider")
    if provider != "zoom":
        status = "provider_removed" if provider == "meet" else "failed"
        result.fail(status, _provider_error(provider))
        return result, None
    rs = recording_scope.stored_or_none(src.config)
    if rs is None:
        result.fail("failed", "the source's config is not one this build reads")
        return result, None
    links, follows_store = await _switches(src)
    applied = await _links_first(src, links, detail, run, result)
    credential = source_ops.credential_of(src)
    if not credential:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result, None
    try:
        session = await open_session(src.config["provider"], credential)
    except recording.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return result, None
    except recording.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return result, None
    except recording.VendorError as e:
        result.fail("failed", sync.client_error(e))
        return result, None
    source = ZoomDiscussionSource(
        src,
        session,
        recording_links=links,
        fleet_reads_options=await instances.fleet_at_cached(
            recording_scope.RECORDING_CONTENT_MIGRATION
        ),
        follows_store=follows_store,
        scope=rs,
    )
    result.kind_state["participants"] = participants_state(session)._asdict()
    result.kind_state["missing_scopes"] = source.missing_scopes
    result.kind_state |= dict.fromkeys(recording_summaries.COUNTS, 0)
    if rs.scope == "ids":
        await _listed_turn(src, stamp, detail, run, result, source)
    else:
        from server.knowledge.app import recording_discovery  # it builds on this module

        await recording_discovery.turn(src, detail, run, rs, result, source)
    # The meeting transcripts the store answered deleted that the turn has not recorded
    # yet: a scope records a user's trash once their window is written.
    await record_store_deleted(src, source)
    result.kind_state |= _store_deleted(detail, source)
    # This turn's counts: the instances written from their first transcript file alone,
    # those with no transcript (yet), waiting or given up, and for an attendees audience
    # the copies written for their host and groups alone: a count, not a reason, since
    # each was written.
    result.kind_state["transcript_files_skipped"] = source.files_skipped
    result.kind_state["no_transcript"] = result.reasons.get("no_transcript", 0)
    if rs.audience == "participants":
        result.kind_state["participants_unknown"] = source.participants_unknown
    if result.status == "too_many_users":
        return result, rs  # an account over the bound retires and writes nothing
    # The summaries whose transcript a person's delete, a retirement or an erasure took.
    await recording_summaries.sweep(src, run, result, detail, summaries=rs.summaries)
    # A turn the store stopped (its rate limit, a refused token) asks it nothing more.
    if links and not applied["applied"] and result.status not in _STORE_STOPPED:
        result.kind_state["links"] = await _links_on_leg(src, source, applied, run)
    # A full listing ended: a scope's walk records its end itself (`recording_discovery`).
    if rs.scope == "ids":
        ended = result.full and result.complete
    else:
        ended = "full_listed_at" in result.kind_state
    recording_summaries.keep_judged(result, source.judged, source.judged_in, listing_ended=ended)
    return result, rs


async def _listed_turn(
    src: KnowledgeSource,
    stamp: str,
    detail: dict[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
    source: ZoomDiscussionSource,
) -> None:
    """An ids scope's turn: every listed instance of its meetings, since the stamp less
    SETTLE_S or, in full, over ZOOM_LISTING_DAYS."""
    result.full = bool(detail.get("full")) or parse_time(stamp) is None or sync.full_due(detail)
    # A full listing goes on over full turns until one completes it, which moves
    # `full_listed_at`.
    source.judge_in(detail, str(detail.get("full_listed_at") or "") if result.full else None)
    sync.start_waits(result, detail)
    listed_at = datetime.now(UTC)
    try:
        metas = await source.list_items(None if result.full else parse_time(stamp))
    except recording.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return
    except recording.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return
    except recording.VendorError as e:
        result.fail("failed", sync.client_error(e))
        return
    if source.lost:
        result.fail("failed", source.lost[0][:200])
    items = list(source.listed.values())
    result.documents_seen = len(items)
    newest = max((f["modifiedTime"] for f in items), default="")
    result.newest = sync.capped(newest, listed_at)
    if result.full and result.complete:
        listed_ids = {f["id"] for f in items}
        result.waits = {k: v for k, v in result.waits.items() if k in listed_ids}
    stored = await sync.stored_copies_with_room(src, result, listed=[f["uri"] for f in items])
    # Newest first: a turn cut at its document bound leaves the oldest for the next.
    for meta in sync.newest_first(metas, key=lambda m: source.listed[m.item_id]):
        f = source.listed[meta.item_id]
        prior = stored.get(f["id"])
        if (
            not result.full
            and prior is not None
            and prior["source_revision"]
            in (f["modifiedTime"] + MEETING_REVISION, media.machine_revision(f["modifiedTime"]))
        ):
            # A stored meeting transcript, or a transcriber's copy of an instance that had
            # none, is read again on a full turn alone, which finds a store transcript
            # made since: an incremental turn neither describes it nor charges the pass bound.
            f["modifiedTime"] = prior["source_revision"]
        write = functools.partial(fetch_and_write, src, source, f, meta, run, result, prior=prior)
        if not await sync.sync_item(src, f, f["uri"], prior, run, result, write, meta=meta):
            break
        if not await summary_step(src, source, f, meta, stored, run, result):
            break


async def _switches(src: KnowledgeSource) -> tuple[bool, bool]:
    """The source's recording links and follow-the-store switches, from one read: the
    gate's controls in a gated turn, else the controls row now. Both off when the row does
    not decode or cannot be read, so such a turn stores no link and records no deletion."""
    gate = source_gate.current()
    if gate is not None:
        return gate.controls.recording_links, gate.controls.follow_store
    try:
        controls = await source_controls.controls_of(src)
    except ControlsUnreadable:
        return False, False
    return controls.recording_links, controls.follow_store


async def _links_first(
    src: KnowledgeSource,
    links: bool,
    detail: Mapping[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
) -> dict[str, Any]:
    """The turn's links work before the credential is read, since an admin who turned
    links off may have revoked the app too: with links off, blank every stored link;
    with them on, mark them stored before any is written. Answers the state's `links` as
    the turn goes on with them."""
    applied = _applied_links(detail)
    if not links and (applied["applied"] or applied["stored"]):
        result.kind_state["links"] = await _links_off_leg(src, run, applied)
    if links and not applied["stored"]:
        applied = await _mark_links_stored(src, applied)
    if links:
        result.kind_state["links"] = applied
    return applied


async def record_store_deleted(src: KnowledgeSource, source: ZoomDiscussionSource) -> None:
    """A `store_deleted` candidate under the source's follow change id for each live copy,
    transcript and summary, of the instances the store answered deleted or trashed since
    the last call (`source.deleted_to_record`), for the governance pass to remove.
    Following is read again first, so a switch turned off during the turn records nothing
    and the rest of the turn finds nothing more, and once more after, written or failed,
    so candidates written as it went off are cancelled. A meeting with a copy recorded
    while the source still follows counts once in `source.store_deleted_count`."""
    deleted, source.deleted_to_record = source.deleted_to_record, set()
    if not deleted:
        return
    if not await store_check.follows(src):
        source.follows_store = False
        return
    summaries = (a for u in deleted if (a := summary_address(u)) is not None)
    asked = sorted({*deleted, *summaries})
    live = await source_store.copies_at(src.org, src.namespace, source_tag(src.name), asked)
    if not live:
        return
    try:
        await document_removals.record_candidates(
            src.org,
            src.namespace,
            sorted(live),
            cause="store_deleted",
            source=src,
            change_id=follow_change_id(src.source_id),
            deletes_at=None,
            # The store named each meeting: in its trash, or in its answer about it.
            decided=document_removals.decided_for(src, "lookup"),
        )
    finally:
        source.follows_store = await store_check.cancel_unfollowed(src)
    if source.follows_store:
        source.store_deleted_count += len({transcript_address(u) or u for u in live})


def _store_deleted(detail: Mapping[str, Any], source: ZoomDiscussionSource) -> dict[str, Any]:
    """The sync state's `store_deleted`: the meetings recorded since the last full listing
    began (`_STORE_DELETED_IN`, the listing `source.judged_in` names), this turn's added.
    The first turn of a full listing counts again from 0, and a turn outside one adds to
    the count; 0 once the source no longer follows the store."""
    if not source.follows_store:
        return {"store_deleted": 0, _STORE_DELETED_IN: None}
    counted, listing = detail.get("store_deleted"), detail.get(_STORE_DELETED_IN)
    if source.judged_in is not None and source.judged_in != listing:
        counted, listing = 0, source.judged_in
    carried = counted if type(counted) is int else 0
    return {"store_deleted": carried + source.store_deleted_count, _STORE_DELETED_IN: listing}


def transcript_completed_at(files: Sequence[Mapping[str, Any]]) -> datetime | None:
    """When the last of a recording's completed transcript files ended; None when none
    says."""
    ends = [parse_time(str(f.get("recording_end") or "")) for f in files]
    return max((e for e in ends if e is not None), default=None)


def titled_anew(prior: Mapping[str, str] | None) -> bool:
    """Whether an instance's write is titled by its topic, as a new one is: no copy is
    stored, or the stored one is a meeting transcript or a transcriber's, titled so when it
    was written, which the store's transcript now replaces."""
    if prior is None:
        return True
    revision = prior["source_revision"]
    return revision.endswith(MEETING_REVISION) or media.is_machine(revision)


async def fetch_and_write(
    src: KnowledgeSource,
    source: ZoomDiscussionSource,
    f: dict[str, Any],
    meta: ItemMeta,
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    prior: Mapping[str, str] | None,
) -> str:
    """Read and write one recording's transcript (`prior`: its stored copy): `written`,
    `skipped` (another writer took the address during the fetch), `waiting`, `given_up`,
    `no_transcript` (a recent recording with none yet, its check given back to the pass
    bound), `queued` or `unchanged` for a meeting with none that is transcribed
    (`_without_transcript`), or `stop`, as `sync.sync_item` expects."""
    new = titled_anew(prior)
    try:
        described, rec = await source.describe(meta)
        # `described` holds the topic and participants: what a title or participant rule
        # judges of the instance before any transcript file is downloaded. A match is
        # remembered, so the next listing skips it with no describe.
        if (gate := source_gate.current()) is not None and (reason := gate.check(described)):
            gate.remember(reason, described)
            result.skipped += 1
            return "skipped"
        item = source.render(described, rec, await source.download(rec), new=new)
    except MeetingTranscriptGone:
        if source.follows_store:
            source.deleted_to_record.add(f["uri"])
        return sync.give_up(f, result, "no_transcript")
    except NoTranscript as e:
        return await _without_transcript(src, source, f, meta, run, result, e, prior)
    except TranscriptOffHost:
        return sync.give_up(f, result, "transcript_off_host")
    except recording.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return "stop"
    except ParticipantsUnreadable as e:
        why = "participants_unreadable: " + sync.client_error(e)
        return sync.wait(f, result, "participants_unreadable", why)
    except recording.TooLarge:
        return sync.give_up(f, result, "too_large")
    except recording.VendorError as e:
        if e.status == 401:
            result.fail("credential_invalid", sync.client_error(e))
            return "stop"
        if e.refused:
            return sync.give_up(f, result, f"http_{e.status}")
        # A 5xx, a timeout, an answer that is not JSON: it may read next time.
        return sync.wait(f, result, sync.vendor_reason(e), sync.client_error(e))
    except Exception as e:  # noqa: BLE001 — one transcript's conversion must not stop the others
        log.warning("knowledge_source_sync: reading %s failed: %s", f["id"], e)
        return sync.wait(f, result, failures.failed_reason("fetch_failed", e), type(e).__name__)
    await sync.require_current(src)
    if rec.meeting is not None:
        f["modifiedTime"] = str(f.get("start") or "") + MEETING_REVISION
        completed_at = rec.meeting.completed_at
    else:
        completed_at = transcript_completed_at(rec.files)
    try:
        written = await discussion_writes.write_item(
            src,
            f,
            item,
            ingested_format="transcript",
            permissions=access_list.UNREAD if rec.access is None else rec.access,
            modified_at=completed_at or meta.starts_at,
        )
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, result, e)
    except ValidationError as e:
        # The write refuses this transcript whatever the pass: it will not go through.
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one transcript's write must not stop the others
        log.warning("knowledge_source_sync: writing %s failed: %s", f["id"], e)
        return sync.wait(f, result, failures.failed_reason("write_failed", e), type(e).__name__)
    if written and source.summaries:
        # The map before the speaker suppression and the opt-out relabel, so a person
        # either removes, one who never spoke included, withholds the summary; the summary
        # is read by whoever reads its transcript.
        source.written_maps[f["id"]] = item.turn_map
        if rec.access is not None:
            source.written_access[f["id"]] = rec.access
    if written and rec.access is not None and not described.participants_known:
        source.participants_unknown += 1
    return sync.counted(result, written)


async def _without_transcript(
    src: KnowledgeSource,
    source: ZoomDiscussionSource,
    f: dict[str, Any],
    meta: ItemMeta,
    run: sync.Pass,
    result: sync.TurnResult,
    e: NoTranscript,
    prior: Mapping[str, str] | None,
) -> str:
    """An instance the store has no transcript for (`e`). Until the meeting settled, read
    from its start and never from its listing revision, it is checked again, unless the
    store says none will come and the source does not transcribe. A settled one is given
    up, or, when the source transcribes and the store lists a media file, handed to a job
    (`media_sources.queue_item`) whose copy carries the revision `stt:<start>`: none while
    a copy stands (the machine copy until the store's transcript comes; a copy of the
    store's own transcript, which is never replaced by a machine one, gives the instance
    up as before), none with no route for its format (counted `no_extractor`, with
    nothing fetched), none for a file the listing says is past
    knowledge_stt_max_media_bytes (given up `too_large`, as a Drive file is), and none
    for an instance the gate's rules keep out (`_kept_out`). An instance whose job failed
    at its start with a code never submitted again is given up again before anything is
    read (`media_sources.given_up_for_good`), so a failed read that waits it cannot
    replace that code and let a later listing pay for its media again."""
    wants_job = source.scope.transcribe and bool(e.media)
    if meta.starts_at is None:  # a start that did not parse: never a job
        return sync.give_up(f, result, "no_transcript")
    if not recording_scope.settled(meta.starts_at, datetime.now(UTC)):
        if e.no_data and not wants_job:  # the store says none will come
            return sync.give_up(f, result, "no_transcript")
        run.left += 1  # a check that found no transcript fetched no document
        result.unconverted_for("no_transcript")
        return "no_transcript"
    if not wants_job:
        return sync.give_up(f, result, "no_transcript")
    start = str(f["start"])  # the bare start: never a meeting transcript's revision
    if prior is not None:
        if prior["source_revision"] == media.machine_revision(start):
            return "unchanged"  # the machine copy stands until the store's transcript comes
        if not media.is_machine(prior["source_revision"]):
            return sync.give_up(f, result, "no_transcript")  # the store's copy stands
    if reason := media_sources.given_up_for_good(f, result):
        return sync.give_up(f, result, reason)
    found = e.media[0]
    fmt, media_type = recording.MEDIA_FILE_TYPES[found.file_type]
    try:
        route = await extractors.media_route(fmt, media_type)
    except extractors.ExtractorUnavailable as ex:
        error = f"extractor_unavailable: {ex}"
        return sync.wait(f, result, "extractor_unavailable", error, service=ex.url)
    if route is None:
        # No wait entry: a route added later is used at the next listing.
        result.unconverted_for("no_extractor")
        return "skipped"
    if found.size is not None and found.size > settings.knowledge_stt_max_media_bytes:
        return sync.give_up(f, result, "too_large")  # the listing says so, as a Drive file's
    if kept := await _kept_out(source, f, meta, result, e.topic):
        return kept
    ref = MediaSourceRef(
        kind="recording",
        source_id=src.source_id,
        item_id=meta.item_id,
        file_id=found.file_id,
        revision=start,
        size_bytes=found.size,
        address=meta.address,
        host_key=str(f.get("host_key") or ""),
    )
    return await media_sources.queue_item(
        src, ref, fmt=fmt, media_type=media_type, route=route, f=f, turn=result
    )


async def _kept_out(
    source: ZoomDiscussionSource,
    f: dict[str, Any],
    meta: ItemMeta,
    result: sync.TurnResult,
    topic: str,
) -> str:
    """The outcome of an instance with no transcript that the turn's gate judges before
    its audio is sent, as `fetch_and_write` judges a written one before its transcript is
    downloaded: '' to queue it; `skipped` when a title or participant rule keeps it out,
    remembered so the next listing skips it with no describe, so no job is queued and no
    transcriber paid for a copy the write would refuse. Its topic is the recording's; its
    participants are read (one request) only when a participant rule needs them, and a
    failed read ends as `fetch_and_write` ends it."""
    gate = source_gate.current()
    if gate is None:
        return ""
    described = replace(meta, topic=topic)
    if gate.rules is not None and any(r.kind == "participant" for r in gate.rules.rules):
        try:
            described = _attended(described, *await source.participants(meta.item_id))
        except ParticipantsUnreadable as e:
            why = "participants_unreadable: " + sync.client_error(e)
            return sync.wait(f, result, "participants_unreadable", why)
        except recording.RateLimited:
            result.fail("rate_limited", "rate_limited")
            return "stop"
        except recording.VendorError as e:  # a 401: `participants` answers every other refusal
            result.fail("credential_invalid", sync.client_error(e))
            return "stop"
    if reason := gate.check(described):
        gate.remember(reason, described)
        result.skipped += 1
        return "skipped"
    return ""


@dataclass(frozen=True, slots=True)
class MachineCopy:
    """A meeting's copy made from a transcriber's transcript, ready to write: its title,
    its item and who reads it (None: every reader of the namespace)."""

    title: str
    item: DiscussionItem
    access: access_list.AccessList | None


async def machine_copy(
    src: KnowledgeSource,
    session: Session,
    ref: MediaSourceRef,
    upload: TranscriptUpload,
    by: TranscribedBy,
    coverage: Coverage,
) -> MachineCopy | None:
    """The copy of a meeting the store has no transcript for, from a transcriber's
    `upload` and the meeting read again at the store, since the job holds no name, time or
    person: titled by its topic and start as a new instance is, its participants (read
    with a participant scope) filling the turn map, which the write's opt-out relabel then
    applies, its host, participants and groups giving a participants audience's list, and
    its metadata naming the user a scope by user listed it for, as `render`'s does. None
    when the store no longer has the instance. A rate limit and a refused credential
    raise for the job; ParticipantsUnreadable when the participants read got no answer."""
    found = await recording.zoom_recording(session.token, ref.item_id)
    if found is None:
        return None
    start = parse_time(str(found.get("start_time") or "")) or parse_time(ref.revision)
    if start is None:
        return None
    # It reads the participants alone: no meeting transcript or summary.
    source = ZoomDiscussionSource(src, session, recording_links=False, fleet_reads_options=False)
    people, known = await source.participants(ref.item_id)
    topic = _topic(found.get("topic"))
    meeting = str(found.get("id") or "")
    title = meeting_title(topic or f"Meeting {meeting}".strip(), start)
    converted = media.media_turn_map(
        replace(upload, participants=people, started_at=start),
        threshold=settings.knowledge_transcript_low_confidence,
    )
    meta = ItemMeta(
        item_id=ref.item_id,
        address=ref.address,
        item_type="meeting_transcript",
        item_time=start,
        title=title,
        topic=topic,
        meeting_id=meeting,
        starts_at=start,
    )
    meta = _attended(meta, people, known)
    metadata = media_sources.transcribed_metadata(by, coverage) | meeting_id_metadata(meeting)
    if ref.host_key:  # the store check judges the copy by the user it was listed for
        metadata["source_host_key"] = ref.host_key
    host = str(found.get("host_email") or "").lower()
    access = recording_kind.access(host, people, source.scope, datetime.now(UTC), known=known)
    item = DiscussionItem(meta, title, converted.text, converted.turn_map, metadata)
    return MachineCopy(title, item, access)


async def summary_step(
    src: KnowledgeSource,
    source: ZoomDiscussionSource,
    f: Mapping[str, Any],
    meta: ItemMeta,
    stored: Mapping[str, dict[str, str]],
    run: sync.Pass,
    result: sync.TurnResult,
) -> bool:
    """The summary step of a listed instance, once the pass handled it, so a new summary
    takes its room under the source's bound after its transcript; False when the turn
    must stop listing. The summary of a transcript the pass just wrote is judged on the
    map it was written from, its read admitted with the transcript's fetch. That of a
    transcript stored at its revision is read when the turn's copies hold no summary and
    a dated listing names one or the turn is full, and when they hold one that a dated
    listing names at another change time or that is built from another revision of the
    transcript (one a speaker erasure rewrote, for instance); it is judged on the turn's
    copies, and only while the pass bound holds (`run.cut_by`: the turn is marked cut
    and stops). A transcriber's copy has no summary beside it on any turn: the store's
    summary is read once the store's own transcript replaces the copy. A meeting judged
    with nothing to write in the turn's listing (`judge_in`), at the same transcript and
    listed summary (`recording_summaries.judged_key`), is not judged again, and a new
    summary past the source's bound or the org's limit waits for room with none of the
    pass bound spent, so neither keeps a full listing from completing. Either step costs
    one of the pass bound, and a store that stopped the turn (its rate limit, a refused
    token) stops it too."""
    if not source.summaries:
        return True
    written_map = source.written_maps.pop(f["id"], None)
    permissions = source.written_access.pop(f["id"], None)
    if result.status in _STORE_STOPPED:
        return False
    key = recording_summaries.judged_key(f)
    copies = None
    if written_map is None:
        prior = stored.get(f["id"])
        if (
            prior is None
            or media.is_machine(prior["source_revision"])
            or (prior["source_revision"], prior["source_uri"]) != (f["modifiedTime"], f["uri"])
        ):
            return True
        kept = stored.get(f"{f['id']}/summary")
        # None: no summaries listing named it; '': one did, with no change time.
        listed = f.get("summary_revision")
        if kept is None:
            due = listed is not None or result.full
        else:
            due = kept["transcript_revision"] != prior["revision"] or listed not in (
                None,
                "",
                kept["source_revision"],
            )
        if not due or source.judged.get(f["id"]) == key:
            return True
        if kept is None and not await sync.room_for_new(src, result):
            return True
        if bound := run.cut_by():
            result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return False
        copies = {d["source_uri"]: d for d in (prior, kept) if d is not None}
    judged = await _write_summary(
        src, source, f, meta, result, turn_map=written_map, copies=copies, permissions=permissions
    )
    if judged != "held":
        run.left -= 1
    if judged == "settled":
        source.judged[f["id"]] = key
    else:
        source.judged.pop(f["id"], None)
    return result.status not in _STORE_STOPPED


async def _write_summary(
    src: KnowledgeSource,
    source: ZoomDiscussionSource,
    f: Mapping[str, Any],
    meta: ItemMeta,
    result: sync.TurnResult,
    *,
    turn_map: TurnMap | None,
    copies: Mapping[str, dict[str, str]] | None,
    permissions: access_list.AccessList | None,
) -> recording_summaries.Judged:
    """`recording_summaries.write_summary` of one instance, answering what it came to: with
    no `turn_map`, its stored map is judged with the instance's participants read from
    the store now, when it needs them, since the speaker suppression and the opt-out
    relabel took the people they remove out of it. `permissions`: the access list its
    transcript was just written with; None takes the stored one, which only a mirrored
    source's copy holds. A summary never undoes its transcript's write: a rate limit or a
    refused token fails the turn, so the next request is not sent; the org's documents
    limit, reached since its room was read, holds it back as `sync.room_for_new` does; a
    secret policy that refuses its text settles the meeting, as a refused transcript is
    given up; any other failure, participants that cannot be read included, is logged and
    read again on a later turn (a `derived_from` refused by a replica the transcript's
    write has not reached yet among them)."""
    if meta.starts_at is None:
        return ""  # no start to date or title the summary by
    if permissions is None and not recording_mirrored(src):
        permissions = access_list.UNREAD  # every reader of the namespace reads its copies
    uuid = str(f["id"])
    try:
        return await recording_summaries.write_summary(
            src,
            source.session.token,
            uuid,
            str(f["uri"]),
            meeting_id=meta.meeting_id,
            start=meta.starts_at,
            turn=result,
            turn_map=turn_map,
            people=functools.partial(source.people, uuid) if turn_map is None else None,
            copies=copies,
            permissions=permissions,
        )
    except recording.RateLimited:
        result.fail("rate_limited", "rate_limited")
    except QuotaExceededError:  # the org reached its limit since its room was read
        sync.hold_for_quota(result)
    except SecretRefusedError as e:  # the same text is refused on every turn
        _summary_failed(f, e)
        return "settled"
    except recording.VendorError as e:
        if e.status == 401:
            result.fail("credential_invalid", sync.client_error(e))
        else:
            _summary_failed(f, e)
    except Exception as e:  # noqa: BLE001 — a summary's read or write must not undo its transcript's
        _summary_failed(f, e)
    return ""


def _summary_failed(f: Mapping[str, Any], e: Exception) -> None:
    """Log that the summary of the listed instance `f` failed, naming the failure's class
    alone, so no text the store or the write gave reaches the log."""
    log.warning("knowledge_source_sync: the summary of %s failed: %s", f["id"], type(e).__name__)


# ======================================================================================
# Recording links
# ======================================================================================


def _applied_links(detail: Mapping[str, Any]) -> dict[str, Any]:
    """The sync state's `links`: whether the on walk finished, whether a link may be
    stored, and where the walk stands."""
    stored = detail.get("links")
    return {
        "applied": False,
        "stored": False,
        "cursor": "",
        **(stored if isinstance(stored, dict) else {}),
    }


async def links_stored(src: KnowledgeSource, detail: Mapping[str, Any]) -> bool:
    """Whether a map written outside a turn may hold the recording link: the sync state's
    `detail` says links may be stored, so a turn with links off blanks it, and the switch
    is on (`_switches`). Off when the controls cannot be read."""
    if not _applied_links(detail)["stored"]:
        return False
    links, _ = await _switches(src)
    return links


async def _save_links(src: KnowledgeSource, links: dict[str, Any]) -> dict[str, Any]:
    """Write `links` into the source's sync state now, every other key kept. A turn that
    raises or stops records no `kind_state`, so what the legs rely on is written before
    they act. SourceGone for a source removed meanwhile; a failed write raises out of the
    turn."""
    if not await source_ops.save_sync_detail(src, {"links": links}):
        raise sync.SourceGone(f"{src.org}/{src.namespace}/{src.name}")
    return links


async def _mark_links_stored(src: KnowledgeSource, applied: dict[str, Any]) -> dict[str, Any]:
    """`stored` in the sync state before any link is written, by `render` or the on
    walk."""
    return await _save_links(src, {**applied, "stored": True})


async def _links_off_leg(
    src: KnowledgeSource, run: sync.Pass, applied: dict[str, Any]
) -> dict[str, Any]:
    """Blank every stored link of the source's maps, LINK_BLANK_BATCH a statement, until
    none is left, the pass's budget is spent or a blanked map reads linked still. Before
    the first blank, the state forgets the on walk (`applied`, `cursor`), so a change
    back to on walks again from the start. `stored` clears only on a turn whose first
    read finds no link."""
    namespace, tag = home(src)
    first = True
    while True:
        pass_context.check_stop()
        if run.budget.exhausted():
            break
        keys = await discussion_turns.linked_keys(src.org, namespace, tag, limit=LINK_BLANK_BATCH)
        if not keys:
            applied = {**applied, "applied": False, "cursor": "", "stored": not first}
            break
        if applied["applied"] or applied["cursor"]:
            applied = await _save_links(src, {"applied": False, "stored": True, "cursor": ""})
        first = False
        pairs = [(uri, revision) for uri, revision, _ in keys]
        version = max(time.time_ns(), max(v for _, _, v in keys) + 1)
        await discussion_turns.blank_links(src.org, namespace, pairs, version=version)
        with own_write_reads():
            left = await discussion_turns.linked_among(src.org, namespace, pairs)
        if left:
            log.warning(
                "knowledge_source_sync: %d recording links of %s/%s read linked after blanking",
                len(left),
                src.namespace,
                src.name,
            )
            break
    return applied


async def _links_on_leg(
    src: KnowledgeSource, source: ZoomDiscussionSource, applied: dict[str, Any], run: sync.Pass
) -> dict[str, Any]:
    """Add the recording link to up to LINK_FETCHES_PER_TURN maps written without one,
    from the cursor in address order, each read back. A rate limit, a 401, no answer or a
    map that does not read back ends the leg with the cursor before it; an instance the
    store refuses or that has no share link is passed. Fewer maps than reads left
    finishes the walk (`applied`). A stopped pass raises before the next map."""
    namespace, tag = home(src)
    cursor = str(applied["cursor"])
    keys = await discussion_turns.unlinked_keys(
        src.org, namespace, tag, after=cursor, limit=LINK_FETCHES_PER_TURN
    )
    for key in keys:
        pass_context.check_stop()
        if run.budget.exhausted() or not await _link_one(src, source, namespace, key):
            return {**applied, "cursor": cursor}
        cursor = key.source_uri
    if len(keys) < LINK_FETCHES_PER_TURN:
        return {**applied, "applied": True, "cursor": ""}
    return {**applied, "cursor": cursor}


async def _link_one(
    src: KnowledgeSource,
    source: ZoomDiscussionSource,
    namespace: str,
    key: discussion_turns.UnlinkedKey,
) -> bool:
    """Set one map's link from its recording; False when the walk stops before it."""
    try:
        found = await recording.zoom_recording(source.session.token, key.item_id)
    except recording.RateLimited:
        return False
    except recording.VendorError as e:
        if e.status == 401 or not e.refused:
            return False
        found = None
    except ValueError:  # not an instance uuid: no recording to ask for
        found = None
    link = recording.zoom_share_link(str((found or {}).get("share_url") or ""))
    if not link:
        return True
    version = max(time.time_ns(), key.version + 1)
    await discussion_turns.set_link(
        src.org, namespace, key.source_uri, key.revision, link, version=version
    )
    where = (namespace, key.source_uri, key.revision)
    with own_write_reads():
        read = await discussion_turns.turn_maps_many(src.org, [where], with_turns=False)
    if (tm := read.get(where)) is None or tm.recording_link != link:
        log.warning("knowledge_source_sync: the link of %s did not read back", key.source_uri)
        return False
    return True


__all__ = [
    "LINK_BLANK_BATCH",
    "LINK_FETCHES_PER_TURN",
    "ZOOM_LISTING_DAYS",
    "MeetingTranscriptGone",
    "NoTranscript",
    "ParticipantsState",
    "ParticipantsUnreadable",
    "Session",
    "TranscriptOffHost",
    "ZoomDiscussionSource",
    "ZoomRecording",
    "fetch_and_write",
    "has_transcript",
    "links_stored",
    "list_recordings",
    "listing_item",
    "listing_meta",
    "missing_scopes",
    "open_session",
    "participants_state",
    "record_store_deleted",
    "summary_step",
    "titled_anew",
    "transcript_completed_at",
    "turn",
]
