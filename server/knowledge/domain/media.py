"""Audio and video through a transcriber: what a route declares it delivers, the options
one call is sent, the checks on the transcript it answers with, the losses the server
counts itself, the job's media record, and when an ended source job is submitted again.

A transcriber's artifact holds its turns in the transcript upload form
(`transcript_upload`), which the server reads with the upload parser and its bounds,
then holds to what a transcriber may say: speaker labels `Speaker N` and nothing that
names a person, a title, a start or a link, which only the upload or the source sets.

Pure and I/O-free.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, get_args

from server.core.document_formats import MEDIA_FORMATS, TRANSCRIPT_JSON_SUFFIX
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.extract.artifact import MEDIA_LOST, Artifact, Coverage, MediaLost
from server.knowledge.domain.transcript_upload import (
    MAX_PARTICIPANTS,
    MAX_SECONDS,
    Converted,
    TranscriptInvalid,
    TranscriptUpload,
    participant_of,
    recording_link_of,
    started_at_of,
    transcript_of,
    upload_turn_map,
)
from server.knowledge.domain.transcript_upload import artifact as transcript_artifact

# What a route may declare a transcript holds, as named in its `media` block and in `lost`.
CAPABILITIES = ("speakers", "word_times", "word_confidence")
Backend = Literal["local", "openai_compatible"]
BACKENDS: tuple[Backend, ...] = get_args(Backend)
SourceKind = Literal["recording", "gdrive", "table"]
SOURCE_KINDS: tuple[SourceKind, ...] = get_args(SourceKind)
# The options a route may take on a call; one that does not take `max_media_seconds` is no
# media route, as the server could not pass it the bound in force.
MEDIA_OPTIONS = ("language", "diarize", "vocabulary", "max_media_seconds", "deadline_factor")
MAX_VOCABULARY = 100  # not a setting: wire contract of the transcription options
MAX_TERM_CHARS = 64  # not a setting: wire contract
# Seconds a call may run past its media's length times the deadline factor. The reference
# transcriber's deadline is 240 s past the same product, counted once it holds the whole
# body and has probed it, so media at the bound leaves the upload and the probe 60 s: a
# slower upload ends the call while the transcriber still runs the job.
CALL_SLACK_S = 300.0  # not a setting: must stay above the transcriber's slack
MAX_JOB_BYTES = 4_096  # not a setting: the most of a job's `media` JSON read back
# The migration that gives a job its transcript and media columns: no audio or video job is
# written, and none is run, until every live replica runs it.
MEDIA_MIGRATION = 313
# The migration after which a source's media is transcribed: a recording source's
# `transcribe` and a Drive source's `audio` and `video` are taken, and a source media job is
# written, only once every live replica runs it.
SOURCE_MEDIA_MIGRATION = 404
# The revision a source copy written from a transcriber's transcript carries, before the
# item's own: a store transcript that comes later is a new revision of the copy.
MACHINE_PREFIX = "stt:"
# A source media job's `source_uri`: the prefix and the source, then a digest of the item's
# address, since the URI is served to every viewer of the job's namespace.
JOB_URI_PREFIX = "media:"
_JOB_URI_DIGEST = 32  # hex characters of the address's sha256
# The reason a source's media item is given up with once its job failed, before the job's
# code.
TRANSCRIPTION_FAILED_PREFIX = "transcription_failed:"

# A language tag such as `en` or `pt-BR`: at most 30 characters.
_LANGUAGE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")
_MODEL = re.compile(r"[A-Za-z0-9._:/+-]{1,80}")
_PROFILE = re.compile(r"[a-z0-9_]{1,40}")
_LABEL = re.compile(r"Speaker [1-9][0-9]{0,3}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class MediaArtifactInvalid(ValueError):
    """A transcriber's artifact the server does not take: `path: what is wrong`."""


class MediaOptionsInvalid(ValueError):
    """Transcription options out of their bounds: `field: what is wrong`."""


