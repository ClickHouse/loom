"""One mail thread as one document, for every mail engine: messages grouped into threads,
each thread composed as a head and then one block and one citable turn per message,
oldest first, without the history a message quotes or its signature. Pure: no I/O; the
thread bounds default to their settings at the call.

A thread is the upstream's conversation when it names one, else a chain of replies linked
by their reply headers, each sent within the thread window after the message it answers.
A forward starts a thread of its own. Automated mail (auto-replies, delivery reports, mail
from a no-reply address, and bulk or list mail that nobody answered) is left out and
counted unless the source includes it. A thread past the message bound, or whose messages
span more than the window, continues in a further part that names the one before it.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, get_args

from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, normalize_name
from server.knowledge.domain.kinds.issues import DOCUMENT_MAX_BYTES
from server.settings import settings

AutomatedSenders = Literal["exclude", "include"]
AUTOMATED_SENDERS: Final[tuple[AutomatedSenders, ...]] = get_args(AutomatedSenders)
# The headers a message keeps, by lower-cased name: the ones that mark automated mail.
AUTOMATED_HEADERS: Final = ("auto-submitted", "precedence", "x-autoreply", "x-autorespond")
# Local parts of the addresses only machines send from.
AUTOMATED_LOCAL_PARTS: Final = frozenset(
    {"no-reply", "noreply", "do-not-reply", "donotreply", "mailer-daemon", "postmaster"}
)
MAX_QUOTE_SCAN: Final = 200_000  # not a setting: characters a quote strip reads per message
SIGNATURE_DELIMITER: Final = "-- "
NO_NEW_TEXT: Final = "(no new text)"
ENCRYPTED_TEXT: Final = "Body not stored: the message is encrypted."
OMITTED_TEXT: Final = "Body not stored: the sender is outside the organization."
# `precedence` values of bulk and list mail: automated while nobody answers in the thread.
_BULK: Final = frozenset({"bulk", "junk", "list"})
_REPLY_PREFIX = r"re(?:\[\d+\])?\s*:\s*"
_REPLIED = re.compile(rf"^(?:{_REPLY_PREFIX})+", re.IGNORECASE)
# A forward's subject, after any reply prefixes.
_FORWARD = re.compile(rf"\s*(?:{_REPLY_PREFIX})*fwd?\s*:", re.IGNORECASE)
# A reply header as a client writes it above the history it quotes, read on one line.
_REPLY_HEADER = re.compile(r"On .{1,200} wrote:")
_SEPARATOR = re.compile(
    r"-{2,}\s*(?:original|forwarded) message\s*-{2,}|begin forwarded message:", re.IGNORECASE
)
# The lines a client writes above an unmarked copy of the message it answers.
_COPY_HEAD = re.compile(r"(?:from|sent|date|to|cc|subject):.*|[-_]{5,}", re.IGNORECASE)
_LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\n)+")


@dataclass(frozen=True, slots=True)
class EmailAddress:
    name: str  # the display name; '' when the header gives none
    address: str  # lower-cased; '' when the header has none

    def shown(self) -> str:
        """`Name <address>`, or whichever of the two the header gave."""
        if self.name and self.address:
            return f"{self.name} <{self.address}>"
        return self.name or self.address


@dataclass(frozen=True, slots=True)
class EmailMessage:
    message_id: str  # the Message-ID header without brackets, or the upstream's id; never ''
    conversation_id: str  # the upstream's conversation id; '' when it names none
    in_reply_to: str  # the id of the message it answers; '' when none
    references: tuple[str, ...]  # the ids the References header lists, oldest first
    subject: str
    sender: EmailAddress
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...]  # a blind copy is never read
    sent_at: datetime  # timezone-aware
    url: str  # the message's own link; '' when the upstream has none
    body_text: str  # the plain-text body
    headers: Mapping[str, str]  # only AUTOMATED_HEADERS, by lower-cased name
    content_type: str  # the message's own media type: `multipart/report` for a bounce
    encrypted: bool  # an encrypted body, or one signed as an opaque blob
    attachments: tuple[tuple[str, int], ...] = ()  # (name, bytes) of each; never content
    # The body is not stored (an outside sender's under the source's terms); it still
    # serves to recognize the copy a reply quotes.
    body_omitted: bool = False
    # A body sent only as HTML, as received: the writer reads it as text through the
    # document extractor into `body_text` before the thread is composed; '' otherwise.
    body_html: str = ""

    def __post_init__(self) -> None:
        if not self.message_id:
            raise ValueError("an email message needs a message id")
        if self.sent_at.utcoffset() is None:
            raise ValueError("an email message's sent_at needs a time zone")


@dataclass(frozen=True, slots=True)
class EmailThreadRecord:
    thread_key: str  # `c:<conversation id>` or `r:<root message id>`
    part: int  # 0, then 1, 2 ... for each continuation
    subject: str
    messages: tuple[EmailMessage, ...]  # oldest first; never empty
    continues: str = ""  # the part before as `<thread_key>#<part>`; '' for part 0
    # The thread's automated messages left out, those sent in this part's time.
    automated_left_out: int = 0
    # The ids of this part's messages that are automated: kept when the source includes
    # them, and their turns are a bot's.
    automated: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class MailThreads:
    records: tuple[EmailThreadRecord, ...]  # by thread in the order each began, then by part
    # Every automated message left out, a thread's that kept no message included.
    automated_left_out: int


@dataclass(frozen=True, slots=True)
class ComposedThread:
    text: str
    turns: tuple[Turn, ...]  # one per message the text holds; sorted, disjoint
    participants: tuple[Participant, ...]  # every sender and visible recipient, sorted
    title: str
    item_time: datetime  # when the part's last message was sent
    automated_left_out: int
    encrypted_n: int  # messages whose body is not stored because it is encrypted
    omitted_n: int  # messages whose body the source's terms leave out
    stripped_quotes: int  # quoted lines left out of the part's messages
    cut_messages: int  # the oldest messages after the first that the size bound left out

    def turn_map(self) -> TurnMap:
        """The document's turn map: a thread's turns are its messages, as a chat's are."""
        return TurnMap(
            "chat",
            "email_thread",
            self.item_time,
            "turn",
            None,
            "",
            self.title,
            self.participants,
            self.turns,
            (),
            False,
        )


