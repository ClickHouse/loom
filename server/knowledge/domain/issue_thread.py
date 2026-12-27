"""An issue thread a source worker, a mapped or table reader or a push sends as one
structured record under `MEDIA_TYPE`, composed on the server by the issue composer
(`kinds.issues.compose_issue`) as a native tracker's issue is, its field changes included,
so the text never depends on the sender's release. Pure: no I/O.

The record is JSON (docs/guides/document-worker-as-a-service.md#shapes): the issue's head
fields, its author, its body, its comments and its field changes, each person a name, an
email and whether no person writes as them. A record names no upstream user id, so its
participants carry their email and no store id, and no `uid:` speaker key is made for
them. The data owner filters authors and fields before the record leaves the sender.

The format refuses what the sender controls: an unknown key, a value of another type, a
missing required value, a time without an offset or past the range of a UTC time, and a
link a copy may not store. A
value the upstream holds never refuses the issue: a text past its bound is cut, an email
that is no address is left out, and the composer bounds what it shows of the comments,
the changes and each change's values (the event fold and the size bound).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Final, Literal, NamedTuple

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.kinds.issues import (
    ComposedIssue,
    IgnoreLists,
    IssueComment,
    IssueEvent,
    IssueRecord,
    compose_issue,
)
from server.knowledge.domain.source_fields import stored_link

# The media type a put, or a put_batch entry, sends an issue thread's record under.
MEDIA_TYPE: Final = "application/vnd.loom.issue-thread+json"
# The copy's `ingested_format` and its item type.
FORMAT: Final = "issue_thread"
# The word a claim answers among `server_features` once every live process composes such
# a record: a worker sends one only then.
PUT_FEATURE: Final = "issue_thread_put"
# schemas/migrations/481_issue_thread_shape_gate.sql: a put of a record is taken only
# once every live process runs it, as an older build refuses the record as invalid input.
ISSUE_THREAD_SHAPE_MIGRATION: Final = 481

# The characters of each key a refusal's dotted path names: a key is the sender's.
_PATH_KEY_CHARS: Final = 64
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_EMAIL_CHARS: Final = 320


def _cut(most: int) -> BeforeValidator:
    """A string past `most` characters, or a list past `most` items, cut to its first
    `most`: a value the upstream holds too long to show never refuses the issue."""
    return BeforeValidator(lambda value: value[:most] if isinstance(value, str | list) else value)


def _stored(link: str) -> str:
    """'' or a link a copy may store, by the put's rule (`stored_link`): https, a host and
    no user name. The composer cites it as a turn's link, which no secret screen reads."""
    if link and stored_link(link) is None:
        raise ValueError("an https link with a host and no user name")
    return link


def _address(email: str) -> str:
    """`email` when it is an address, else '': the person is then keyed by name."""
    return email if len(email) <= _EMAIL_CHARS and _EMAIL.fullmatch(email) else ""


def _in_utc(at: datetime) -> datetime:
    """`at` in UTC, as the composer reads every time; refused when its UTC form is past
    the years a time holds, as midnight of year 1 at a positive offset is."""
    try:
        return at.astimezone(UTC)
    except OverflowError:
        raise ValueError("a time within years 1 to 9999 in UTC") from None


_Url = Annotated[str, AfterValidator(_stored)]
_Email = Annotated[str, AfterValidator(_address)]
_Time = Annotated[AwareDatetime, AfterValidator(_in_utc)]