@dataclass(frozen=True, slots=True)
class MediaCapabilities:
    """One media format's entry in a route's `/v1/capabilities`."""

    speakers: bool
    word_times: bool
    word_confidence: bool
    languages: tuple[str, ...]  # language tags; ("*",) for any
    max_media_seconds: int  # 1 to transcript_upload.MAX_SECONDS
    backend: Backend
    model: str
    profile: str
    options: tuple[str, ...]  # the names it takes, within MEDIA_OPTIONS


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def media_capabilities_of(entry: Mapping[str, Any]) -> MediaCapabilities | None:
    """A `/v1/capabilities` format entry's media capabilities, or None (not declared) when
    a field is missing or out of its bounds, or the entry does not take
    `max_media_seconds`. Option names outside MEDIA_OPTIONS are dropped."""
    media, options = entry.get("media"), entry.get("options")
    if not isinstance(media, dict) or not isinstance(options, list):
        return None
    flags = [media.get(name) for name in CAPABILITIES]
    languages, seconds = media.get("languages"), media.get("max_media_seconds")
    taken = tuple(name for name in MEDIA_OPTIONS if name in options)
    if (
        not all(type(flag) is bool for flag in flags)
        or not isinstance(languages, list)
        or not languages
        or not all(v == "*" or _matches(_LANGUAGE, v) for v in languages)
        or type(seconds) is not int
        or not 1 <= seconds <= MAX_SECONDS
        or media.get("backend") not in BACKENDS
        or not _matches(_MODEL, media.get("model"))
        or not _matches(_PROFILE, media.get("profile"))
        or "max_media_seconds" not in taken
    ):
        return None
    return MediaCapabilities(
        speakers=media["speakers"],
        word_times=media["word_times"],
        word_confidence=media["word_confidence"],
        languages=tuple(languages),
        max_media_seconds=seconds,
        backend=media["backend"],
        model=media["model"],
        profile=media["profile"],
        options=taken,
    )


@dataclass(frozen=True, slots=True)
class TranscribedBy:
    backend: Backend
    model: str
    profile: str
    capabilities: tuple[str, ...]  # the declared ones the call delivered
    lost: tuple[MediaLost, ...]


@dataclass(frozen=True, slots=True)
class MediaSourceRef:
    """A source item whose media a job transcribes: ids and the copy's address, never a
    download link, a name or text. No op serves it."""

    kind: SourceKind
    source_id: str
    item_id: str  # the item's id at the store
    file_id: str  # the media file's id within the item; '' when the item is the file
    revision: str  # the item's revision at the store
    size_bytes: int | None
    address: str  # the address the transcript is written at
    # The key of the user a recording scope by user listed the item for, which its copy
    # names as a transcript copy does (`source_host_key`); '' for every other item.
    host_key: str = ""