def thread_records(
    messages: Iterable[EmailMessage],
    *,
    window_days: int | None = None,
    per_thread_max: int | None = None,
    automated_senders: AutomatedSenders = "exclude",
) -> MailThreads:
    """`messages` as threads, each cut into parts, one record per part.

    A message with a conversation id joins that conversation. Any other message joins the
    thread of the message it answers, named by `in_reply_to`, else by the last of its
    `references` that is a message read here, when that message was sent at most
    `window_days` before it; else it starts a thread of its own, as a forward does, whatever
    its `references` name. A message read twice counts once. Under `exclude`, the
    automated messages (`automated`) are left out and counted, and a thread with nothing
    else makes no record. A thread past `per_thread_max` messages, or whose messages span
    more than `window_days` from a part's first, continues in a further part; no part is
    empty. Both bounds default to their settings when not given."""
    if window_days is None:
        window_days = settings.knowledge_mail_thread_window_days
    if per_thread_max is None:
        per_thread_max = settings.knowledge_mail_messages_per_thread_max
    window = timedelta(days=window_days)
    threads: dict[str, list[EmailMessage]] = {}
    seen: dict[str, tuple[EmailMessage, str]] = {}  # message id -> (message, thread key)
    for m in sorted(messages, key=lambda each: (each.sent_at, each.message_id)):
        if m.message_id not in seen:
            key = _thread_key(m, seen, window)
            seen[m.message_id] = (m, key)
            threads.setdefault(key, []).append(m)
    records: list[EmailThreadRecord] = []
    left_out = 0
    for key, thread in threads.items():
        # Somebody answered when a message after the first is no machine's.
        answered = not all(_machine(m) for m in thread[1:])
        machine = {m.message_id for m in thread if automated(m, answered=answered)}
        if automated_senders == "include":
            kept, left = thread, []
        else:
            kept = [m for m in thread if m.message_id not in machine]
            left = [m for m in thread if m.message_id in machine]
            left_out += len(left)
        if not kept:
            continue
        parts = _parts(kept, window, per_thread_max)
        starts = [part[0].sent_at for part in parts]
        counts = [0] * len(parts)
        for m in left:
            counts[max(0, bisect_right(starts, m.sent_at) - 1)] += 1
        subject = _REPLIED.sub("", " ".join(kept[0].subject.split())) or "(no subject)"
        for n, part in enumerate(parts):
            records.append(
                EmailThreadRecord(
                    key,
                    n,
                    subject,
                    tuple(part),
                    f"{key}#{n - 1}" if n else "",
                    counts[n],
                    frozenset(m.message_id for m in part if m.message_id in machine),
                )
            )
    return MailThreads(tuple(records), left_out)