class _Record(ClosedModel):
    """An object of the record. Only a refusal's first error is read, so an object of
    many unknown keys builds one error (`ClosedModel`), and a list stops at its first
    refused item (`fail_fast`): a payload inflated to the live bound builds a few errors,
    never one for each item."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)


class ThreadPerson(_Record):
    """Who wrote a comment or made a change: a display name, an email ('' when the
    upstream has none; stored lower-cased) and whether no person writes as them."""

    name: Annotated[str, _cut(256)] = ""
    email: _Email = ""
    non_human: bool = False


class IssueThreadComment(_Record):
    author: ThreadPerson = ThreadPerson()
    created_at: _Time
    url: _Url = ""
    body: str = ""
    hidden: bool = False


class IssueThreadEvent(_Record):
    """One field change: the field, its value before and after as shown upstream (the
    composer cuts a long one), who changed it, when, and its link ('' cites the
    issue's)."""

    field: Annotated[str, _cut(64)] = Field(..., min_length=1)
    from_value: str = Field("", alias="from")
    to_value: str = Field("", alias="to")
    actor: ThreadPerson = ThreadPerson()
    at: _Time
    url: _Url = ""
    id: Annotated[str, _cut(128)] = ""


class IssueThreadRecord(_Record):
    """One issue. Its comments and changes take no count of their own: the payload's
    bound holds them, and the composer keeps the newest comments within the document
    bound and folds the changes past `events_max`."""

    number: Annotated[str, _cut(64)] = ""
    title: Annotated[str, _cut(1000)]
    container_label: Literal["Repository", "Team", "Project"] = "Project"
    container: Annotated[str, _cut(256)] = ""
    state: Annotated[str, _cut(200)] = ""
    labels: Annotated[list[Annotated[str, _cut(256)]], _cut(100)] = Field(
        default_factory=list, fail_fast=True
    )
    author: ThreadPerson = ThreadPerson()
    opened_at: _Time
    url: _Url = ""
    body: str = ""
    comments: list[IssueThreadComment] = Field(default_factory=list, fail_fast=True)
    events: list[IssueThreadEvent] = Field(default_factory=list, fail_fast=True)


class RecordInvalid(ValueError):
    """A record the format refuses. `location` names the first field that breaks it, as a
    dotted path of keys each cut to `_PATH_KEY_CHARS`, never a value."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def parse(text: str) -> IssueThreadRecord:
    """The record `text` holds; RecordInvalid naming the first field the format refuses."""
    try:
        return IssueThreadRecord.model_validate_json(text)
    except PydanticValidationError as e:
        first = e.errors(include_input=False, include_url=False)[0]
        path = ".".join(str(key)[:_PATH_KEY_CHARS] for key in first["loc"])
        raise RecordInvalid(path or "record") from None


def record_of(model: IssueThreadRecord) -> IssueRecord:
    """The composer's record of `model`: each person by name and lower-cased email, with no
    tracker id, and each change citing the issue's link when it names none of its own."""
    return IssueRecord(
        number=model.number,
        title=model.title,
        url=model.url,
        container_label=model.container_label,
        container=model.container,
        state=model.state,
        labels=tuple(model.labels),
        author=model.author.name,
        author_id="",
        author_non_human=model.author.non_human,
        opened_at=model.opened_at,
        body=model.body,
        comments=tuple(
            IssueComment(
                author=c.author.name,
                author_id="",
                non_human=c.author.non_human,
                created_at=c.created_at,
                url=c.url,
                body=c.body,
                hidden=c.hidden,
                author_email=c.author.email.lower(),
            )
            for c in model.comments
        ),
        events=tuple(
            IssueEvent(
                field=e.field,
                from_value=e.from_value,
                to_value=e.to_value,
                actor=e.actor.name,
                actor_id="",
                actor_non_human=e.actor.non_human,
                at=e.at,
                url=e.url or model.url,
                event_id=e.id,
                actor_email=e.actor.email.lower(),
            )
            for e in model.events
        ),
        author_email=model.author.email.lower(),
    )


class Thread(NamedTuple):
    """A record as its copy is written: the copy's title (the issue's number and title, as
    a native issue's is), the topic its turn map names (the title), when the issue was
    opened and by whom, its last time (the latest the record names, opened, a comment or
    a change), and the composed issue."""

    title: str
    topic: str
    opened_at: datetime
    author: str
    updated_at: datetime
    composed: ComposedIssue


def compose(text: str, *, events_max: int) -> Thread:
    """The record `text` holds composed as a native tracker's issue is, with no ignore
    list: the sender filtered it, and the server applies only the event fold past
    `events_max` and the size bound. RecordInvalid naming the first field the format
    refuses."""
    model = parse(text)
    composed = compose_issue(record_of(model), IgnoreLists(), events_max=events_max)
    assert composed is not None  # an empty ignore list leaves no issue out
    times = (
        model.opened_at,
        *(c.created_at for c in model.comments),
        *(e.at for e in model.events),
    )
    return Thread(
        title=f"{model.number} {model.title}".strip(),
        topic=model.title,
        opened_at=model.opened_at,
        author=model.author.name,
        updated_at=max(times),
        composed=composed,
    )


__all__ = [
    "FORMAT",
    "ISSUE_THREAD_SHAPE_MIGRATION",
    "MEDIA_TYPE",
    "PUT_FEATURE",
    "IssueThreadComment",
    "IssueThreadEvent",
    "IssueThreadRecord",
    "RecordInvalid",
    "Thread",
    "ThreadPerson",
    "compose",
    "parse",
    "record_of",
]