@dataclass(frozen=True, slots=True)
class MediaJob:
    """A media job's `media` column."""

    seconds: float | None = None  # the decoded length, once transcribed
    transcribed_by: TranscribedBy | None = None
    source: MediaSourceRef | None = None  # None: an upload
    # The effective bound a too_long (seconds) or too_large (bytes) failure met.
    bound: int | None = None
    # What the required regression suite that held a source job's copy said of its text,
    # whose address is the source's (`source.address`, stored once): the source's next
    # listing that names the item records it where the source's status serves it.
    held: HeldDocument | None = None

    def to_json(self) -> str:
        """The record as stored, a suite's hold without its address, which is the
        source's (`of` restores it from `source.address`). ValueError when it is over
        MAX_JOB_BYTES, or when the hold names another address, which would not round-trip."""
        d = asdict(self)
        if self.held is not None:
            if self.source is None or self.held.source_uri != self.source.address:
                raise ValueError("held: a hold of the job's own source address is required")
            del d["held"]["source_uri"]
        out = json.dumps(d, sort_keys=True, separators=(",", ":"))
        if len(out) > MAX_JOB_BYTES:  # ASCII: json.dumps escapes the rest
            raise ValueError(f"a job's media is over {MAX_JOB_BYTES} bytes")
        return out

    @staticmethod
    def of(raw: str) -> MediaJob:
        """The record `to_json` wrote. ValueError on JSON over MAX_JOB_BYTES or nested past
        the parser's depth, an unknown backend, source kind, capability or lost name, a
        number out of its bound, or a suite's hold on a job that names no source."""
        if len(raw.encode()) > MAX_JOB_BYTES:
            raise ValueError(f"a job's media is over {MAX_JOB_BYTES} bytes")
        try:
            d = json.loads(raw)
        except RecursionError as e:  # within 4 KiB on an interpreter with a low C stack limit
            raise ValueError("a job's media is nested too deep") from e
        if not isinstance(d, dict):
            raise ValueError("a job's media is not an object")
        by, source, held = d.get("transcribed_by"), d.get("source"), d.get("held")
        seconds = d.get("seconds")
        if seconds is not None and not (_number(seconds) and 0 <= seconds <= MAX_SECONDS):
            raise ValueError(f"seconds: a number of 0 to {MAX_SECONDS} or null is required")
        ref = None if source is None else _source_ref(source)
        return MediaJob(
            seconds=None if seconds is None else float(seconds),
            transcribed_by=None if by is None else _transcribed_by(by),
            source=ref,
            bound=_count(d.get("bound"), "bound"),
            held=None if held is None else _held(held, ref),
        )


def machine_revision(revision: str) -> str:
    """The revision of a copy a transcriber's transcript made of the item at `revision`."""
    return MACHINE_PREFIX + revision


def is_machine(revision: str) -> bool:
    """Whether a copy at `revision` was written from a transcriber's transcript."""
    return revision.startswith(MACHINE_PREFIX)


def transcription_failed(code: str) -> str:
    """The reason a source's media item is given up with once its job failed with `code`."""
    return TRANSCRIPTION_FAILED_PREFIX + code


def job_uri_prefix(source_id: str) -> str:
    """The `source_uri` prefix every media job of the source carries."""
    return f"{JOB_URI_PREFIX}{source_id}:"


def job_uri(source_id: str, address: str) -> str:
    """The `source_uri` of the source's media job for the item at `address`: one address
    gives one URI, and the URI names neither the address nor any of its words."""
    digest = hashlib.sha256(address.encode()).hexdigest()[:_JOB_URI_DIGEST]
    return job_uri_prefix(source_id) + digest


def in_transcribe_lane(job: Mapping[str, Any]) -> bool:
    """Whether `job` waits for its transcript: an audio or video job with none stored, which
    only the transcribe worker runs (`ingestions.Lane`)."""
    return str(job.get("format") or "") in MEDIA_FORMATS and not job.get("transcript_sha256")


def transcript_name(filename: str) -> str:
    """The file name a media document's stored transcript is served as:
    `<stem>.transcript.json`."""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return f"{stem or 'media'}{TRANSCRIPT_JSON_SUFFIX}"


def stt_cost_usd(seconds: float, backend: str, price_per_minute: float | None) -> float:
    """What a call of `seconds` cost in USD: the price per minute on a remote route, nothing
    on a local one or with no price set."""
    if backend != "openai_compatible" or not price_per_minute:
        return 0.0
    return seconds / 60 * price_per_minute


TRANSCRIBED_BY_KEY = "transcribed_by"  # the document metadata key that names the transcriber


def transcribed_by_json(by: TranscribedBy) -> dict[str, Any]:
    """`by` as a media document's metadata holds it, which `transcribed_by_of` reads."""
    return {
        "backend": by.backend,
        "model": by.model,
        "profile": by.profile,
        "capabilities": list(by.capabilities),
        "lost": list(by.lost),
    }