def _thread_key(
    m: EmailMessage, seen: Mapping[str, tuple[EmailMessage, str]], window: timedelta
) -> str:
    """The thread `m` joins, from the messages before it (`seen`: id -> message, key)."""
    if m.conversation_id:
        return f"c:{m.conversation_id}"
    if not m.in_reply_to and _FORWARD.match(m.subject):
        return f"r:{m.message_id}"  # a forward is a new conversation, whatever it references
    parent = seen.get(m.in_reply_to) or next(
        (seen[r] for r in reversed(m.references) if r in seen), None
    )
    if parent is None or m.sent_at - parent[0].sent_at > window:
        return f"r:{m.message_id}"
    return parent[1]


def _parts(kept: Sequence[EmailMessage], window: timedelta, most: int) -> list[list[EmailMessage]]:
    """`kept` cut into parts of at most `most` messages, each within `window` of its first."""
    parts = [[kept[0]]]
    for m in kept[1:]:
        part = parts[-1]
        if len(part) >= most or m.sent_at - part[0].sent_at > window:
            parts.append([m])
        else:
            part.append(m)
    return parts


def _machine(m: EmailMessage) -> bool:
    """Whether a machine sent `m` by its own marks, whoever else writes in its thread."""
    submitted = m.headers.get("auto-submitted")
    return (
        (submitted is not None and submitted.partition(";")[0].strip().lower() not in ("", "no"))
        or "x-autoreply" in m.headers
        or "x-autorespond" in m.headers
        or _machine_address(m.sender)
        or m.content_type == "multipart/report"
    )


def _machine_address(who: EmailAddress) -> bool:
    """Whether only machines send from `who`: a no-reply or mailer local part, with any
    `+tag`."""
    return who.address.partition("@")[0].partition("+")[0] in AUTOMATED_LOCAL_PARTS


def automated(m: EmailMessage, *, answered: bool) -> bool:
    """Whether `m` is automated mail: `auto-submitted` other than `no`, an auto-reply
    header, a no-reply or mailer address, or a delivery report; or bulk, junk or list mail
    (`precedence`) when `answered` is false, so nobody answered in its thread."""
    bulk = m.headers.get("precedence", "").strip().lower() in _BULK
    return _machine(m) or (bulk and not answered)


def compose_thread(
    record: EmailThreadRecord, *, max_bytes: int = DOCUMENT_MAX_BYTES
) -> ComposedThread:
    """The part's document.

    The text is a head (`# <subject>`, the participants, and for a continuation the part it
    continues), then per message, oldest first, `<sender> wrote at <time>:` over its own
    text: the body without the history it quotes (`strip_quotes`, against the message it
    answers, else the one before it) and without its signature, then its attachments'
    names and sizes. An encrypted body, or one the source's terms leave out, keeps its turn
    with a line that says so. Past `max_bytes` the head and the first message stay, the
    oldest messages after it leave first and one line counts them; no block is cut. A
    message whose HTML body was not yet read as text is refused, so no markup is stored."""
    if any(m.body_html for m in record.messages):
        raise ValueError("an HTML body is read as text before its thread is composed")
    shown, index, participants = _participants(record)
    head = [f"# {record.subject}"]
    if shown:
        head.append("Participants: " + ", ".join(who.shown() for who in shown))
    if record.continues:
        head.append(f"Continues: {record.continues}")
    blocks: list[tuple[str, EmailMessage]] = []
    stripped = encrypted = omitted = 0
    earlier: dict[str, EmailMessage] = {}
    previous: EmailMessage | None = None
    for m in record.messages:
        if m.encrypted:
            encrypted += 1
            text = ENCRYPTED_TEXT
        elif m.body_omitted:
            omitted += 1
            text = OMITTED_TEXT
        else:
            parent = _answered_message(m, earlier) or previous
            quoted = parent.body_text if parent is not None and not parent.encrypted else ""
            text, n = strip_quotes(m.body_text, quoted)
            stripped += n
            text = _LEADING_BLANK_LINES.sub("", strip_signature(text)).rstrip() or NO_NEW_TEXT
        blocks.append((_block(m, text), m))
        earlier[m.message_id] = m
        previous = m
    parts: list[tuple[str, EmailMessage | None]] = [("\n".join(head), None), blocks[0]]
    # Each later block costs its text and the blank line before it. The line that counts
    # the ones left out is paid for only when one is.
    costs = [len(text.encode()) + 2 for text, _ in blocks[1:]]
    room = max_bytes - len("\n\n".join(text for text, _ in parts).encode())
    cut = 0
    if sum(costs) > room:
        room -= len(_omitted(len(costs)).encode()) + 2
        while costs and room >= costs[-1]:
            room -= costs.pop()
        cut = len(costs)
        parts.append((_omitted(cut), None))
    parts += blocks[1 + cut :]
    turns: list[Turn] = []
    at = 0
    for text, by in parts:
        if by is not None:
            turns.append(
                Turn(
                    len(turns) + 1,
                    by.sender.name or by.sender.address,
                    index.get(_key(by.sender), -1),
                    None,
                    None,
                    by.sent_at.astimezone(UTC),
                    at,
                    at + len(text),
                    source_fields.stored_link(by.url) or "",
                    None,
                    author_kind="bot" if by.message_id in record.automated else "person",
                )
            )
        at += len(text) + 2
    return ComposedThread(
        "\n\n".join(text for text, _ in parts),
        tuple(turns),
        participants,
        record.subject,
        record.messages[-1].sent_at.astimezone(UTC),
        record.automated_left_out,
        encrypted,
        omitted,
        stripped,
        cut,
    )