def transcribed_by_of(fmt: str, metadata: Mapping[str, Any]) -> TranscribedBy | None:
    """The transcriber the metadata of a document of format `fmt` names; None for a document
    that is not audio or video (a writer's metadata may hold the key: only the transcribe
    stage writes a media document), or a value that is not one `transcribed_by_json` wrote."""
    value = metadata.get(TRANSCRIBED_BY_KEY) if fmt in MEDIA_FORMATS else None
    if value is None:
        return None
    try:
        return _transcribed_by(value)
    except ValueError:
        return None


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _count(value: object, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"{name}: a whole number from 0 or null is required")
    return value


def _transcribed_by(d: object) -> TranscribedBy:
    if not isinstance(d, dict):
        raise ValueError("transcribed_by: an object is required")
    capabilities, lost = d.get("capabilities"), d.get("lost")
    if (
        d.get("backend") not in BACKENDS
        or not _matches(_MODEL, d.get("model"))
        or not _matches(_PROFILE, d.get("profile"))
        or not isinstance(capabilities, list)
        or not all(c in CAPABILITIES for c in capabilities)
        or not isinstance(lost, list)
        or not all(v in MEDIA_LOST for v in lost)
    ):
        raise ValueError("transcribed_by: an unknown backend, capability or lost name")
    return TranscribedBy(d["backend"], d["model"], d["profile"], tuple(capabilities), tuple(lost))


def _held(d: object, ref: MediaSourceRef | None) -> HeldDocument:
    if ref is None or not isinstance(d, dict):
        raise ValueError("held: an object, of a source job only, is required")
    texts = ("suite", "state", "content_sha256")
    counts = ("revision", "passed", "failed", "unavailable", "drifted")
    if not all(isinstance(d.get(k), str) for k in texts) or not all(
        type(d.get(k)) is int and d[k] >= 0 for k in counts
    ):
        raise ValueError("held: its suite, state and hash are strings, its counts whole numbers")
    return HeldDocument(source_uri=ref.address, **{k: d[k] for k in (*texts, *counts)})


def _source_ref(d: object) -> MediaSourceRef:
    if not isinstance(d, dict) or d.get("kind") not in SOURCE_KINDS:
        raise ValueError("source: an object of a known kind is required")
    keys = ("source_id", "item_id", "file_id", "revision", "address", "host_key")
    ids: dict[str, Any] = {k: d.get(k) for k in keys}
    if not all(isinstance(v, str) for v in ids.values()):
        raise ValueError("source: its ids and address are strings")
    return MediaSourceRef(
        kind=d["kind"], size_bytes=_count(d.get("size_bytes"), "source.size_bytes"), **ids
    )


# The text each fixed code of a media job stores. too_large past
# knowledge_stt_max_media_bytes and too_long hold numbers and are written by
# `too_large_text` and `too_long_text`; CODE_TEXT's too_large is the transcriber's own byte
# bound's. The run's own ends (retries_exhausted, cancelled) and the screening's
# secret_refused store the texts of the ingest queue. The media upload is released once its
# job ends, so a job that ended is not ingested again from it: its file is uploaded again.
STT_UNPRICED_TEXT = (
    "the transcriber is a remote endpoint and knowledge_stt_price_per_minute_usd is unset,"
    " so it is not called; once a price is set, upload the file again and ingest it"
)
# A source media job's ends that are not the media's own.
SOURCE_GONE_TEXT = "the source or its item is gone, so the transcript was not written"
SOURCE_CHANGED_TEXT = (
    "the item changed or was removed in the store during the job; a later listing reads it again"
)
CREDENTIAL_INVALID_TEXT = "the store refused the source's credential; reconnect the source"
# An audio or video job a server that does not transcribe queued, with no format of its own.
UNQUEUED_TEXT = (
    "an audio or video job queued by a server that does not transcribe;"
    " upload the file again and ingest it"
)
CODE_TEXT: Mapping[str, str] = {
    "no_extractor": (
        "no transcriber is configured for this format on this deployment;"
        " once one is, upload the file again and ingest it"
    ),
    "stt_unpriced": STT_UNPRICED_TEXT,
    "too_large": (
        "the file is larger than the transcriber takes (the max_bytes it declares);"
        " export the audio only"
    ),
    "no_speech": "no speech was found in the media",
    "corrupt": "the media could not be decoded",
    "format_mismatch": "the file's contents are not the audio or video format it was sent as",
    "unsupported_format": "the transcriber does not decode this file's codec",
    "resource_limit": "the media needed more memory or CPU time than the transcriber allows",
    "invalid_artifact": "the transcriber's answer failed the transcript check",
    "original_gone": "the uploaded original is no longer stored",
    "transcript_gone": (
        "the stored transcript is no longer held; upload the file again and ingest it"
    ),
    # A source media job's own codes. Each text is fixed: a store's message can name a file
    # or a meeting, and the job's message is served to every viewer of its namespace.
    "source_gone": SOURCE_GONE_TEXT,
    "source_changed": SOURCE_CHANGED_TEXT,
    "credential_invalid": CREDENTIAL_INVALID_TEXT,
    "unsupported_source": (
        "this server does not read media from this kind of source; it is transcribed once"
        " every server runs a build that does"
    ),
    "write_refused": "the source did not take the transcript",
    "checks_required": (
        "a required regression suite holds the transcript's text, so it was not written; the"
        " source's checks_held names it. The transcript is not kept: a release transcribes"
        " the item again, which can give other text, so in practice it is released when the"
        " suite stops covering its address"
    ),
    "superseded": "a store transcript was written first",
}


class Waits(StrEnum):
    """The codes of an audio or video job that waits, pending until `next_attempt_at` with
    its attempt refunded: none is a failure, so none ends the job."""

    OVER_QUOTA = "over_quota"
    OVER_BUDGET = "over_budget"
    QUOTA_UNREAD = "quota_unread"
    EXTRACTOR_UNAVAILABLE = "extractor_unavailable"
    EXTRACTOR_BUSY = "extractor_busy"
    OPTOUT_UNREADABLE = "optout_unreadable"
    RATE_LIMITED = "rate_limited"
    SOURCE_BUSY = "source_busy"


WAIT_TEXT: Mapping[Waits, str] = {
    Waits.OVER_QUOTA: (
        "the namespace used its daily audio quota (knowledge_stt_daily_audio_seconds);"
        " the job runs when the 24-hour window allows"
    ),
    Waits.OVER_BUDGET: (
        "the namespace reached its transcription share of the daily spend cap"
        " (knowledge_stt_cap_share); the job runs when spend allows"
    ),
    Waits.QUOTA_UNREAD: "the audio quota or the spend total could not be read; the job waits",
    Waits.EXTRACTOR_UNAVAILABLE: "the transcriber cannot be reached; the job waits for it",
    Waits.EXTRACTOR_BUSY: "the transcriber is busy with other jobs; the job runs when a slot frees",
    Waits.OPTOUT_UNREADABLE: "the attribution opt-out list could not be read; the job waits",
    Waits.RATE_LIMITED: "the store asked Loom to slow down; the job waits",
    Waits.SOURCE_BUSY: (
        "the source is not taking new work yet (busy, paused or held by its environment"
        " tier); the job runs later"
    ),
}


def _mib(n: int) -> str:
    return f"{math.ceil(n / 2**20):,}"


def too_large_text(size: int | None, bound: int, *, source: bool = False) -> str:
    """Why a file of `size` bytes (None: the store sent no length) is not transcribed under
    knowledge_stt_max_media_bytes, `bound`, and what its owner can do: an upload's owner
    exports the audio, a source's raises the setting."""
    told = "the file is" if size is None else f"the file is {_mib(size)} MiB,"
    if source:
        return (
            f"{told} larger than the {_mib(bound)} MiB this deployment transcribes"
            " (knowledge_stt_max_media_bytes); it is transcribed once the setting is raised"
        )
    return (
        f"{told} larger than the {_mib(bound)} MiB this deployment"
        " transcribes (knowledge_stt_max_media_bytes); export the audio only, or read long"
        " recordings from a recording source"
    )