def _key(who: EmailAddress) -> str:
    """Who `who` is across a thread: the address, else the name; '' for neither."""
    if who.address:
        return who.address
    name = normalize_name(who.name)
    return f"name:{name}" if name else ""


def _participants(
    record: EmailThreadRecord,
) -> tuple[tuple[EmailAddress, ...], dict[str, int], tuple[Participant, ...]]:
    """Every sender and visible recipient of the part, once each with the first name given
    for them, sorted as the head shows them; each one's index by `_key`; and the turn map's
    participants, an address only machines send from marked as no person's."""
    found: dict[str, EmailAddress] = {}
    for m in record.messages:
        for who in (m.sender, *m.to, *m.cc):
            key = _key(who)
            if key and not (key in found and found[key].name):
                found[key] = who
    order = sorted(found, key=lambda k: (found[k].shown().casefold(), k))
    shown = tuple(found[k] for k in order)
    return (
        shown,
        {k: i for i, k in enumerate(order)},
        tuple(Participant(a.name or a.address, a.address, "", _machine_address(a)) for a in shown),
    )


def _answered_message(m: EmailMessage, earlier: Mapping[str, EmailMessage]) -> EmailMessage | None:
    """The earlier message `m` answers: the one `in_reply_to` names, else the last one its
    references name; None when neither is among `earlier`."""
    found = earlier.get(m.in_reply_to)
    return found or next((earlier[r] for r in reversed(m.references) if r in earlier), None)


def _block(m: EmailMessage, text: str) -> str:
    when = f"{m.sent_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
    lines = [f"{m.sender.shown() or 'Unknown sender'} wrote at {when}:", text]
    if m.attachments:
        named = (f"{' '.join(name.split()) or 'unnamed'} ({_size(n)})" for name, n in m.attachments)
        lines.append("Attachments: " + ", ".join(named))
    return "\n".join(lines)


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{round(n / 1024)} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _omitted(count: int) -> str:
    return f"{count} earlier message{' is' if count == 1 else 's are'} not included."


def strip_signature(text: str) -> str:
    """`text` up to its signature: from the first line that is the standard delimiter
    `-- ` on, nothing is kept."""
    lines = text.split("\n")
    if SIGNATURE_DELIMITER not in lines:
        return text
    return "\n".join(lines[: lines.index(SIGNATURE_DELIMITER)])