def too_long_text(max_s: int, setting_s: int, route: MediaCapabilities) -> str:
    """Why a recording past `max_s` seconds, the effective bound, is not transcribed: both
    bounds it is the lower of, so the text says which one held."""
    return (
        f"the recording is longer than the {max_s:,} s ({max_s / 3600:g} h) this deployment"
        f" transcribes, the lower of knowledge_stt_max_media_seconds ({setting_s:,} s) and the"
        f" transcriber's max_media_seconds ({route.max_media_seconds:,} s)"
    )


# Job codes that end a source media job for good at its revision: the media itself caused
# them, so the same bytes would fail the same way (and a remote route would charge again), or
# the source refused the copy after the call was paid. invalid_artifact is the transcriber's
# defect, not the media's, so it is not here.
TERMINAL_CODES = frozenset(
    {"no_speech", "corrupt", "format_mismatch", "secret_refused", "write_refused"}
)
# Codes past a bound the operator sets: submitted again at the same revision once the
# effective bound is above the one the job met (MediaJob.bound), never before.
BOUND_CODES = frozenset({"too_long", "too_large"})
# Any other ended failure of a source media job is submitted again at a full listing, once
# this long after it ended.
RESUBMIT_AFTER = timedelta(hours=24)  # not a setting: at most one retry a day


def resubmits(
    latest: Mapping[str, Any], *, full: bool, now: datetime, max_seconds: int, max_bytes: int
) -> bool:
    """Whether an ended failed or cancelled job (`error_code`, `media`, `updated_at`) at the
    item's revision is submitted again: never for TERMINAL_CODES; for too_long once
    `max_seconds` (the effective bound now) is above the job's bound, for too_large once
    `max_bytes` is; for any other code, or a bound code with no stored bound, on a full
    listing RESUBMIT_AFTER after the job ended. An unreadable `media` record counts as one
    with no bound, so one bad row never fails a pass over a source's jobs."""
    code = str(latest.get("error_code") or "")
    if code in TERMINAL_CODES:
        return False
    if code in BOUND_CODES:
        try:
            bound = MediaJob.of(str(latest.get("media") or "{}")).bound
        except ValueError:
            bound = None
        if bound is not None:
            return (max_seconds if code == "too_long" else max_bytes) > bound
    return full and now - latest["updated_at"] >= RESUBMIT_AFTER


def is_terminal_reason(reason: str) -> bool:
    """Whether a source item given up with `reason` (`transcription_failed`) failed with a
    code never submitted again at its revision (TERMINAL_CODES)."""
    code = reason.removeprefix(TRANSCRIPTION_FAILED_PREFIX)
    return code != reason and code in TERMINAL_CODES


@dataclass(frozen=True, slots=True)
class MediaOptions:
    """The transcription options of one media job, checked."""

    language: str = "auto"  # "auto" or a language tag
    diarize: bool | None = None  # None: the route's `speakers`
    vocabulary: tuple[str, ...] = ()
    participants: tuple[Participant, ...] = ()
    recording_link: str = ""
    started_at: datetime | None = None

    def to_json(self) -> dict[str, Any]:
        """What `parse_media_options` reads back as these options."""
        return {
            "language": self.language,
            "diarize": self.diarize,
            "vocabulary": list(self.vocabulary),
            "participants": [{"name": p.name, "email": p.email} for p in self.participants],
            "recording_link": self.recording_link,
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }


def _vocabulary(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if (
        not isinstance(value, list)
        or len(value) > MAX_VOCABULARY
        or not all(isinstance(t, str) and 1 <= len(t) <= MAX_TERM_CHARS for t in value)
    ):
        raise MediaOptionsInvalid(
            f"vocabulary: at most {MAX_VOCABULARY} terms of 1 to {MAX_TERM_CHARS} characters"
        )
    if any(_CONTROL.search(t) for t in value):
        raise MediaOptionsInvalid("vocabulary: a term holds a control character")
    return tuple(value)


def parse_media_options(raw: Mapping[str, Any]) -> MediaOptions:
    """The transcription options in `raw` (the request's, or what `to_json` stored), keys
    it does not name ignored. MediaOptionsInvalid names the first field out of bounds;
    participants, the link and the start are read as the transcript upload form reads
    them."""
    language = raw.get("language")
    if language is None:
        language = "auto"
    elif language != "auto" and not _matches(_LANGUAGE, language):
        raise MediaOptionsInvalid("language: auto or a language tag such as en or pt-BR")
    diarize = raw.get("diarize")
    if diarize is not None and not isinstance(diarize, bool):
        raise MediaOptionsInvalid("diarize: true, false or null")
    people = raw.get("participants")
    if people is None:
        people = []
    if not isinstance(people, list) or len(people) > MAX_PARTICIPANTS:
        raise MediaOptionsInvalid(f"participants: at most {MAX_PARTICIPANTS:,} participants")
    try:
        participants = tuple(participant_of(p, f"participants[{i}]") for i, p in enumerate(people))
        link = recording_link_of(raw.get("recording_link"))
        started_at = started_at_of(raw.get("started_at"))
    except TranscriptInvalid as e:
        raise MediaOptionsInvalid(str(e)) from e
    return MediaOptions(
        language, diarize, _vocabulary(raw.get("vocabulary")), participants, link, started_at
    )


def request_options(
    opts: MediaOptions, caps: MediaCapabilities, *, max_seconds: int, factor: float
) -> tuple[dict[str, str], tuple[str, ...]]:
    """The query options of one call, and the names of those the route ignores. Only names
    the route takes are sent. A language it does not recognize goes as `auto`. Diarization
    is on by default where the route labels speakers, and never sent on where it does not;
    a route that takes no `diarize` diarizes as its `speakers` says. A vocabulary goes only
    to a route that takes one, as a JSON list."""
    sent: dict[str, str] = {}
    ignored: list[str] = []
    known = opts.language == "auto" or "*" in caps.languages or opts.language in caps.languages
    if "language" in caps.options:
        sent["language"] = opts.language if known else "auto"
    if opts.language != "auto" and not (known and "language" in caps.options):
        ignored.append("language")
    if "diarize" in caps.options:
        sent["diarize"] = "true" if caps.speakers and opts.diarize is not False else "false"
        if opts.diarize and not caps.speakers:
            ignored.append("diarize")
    elif opts.diarize is not None and opts.diarize != caps.speakers:
        ignored.append("diarize")
    if opts.vocabulary and "vocabulary" in caps.options:
        sent["vocabulary"] = json.dumps(list(opts.vocabulary), separators=(",", ":"))
    elif opts.vocabulary:
        ignored.append("vocabulary")
    sent["max_media_seconds"] = str(max_seconds)
    if "deadline_factor" in caps.options:
        sent["deadline_factor"] = f"{factor:g}"
    return sent, tuple(ignored)


def effective_max_seconds(setting_s: int, caps: MediaCapabilities) -> int:
    """The longest media a call takes: the deployment's bound or the route's, the lower."""
    return min(setting_s, caps.max_media_seconds)


def call_deadline_s(max_seconds: int, factor: float) -> float:
    """Seconds one call may take: the longest media it takes times `factor`, plus slack.
    It counts from before the upload, the transcriber's deadline from after the upload and
    its probe, so at media of the bound's length those two have 60 s (CALL_SLACK_S less the
    reference transcriber's slack) before the call gives up on a job still running."""
    return max_seconds * factor + CALL_SLACK_S


def checked_transcript(
    artifact: Artifact, caps: MediaCapabilities, *, video: bool, diarize: bool
) -> tuple[TranscriptUpload, TranscribedBy]:
    """A transcriber's transcript, read by the upload parser and held to what a transcriber
    may say, and what made it with what it lost. `diarize` is whether the call diarized.
    The server counts the losses itself, so a transcriber that omits one hides nothing:
    `visual` for a video, `speakers` when the call did not diarize or fewer than two
    speakers were labelled, `word_times` when a word is untimed or a turn has no words,
    `word_confidence` when no word is scored, and whatever the artifact names. `artifact`
    is one `parse_artifact` read, whose `coverage.lost` holds only MEDIA_LOST names.
    MediaArtifactInvalid names the first field refused, a turn by its index in the
    artifact's `turns`."""
    if artifact.transcript is None:
        raise MediaArtifactInvalid("transcript: a media artifact carries one")
    try:
        upload = transcript_of(artifact.transcript)
    except TranscriptInvalid as e:
        raise MediaArtifactInvalid(str(e)) from e
    if upload.participants:
        raise MediaArtifactInvalid("transcript.participants: a transcriber names no person")
    for name, value in (
        ("title", upload.title),
        ("started_at", upload.started_at),
        ("recording_link", upload.recording_link),
    ):
        if value:
            raise MediaArtifactInvalid(f"transcript.{name}: set by the upload or the source")
    seconds = artifact.coverage.total
    labels: set[str] = set()
    for turn in upload.turns:
        path = f"turns[{turn.index}]"
        if turn.speaker_email:
            raise MediaArtifactInvalid(f"{path}.speaker_email: a transcriber names no person")
        if turn.speaker and not diarize:
            raise MediaArtifactInvalid(f"{path}.speaker: a call without diarization labels none")
        if turn.speaker and not _LABEL.fullmatch(turn.speaker):
            raise MediaArtifactInvalid(f"{path}.speaker: a transcriber's label is Speaker N")
        if turn.end > seconds + 1:
            raise MediaArtifactInvalid(f"{path}.end: past the media's {seconds} seconds")
        if turn.speaker:
            labels.add(turn.speaker)
    words = [w for turn in upload.turns for w in turn.words]
    found = set(artifact.coverage.lost)
    if video:
        found.add("visual")
    if not (caps.speakers and diarize) or len(labels) < 2:
        found.add("speakers")
    if any(not turn.words for turn in upload.turns) or any(w.start is None for w in words):
        found.add("word_times")
    if all(w.confidence is None for w in words):
        found.add("word_confidence")
    lost = tuple(name for name in MEDIA_LOST if name in found)
    delivered = tuple(name for name in CAPABILITIES if getattr(caps, name) and name not in found)
    return upload, TranscribedBy(caps.backend, caps.model, caps.profile, delivered, lost)


def media_turn_map(upload: TranscriptUpload, *, threshold: float) -> Converted:
    """A transcriber's transcript laid out with its turn map at `turn` precision: its labels
    (`Speaker 1`) tie no turn to a participant, and the participants the caller set on
    `upload` fill the map."""
    return upload_turn_map(upload, threshold=threshold, diarized=True)


def coverage_of(seconds: float, lost: Sequence[MediaLost]) -> Coverage:
    """A media document's coverage: the decoded seconds, rounded up, all extracted (silence
    is no shortfall), and what the transcript lost."""
    decoded = math.ceil(seconds)
    return Coverage("seconds", total=decoded, extracted=decoded, lost=tuple(lost))


def artifact_of(c: Converted, *, coverage: Coverage, fmt: str, by: TranscribedBy) -> Artifact:
    """The extraction record of a media document: the transcript's blocks, named for the
    format and for what transcribed it (its model is part of the parser version)."""
    return replace(
        transcript_artifact(c),
        format=fmt,
        parser=f"stt-{by.backend}",
        parser_version=f"{by.model}/{by.profile}",
        coverage=coverage,
    )