def strip_quotes(body: str, parent_body: str = "") -> tuple[str, int]:
    """`body` without the history it quotes, and how many lines of text that left out.

    Only the first `MAX_QUOTE_SCAN` characters are read: a message's own text leads its
    body, and what runs past them is left out as history. Then, in order:
    - with `parent_body`, the body of the message it answers, the longest run of last lines
      whose words end the parent's words goes, with the header lines (`From:`, `Sent:` and
      the like) a client writes above such a copy;
    - a forwarded or original-message separator line drops itself and every line after it;
      so does a reply header (`On <when>, <who> wrote:`, on one line or wrapped over two)
      unless an answer follows the lines it quotes, as in an inline reply;
    - the trailing lines that begin with `>` go.
    Blank lines are never counted."""
    body = body.replace("\r\n", "\n")
    dropped = 0
    if len(body) > MAX_QUOTE_SCAN:
        end = body.rfind("\n", 0, MAX_QUOTE_SCAN)
        end = end if end > 0 else MAX_QUOTE_SCAN
        dropped = _text_lines(body[end:].split("\n"))
        body = body[:end]
    lines = body.split("\n")
    if parent_body:
        dropped += _drop_from(lines, _copy_start(lines, parent_body))
    dropped += _drop_from(lines, _history_start(lines))
    end = len(lines)
    while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(">")):
        end -= 1
    return "\n".join(lines[:end]), dropped + _text_lines(lines[end:])


def _drop_from(lines: list[str], cut: int | None) -> int:
    """Drop `lines` from `cut` on; the lines of text dropped."""
    if cut is None:
        return 0
    dropped = _text_lines(lines[cut:])
    del lines[cut:]
    return dropped


def _text_lines(lines: Iterable[str]) -> int:
    return sum(1 for line in lines if line.strip())


def _history_start(lines: Sequence[str]) -> int | None:
    """The first line that starts quoted history: a separator, or a reply header that no
    answer follows; None when there is none."""
    answered: list[bool] | None = None
    for i, line in enumerate(lines):
        s = line.strip()
        if _SEPARATOR.fullmatch(s):
            return i
        if not s.startswith("On "):
            continue
        wrapped = i + 1 < len(lines) and _REPLY_HEADER.fullmatch(f"{s} {lines[i + 1].strip()}")
        if _REPLY_HEADER.fullmatch(s) or wrapped:
            if answered is None:
                answered = _answers_below(lines)
            if not answered[i + 1]:
                return i
    return None


def _answers_below(lines: Sequence[str]) -> list[bool]:
    """For each place in `lines`, whether an answer stands below it: a line of text that
    is not quoted after one that is, above any signature. One pass from the end."""
    below = [False] * (len(lines) + 1)
    text_after = False
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if line == SIGNATURE_DELIMITER:
            text_after = False
            continue
        quoted = line.lstrip().startswith(">")
        below[i] = below[i + 1] or (quoted and text_after)
        text_after = text_after or (bool(line.strip()) and not quoted)
    return below


def _copy_start(lines: Sequence[str], parent_body: str) -> int | None:
    """Where the copy of `parent_body` that ends `lines` starts, with the header lines a
    client writes above it when they name a sender. The copy counts when it holds the
    parent's every word or such header lines name its sender, so a sign-off two messages
    share is no copy; None when it does not. Words are compared whole, so a copy wrapped
    differently still matches."""
    theirs = parent_body[-MAX_QUOTE_SCAN:].split()
    left = len(theirs)
    start = None
    for i in range(len(lines) - 1, -1, -1):
        words = lines[i].split()
        if len(words) > left or theirs[left - len(words) : left] != words:
            break
        if words:
            left -= len(words)
            start = i
    if start is None:
        return None
    top, named = start, False
    while top:
        s = lines[top - 1].strip()
        if s and not _COPY_HEAD.fullmatch(s):
            break
        top -= 1
        named = named or s.lower().startswith("from:")
    if named:
        return top
    return start if left == 0 else None


__all__ = [
    "AUTOMATED_HEADERS",
    "AUTOMATED_LOCAL_PARTS",
    "AUTOMATED_SENDERS",
    "ENCRYPTED_TEXT",
    "MAX_QUOTE_SCAN",
    "NO_NEW_TEXT",
    "OMITTED_TEXT",
    "SIGNATURE_DELIMITER",
    "AutomatedSenders",
    "ComposedThread",
    "EmailAddress",
    "EmailMessage",
    "EmailThreadRecord",
    "MailThreads",
    "automated",
    "compose_thread",
    "strip_quotes",
    "strip_signature",
    "thread_records",
]
