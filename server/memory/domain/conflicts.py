"""The values a conflict check answers with (ConflictResult and its peers, the
per-namespace write config) and the pure rules it applies: canonical text,
same-content and templated-substitution tests and intra-batch supersession. The
reads are server/memory/app/conflicts.py."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from server.core.datetimes import to_naive_utc
from server.memory.domain.conflict_resolution import (
    DENOMINATOR,
    RATE_PER,
    VALUE_QUALIFIER,
    different_measures,
)
from server.memory.domain.excerpt import readable_json
from server.memory.domain.memory_types import JUDGED_ALONE_TYPES
from server.memory.domain.merge_guard import negations

# The refused changes an agent could still make at another key.
_ELSEWHERE = ("text", "move")


def refused_advice(
    action: str = "text", *, sendable: bool = False, too_long: bool = False, rejected: str = ""
) -> str:
    """What a call refused for a pinned or protected memory is told: to follow it, and never
    a way round the refusal (an update, an unpin, a write that pins, another key).
    `sendable`: the refusal carries `next`, without the text when it is `too_long`.
    `rejected`: the day a person rejected the same change."""
    if rejected:
        advice = f"Keep following it. A person rejected this change on {rejected}."
    else:
        send = ""
        if sendable:
            asked = "text" if action == "text" else "request"
            call = "add your text as `value` to `next` and send it" if too_long else "send `next`"
            send = f", or {call}, which puts your {asked} in Review for a person to decide"
        advice = (
            "Keep following it. If it is wrong or out of date, tell the user what you would "
            f"change{send}."
        )
    if action in _ELSEWHERE:
        advice += " Do not save your version under another key."
    return advice


def pinned_key_text(memory_key: str, advice: str = "") -> str:
    """The refusal of a write to a key a pinned memory holds."""
    return f"`{memory_key}` is pinned and was not changed. {advice or refused_advice()}"


def pinned_peer_text(memory_key: str) -> str:
    """The refusal of a write whose text is close to the pinned memory `memory_key`, "" for
    one its writer may not read."""
    peer = f"`{memory_key}`, which is pinned" if memory_key else "a pinned memory"
    return f"Nothing was saved: this text is close to {peer}. {refused_advice()}"


@dataclass(frozen=True)
class ConflictPeer:
    memory_id: str
    memory_key: str
    similarity: float
    pinned: bool
    canonical: str
    # Embedding identity + raw value: a `refines` verdict supersedes the peer through
    # the embedding identity the same way same-key supersession does.
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    value: str = ""
    # The run that wrote the peer ('-' = none). A canonical match across run scopes is a
    # duplicate, not a merge.
    run_id: str = "-"
    # When the peer's fact held: a templated substitution under `newest_wins`
    # retires the peer only if this is not later than the new row's own valid_at —
    # arrival order is the clock only when the calendar cannot tell.
    valid_at: datetime | None = None
    # The peer reads undecided (`memory_stage`): an idea nobody decided is no rule to
    # contradict, so a write's verdict and its resolver mark leave it out.
    undecided: bool = False
    # The peer's tags its scope is read from (`fact_scope.scope_tag_subset`): one that
    # another repository alone is served stands for no write.
    scope_tags: tuple[str, ...] = ()
    # Where the peer is stored: the write's namespace, or a derived shadow of it a
    # labelled write is judged beside.
    namespace: str = ""
    # The peer's class as stored; '' when it was not read, which a write's answer names
    # `imported` (`provenance.copied_of`).
    source_class: str = ""
    # Set when this peer is a superseded row an undo restores: the memory it retired behind.
    superseded_by: str = ""


def conflict_peer(row: Any) -> ConflictPeer:
    """A stored row as the peer a retirement names (`conflicts.apply_refines`): its id,
    key, embedding identity and pin. A peer named by a decision, not by a similarity
    search, so its similarity is 1."""
    return ConflictPeer(
        memory_id=str(row.memory_id),
        memory_key=str(row.memory_key),
        similarity=1.0,
        pinned=bool(row.pinned),
        canonical="",
        agent=str(row.agent),
        user_id=str(row.user_id),
        session_id=str(row.session_id),
        run_id=str(getattr(row, "run_id", "-") or "-"),
        namespace=str(getattr(row, "namespace", "") or ""),
        source_class=str(getattr(row, "source_class", "") or ""),
    )


@dataclass(frozen=True)
class ConflictResult:
    """Outcome of check_on_commit. Caller branches on `verdict`:

    - "clear":     no conflict; normal insert
    - "merge":     canonical-form match; return existing_memory_id, skip insert
    - "duplicate": similarity ≥ duplicate_threshold, canonical differs; insert
                   with status='duplicate' + duplicate_of pointer
    - "conflict":  peer close-but-different; insert + flag both conflicted
    - "refines":   templated substitution under `newest_wins`, or a correction of
                   the same subject below the conflict threshold; insert active,
                   supersede refined_peers
    - "reverts":   undo of a subject that has a superseded value; restore that
                   row, supersede the live one, insert nothing
    - "rejected":  peer pinned and close-but-different; raise 409 PINNED_CONFLICT
    """

    verdict: str
    peers: list[ConflictPeer]
    existing_memory_id: str | None = None  # set when verdict=='merge'
    # verdict=='merge': the name that row is stored in (`ConflictPeer.namespace`), the
    # write's namespace or, beside a labelled entry, its derived shadow: a batch records
    # the merge's evidence bump there (`bulk_verdicts.BulkVerdictPlan.reinforced`).
    existing_namespace: str = ""
    pinned_blocker_id: str | None = None  # set when verdict=='rejected'
    duplicate_of_id: str | None = None  # set when verdict=='duplicate'
    # verdict=='merge': which scope the restated peer belongs to — "same_run",
    # "unscoped" (no run on the write), or "cross_run" (must not happen; the
    # write path records it as a drop so a regression shows on the dashboard).
    merge_scope: str = ""
    # verdict=='refines': the peers the new row replaces; the caller inserts the row
    # active and supersedes these.
    refined_peers: list[ConflictPeer] = field(default_factory=list)
    # Beside peers whose value the write updates (`updates_value`), the ones it disputes and
    # does not update: `review` is owed for these pairs.
    disputed: list[ConflictPeer] = field(default_factory=list)
    # The conflict resolver owes this write a judgement: a `conflict`, a `refines` that
    # leaves a peer it disputes live, or a `clear` with a peer between the resolver floor
    # and the conflict threshold.
    review: bool = False
    # The memory ids of the rows of the write's scope the verdict was reached on: a
    # batch's commit sends a gap that changed one back to its verdicts
    # (`pg_admission.batch_gap_check`).
    read_ids: frozenset[str] = frozenset()
    # For a batch's check, when one of those rows carries a removal entry, which a reader
    # of the namespace may not be served when the batch's audit row is listed: the
    # verdict the rows read that carry none reach alone. Where the two differ, the audit
    # row names a merged or refused entry under neither `merged` nor `rejected_pinned`
    # (`bulk_verdicts.BulkVerdictPlan.file`). None otherwise.
    unlabelled: ConflictResult | None = None
    # verdict=='reverts': the superseded row to make active again. The live rows it
    # retired behind are `refined_peers`; the caller restores this one and supersedes those.
    restore_peer: ConflictPeer | None = None
    # verdict=='refines', when set: the `memory.auto_supersede` reason. Empty keeps
    # `newest_wins_contradiction`.
    refine_reason: str = ""


# The namespace conflict policy under which the gate never reaches a verdict against a
# peer (see ConflictPolicyStr).
APPEND_ONLY_POLICY = "append_only"

_WHITESPACE = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s]")


_CONTENT_STOP = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "at",
        "to",
        "is",
        "are",
        "was",
        "were",
        "be",
        "and",
        "or",
        "for",
        "with",
        "by",
        "as",
        "it",
        "its",
        "that",
        "this",
        "has",
        "have",
        "had",
        "from",
        "into",
        "his",
        "her",
        "their",
        "he",
        "she",
        "they",
        "user",
        "users",
    }
)


# a blank run is read from its first blank only
_PARENTHETICAL_RE = re.compile(r"(?<!\s)\s*\([^()]*\)")


# The old value an update names in an aside: "(updated from X)".
_HISTORY_ASIDE_RE = re.compile(r"\s*\(updated from\b[^()]*\)", re.I)


def strip_parentheticals(text: str) -> str:
    """ "Basketball was created in the country of Soviet Union (updated from
    United States of America)" → the statement without its aside. The
    extractor sometimes writes the value it is replacing inside parentheses;
    with the aside kept, the new row's words are a superset of the old row's
    and the duplicate step files the update as a restatement (the original
    stays active, the update `duplicate`)."""
    return _PARENTHETICAL_RE.sub("", text or "").strip()


# Value tokens: clock times (27:12, 5:30pm), money, percentages, plain numbers with an
# optional unit (5k, 10km).
_MINUS = re.compile(r"(?<!\w)[-−](?=[$€£]?\d)")
# Keep an attached unit with its entire amount. Otherwise "12ms" can
# match just "1" or be mistaken for a name in a change of value.
_FRACTION = r"(?<![\d/])\d+/\d+(?![\d/])"
_VALUE_RE = re.compile(
    rf"(?<![A-Za-z])(?:(?<!\w)[-−])?(?:\$|€|£)?(?:{_FRACTION}|\d+(?:[.,:]\d+)*)"
    r"(?:°?[^\W\d_]{1,20}(?:/[^\W\d_]{1,20})?|\s?(?:%|am|pm|k|km|kg|lb|lbs|mi|hrs?|min|s))?"
    r"(?![A-Za-z\d])",
    re.IGNORECASE,
)
# a comma before exactly three digits: "1,000" is 1000
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")


def _values(text: str) -> Iterator[str]:
    for m in _VALUE_RE.finditer(text or ""):
        # "5 k" reads as "5k"
        token = "".join(m.group(0).split()).lower().replace("−", "-")
        yield _THOUSANDS.sub("", token)


def value_tokens(text: str) -> set[str]:
    """Normalised value tokens in `text` ("27:12", "25:50", "$40", "5k")."""
    return set(_values(text))


_DATE_IN_TEXT_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")


def date_tokens(text: str) -> set[str]:
    """The value tokens that are only the pieces of an ISO day written into
    the text ("2023", "05", "15" of "on 2023-05-15"). An event's date is its
    anchor, not the value of an attribute."""
    out: set[str] = set()
    for m in _DATE_IN_TEXT_RE.finditer(text or ""):
        out.update(m.groups())
    return out


def plain_claim(stored: str) -> str:
    """A stored value as text: a JSON string is shown unquoted."""
    if not stored.startswith('"'):
        return stored
    try:
        value = json.loads(stored)
    except (TypeError, ValueError):
        return stored
    return value if isinstance(value, str) else stored


# The old value in an explicit change can make the earlier statement look
# like part of the new one. Keep ranges ("from 10 to 20") intact. A short
# value can include units or the dots of a host, version or email address.
_VALUE_WORD = r"(?:[^\s.,;!?()]|\.(?=\w)|,(?=\d)){1,128}"
# A rate can repeat on both sides of a change. Keep each denominator
# with its amount, including when the number has no separate unit word.
_AMOUNT = (
    _VALUE_RE.pattern
    + rf"(?:\s+(?!(?:per|each|every)\b|{VALUE_QUALIFIER}\s+\S)°?[^\W\d_]{{1,20}})?"
    + r"(?:/[^\W\d_]{1,20})?"
)
_RATE = _AMOUNT + RATE_PER + r"{0,3}"
_OLD_VALUE = rf"(?:{_AMOUNT}{RATE_PER}{{1,3}}|{_VALUE_WORD}(?:\s+(?!to\b){_VALUE_WORD}){{0,2}})"
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_CALENDAR_DAY = (
    rf"(?:\d{{4}}-\d\d-\d\d|(?:{_MONTH}\s+\d{{1,2}}|\d{{1,2}}\s+{_MONTH})(?:,?\s+\d{{4}})?)"
)
_WEEKDAY = (
    r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:s|nesday)?|thu(?:r(?:s(?:day)?)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
)
_ORDINAL = r"\d{1,2}(?:st|nd|rd|th)"
# Time on a previous reading is local to it. Match whole words so a number
# in a name such as billing-2025 or api.v2 cannot make it a date.
_CLOCK = r"\d{1,2}:\d\d(?:\s*(?:am|pm))?"
_TIME_OF_DAY = rf"(?:{_CLOCK}|\d{{1,2}}\s*[ap]m)"
_NUMERIC_PERIOD = (
    rf"(?:{_ORDINAL}|(?:19|20)\d{{2}}(?:[./-]\d{{1,2}}){{0,2}}|"
    r"\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d{1,2}\.\d{1,2}\.\d{2,4}|"
    rf"{_TIME_OF_DAY}|"
    r"(?:\d+(?:\.\d+)?\s*(?:ms|s|secs?|m|mins?|h|hrs?|d|w|wks?|yrs?)){1,4})"
)
_PERIOD_END = rf"(?:{_MONTH}|{_WEEKDAY}|{_NUMERIC_PERIOD})"
_HISTORY_PERIOD = re.compile(
    rf"(?<!\S)(?:(?:(?:early|mid|late)-)?{_PERIOD_END}(?:-{_PERIOD_END})?|"
    r"today|yesterday|tomorrow|tonight|noon|midnight|now|q[1-4]|"
    r"spring|summer|autumn|fall|winter|"
    r"(?:(?:\d+(?:\.\d+)?|[a-z]+)-)?(?:morning|afternoon|evening|night|"
    r"millisecond|second|minute|hour|day|weekend|week|fortnight|month|quarter|year)s?"
    r"(?:-long)?)(?!\S)",
    re.I,
)
_ON_DAY = re.compile(rf"\bon\s+{_CALENDAR_DAY}\b", re.I)
# Identifying a service does not require knowing which day “3/12” denotes.
# A following count belongs to the next statement. Only a month
# abbreviation can take a full stop before its day.
_DAY_NUMBER = rf"(?:the\s+)?(?:{_ORDINAL}|\d{{1,2}})"
_SHORT_MONTH = r"(?:jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)"
_DATE_MONTH = rf"(?:{_MONTH}|{_SHORT_MONTH}\.)"
_WRITTEN_DAY = (
    rf"(?:{_DATE_MONTH}\s+{_DAY_NUMBER}|{_DAY_NUMBER}\s+(?:of\s+)?{_MONTH})"
    r"(?:,?\s+\d{4})?"
)
_NUMERIC_DAY = r"(?:\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?)"
_SCHEDULE_DAY = (
    rf"(?:(?:{_WEEKDAY},?\s+)?(?:{_WRITTEN_DAY}|{_NUMERIC_DAY}|(?:the\s+)?{_ORDINAL})|{_WEEKDAY})"
)
_SERVICE_DAY = re.compile(
    rf"\s+on\s+(?:{_SCHEDULE_DAY}|{_MONTH}(?:\s+\d{{4}})?|\d{{4}})\b",
    re.I,
)
_MERIDIEM = r"[ap]\.?\s*m"
# A zone has to end before the next qualifier. In "east 1" and "west-1"
# the whole name belongs to the site.
_ZONE_NAME = (
    r"(?:z|utc|gmt|[aecmp]t|"
    r"[acehmnp][sd]t|(?:ac|ae|ak|ce|ee|nz|cha)[sd]t|awst|acwst|azost|bst|chst|"
    r"east|idt|ist|jst|kst|sast|pkst|sgt|sst|west|wgst|[cew]et|[cew]at|hkt|msk|pkt|wib|wita?|"
    r"(?:africa|america|antarctica|arctic|asia|atlantic|australia|europe|indian|pacific|etc|us|canada)"
    r"(?:/[\w+-]+){1,2})"
)
_SERVICE_ZONE = (
    r"(?:(?:utc|gmt|z)(?=\s)|" + _ZONE_NAME + r"(?=$|[!?,;)]|\.(?![\w+-])|"
    r"\s+(?:at|in|on|for|is|are|was|were|changed|changes|went|moved|rose|fell)\b))"
)
# A stop can also end the sentence. Take the zone after it only
# at the end of a qualifier, before an offset or before a site.
_BEFORE_ZONE = (
    rf"(?<=m)\.(?=\s*(?:[+\-−]|{_ZONE_NAME}(?:$|\s*[+\-−]|[!,;?)]|\.(?:\s|$)|"
    r"\s+(?:at|in|on|for)(?:\s+[\w/-]+){1,2}(?:[,;.!?]|$)|"
    r"\s+(?:[\w/-]+\s+)?[\w/-]*\d[\w/-]*(?:[,;.!?]|$))))"
)


def _service_time(before_zone: str) -> str:
    return (
        rf"\s+at\s+(?P<hour>\d{{1,2}})(?::(?P<minute>\d\d)(?::(?P<second>\d\d))?(?:\s*"
        rf"(?P<period>{_MERIDIEM}))?|\s*(?P<whole>{_MERIDIEM}))"
        rf"(?:(?:{before_zone})?\s*"
        r"(?:(?:(?:utc|gmt)\s*)?(?P<sign>[+\-−])\s*"
        rf"(?P<offset>\d{{1,2}})(?::?(?P<offset_minutes>\d\d))?|(?P<zone>{_SERVICE_ZONE})))?"
        # Keep a short location with the time in “8 a.m. in production”.
        # The stop in “08:00. In production the rollout failed” ends a sentence.
        r"\b(?:(?<=m)\.(?=\s+(?:at|in|on|for)\s+"
        r"(?:(?:[\w/-]+\s+)?[\w/-]+(?:[,;.!?]|$)|"
        r"(?:the\s+)?[\w/-]+(?:\s+\d+)?\s+(?:is|are|was|were)\s+\d))"
        rf"|(?<=m)\.(?=\s+(?:{_ZONE_NAME}\s+)?(?:{_ZONE_NAME}[\w/-]*\b|"
        r"(?:[\w/-]+\s+)?[\w/-]*\d[\w/-]*)(?:[,;!?]|\.(?:\s|$)|$)))?"
    )


_SERVICE_TIME = re.compile(_service_time(_BEFORE_ZONE), re.I)
# A space in “a. m.” can look like a sentence boundary at either stop.
_IN_CLOCK = re.compile(rf"\bat\s+\d\d?(?::\d\d(?::\d\d)?)?\s*(?:[ap]|{_MERIDIEM})\.$", re.I)
_CLOCK_SITE = re.compile(
    rf"(?<=m)\.\s+(?:{_ZONE_NAME}\s+)?(?P<site>north|south|{_ZONE_NAME})(?:\s+|\.)(?P<name>[\w/-]+)"
    r"(?=[,;.!?]|$|\s+(?:\d+|is|are|was|were)\b)",
    re.I,
)
_CHANGE_PREFIX = (
    r"\b(?:(?P<actor>we|i|they)\s+)?(?:(?:was|were|has been|have been|has|have)\s+)?"
    r"(?:changed|updated|switched|increased|decreased|raised|lowered|reduced|"
    r"(?P<motion>moved|went|rose|fell|dropped))"
    r"\s+(?P<subject>(?:the|our|my)\s+\w+(?:\s+\w+){0,2}\s+)?"
    rf"(?:(?P<event>{_ON_DAY.pattern})\s+)?"
    r"from\s+"
)
_CHANGE_FROM = re.compile(
    _CHANGE_PREFIX + rf"(?P<old>{_CALENDAR_DAY}|{_OLD_VALUE})\s+to\s+(?=\S)",
    re.IGNORECASE,
)
_NOW = re.compile(
    r"[,;.]\s*(?:but\s+)?(?:(?:it\s+|they\s+)?(?P<verb>is|are)\s+)?now\s+"
    r"(?P<subject>it\s+is\s+|they\s+are\s+)?",
    re.I,
)
_WAS_NOW = re.compile(
    rf"\b(?P<past>was|were|used to be)\s+(?P<old>{_OLD_VALUE}){_NOW.pattern}(?=\S)",
    re.IGNORECASE,
)
_STATES = (
    {"on", "off", "enabled", "disabled"},
    {"open", "closed"},
    {"online", "offline"},
    {"onsite", "remote", "hybrid"},
)
_STATE = re.compile(r"\b(?:" + "|".join(sorted(set.union(*_STATES))) + r")\b", re.I)
_NAMED_ATTRIBUTE = re.compile(
    r"\b(?:owner|lead|primary|contact|city|region|location|office)"
    r"(?:\s+(?:of|for)(?:\s+[\w-]+){1,8})?\s+$",
    re.I,
)
_MEASURED_VALUE = re.compile(_RATE, re.I)
_SERVICE_VALUE = re.compile(rf"(?:{_RATE}|{_STATE.pattern})", re.I)
_CURRENT_VALUE = re.compile(_OLD_VALUE, re.I)
_VALUE_END = re.compile(r"(?:\s+again)?[.!?]*\s*\Z", re.I)
_HISTORY_LINK = (
    r"(?:,\s*(?:(?:up|down)\s+from"
    r"|(?P<attribute>previously|formerly|(?:who\s+)?took\s+over\s+from))|(?P<alternative>(?<!\s)\s+instead\s+of)"
    r"|\.\s+it\s+(?:(?P<movement>moved|changed|switched)\s+from|(?P<was>was)))"
)
_HISTORY_END = re.compile(
    _HISTORY_LINK
    + rf"\s+(?P<previous>{_SCHEDULE_DAY}|{_OLD_VALUE})(?P<day>\s+on\s+{_SCHEDULE_DAY})?\.?\s*$",
    re.IGNORECASE,
)
_QUALIFIED_HISTORY = re.compile(
    _HISTORY_LINK + rf"\s+(?P<previous>{_RATE}|{_OLD_VALUE})(?=\s+{VALUE_QUALIFIER}\s+\S)",
    re.I,
)


_USED_TO = re.compile(r"\bused to\b[^.!?]{1,96}\bnow\b", re.I)
_REVERSAL = re.compile(
    r"\b(?:(?:and|then|but|went|moved|rolled|changed|switched|was|is)\s+back|"
    r"back(?:\s+to\b|(?=\s*(?:[.,;!?]|$)))|reverted|reversed|undone|restored|"
    r"return(?:ed|s|ing)?\s+(?:it\s+)?to|reset|(?:original|previous|prior|initial)\s+value)\b",
    re.I,
)
_QUANTITY = re.compile(
    r"\b(?:altitude|amount|balance|budget|cap|capacity|cost|count|delay|distance|duration|fee|"
    r"height|interval|latency|length|limit|population|price|quota|rate|rent|revenue|sales|score|size|speed|"
    r"temperature|threshold|timeout|total|weight|width)"
    # A service or site may follow the property before the verb. The
    # comparison still needs the whole subject, including that qualifier.
    rf"(?:\s+{VALUE_QUALIFIER}\s+[^.!?\n]{{1,128}})?\s*$",
    re.I,
)
_PRESENT_VALUE = re.compile(
    rf"\b(?:is|are)\s+(?:(?:now|currently)\s+)?(?P<current>{_OLD_VALUE})$", re.I
)
_TIME = re.compile(r":|(?<=\d)\s*(?:am|pm)$|^(?:[01]\d|2[0-3])[0-5]\dZ$", re.I)
_MEASURE_VERB = (
    r"\b(?:(?:is|are|costs?|equals?)\s+(?:(?:now|currently)\s+)?(?:(?:set\s+)?(?:at|for|to)\s+)?"
    rf"|(?:was|were|used\s+to\s+be)\s+at\s+(?={_CLOCK}\b))"
)
_MEASURE = re.compile(rf"{_MEASURE_VERB}(?P<value>{_RATE})$", re.I)
_ON_DATE = re.compile(rf"\s+(?P<event>{_ON_DAY.pattern})[.!?]?\s*$", re.I)
_CURRENT = re.compile(r"\b(?:is|are)\s+(?:now|currently)\s+(?P<where>[^.!?]+)$", re.I)
_PLACE = re.compile(r"\b(?:office|headquarters|address|location|region|site|city|country)\b", re.I)


def _current_place(claim: str) -> bool:
    """“It moved from Rome” can describe a journey even when a train is now on time."""
    current = _CURRENT.search(claim)
    if current is None:
        return False
    where = re.sub(r"^(?:in|at)\s+", "", current["where"], flags=re.I)
    return bool(where and where[0].isupper() and _PLACE.search(claim[: current.start()]))


def _same_measure_or_state(claim: str, previous: str) -> bool:
    """An order number in one sentence need not be a price in the next."""
    if _STATE.fullmatch(previous):
        return _same_prior_attribute(claim, previous)
    if not _MEASURED_VALUE.fullmatch(previous):
        return False
    amount = _MEASURE.search(claim)
    return amount is not None and _unit(amount["value"]) == _unit(previous)


# A word following a number need not be a unit at all. Preserve case
# only for symbols, including prefixes and binary storage units.
_UNIT_SYMBOL = re.compile(
    r"(?:[pnumµμcdhkMGTPEZY]|da|[KMGTPEZY]i)?(?:[sAgmLNKJWBbVFCSTHΩ]|Hz|Pa|Wh|bps|mol|rad)",
    re.I,
)
_UNIT_WORD = re.compile(r"[^\W\d_]+")


def _symbol_case(text: str, *, prose: bool = False) -> str:
    # The article before a noun is not an ampere symbol after a number.
    if prose:
        text = re.sub(r"\bA(?=\s+[^\W\d_])", "a", text)
    return _UNIT_WORD.sub(
        lambda word: word[0] if _UNIT_SYMBOL.fullmatch(word[0]) else word[0].casefold(), text
    )


def _unit(value: str) -> str:
    if _TIME.search(value) and _VALUE_RE.fullmatch(value):
        return "clock"
    # Drop digits only from the amount. The rate can refer to a
    # specific count or identifier, such as “per 1000” or “per pool_2”.
    value = _symbol_case(value)
    end = part.start() if (part := re.search(DENOMINATOR, value, re.I)) else len(value)
    # Preserve the case of symbols such as MB and Mb even if the
    # surrounding words differ only in capitalization.
    unit = re.sub(r"[\d.,\s−-]|(?<=\d)/(?=\d)", "", value[:end])
    # In “ms per MB”, both symbols are part of the unit.
    rate = re.sub(DENOMINATOR, lambda m: m[0].lower(), value[end:], flags=re.I)
    return unit + _THOUSANDS.sub("", " ".join(rate.split()))


_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+")
# Leave later sentences for the next match. A single note can assign
# its readings to different services in separate sentences.
_APPLIES = re.compile(
    rf"(?<=[.!?])\s+(?:this|it|that)\s+applies\s+to\s+(?P<scope>.+?)(?={_SENTENCE_GAP.pattern}|$)",
    re.I | re.M,
)


_FOLLOWUP_RESET = re.compile(
    r"(^|[.!?])\s*(?:please\s+)?(?:(?:do\s+not|don['’]t|never)\s+)?"
    r"reset(?=\s+(?:an?|the|your|our)\s)",
    re.I,
)
_CHANGE_REFERENCE = re.compile(
    r"(?:^|[.!?])\s*(?:it|this|that|they|the (?:change|switch|update|increase|decrease))\b", re.I
)


def _ambiguous_change(text: str, peer: str = "") -> bool:
    """A reversed, denied or multi-service change does not establish one new value."""
    if multiple_targets(text):
        return True
    offset, stop = _change_span(text, peer)
    statement = text[offset:stop]
    reading, _ = _measurement_day(statement)
    if _earlier_qualifier(reading):
        return True
    text, peer = text[offset:], peer[offset:]
    head = _one_service(reading)
    claim, _ = _history_target(head)
    change = _CHANGE_FROM.search(head) or _WAS_NOW.search(head) or _HISTORY_END.search(claim)
    if not change:
        return False
    # A matching instruction before or after the policy can itself say
    # “do not” or “reset the counter”. Keep it in the comparison. It does
    # not negate the change. A later rollback or denial still counts.
    # “It was 12” can follow an identical present claim. Only skip
    # sentences before that claim, even when it also matches the peer.
    start = _shared_intro(text[: change.start()], peer)[0] if peer else 0
    end = len(statement)
    if applies := _APPLIES.match(text, end):
        end = applies.end("scope")
    tail = text[end:]
    if tail and peer.endswith(text[end - 1 :]):
        if _REVERSAL.search(_FOLLOWUP_RESET.sub(r"\1", tail)):
            return True
        if "not" in negations(tail) and _CHANGE_REFERENCE.search(tail):
            return True
        text = text[:end]
    return bool(_REVERSAL.search(text, start) or "not" in negations(text[start:]))


def _interval(m: re.Match[str]) -> bool:
    """A shared ending can be a destination or an end time, even for bare numbers."""
    old = m["old"]
    if re.fullmatch(_CALENDAR_DAY, old, re.I):
        return True
    end = _VALUE_RE.match(m.string, m.end())
    if _TIME.search(old) or (end and _TIME.search(end[0])):
        # A meeting went from 8 to 10 am. An alarm moved from 8 to 10 am.
        return m["motion"].lower() == "went"
    if not _MEASURED_VALUE.fullmatch(old):
        return False
    # A road can rise from one elevation to another. An altitude reading
    # can change by the same amount. Only the subject distinguishes them.
    subject = m["subject"] or m.string[: m.start()]
    return not _QUANTITY.search(subject)


def _same_attribute(m: re.Match[str]) -> bool:
    """“It is now ready” can follow either verdict on a report."""
    old = m["old"]
    amount = _measurement_at(m.string, m.end())
    if amount and _QUALIFIER.match(m.string, amount.end()):
        # “Was 12 ms, now 40 ms in production” keeps the environment
        # in the claim, outside the amount used to compare units.
        current = amount[0]
    else:
        new = _CURRENT_VALUE.match(m.string, m.end())
        if not new or not _VALUE_END.match(m.string, new.end()):
            return False
        current = new[0].removesuffix(" again")
    # After excluding intervals, both “was 12, now 40ms” and “went
    # from 12 to 40ms” can put the unit on the second number alone.
    attribute = m["subject"] if m.re is _CHANGE_FROM else None
    if (
        _QUANTITY.search(attribute or m.string[: m.start()])
        and _MEASURED_VALUE.fullmatch(old)
        and not _unit(old)
        and _MEASURED_VALUE.fullmatch(current)
    ):
        return True
    subject = ""
    if m.re is _WAS_NOW and (m["verb"] or m["subject"]):
        subject = m.string[: m.start()]
    return _comparable_values(old, current, subject)


_QUALIFIER = re.compile(rf"\s+{VALUE_QUALIFIER}\s+\S", re.I)


def _unqualified_name(value: str) -> bool:
    """Title case alone would read “Sam For Billing” as one name."""
    return not _QUALIFIER.search(value) and all(word[0].isupper() for word in value.split())


def _comparable_values(old: str, current: str, subject: str) -> bool:
    """A named handoff needs an explicit subject. “Now open a ticket” is an instruction."""
    if _MEASURED_VALUE.fullmatch(old) and _MEASURED_VALUE.fullmatch(current):
        return _unit(old) == _unit(current)
    if any({old.lower(), current.lower()} <= group for group in _STATES):
        return True
    return bool(
        _NAMED_ATTRIBUTE.search(subject) and _unqualified_name(old) and _unqualified_name(current)
    )


def _same_prior_attribute(claim: str, previous: str) -> bool:
    current = _PRESENT_VALUE.search(claim)
    return bool(
        current and _comparable_values(previous, current["current"], claim[: current.start()])
    )


def _measurement_at(text: str, start: int) -> re.Match[str] | None:
    # In “40ms in production” the compact value already contains the unit.
    amount = _VALUE_RE.match(text, start)
    if amount and _QUALIFIER.match(text, amount.end()):
        return amount
    return _MEASURED_VALUE.match(text, start)


def _unqualified_value(m: re.Match[str]) -> bool:
    """“12 for billing” can name the service whose limit changed. Keep that context."""
    old = m["old"]
    if re.fullmatch(_CALENDAR_DAY, old, re.I):
        return True
    if _DATE_NAME.search(m.string, 0, m.start()) and _DAY_FIELD.fullmatch(old):
        return True
    if _MEASURED_VALUE.fullmatch(old):
        # A bare number can share the later unit (“12 to 40 seconds”).
        # A compact unit such as “12%” or “12 min” still has to match.
        if not _unit(old):
            return True
        new = _measurement_at(m.string, m.end())
        return new is not None and _unit(old) == _unit(new[0])
    if re.match(r"[+−-]?[$€£]?\d", old):
        return False
    return len(old.split()) == 1 or _unqualified_name(old)


def _stated_change(m: re.Match[str]) -> str:
    """Keep both ends of a journey and an independent sentence like “Now send it”."""
    if m.re is _CHANGE_FROM:
        subject = m["subject"] or ""
        # In “We switched the owner” the owner is the subject of the new claim.
        if m["actor"]:
            if not subject:
                return m[0]
            if m.start() == 0 and m[0][0].isupper():
                subject = subject[0].upper() + subject[1:]
        if not m["motion"]:
            return subject + "is " if _unqualified_value(m) else m[0]
        if _interval(m):
            return m[0]
    else:
        plural = m["verb"] or m["subject"] or m["past"]
        if plural.lower().strip() in {"were", "are", "they are"}:
            return "are " if _same_attribute(m) else m[0]
        subject = ""
    return subject + "is " if _same_attribute(m) else m[0]


def _previous_value(claim: str, tail: re.Match[str]) -> str:
    """Only the old value can be omitted. A day or service after it can qualify the claim."""
    previous = tail["previous"]
    # In “1ms in production, down from 4ms” compare the measurements
    # before the site, but keep the site on the current claim.
    if (
        _MEASURED_VALUE.fullmatch(previous)
        and (site := _SITE_WITH_SERVICE.search(claim))
        and _same_measure_or_state(claim[: site.start()], previous)
    ):
        return previous
    if tail["was"] or tail["movement"]:
        if tail["movement"] and _current_place(claim):
            return previous if _unqualified_name(previous) else ""
        return previous if _same_measure_or_state(claim, previous) else ""
    if tail["alternative"] and _DEADLINE.search(claim) and _DAY_FIELD.fullmatch(previous):
        return previous
    if tail["alternative"] and _SCHEDULE.search(claim):
        # “Instead of” may refer to either field, regardless of their order.
        return previous if _SCHEDULE_FIELD.fullmatch(previous) else ""
    if _same_prior_attribute(claim, previous):
        return previous
    if tail["attribute"]:
        # A bare earlier count can borrow its unit from the same quantity.
        if (
            tail["attribute"].casefold() in {"previously", "formerly"}
            and re.fullmatch(_SITE_VALUE, previous)
            and (amount := _MEASURE.search(claim))
            and _QUANTITY.search(claim[: amount.start()])
        ):
            return previous
        return ""
    if amount := _VALUE_RE.match(previous):
        # "10:00 instead of 09:00 on Tuesday" still refers to Tuesday.
        # A different unit, as in "order 25, previously 15 days", is ambiguous.
        if _unit(amount[0]) and not _same_measure_or_state(claim, amount[0]):
            return ""
        suffix = previous[amount.end() :]
        if not suffix or _QUALIFIER.match(suffix):
            return amount[0]
        return ""
    # An alternative action on the same object, such as "instead of stopping it".
    return previous if re.fullmatch(r"\w+ing (?:it|them)", previous, re.I) else ""


def _service_name(scope: str) -> str:
    return " ".join(_symbol_case(scope, prose=True).split())


def _reading_site(claim: str) -> str:
    """The location can precede the service, the verb or a comma."""
    prefix = claim.partition(",")[0].strip()
    if leading := _LEADING_SITE.fullmatch(prefix):
        return " " + leading["site"]
    if _FOR_WORD.match(prefix) and (service := _TRAILING_SITE.search(prefix)):
        return service["site"]
    field = _CHANGE_FROM.search(claim) or _WAS_NOW.search(claim) or _READING_FIELD.search(claim)
    if field and (before := _SITE_WITH_SERVICE.search(claim[: field.start()].rstrip())):
        return before["site"]
    return ""


def _target_at(scope: str, site: str) -> str:
    # “For billing in production” already includes its site.
    return _service_name(scope if scope.casefold().endswith(site.casefold()) else scope + site)


def _service_site(claim: str) -> str:
    """A site can also come right before a trailing service name."""
    if location := _reading_site(claim):
        return location
    trailing = _SITE_WITH_SERVICE.search(claim)
    return trailing["site"] if trailing else ""


def _applied_targets(text: str) -> Iterator[str]:
    """In “1ms in production. This applies to billing”, both qualifiers
    name the target. Look back only as far as the last reading."""
    start = 0
    for match in _APPLIES.finditer(text):
        claim = _SENTENCE_GAP.split(text[start : match.start() - 1])[-1]
        yield _target_at(match["scope"].rstrip(".!?"), _service_site(claim))
        start = match.end()


def _service_targets(text: str) -> Iterator[str]:
    """Keep a leading service and site together in either order. The number
    in “At station 1 for billing,” belongs to the site, not to a reading."""
    for sentence in _SENTENCE_GAP.split(text):
        claim = sentence.rstrip(".!?")
        location = _reading_site(claim)
        lead, comma, rest = claim.partition(",")
        if comma:
            prefix = " " + lead.strip()
            place = _SITE_WITH_SERVICE.fullmatch(prefix)
            if place and place["scope"]:
                yield _service_name(place["scope"] + place["site"])
                claim = rest
            elif service := _FOR_TARGET.fullmatch(prefix):
                yield _target_at(service["scope"], location or _service_site(rest))
                claim = rest
        before: set[int] = set()
        for match in _SERVICE_BEFORE_VALUE.finditer(claim):
            before.add(match.start("scope"))
            site = match["site"] or location or _service_site(claim[match.end() :])
            yield _target_at(match["scope"], site)
        for match in _VALUE_SERVICE.finditer(claim):
            # In “on node 1 for billing was 4ms” the 1 is not another reading.
            if match.start("scope") not in before:
                yield _target_at(match["scope"], match["site"] or location)


def _distinct_sites(text: str) -> bool:
    """Two deployments can name the same property without naming a service."""
    if not _SITE_GAP.search(text) or not _QUALIFIER.search(text):
        return False
    sites: set[str] = set()
    for clause in _SITE_GAP.split(text):
        statement = clause.rstrip(".!?")
        # In “at 10:00 instead of 09:00 on Tuesday”, the preposition
        # introduces the time. Only Tuesday qualifies the meeting.
        field = (
            _CHANGE_FROM.search(statement)
            or _MEASURE_START.search(statement)
            or _READING_FIELD.search(statement)
        )
        if field:
            before = _SITE_WITH_SERVICE.search(statement[: field.start()].rstrip())
            if before:
                sites.add(_service_name(before["site"]))
        if field and (reading := _SERVICE_VALUE.match(statement, field.end())):
            site = _SITE_WITH_SERVICE.search(statement, reading.end())
        elif _VALUE_RE.search(statement) or _FOR_WORD.match(statement):
            site = _SITE_WITH_SERVICE.search(statement)
        else:
            site = None
        if site:
            sites.add(_service_name(site["site"]))
        # In “In production, the delay is 1ms” the comma ends the site clause.
        if leading := _LEADING_SITE.match(statement):
            sites.add(_service_name(leading["site"]))
    return len(sites) > 1


def _measurement_day(text: str) -> tuple[str, str]:
    """Read the date of an explicit change apart from the site.
    “Changed on March 12 from ...” and “... to 40 in production on
    March 12” date the change. A date on the earlier amount stays there."""
    if not _ON_DAY.search(text):
        return text, ""
    change = _FROM.search(text) or _WAS.search(text)
    if not change:
        return text, ""
    subject = change["subject"] if change.re is _FROM else ""
    if not _QUANTITY.search(subject or text[: change.start()]):
        return text, ""
    if change.re is _FROM and change["event"]:
        return text[: change.start("event")] + text[change.end("event") :].lstrip(), change["event"]
    day = _ON_DATE.search(text)
    if not day:
        return text, ""
    link = (_TO if change.re is _FROM else _NOW).search(text, change.end(), day.start())
    if not link or not (amount := _measurement_at(text, link.end())) or _TIME.search(amount[0]):
        return text, ""
    where = text[amount.end() : day.start()]
    if where and not (_SITE_WITH_SERVICE.fullmatch(where) or _FOR_TARGET.fullmatch(where)):
        return text, ""
    return text[: day.start()] + text[day.end("event") :], day["event"]


def _located_reading(sentence: str) -> str:
    """Keep the current site when a measured aside follows it. An
    earlier reading with its own service or site stays in the comparison."""
    # A service on the earlier amount can repeat the current one. A
    # different location must survive for the review decision.
    sentence = _shared_place(_measurement_day(sentence)[0])
    body, target = _history_target(sentence)
    if target and _distinct_sites(sentence):
        return sentence
    tail = _HISTORY_END.search(body)
    if tail and _MEASURED_VALUE.fullmatch(tail["previous"]):
        current, prior = _stated_values(sentence)
        if prior == [tail["previous"]]:
            return current.rstrip(".") + ("." if sentence.endswith(".") else "")
    return sentence


def _qualified_history(text: str) -> bool:
    """Only a known site or service can carry over from an earlier amount.
    A time or other qualifier can describe just the previous reading."""
    # A period on the first amount in “was …, now …” or “from … to …”
    # belongs to that amount just as it does in a trailing “It was …”.
    if _FOR_WORD.search(text):
        for amount in _VALUE_PERIOD.finditer(text):
            # In “node 1 for billing changed from 4ms”, 1 names the
            # node and 4ms is the earlier delay.
            if _SERVICE_BEFORE_VALUE.match(text, amount.start("service")):
                continue
            if _HISTORY_PERIOD.search(amount["scope"]) and (
                _TO.match(text, amount.end()) or _NOW.match(text, amount.end())
            ):
                return True
    for history in _QUALIFIED_HISTORY.finditer(text):
        if history["alternative"] and _TIME.search(history["previous"]):
            # “10:00 instead of 09:00 on Tuesday” still refers to Tuesday.
            continue
        gap = _SENTENCE_GAP.search(text, history.end())
        context = text[history.end() : gap.start() if gap else None].rstrip(".!? ")
        if history["movement"] and not _SERVICE_VALUE.fullmatch(history["previous"]):
            # “It moved from Paris in June” describes a separate event.
            if not _ON_DATE.fullmatch(context):
                continue
        if _PLACE_NUMBER.fullmatch(context.strip()) or re.fullmatch(
            rf"\s+with\s+{_SERVICE_WORD}", context, re.I
        ):
            continue
        if service := _FOR_TARGET.fullmatch(context):
            site = _TRAILING_SITE.search(service["scope"])
            scope = service["scope"][: site.start()] if site else service["scope"]
        elif site := _SITE_WITH_SERVICE.fullmatch(context):
            scope = site["scope"]
        else:
            return True
        # In “was 2ms for two weeks”, only the earlier reading has a duration.
        if scope and _HISTORY_PERIOD.search(scope):
            return True
        if not site:
            continue
        place = site["site"]
        if _DEPLOYMENT.fullmatch(place) or _PLACE_NUMBER.fullmatch(place.strip()):
            continue
        # A repeated site already qualifies the current amount.
        claim = _SENTENCE_GAP.split(text[: history.start()])[-1]
        if _service_name(place) != _service_name(_service_site(claim)):
            return True
    return False


def multiple_targets(text: str) -> bool:
    """A decision about one reading or service cannot retire a whole record."""
    if _CHANGE_WORD.search(text) and _QUALIFIER.search(text):
        if _qualified_history(text):
            return True
        text = " ".join(_located_reading(sentence) for sentence in _READING_GAP.split(text))
    if _names_service(text):
        text = _service_text(text)
    if _compound_site(text) or _distinct_sites(text):
        return True
    targets = set(_applied_targets(text))
    if len(targets) > 1:
        return True
    if not (mention := _FOR_WORD.search(text)):
        return False
    if not targets and not _FOR_WORD.search(text, mention.end()):
        return False
    for claim in _service_claims(text):
        targets.update(_service_targets(claim))
    return len(targets) > 1


def _place_and_service(amount: re.Match[str]) -> tuple[str, str]:
    place, scope = amount["site"] or "", amount["scope"] or ""
    if not place and (after := _TRAILING_SITE.search(scope)):
        return after["site"], scope[: after.start()]
    return place, scope


def _located_pair(text: str) -> tuple[re.Match[str], re.Match[str], bool] | None:
    """Compare both locations without counting the date of the change as a site."""
    dated = _ON_DATE.search(text)
    readings = text[: dated.start()] if dated else text.rstrip(".!? ")
    amounts = _LOCATED_AMOUNT.finditer(readings)
    first, last = next(amounts, None), next(amounts, None)
    if not first or not last or next(amounts, None):
        return None
    return first, last, bool(dated)


def _earlier_qualifier(text: str) -> bool:
    """A deadline can belong to the old amount alone. Only a known
    deployment or numbered site can carry over to a new measurement."""
    if not (_CHANGE_WORD.search(text) and _FOR_WORD.search(text) and _QUALIFIER.search(text)):
        return False
    if not (pair := _located_pair(text)):
        return False
    first, last, _ = pair
    gap = text[first.end() : last.start()]
    old, new = (first, last) if _NOW.fullmatch(gap) or _TO.fullmatch(gap) else (last, first)
    place, _ = _place_and_service(old)
    return bool(
        place
        and not _place_and_service(new)[0]
        and _service_name(place) != _service_name(_reading_site(text[: first.end("value")]))
        and not _DEPLOYMENT.fullmatch(place)
        and not _PLACE_NUMBER.fullmatch(place.strip())
    )


def _shared_place(text: str) -> str:
    """Keep the site and service together on the current reading. They may
    qualify either amount, in either order. Two sites or services stay separate."""
    if not _CHANGE_WORD.search(text) or not _QUALIFIER.search(text):
        return text
    if not (pair := _located_pair(text)):
        return text
    first, last, dated = pair
    readings = first.string
    # A site on the subject already qualifies the reading.
    if _reading_site(_SENTENCE_GAP.split(text[: first.end("value")])[-1]):
        return text
    sites: dict[str, str] = {}
    services: dict[str, str] = {}
    for amount in (first, last):
        place, scope = _place_and_service(amount)
        if place:
            sites[_service_name(place)] = place
        if scope:
            services[_service_name(scope)] = scope
    if len(sites) > 1 or len(services) > 1:
        return text
    if dated and (sites or services) and _place_and_service(first) == _place_and_service(last):
        # Keep the current service and site in the order the writer gave them.
        target = readings[last.end("value") : last.end()]
    else:
        if not sites or (not services and not (first["site"] and last["site"])):
            return text
        target = next(iter(sites.values()))
        if services:
            target += " for " + next(iter(services.values()))
    end = first.end("value")
    gap = text[first.end() : last.start()]
    body = text[:end] + gap + last["value"]
    if last.end() != len(readings):
        return text
    suffix = text[last.end() :]
    change = _WAS_NOW.search(body) or _CHANGE_FROM.search(body)
    if change and change.start("old") == first.start() and change.end() == end + len(gap):
        return body + target + suffix if _same_attribute(change) else text
    tail = _HISTORY_END.search(body)
    if tail and tail.start() == end and _previous_value(body[:end], tail):
        return body[:end] + target + body[end:] + suffix
    return text


def _one_service(text: str) -> str:
    """Move a shared service to the current value. Use the same change
    grammar as the comparison, including “but is now” and “changed from”."""
    text = _shared_place(text)
    if not _FOR_WORD.search(text):
        return text
    first = _VALUE_SERVICE.search(text)
    if not first:
        return text
    # A service on the earlier amount is the only one, or it repeats
    # on the later amount. A different service makes two separate claims.
    service = text[first.end("value") : first.end()]
    body = text[: first.end("value")] + text[first.end() :]
    # A repeated target can give the site before or after the service.
    last = _VALUE_SERVICE.search(body, first.end("value"))
    if last and last.end() == len(body.rstrip(".!?")):
        if _target_at(first["scope"], first["site"] or "") != _target_at(
            last["scope"], last["site"] or ""
        ):
            return text
        service = body[last.end("value") : last.end()]
        body = body[: last.end("value")] + body[last.end() :]
    change = _WAS_NOW.search(body) or _CHANGE_FROM.search(body)
    if not change or change.start("old") != first.start("value") or not _same_attribute(change):
        return text
    claim = body.rstrip(".!? ")
    return claim + service + body[len(claim) :]


def _without_repeated_site(text: str) -> str:
    """In “1ms in production instead of 4ms in production for billing”
    the site repeats but the service can occur just once."""
    if not _CHANGE_WORD.search(text) or not (site := _SITE_WITH_SERVICE.search(text.rstrip(".!?"))):
        return text
    body = text[: site.start()]
    service = site["scope"]
    if not service and (before := _FOR_TARGET.search(body)):
        # “4ms for billing in production” puts the service first.
        service = before["scope"]
        body = body[: before.start()]
    tail = _HISTORY_END.search(body)
    if not tail or not _MEASURED_VALUE.fullmatch(tail["previous"]):
        return text
    claim = body[: tail.start()]
    # A service in the introduction can belong to a different policy.
    reading = _SENTENCE_GAP.split(claim)[-1]
    location = _service_name(site["site"])
    if _FOR_WORD.search(reading):
        _, scope = _inline_target(reading)
        if service:
            return body if scope == _target_at(service, site["site"]) else text
        if scope.endswith(" " + location):
            return body
    place = _service_site(reading)
    if _service_name(place) != location:
        return text
    if service:
        return claim + " for " + service + body[tail.start() :]
    return body


def _history_target(text: str) -> tuple[str, str]:
    """A service can follow either amount. Compare the two amounts
    without it only if the units agree and they name at most one service."""
    body, target = _trailing_target(_without_repeated_site(text))
    tail = _HISTORY_END.search(body)
    if not tail or not _SERVICE_VALUE.fullmatch(tail["previous"]):
        return body, target
    claim = body[: tail.start()]
    inline = _FOR_TARGET.search(claim)
    if not inline or not (
        _same_measure_or_state(claim[: inline.start()], tail["previous"])
        or _previous_value(claim[: inline.start()], tail)
    ):
        return body, target
    if target and target.rstrip(".!?").casefold() != inline[0].casefold():
        return text, ""
    return claim[: inline.start()] + body[tail.start() :], inline[0]


def _trailing_target(text: str) -> tuple[str, str]:
    """In “was 12, now 40 for billing” the service follows the current
    amount. In “40, up from 12 for billing” it follows the earlier one."""
    target = _FOR_TARGET.search(text.rstrip(".!?"))
    if target:
        body = text[: target.start()]
        if history := _HISTORY_END.search(body):
            amount = history["previous"]
            # “Enabled instead of disabled for writers” can qualify just
            # the alternative. It does not say who has access now.
            if history["alternative"] and _STATE.fullmatch(amount):
                return text, ""
        elif change := _WAS_NOW.search(body):
            amount = body[change.end() :]
        else:
            # A site can separate the previous amount from the service.
            amount = ""
        if _SERVICE_VALUE.fullmatch(amount):
            return body, text[len(body) :]
    body, context = _history_scope(text)
    if (
        context
        and (history := _HISTORY_END.search(body))
        and _same_measure_or_state(body[: history.start()], history["previous"])
    ):
        return body, context
    return text, ""


def _history_scope(text: str) -> tuple[str, str]:
    """In “40 ms, up from 12 ms at station 1” the station locates
    the reading. An earlier sentence can contain its own measurement."""
    start = 0
    for gap in _SENTENCE_GAP.finditer(text):
        start = gap.end()
    reading = _QUALIFIED_MEASURE.search(text, start)
    if reading and reading["history"] and _QUALIFIER.match(reading["context"]):
        return text[: reading.start("context")], reading["context"]
    return text, ""


def same_change_elsewhere(left: str, right: str) -> bool:
    """“40, up from 12 in Asia” and the same change in Europe can coexist.
    Both measurements must match before considering the different scopes."""
    if _SENTENCE_GAP.search(left) or _SENTENCE_GAP.search(right):
        return False
    a, x = _history_scope(left)
    b, y = _history_scope(right)
    return bool(
        a == b
        and x.casefold() != y.casefold()
        and _TRAILING_SITE.fullmatch(x.rstrip(".!?"))
        and _TRAILING_SITE.fullmatch(y.rstrip(".!?"))
    )


def _change_span(text: str, peer: str = "") -> tuple[int, int]:
    """Skip a complete change shared with the peer. Keep a present
    statement with its history, even when only “It was ...” differs."""
    shared = _shared_intro(text, peer)[0] if peer and _CHANGE_WORD.search(text) else 0
    if shared and not (_CHANGE_WORD.search(text, shared) or _CHANGE_WORD.search(peer, shared)):
        shared = 0
    offset = start = 0
    previous = ""
    for end in _SENTENCE_GAP.finditer(text):
        if end.end() <= shared and _READING_GAP.match(text, end.start()):
            offset = start = end.end()
            previous = ""
            continue
        sentence = text[start : end.start()]
        pair, _ = _measurement_day(previous + sentence)
        # A service can separate “was” from “now”. Keep the original
        # pair when checking a repeated site such as “on node 2”.
        located = _shared_place(pair)
        probe = _VALUE_SERVICE.sub(r"\g<value>", pair) if _FOR_WORD.search(pair) else pair
        if (
            located != pair
            or _CHANGE_FROM.search(probe)
            or _WAS_NOW.search(probe)
            or _HISTORY_END.search(_history_target(pair)[0])
            or (_CHANGE_WORD.search(sentence) and _history_scope(sentence)[1])
        ):
            if end.end() > shared:
                return offset, end.start()
            offset = end.end()
            previous = ""
        else:
            previous = sentence + end[0]
        start = end.end()
    return offset, len(text)


def _stated_values(text: str, peer: str = "") -> tuple[str, list[str]]:
    """The current claim and the values explicitly named as earlier ones."""
    original = text
    start, end = _change_span(text, peer)
    suffix = original[end - 1 :] if end < len(original) else ""
    applies = _APPLIES.match(original, end)
    reading, event = _measurement_day(text[start:end])
    text, target = _history_target(_one_service(reading))
    previous: list[str] = []
    # A timeout and a later limit can each have their own date. Compare
    # the corresponding statements, keeping “It was ...” with its claim.
    dated_peer = False
    if (event or _ON_DAY.search(text)) and _ON_DAY.search(peer):
        index = sum(1 for _ in _READING_GAP.finditer(original, 0, end))
        counterparts = _READING_GAP.split(peer)
        if index < len(counterparts):
            dated_peer = bool(_ON_DAY.search(counterparts[index]))

    def replace_change(match: re.Match[str]) -> str:
        nonlocal event
        current = _stated_change(match)
        if current != match[0]:
            previous.append(match["old"])
            # Put “changed on March 12 from ...” on the same footing as
            # “changed from ... on March 12” when the peer also gives a day.
            if dated_peer and match.re is _CHANGE_FROM and match["event"]:
                event = match["event"]
        return current

    value = _WAS_NOW.sub(replace_change, _CHANGE_FROM.sub(replace_change, text))
    # “It was approved” adds a fact. Keep only comparable measurements
    # or states of one attribute as history in the bare “It was” form.
    tail = _HISTORY_END.search(value)
    if tail is not None:
        claim = value[: tail.start()]
        if old := _previous_value(claim, tail):
            previous.append(old)
            value = claim + tail["previous"][len(old) :] + (tail["day"] or "")
    if not previous:
        return original, []
    value += target
    if dated_peer and event:
        body = value.rstrip(".!?")
        value = f"{body} {event}" + value[len(body) :]
    if suffix:
        # A repeated “This applies to ...” can name the service again.
        if applies and (inline := _FOR_TARGET.search(value.rstrip(".!?"))):
            scope = applies["scope"].rstrip(".!?")
            if _service_name(inline["scope"]) == _service_name(scope):
                value = value[: inline.start()]
        value = value.rstrip(".!?") + suffix
    return original[:start] + value, previous


# “It was 9 attempts” and “It is now 40” can finish a change across a full stop.
_READING_GAP = re.compile(
    rf"{_SENTENCE_GAP.pattern}(?!(?:but\s+)?(?:it(?!\s+applies\s+to\b)|they|now)\b)", re.I
)


def _current_readings(text: str, peer: str) -> str:
    """Keep the punctuation inside each change until its current reading is known.
    A timeout and a later limit can each name an earlier value."""
    value, previous = _stated_values(text, peer)
    if not previous or not _CHANGE_WORD.search(value) or not _SENTENCE_GAP.search(value):
        return value
    # A change in a later statement can trigger this pass on just one
    # side. Skip only the opening shared before either side was parsed.
    shared, _ = _shared_intro(text, peer)
    first = sum(gap.end() <= shared for gap in _READING_GAP.finditer(text)) if shared else 0
    sentences = _READING_GAP.split(value)
    counterparts = _READING_GAP.split(peer)
    for i in range(first, len(sentences)):
        sentence = sentences[i]
        counterpart = counterparts[i] if i < len(counterparts) else ""
        # A shared statement may be the first change on just one side.
        # Read it on both, with or without a full stop on the final claim.
        if not _CHANGE_WORD.search(sentence):
            continue
        if not _LIMIT_TERM.search(sentence) and sentence.rstrip().removesuffix(
            "."
        ) != counterpart.rstrip().removesuffix("."):
            continue
        current, prior = _stated_values(sentence, counterpart)
        if prior:
            # Removing “, up from 9.” also consumes the full stop.
            sentences[i] = current.rstrip(".") + "." if sentence.endswith(".") else current
    return " ".join(sentences)


def current_claims(a: str, b: str) -> tuple[str, str]:
    """Compare the stated values of a change for duplicate and review decisions."""
    original = a, b
    a, b = _meeting_text(a), _meeting_text(b)
    if _ambiguous_change(a, b) or _ambiguous_change(b, a):
        return a, b
    left = _without_repeated_limit(_current_readings(a, b))
    right = _without_repeated_limit(_current_readings(b, a))
    if (left, right) == original:
        return a, b

    def present(value: str) -> str:
        value = _with_target(_service_last(value)).strip().removesuffix(".").replace("−", "-")
        value = re.sub(r"\b(is|are)\s+(?:now|currently)\s+", r"\1 ", value, flags=re.I)
        # “The alarm moved from 09:00” can replace “The alarm is at 09:00”.
        value = re.sub(
            r"\b(is|are)\s+at\s+(?=(?:[01]?\d|2[0-3]):[0-5]\d\b)", r"\1 ", value, flags=re.I
        )
        # Compare the service like the target checks do, without folding
        # a person's name, the amount or any following sentence.
        if service := _VALUE_SERVICE.search(value):
            # Keep a date after both the site and the service, whichever
            # one the writer put first.
            scope = service["scope"]
            day = _ON_DATE.search(scope)
            end = day.start() if day else len(scope)
            value = (
                value[: service.end("value")]
                + " for "
                + _target_at(scope[:end], service["site"] or "")
                + scope[end:]
                + value[service.end() :]
            )
        return _THOUSANDS.sub("", re.sub(r"(?<!\s)\s+again$", "", value, flags=re.I))

    left, right = present(left), present(right)
    # A quoted change can restate the same meeting in the other order.
    if left != right and (meeting := _schedule_fields(left)) and meeting == _schedule_fields(right):
        return left, left
    return left, right


def restates_current(a: str, b: str) -> bool:
    """After an explicit change the two present statements agree exactly."""
    left, right = plain_claim(a), plain_claim(b)
    if left == right:
        return False
    old, new = current_claims(left, right)
    return old == new or reading_change(old, new) == "same_current_value"


def quotes_old_value(written: str, current: str, other: str) -> bool:
    """The change names the value that distinguishes the other statement."""
    if written == current:
        return False
    # A previous value must appear intact. The hour of one time and
    # the minutes of another do not make a third time.
    _, previous = _stated_values(written, other)
    if signs := _changed_signs(other, current):
        return any(value_tokens(prior) == signs for prior in previous)
    # A server number can equal the limit being revised. Count the two
    # occurrences separately so that the shared subject cancels only one.
    numbers = Counter(_values(other)) - Counter(_values(current))
    old = Counter(canonical(other).split()) - Counter(canonical(current).split())
    # Removing punctuation makes 1.2 and 12 the same word.
    if not old and not numbers:
        return False
    # A date or a second update can contain some of the same words.
    # One previous value must account for the whole difference.
    return any(
        numbers <= Counter(_values(value)) and old <= Counter(canonical(value).split())
        for value in previous
    )


def _changed_signs(before: str, after: str) -> set[str]:
    """Align values before taking sets. Station 5 can read 5 or −5 degrees."""
    if not (_MINUS.search(before) or _MINUS.search(after)):
        return set()
    if canonical(_MINUS.sub("", before)) != canonical(_MINUS.sub("", after)):
        return set()
    return {
        x
        for x, y in zip(_values(before), _values(after), strict=False)
        if x != y and x.removeprefix("-") == y.removeprefix("-")
    }


_DECISION = re.compile(
    r"(?P<subject>(?:the|our|my)(?:\s+[\w-]+){1,6}\s+(?:was|were|is|are))\s+"
    r"(?:(?:now|currently)\s+)?(?P<state>\w+)\b",
    re.I,
)
_OPPOSED = (
    ({"approved", "accepted"}, {"rejected", "declined", "denied"}),
    ({"enabled", "on"}, {"disabled", "off"}),
    ({"open"}, {"closed"}),
)


_RESTORED = re.compile(
    _MEASURED_VALUE.pattern + r",?\s+(?:(?:then|but|and|before)\s+)?(?:was\s+)?"
    r"(?:(?:return(?:ed|ing)?|reset|reverted|restored|(?:rolled|changed|switched|went|moved) back)"
    r"\s+to\s+(?:(?:its|the)\s+)?(?:old|previous|original|initial|prior)\s+"
    r"(?:value|amount|setting|limit)|rolled back|undone|reverted)"
    r"[.!?]?\s*",
    re.I,
)


def different_restored_values(a: str, b: str, *, old_key: str, new_key: str) -> bool:
    """Rolling the same change back to two different amounts leaves a dispute."""
    left, right = _CHANGE_FROM.search(a), _CHANGE_FROM.search(b)
    if not left or not right:
        return False
    x, y = left["old"], right["old"]
    return bool(
        a[: left.start("old")] == b[: right.start("old")]
        and a[left.end("old") :] == b[right.end("old") :]
        and _MEASURED_VALUE.fullmatch(x)
        and _MEASURED_VALUE.fullmatch(y)
        and _unit(x) == _unit(y)
        and value_tokens(x) != value_tokens(y)
        and _RESTORED.fullmatch(a, left.end())
        and "not" not in negations(a)
        and not _keys_name_their_values(a, b, old_key, new_key)
    )


def opposing_decisions(a: str, b: str, *, old_key: str, new_key: str) -> bool:
    """Opposite decisions on one named subject, with the rest of the claim unchanged."""
    a, b = _without_shared_target(*_after_intro(a, b, for_review=True))
    a, b = a.removesuffix("."), b.removesuffix(".")
    left, right = _DECISION.match(a), _DECISION.match(b)
    if not left or not right or left["subject"].casefold() != right["subject"].casefold():
        return False
    one, two = left["state"].lower(), right["state"].lower()
    if not any((one in yes and two in no) or (two in yes and one in no) for yes, no in _OPPOSED):
        return False
    tail_a, tail_b = a[left.end() :], b[right.end() :]
    if tail_a != tail_b:
        # “Approved for import” and “denied import” share the same object.
        if {one, two} != {"approved", "denied"}:
            return False
        approved, denied = (tail_a, tail_b) if one == "approved" else (tail_b, tail_a)
        if not denied.startswith(" ") or approved != " for" + denied:
            return False
    return not _keys_name_their_values(a, b, old_key, new_key)


def opposite_signs(a: str, b: str) -> bool:
    """The object tokenizer drops punctuation. A minus can be the whole dispute."""
    return bool(_changed_signs(a, b))


_BOUND_WORD = re.compile(r"\b(?:minimum|maximum)\b", re.I)
_BOUND = re.compile(
    r"(?:the )?(?P<bound>minimum|maximum) (?P<property>[\w-]+(?: [\w-]+){0,10}) is (?:now )?"
    r"(?P<number>[+−-]?[0-9]{1,18}(?:\.[0-9]{1,12})?)"
    rf"(?P<unit>(?: ?(?:[a-z]+(?:/[a-z]+)?|°[cf]|%))?{RATE_PER}{{0,3}})\.?",
    re.I,
)


def _comparable_claims(a: str, b: str, *, for_review: bool = False) -> tuple[str, str]:
    """A shared introduction can precede two readings of the same property."""
    left, right = current_claims(plain_claim(a), plain_claim(b))
    return _without_shared_target(*_after_intro(left, right, for_review=for_review))


def compatible_bounds(a: str, b: str) -> bool | None:
    """Whether the minimum permits the maximum. Compare a single pair of
    opposite bounds on the same property. Unit symbols retain their case."""
    if not (_BOUND_WORD.search(a) and _BOUND_WORD.search(b)):
        return None
    a, b = _comparable_claims(a, b, for_review=True)
    left = _BOUND.fullmatch(a.strip())
    if not left:
        return None
    right = _BOUND.fullmatch(b.strip())
    if (
        not right
        or left["bound"].lower() == right["bound"].lower()
        or _symbol_case(left["property"], prose=True) != _symbol_case(right["property"], prose=True)
        or _unit(left["unit"]) != _unit(right["unit"])
    ):
        return None
    low, high = (left, right) if left["bound"].lower() == "minimum" else (right, left)
    return Decimal(low["number"].replace("−", "-")) <= Decimal(high["number"].replace("−", "-"))


_LOCATION = (
    r"(?:latitude|longitude|(?:station|sensor|probe|site)"
    r"(?:[\s_-]+(?:id|identifier|number|code|key))?)"
)
_SITE_VALUE = r"[+−-]?[0-9]{1,18}(?:\.[0-9]{1,12})?"
_FIELD = r"(?:\b(?:is|are|was|were|equals)\s+(?:now\s+)?|[:=]\s*)"
# “Probe reads −15” gives a measurement, while “probe: −15” can name the site.
_VALUE_PREFIX = rf"(?:{_FIELD}|\breads\s+(?:now\s+)?)"
_LOCATION_FIELD = re.compile(rf'\b{_LOCATION}"?\s*{_FIELD}', re.I)
_COORDINATE = re.compile(r"\b(?:latitude|longitude)\s*$", re.I)
_READING_FIELD = re.compile(_VALUE_PREFIX, re.I)
_READING = re.compile(rf"{_VALUE_PREFIX}[-−]?[$€£]?\d", re.I)


_PLACE_NUMBER = re.compile(
    rf'(?:\bat\s+(?P<at>{_LOCATION})\s+|\b(?P<field>{_LOCATION})"?\s*{_FIELD})'
    rf"(?P<number>{_SITE_VALUE})(?!\w|\.\d)",
    re.I,
)


def _has_other_reading(text: str) -> bool:
    return bool(_READING.search(_LOCATION_FIELD.sub(" ", text)))


_CONJUNCTION = r"\s+(?:and|or|but|while|whereas)\s+"
_CLAUSE_GAP = re.compile(rf"{_SENTENCE_GAP.pattern}|[,;]\s+|{_CONJUNCTION}", re.I)
# A note can give the service and then add an independent decision.
# Only split separators outside names such as api-v2 and cache:read.
_SERVICE_GAP = re.compile(
    rf"{_CLAUSE_GAP.pattern}|:\s+|\s+\(|"
    r"\s+(?:[-–—]|when|because|after|before|so|since|as|although|even though|then)\s+",
    re.I,
)


# In “1ms in production instead of 4ms in staging” each side names a site.
_SITE_GAP = re.compile(
    rf"{_CLAUSE_GAP.pattern}|\s+instead\s+of\s+|\s+to\s+(?={_VALUE_RE.pattern})", re.I
)


_LIMIT_TERM = re.compile(r"\b(?:min(?:imum)?|max(?:imum)?|limit|cap)\b", re.I)


def _repeats_limit(limit: str, reading: tuple[Decimal | str, str]) -> bool:
    """After “40 attempts per batch”, “the new limit is 40 attempts”
    can repeat the amount. A different unit or denominator adds a claim."""
    amount = re.split(DENOMINATOR, limit, maxsplit=1, flags=re.I)[0]
    return reading[0] == _amount_number(limit) and reading[1] in {
        _unit(limit),
        _unit(amount),
    }


_LIMIT_SUMMARY = re.compile(rf"\.\s+(?:the\s+)?(?:new|current)\s+limit\s+is\s+({_RATE})\.?\Z", re.I)


def _without_repeated_limit(text: str) -> str:
    """Keep the full rate and its scope when a closing sentence repeats it."""
    if not (summary := _LIMIT_SUMMARY.search(text)):
        return text
    statement = text[: summary.start()]
    clause = _CLAUSE_GAP.split(statement)[-1]
    amount = _QUALIFIED_MEASURE.search(clause)
    if not amount or not _LIMIT_TERM.search(clause[: amount.start()]):
        return text
    value = summary[1]
    if _repeats_limit(amount["value"], (_amount_number(value), _unit(value))):
        return statement
    return text


def _joined_readings(text: str) -> dict[str, set[tuple[Decimal | str, str]]] | None:
    """Return current readings, or None when a limit contradicts its own summary."""
    claims: dict[str, set[tuple[Decimal | str, str]]] = {}
    limit = ""
    for clause in _CLAUSE_GAP.split(text):
        previous, limit = limit, ""
        # An earlier sentence can have its own history. Read each later
        # change before comparing its amount with the next sentence.
        if _CHANGE_FROM.search(clause):
            clause, _ = _stated_values(clause)
        # A leading service can include a clock. Its colon does not
        # introduce a second reading such as "00 east".
        if _FOR_WORD.match(clause):
            clause = _SERVICE_TIME.sub("", clause)
        field = _READING_FIELD.search(clause)
        if not field or not (match := _SERVICE_VALUE.match(clause, field.end())):
            continue
        # Coordinates identify the site of a measurement.
        if _LOCATION_FIELD.search(clause):
            continue
        subject = canonical(clause[: field.start()]).removeprefix("the ")
        if not subject or subject in {"it", "they", "now", "now it", "now they"}:
            continue
        value = match[0]
        if _STATE.fullmatch(value):
            claims.setdefault(subject, set()).add((value.casefold(), ""))
        else:
            reading = _amount_number(value), _unit(value)
            if previous and subject in {"new limit", "current limit"}:
                if clause[match.end() :].strip(" .!?") or not _repeats_limit(previous, reading):
                    return None
                continue
            if _LIMIT_TERM.search(subject):
                limit = value
            claims.setdefault(subject, set()).add(reading)
    return claims


def several_changes(left: str, right: str) -> bool:
    """A shared baseline still leaves one change. An unrelated delay
    beside a dispute about a gate cannot settle the whole record."""
    if multiple_targets(left) or multiple_targets(right):
        return not _same_clock_text(left, right)
    gap = _SERVICE_GAP if _names_service(left) or _names_service(right) else _CLAUSE_GAP
    if not (gap.search(left) or gap.search(right)):
        return False
    # Compare the stated measurement first. Expanding historical wording
    # such as “changed from 20 to 40” can create a shared baseline.
    return _separate_readings(
        *current_claims(left, right), schedule_changed=_schedule_changed(left, right)
    )


def _service_claims(text: str) -> Iterator[str]:
    """Keep “this applies to” with the claim it qualifies. A second
    predicate after a comma or conjunction can name another limit."""
    start = scan = 0
    for gap in _SERVICE_GAP.finditer(text):
        if _APPLIES.match(text, gap.start()) or _NOW.match(text, gap.start()):
            continue
        if not _SENTENCE_GAP.match(text, gap.start()) and (
            _LEADING_SITE.fullmatch(text, start, gap.start())
            or (_FOR_WORD.match(text, start) and not _READING_FIELD.search(text, scan, gap.start()))
        ):
            # Scan each part of a list of services just once.
            scan = gap.end()
            continue
        yield text[start : gap.start()].rstrip(".!?")
        start = scan = gap.end()
    yield text[start:].rstrip(".!?")


def _service_differences(left: str, right: str) -> Iterator[tuple[str, str]]:
    """Compare the clauses that differ, including ones after a shared assertion."""
    if _SERVICE_TIME.search(left) and _SERVICE_TIME.search(right):
        # “At 8 a.m. north wing” and “at 08:00 north wing” can agree.
        # Keep the stop before a different statement such as “East failed.”
        a, b = _review_times(left), _review_times(right)
        _, old = _split_target(a)
        _, new = _split_target(b)
        if old and old == new:
            left, right = a, b
        elif (one := _CLOCK_SITE.search(left)) and (two := _CLOCK_SITE.search(right)):
            # “East office” and “west office” name different sites.
            if (
                one["site"].casefold() != two["site"].casefold()
                and one["name"].casefold() == two["name"].casefold()
            ):
                left, right = a, b
    x, y = _after_intro(_service_text(left), _service_text(right), for_review=True)
    for first, other in zip(_service_claims(x), _service_claims(y), strict=False):
        if first != other:
            yield first, other


def _separate_readings(left: str, right: str, *, schedule_changed: bool) -> bool:
    """A shared reading does not account for a second, independent claim."""
    if _same_clock_text(left, right):
        return False
    if _names_service(left) and _names_service(right):
        distinct = False
        disputed = 0
        for first, other in _service_differences(left, right):
            if _different_services(first, other):
                distinct = True
            else:
                disputed += 1
        # Separate services explain only their own differences.
        if distinct:
            return bool(disputed)
        # A schedule can name the service without giving a measurement.
        if disputed > 1 and _SERVICE_TIME.search(left) and _SERVICE_TIME.search(right):
            return True
    if schedule_changed:
        return True
    # A comma in a meeting date does not introduce another quantity.
    first_meeting, second_meeting = _schedule_fields(left), _schedule_fields(right)
    if first_meeting and second_meeting and first_meeting[0] == second_meeting[0]:
        return False
    a, b = _joined_readings(left), _joined_readings(right)
    if a is None or b is None:
        return True
    changed_fields = {name for name in a.keys() & b.keys() if a[name] != b[name]}
    return bool(changed_fields) and (len(changed_fields) > 1 or a.keys() != b.keys())


def _compound_site(text: str) -> bool:
    """A station or coordinate locates one reading, not an independent claim."""
    if not _PLACE_NUMBER.search(text):
        return False
    for sentence in _SENTENCE_GAP.split(text):
        claim, count = _PLACE_NUMBER.subn(" ", sentence)
        if not count or not _READING.search(claim):
            continue
        # A previous reading of this station belongs to the same claim.
        # Removing a repeated station leaves whitespace before the history.
        claim = re.sub(r"(?<!\s)\s+([.,])(?=\s|$)", r"\1", claim)
        current, _ = _stated_values(claim.rstrip(" .!?"))
        # The punctuation and digits in a service identifier are not readings.
        if service := _FOR_TARGET.search(current):
            if re.fullmatch(_SERVICE_WORD, service["scope"]):
                current = current[: service.start()]
        if len(_READING_FIELD.findall(current)) > 1:
            return True
        # The calendar day at the same station is not another reading.
        amounts = len(_VALUE_RE.findall(_ON_DATE.sub("", current)))
        # Keep both units for review without inventing a second station.
        if amounts > 1 and not (count == 1 and amounts == 2 and _mixed_units(current)):
            return True
    return False


_SITE_READING = re.compile(_VALUE_PREFIX + _VALUE_RE.pattern, re.I)


def _reading_context(text: str) -> str:
    """A leading article can differ between a heading and a sentence."""
    return re.sub(r"^(?:an?|the) ", "", canonical(text))


def _other_site_claims(text: str) -> str:
    """Remove the measurement, not the rest of its sentence. A decision
    can precede a reading in parentheses or follow it without a comma."""
    return _reading_context(_SITE_READING.sub(" ", _PLACE_NUMBER.sub(" ", text)))


_CLAUSES = re.compile(rf"({_CLAUSE_GAP.pattern})", re.I)


def different_sites_only(a: str, b: str) -> bool:
    """A shared decision beside two different sites needs no new flag.
    Compare separators as well, since 'and' and 'or' need not mean the same thing."""
    if not (_PLACE_NUMBER.search(a) and _PLACE_NUMBER.search(b)):
        return False
    first, second = _CLAUSES.split(a), _CLAUSES.split(b)
    if len(first) < 3 or len(first) != len(second):
        return False
    changes = [(x, y) for x, y in zip(first, second, strict=True) if x != y]
    if len(changes) != 1:
        return False
    left, right = changes[0]
    return separate_facts_reason(left, right) == "different_locations"


def _locations(text: str) -> dict[str, set[Decimal]]:
    """A coordinate can itself be the disputed value. Treat it as a site only
    alongside another reading in the same statement."""
    if not _has_other_reading(text) or _compound_site(text):
        return {}
    sites: dict[str, set[Decimal]] = {}
    for match in _PLACE_NUMBER.finditer(text):
        field = (match["at"] or match["field"]).lower()
        sites.setdefault(field, set()).add(Decimal(match["number"].replace("−", "-")))
    return sites


_CONTEXT = re.compile(
    rf"\b(?:{_LOCATION}|count|number|quantity|server|node|host|production|staging|development|test|upload|download)\b",
    re.I,
)


# A separator inside an identifier belongs to the service. A final
# period still ends a sentence.
_SERVICE_WORD = r"[\w-]+(?:[./:][\w-]+)*"
_SCOPE_WORDS = (
    rf"{_SERVICE_WORD}"
    rf"(?:\s+(?!(?:to|is|are|was|were|for|instead\s+of|used\s+to\s+be)\b){_SERVICE_WORD}){{0,7}}"
)
_FOR_SERVICE = rf"\s+for\s+(?P<scope>(?=[^\W\d_]){_SCOPE_WORDS})"
_FOR_TARGET = re.compile(_FOR_SERVICE + r"$", re.I)
_FOR_WORD = re.compile(r"\bfor\b", re.I)
# Compare the service and its site together in either order.
_SERVICE_SITE = (
    rf"(?P<site>\s+(?!for\b){VALUE_QUALIFIER}"
    rf"(?:\s+(?!(?:for|to|and|but|instead\s+of)\b){_SERVICE_WORD}){{1,8}})"
)
_TRAILING_SITE = re.compile(rf"{_SERVICE_SITE}\Z", re.I)
_LOCATED_AMOUNT = re.compile(
    rf"(?P<value>{_RATE}){_SERVICE_SITE}?(?:{_FOR_SERVICE})?"
    r"(?=\s+(?:to|instead\s+of)\s+|[,;.]\s|$)",
    re.I,
)
# The service can come after the site, including before the verb or a comma.
_SITE_WITH_SERVICE = re.compile(rf"{_SERVICE_SITE}(?:{_FOR_SERVICE})?\Z", re.I)
_LEADING_SITE = re.compile(
    rf"(?P<site>(?:in|at|on)\s+{_SERVICE_WORD}(?:\s+[0-9]+)?)(?:{_FOR_SERVICE})?\Z", re.I
)
# Match the entire span once. In “1ms at station 1 for billing”, the
# station number must not start a second match without the location.
_VALUE_SERVICE = re.compile(
    rf"(?P<value>{_SERVICE_VALUE.pattern}){_SERVICE_SITE}?(?P<service>{_FOR_SERVICE})"
    r"(?=\s+(?:to|and|but|instead\s+of)\b|[,;.!?]|$)",
    re.I,
)
# A duration such as “for 2 weeks” can start with a number.
_VALUE_PERIOD = re.compile(
    rf"{_SERVICE_VALUE.pattern}{_SERVICE_SITE}?(?P<service>\s+for\s+(?P<scope>{_SCOPE_WORDS}))",
    re.I,
)
_SERVICE_BEFORE_VALUE = re.compile(
    rf"{_FOR_SERVICE}(?=\s+(?:{_MEASURE_VERB}|{_CHANGE_PREFIX}|(?:was|were|used\s+to\s+be)\s+)"
    rf"{_SERVICE_VALUE.pattern}{_SERVICE_SITE}?)",
    re.I,
)
_MEASURE_START = re.compile(_MEASURE_VERB, re.I)


def _add_service(claim: str, scope: str) -> str:
    """“For billing” and “This applies to billing” may name the same service."""
    if _FOR_WORD.search(claim) and _target_at(scope, _service_site(claim)) in _service_targets(
        claim
    ):
        return claim
    return claim + " for " + scope


def _service_last(text: str) -> str:
    """Keep the service beside the state or reading, including its qualifiers."""
    if not _FOR_WORD.search(text):
        return text
    claim = first_statement(text).rstrip(".!?")
    service = _SERVICE_BEFORE_VALUE.search(claim)
    if not service:
        return text
    body = claim[: service.start()] + claim[service.end() :]
    return _add_service(body, service["scope"]) + text[len(claim) :]


def _inline_target(text: str) -> tuple[str, str]:
    """Keep the service after a complete amount or state, whatever the unit.
    A schedule such as “set for 6 pm” supplies the value itself."""
    text = _service_last(text)
    claim = first_statement(text).rstrip(".!?")
    suffix = text[len(claim) :]
    lead, comma, rest = claim.partition(",")
    if comma and _FOR_WORD.search(claim):
        if service := _FOR_TARGET.fullmatch(" " + lead.strip()):
            claim = _add_service(rest.strip(), service["scope"])
        elif location := _LEADING_SITE.fullmatch(lead.strip()):
            claim = rest.strip() + " " + location["site"]
            if location["scope"]:
                claim = _add_service(claim, location["scope"])
    target = _FOR_TARGET.search(claim)
    if not target:
        return text, ""
    body = claim[: target.start()]
    value = _MEASURE_START.search(body) or _CHANGE_FROM.search(body) or _WAS_NOW.search(body)
    if not value:
        return text, ""
    stated = body[value.end() :]
    scope = target["scope"]
    if state := _STATE.match(stated):
        qualifier = stated[state.end() :]
        if qualifier:
            if not _QUALIFIER.match(qualifier) or _FOR_WORD.search(qualifier):
                return text, ""
            # “In production” can precede or follow the service.
            scope += qualifier
            body = body.removesuffix(qualifier)
    elif not _VALUE_RE.match(stated):
        return text, ""
    elif site := _TRAILING_SITE.search(stated):
        scope = _target_at(scope, site["site"])
        body = body.removesuffix(site["site"])
    # “Delay in production for billing is 1ms” names the same target as
    # “delay for billing is 1ms in production”.
    if before := _TRAILING_SITE.search(body[: value.start()].rstrip()):
        scope = _target_at(scope, before["site"])
        body = body[: before.start()] + " " + body[value.start() :]
    return body + suffix, _service_name(scope)


def _split_target(text: str) -> tuple[str, str]:
    """Keep other sentences, including an account of the previous value."""
    match = _APPLIES.search(text)
    if not match:
        return _inline_target(text)
    body, scope = _inline_target(_with_target(text))
    if scope:
        return body, scope
    body = text[: match.start()] + text[match.end("scope") :]
    return body, _service_name(match["scope"].rstrip(".!?"))


def _without_shared_target(a: str, b: str) -> tuple[str, str]:
    """Compare the claims alone only when their explicit targets agree."""
    left, old = _split_target(a)
    right, new = _split_target(b)
    return (left, right) if old and old == new else (a, b)


def _shared_intro(a: str, b: str, *, for_review: bool = False) -> tuple[int, int]:
    """Equal readings of different lengths can precede a dispute. Only
    identical introductions may be skipped when retiring a claim. Keep an
    “applies to” clause with the measurement it qualifies."""
    i = j = 0
    for x, y in zip(_SENTENCE_GAP.finditer(a), _SENTENCE_GAP.finditer(b), strict=False):
        # A clock can precede the site in a service qualifier.
        # In "for billing at 8 a.m. west 1", keep the whole qualifier.
        if (
            _IN_CLOCK.search(a, i, x.start())
            and _FOR_WORD.search(a, i, x.start())
            and not _MEASURE_START.search(a, i, x.start())
        ):
            break
        left_scope = _APPLIES.match(a, x.start())
        right_scope = _APPLIES.match(b, y.start())
        if left_scope or right_scope:
            if not left_scope or not right_scope or left_scope["scope"] != right_scope["scope"]:
                break
            # Compare the two statements together at the next boundary.
            continue
        if a[i : x.end()] != b[j : y.end()]:
            if not for_review:
                break
            left, right = a[i : x.start()], b[j : y.start()]
            if _compare_amounts(left, right, allow_history=False) != "same_current_value":
                break
        i, j = x.end(), y.end()
    return i, j


def _after_intro(a: str, b: str, *, for_review: bool = False) -> tuple[str, str]:
    i, j = _shared_intro(a, b, for_review=for_review)
    return a[i:], b[j:]


def _names_service(text: str) -> bool:
    return bool(_FOR_WORD.search(text) or _APPLIES.search(text))


def _review_clock(match: re.Match[str]) -> str:
    """Compare local clocks without guessing a zone or a daylight saving rule."""
    hour, minute, second = int(match["hour"]), int(match["minute"] or 0), int(match["second"] or 0)
    period = match["period"] or match["whole"]
    if hour > 23 or minute > 59 or second > 59 or (period and not 1 <= hour <= 12):
        return match[0]
    if period:
        hour = hour % 12 + (12 if period[0].lower() == "p" else 0)
    zone = (match["zone"] or "").casefold()
    if match["sign"]:
        sign = "+" if match["sign"] == "+" else "-"
        zone = f"{sign}{int(match['offset']):02}{match['offset_minutes'] or '00'}"
    if zone in ("utc", "z", "gmt", "+0000"):
        zone = "utc"
    return f" at {hour:02}:{minute:02}:{second:02} {zone}".rstrip()


# Try reading the final stop as part of the meridiem when comparing
# two spellings of a service. Keep sentence boundaries for other claims.
_REVIEW_TIME = re.compile(_service_time(r"(?<=m)\.") + r"(?:(?<=m)\.)?", re.I)


def _review_times(text: str) -> str:
    # Only protect a dispute. A clock spelling cannot authorize a replacement.
    return _REVIEW_TIME.sub(_review_clock, text) if _names_service(text) else text


# The stop in “8 a.m.” can end the first statement or the clock alone.
# Compare the same local time in both spellings, including a following stop.
_EVENT_CLOCK = re.compile(_REVIEW_TIME.pattern + r"(?:\.(?=\s|$))?", re.I)
# A short date can look like a decimal, fraction or range. Keep the
# label in “Date: 3/12” as the subject even when no other words follow.
_DATE_LABEL = re.compile(r"\b(?:date|deadline)\b", re.I)
_DATE_NUMBER = re.compile(rf"\b{_NUMERIC_DAY}\b")
_EVENT_TIME = re.compile(
    rf"{_REVIEW_TIME.pattern}|{_SERVICE_DAY.pattern}|"
    rf"\b(?:(?:due|by|before|after|until)\s+(?:{_NUMERIC_DAY}|{_MONTH}|{_ORDINAL}|\d{{4}})|"
    rf"{_WRITTEN_DAY}|{_WEEKDAY}|\d{{4}}[-./]\d{{1,2}}[-./]\d{{1,2}}|"
    rf"\d{{1,2}}/\d{{1,2}}/\d{{2,4}}|\d{{1,2}}:\d\d|\d{{1,2}}\s*{_MERIDIEM}|"
    r"today|tomorrow|tonight|noon|midnight)\b",
    re.I,
)


def _clock_text(text: str) -> str:
    return _EVENT_CLOCK.sub(lambda m: _review_clock(m) + ".", text)


def _same_clock_text(a: str, b: str) -> bool:
    return bool(
        _SERVICE_TIME.search(a) and _SERVICE_TIME.search(b) and _clock_text(a) == _clock_text(b)
    )


# A comma can belong to a date, as in “March 12, 2025”.
_STATEMENT_GAP = re.compile(rf"{_SENTENCE_GAP.pattern}|(?<=;)\s+")
_EVENT_GAP = re.compile(rf"{_STATEMENT_GAP.pattern}|(?P<joined>{_CONJUNCTION})", re.I)


def _scheduled_event(text: str) -> str | None:
    """Keep the first amount with its statement and compare the rest as a whole."""
    # Split the original statements before normalizing clock spellings.
    if not _EVENT_GAP.search(text):
        return None
    reading = _VALUE_RE.search(text)
    if not reading or not (gap := _EVENT_GAP.search(text, reading.end())):
        return None
    # “A 5K run and a time of 25:50” gives one result. Only split a
    # conjunction after an asserted reading or a change of value.
    if gap["joined"] and not (
        _MEASURE.search(text, 0, reading.end())
        or _READING.search(text, 0, reading.end())
        or _FROM.search(text, 0, reading.end())
    ):
        if not (gap := _STATEMENT_GAP.search(text, gap.end())):
            return None
    # “At 8 a.m. in production.” can place a site after the clock's
    # last stop. Keep a full clause like “In billing, we stop” separate.
    if (
        _IN_CLOCK.search(text, 0, gap.start())
        and not _EVENT_TIME.match(text, gap.start())
        and (following := _EVENT_GAP.search(text, gap.end()))
    ):
        site = text[gap.start() : following.start()].rstrip(".,;!?")
        if _LEADING_SITE.fullmatch(site.strip()) or _FOR_TARGET.fullmatch(site):
            gap = following
    # The current amount in “It is now 40ms until midnight” finishes
    # a change that starts in the previous sentence.
    history = _WAS_NOW.search(text) if _NOW.match(text, gap.start() - 1) else None
    if history and history.start() < gap.start() < history.end():
        if not (gap := _EVENT_GAP.search(text, history.end())):
            return None
    # A service restriction belongs to the measurement above it.
    while applies := _APPLIES.match(text, gap.start()):
        if not (gap := _EVENT_GAP.search(text, applies.end())):
            return None
    # “It was 4 pm” can finish the previous change.
    if past := _HISTORY_END.match(text, gap.start() - 1):
        if _previous_value(text[: past.start()], past):
            return None
    # Keep the leading space the day and time patterns expect, without
    # counting the conjunction as part of the event.
    event = _clock_text(text[gap.end() - 1 :])
    body, count = _EVENT_TIME.subn("", event)
    if not count and _DATE_LABEL.search(event):
        body, count = _DATE_NUMBER.subn("", event)
    if not count or not _UNIT_WORD.search(body):
        return None
    return _symbol_case(event).rstrip(".!?")


def _schedule_changed(left: str, right: str) -> bool:
    """A shared measurement cannot decide when a later event happens."""
    a, b = _scheduled_event(_meeting_text(left)), _scheduled_event(_meeting_text(right))
    if a is None or b is None:
        return a != b
    if a == b:
        return False
    # A later deadline can quote its own previous date. Compare just
    # that statement so the first amount cannot hide a changed date.
    current_a, current_b = current_claims(a, b)
    if current_a == current_b:
        return False
    return _compare_amounts(*_after_intro(a, b), allow_history=False) != "same_current_value"


# A sentence boundary wins over “On Tuesday” or “At 08:00” at the
# same position. Keep the stops inside a day or clock together.
_TIME_OR_GAP = re.compile(
    rf"(?P<gap>{_SENTENCE_GAP.pattern})|{_SERVICE_TIME.pattern}|{_SERVICE_DAY.pattern}", re.I
)


def _service_text(text: str) -> str:
    """A date can qualify a measurement. A later sentence can disagree
    about the time itself, even when it also names a service."""
    if not (_SERVICE_TIME.search(text) or _SERVICE_DAY.search(text)):
        return text
    parts = []
    start = 0
    # The space after a matched “a.m.” still follows a stop.
    stop = -1
    for gap in _TIME_OR_GAP.finditer(text):
        if not gap["gap"]:
            stop = gap.end()
            continue
        if _APPLIES.match(text, gap.start()):
            continue
        if gap.start() == stop:
            # “at 8 a.m. on Monday” ends a qualifier. In “at 8 a.m. On Tuesday, we start”
            # the last stop serves as a sentence boundary too.
            when = _SERVICE_DAY.match(text, stop) or _SERVICE_TIME.match(text, stop)
            if not when or not _UNIT_WORD.search(text, when.end()):
                continue
        parts.append(text[start : gap.end()])
        start = gap.end()
    parts.append(text[start:])
    for i, part in enumerate(parts):
        reading = _SERVICE_DAY.sub("", _SERVICE_TIME.sub("", part))
        if i == 0 or (_names_service(part) and _QUALIFIED_MEASURE.search(reading.rstrip(".!? "))):
            parts[i] = reading
    return "".join(parts)


def different_targets(a: str, b: str) -> bool:
    """A service can qualify the amount inline or in a sentence of its own."""
    if not (_names_service(a) or _names_service(b)):
        return False
    return any(_different_services(x, y) for x, y in _service_differences(a, b))


def _different_services(a: str, b: str) -> bool:
    left, old = _split_target(a)
    right, new = _split_target(b)
    # A service on the final measurement cannot settle an earlier disagreement.
    if (one := _MEASURE.search(left)) and (two := _MEASURE.search(right)):
        if _reading_context(left[: one.start()]) != _reading_context(right[: two.start()]):
            return False
    # A change from MB to Mb can need review on the same service.
    if old and new and old.casefold() != new.casefold():
        return True
    # When both say which service, keep any narrower inline context too.
    x = "for " + old.casefold() if old and not new else _value_context(left)
    y = "for " + new.casefold() if new and not old else _value_context(right)
    return x.startswith("for ") and y.startswith("for ") and x != y


def compatible_claims(a: str, b: str) -> bool:
    """The new claim and a peer can both stand, even if the peer resembles the old text."""
    return (
        compatible_bounds(a, b) is True
        or bool(separate_facts_reason(a, b))
        or restates_current(a, b)
    )


_DEPLOYMENT = re.compile(
    r"(?:\s+in\s+(?P<environment>production|staging|development|test)"
    r"|\s+on\s+(?P<machine>server|node|host)\s+(?P<number>[0-9]{1,18}))$",
    re.I,
)
_DIRECTION = re.compile(r"\b(?:upload|download)\b", re.I)


def _reading_targets(text: str) -> dict[tuple[str, str], str]:
    """Only a single measurement can establish independent targets."""
    if _SENTENCE_GAP.search(text):
        return {}
    body = text.rstrip(".!?")
    site = _DEPLOYMENT.search(body)
    if site:
        body = body[: site.start()]
    if amount := _MEASURE.search(body):
        subject = body[: amount.start()]
    elif (change := _change_amounts(body)) and body.endswith(change[2]):
        subject = change[0]
    else:
        return {}
    # A qualifier on the final measurement cannot settle a separate
    # disagreement earlier in the sentence.
    if (
        _CLAUSE_GAP.search(subject)
        or _READING_FIELD.search(subject)
        or _MEASURE_START.search(subject)
        or _VALUE_RE.search(subject)
    ):
        return {}
    targets = {}
    if site:
        if site["environment"]:
            targets["environment"] = site["environment"].casefold()
        else:
            targets[site["machine"].casefold()] = str(int(site["number"]))
    directions = set(_DIRECTION.findall(subject.casefold()))
    if len(directions) == 1:
        targets["direction"] = directions.pop()
    context = _reading_context(_DIRECTION.sub(" ", subject))
    return {(context, field): value for field, value in targets.items()}


def separate_facts_reason(a: str, b: str) -> str:
    """Readings of different properties or at distinct sites can coexist.
    Use the current statements even when one quotes a previous reading."""
    if not (_CONTEXT.search(a) or _CONTEXT.search(b)):
        return ""
    left, right = _comparable_claims(a, b)
    if different_measures(left, right):
        return "different_measures"
    first, second = _reading_targets(left), _reading_targets(right)
    if any(first[k] != second[k] for k in first.keys() & second.keys()):
        return "different_targets"
    if _PLACE_NUMBER.search(left) and _PLACE_NUMBER.search(right):
        # An identical note after the reading cannot turn its site into
        # the disputed value. Different second sentences can add a dispute.
        a, b = first_statement(left), first_statement(right)
        if left[len(a) :] != right[len(b) :] or _other_site_claims(a) != _other_site_claims(b):
            return ""
        old, new = _locations(a), _locations(b)
        if any(old[k].isdisjoint(new[k]) for k in old.keys() & new.keys()):
            return "different_locations"
    return ""


_READING_SIGN = re.compile(rf"({_VALUE_PREFIX})[-−](?=[$€£]?\d)", re.I)
_AT_SITE = re.compile(rf"\bat\s+{_LOCATION}\s+{_SITE_VALUE}\s*$", re.I)
_READING_NAME = re.compile(r"\b(?:pressure|reading)\s*$", re.I)


def _reading_subject(text: str) -> str:
    """A coordinate can be the reading itself, or locate another reading."""
    coordinate_is_reading = not _has_other_reading(text)

    def reading(match: re.Match[str]) -> str:
        # A field like “record ID is −5” names a different object. Only
        # discard a sign when the predicate or subject identifies a reading.
        subject = _AT_SITE.sub("", text[: match.start()])
        if (
            match[1].lower().startswith("reads")
            or _QUANTITY.search(subject)
            or _READING_NAME.search(subject)
            or (coordinate_is_reading and _COORDINATE.search(subject))
        ):
            return match[1]
        return match[0]

    return canonical(_READING_SIGN.sub(reading, text))


def different_readings(a: str, b: str) -> bool:
    """A minus alone can change a reading only on the same scale and subject."""
    if several_changes(plain_claim(a), plain_claim(b)):
        return False
    if compatible_bounds(a, b) is not None or not values_differ(a, b) or restates_current(a, b):
        return False
    left, right = current_claims(a, b)
    # Two accounts can give different histories for the same current value.
    if (
        not values_differ(left, right)
        or separate_facts_reason(a, b)
        or different_targets(left, right)
    ):
        return False
    if _MINUS.search(a) or _MINUS.search(b):
        if opposite_signs(left, right):
            # A minus in structured data can distinguish two record identifiers.
            # The prose rule cannot tell which fields are measurements.
            if any(text.lstrip().startswith(("{", "[")) for text in (a, b)):
                return False
            return _reading_subject(left) == _reading_subject(right)
        return values_differ(_MINUS.sub("", a), _MINUS.sub("", b))
    return True


def first_statement(text: str) -> str:
    """A separate sentence may follow the changed value on one side."""
    return _SENTENCE_GAP.split(text, maxsplit=1)[0]


_DAY_FIELD = re.compile(_SCHEDULE_DAY, re.I)
_DATE_SUBJECT = _DATE_LABEL.pattern + r"\s+"
_DATE_NAME = re.compile(_DATE_SUBJECT + r"$", re.I)
_DEADLINE = re.compile(rf"{_DATE_SUBJECT}is\s+(?:now\s+)?(?:on\s+)?{_SCHEDULE_DAY}$", re.I)
_SCHEDULE_FIELD = re.compile(rf"(?:{_TIME_OF_DAY}|{_SCHEDULE_DAY})", re.I)
_SCHEDULE = re.compile(
    rf"\b(?:is|are)\s+(?:now\s+)?(?:(?:on\s+)?(?P<day>{_SCHEDULE_DAY})\s+at\s+(?P<time>{_TIME_OF_DAY})"
    rf"|(?:at\s+)?(?P<start>{_TIME_OF_DAY})\s+on\s+(?P<date>{_SCHEDULE_DAY}))$",
    re.I,
)


_DOTTED_CLOCK = re.compile(r"(?<=\d)(\s*[ap])\.\s*m\b\.?", re.I)


def _meeting_text(text: str) -> str:
    """Keep a stop inside a clock only when the full meeting accounts for it."""
    if "." not in text or not _DOTTED_CLOCK.search(text):
        return text
    plain = _DOTTED_CLOCK.sub(r"\1m", text)
    claim = plain.rstrip(".")
    if (tail := _HISTORY_END.search(plain)) and tail["alternative"]:
        claim = plain[: tail.start()] + (tail["day"] or "")
    match = _SCHEDULE.search(claim)
    if not match or not text.startswith(claim[: match.start()]):
        return text
    return plain


def _schedule_field(value: str) -> str:
    """Compare the weekday and clock without changing the subject or dropping AM or PM."""
    return re.sub(r"\s+(?=[ap]m$)", "", value.casefold())


def _schedule_fields(text: str) -> tuple[str, str, str] | None:
    """Both orders of day and time identify the same meeting."""
    match = _SCHEDULE.search(text)
    if not match or not match.start():
        return None
    day, clock = match["day"] or match["date"], match["time"] or match["start"]
    return text[: match.start()], _schedule_field(day), _schedule_field(clock)


def _quoted_schedule(a: str, b: str, left: str, right: str) -> bool:
    """Keep one field fixed and require the other field's previous value in full."""
    x, y = _schedule_fields(a), _schedule_fields(b)
    if not x or not y or x[0] != y[0]:
        return False
    if x[1] == y[1] and x[2] != y[2]:
        old, new = x[2], y[2]
    elif x[2] == y[2] and x[1] != y[1]:
        old, new = x[1], y[1]
    else:
        return False
    return any(_schedule_field(v) == new for v in _stated_values(left, b)[1]) or any(
        _schedule_field(v) == old for v in _stated_values(right, a)[1]
    )


def _first_with_history(text: str) -> str:
    """An immediately following sentence can finish this change. A change
    to another subject later in the note cannot supply the old value."""
    first = first_statement(text)
    if first == text:
        return text
    pair = first + first_statement(text[len(first) :])
    probe = _VALUE_SERVICE.sub(r"\g<value>", pair)
    match = _WAS_NOW.search(probe) or _HISTORY_END.search(probe)
    boundary = len(first_statement(probe))
    return pair if match and match.start() < boundary < match.end() else first


def explicit_replacement(
    a: str, b: str, left: str, right: str, *, old_key: str, new_key: str
) -> bool:
    """A shared attribute can be short when the change itself names the prior value."""
    from server.memory.domain.triples_follow_rows import object_substitution

    left, right = _meeting_text(left), _meeting_text(right)
    i, j = _shared_intro(left, right, for_review=True)
    if a.startswith(left[:i]) and b.startswith(right[:j]):
        a, b, left, right = a[i:], b[j:], left[i:], right[j:]
    if different_targets(a, b):
        return False
    a, b = _without_shared_target(_review_times(a), _review_times(b))
    left, right = _without_shared_target(_review_times(left), _review_times(right))
    # Match a quoted change against its own sentence. A value repeated for
    # another subject says nothing about which value this change replaced.
    # Preserve a second sentence when it supplies the history ("It was 12").
    if a != first_statement(a):
        a, left = first_statement(a), _first_with_history(left)
    if b != first_statement(b):
        b, right = first_statement(b), _first_with_history(right)
    if _keys_name_their_values(a, b, old_key, new_key):
        return False
    return _quoted_schedule(a, b, left, right) or (
        (quotes_old_value(left, a, b) or quotes_old_value(right, b, a))
        and (
            object_substitution(_MINUS.sub("minus", a), _MINUS.sub("minus", b)) is not None
            or _different_amounts(a, b)
        )
    )


def values_differ(a: str, b: str) -> bool:
    """True when both texts state values and each holds one the other lacks ("27:10" /
    "26:30"). One side restating the other's value plus more ("27:12" / "27:12 in the 5k")
    does not differ, and the day written into a text is not a value."""
    va, vb = value_tokens(a) - date_tokens(a), value_tokens(b) - date_tokens(b)
    return (bool(va and vb) and not (va <= vb or vb <= va)) or opposite_signs(a, b)


def _change_amounts(text: str) -> tuple[str, str, str] | None:
    """Keep both measurements even when their units differ."""
    if not _CHANGE_WORD.search(text) or not re.search(r"\d", text):
        return None
    # A service after either amount is not part of the unit.
    _, stop = _change_span(text)
    claim = _SERVICE_BEFORE_VALUE.sub("", text[:stop])
    body = _VALUE_SERVICE.sub(r"\g<value>", claim)
    if change := _CHANGE_FROM.search(body) or _WAS_NOW.search(body):
        old = change["old"]
        current = _measurement_at(body, change.end())
        if not current or not _MEASURED_VALUE.fullmatch(old):
            return None
        subject, new = body[: change.start()], current[0]
        if change.re is _CHANGE_FROM and change["subject"]:
            subject += change["subject"]
    else:
        body, _ = _history_scope(body)
        tail = _HISTORY_END.search(body)
        if not tail or not _MEASURED_VALUE.fullmatch(tail["previous"]):
            return None
        measure = _MEASURE.search(body[: tail.start()])
        if not measure:
            return None
        subject, old, new = body[: measure.start()], tail["previous"], measure["value"]
    return subject, old, new


def _mixed_units(text: str) -> bool:
    if not (amounts := _change_amounts(text)):
        return False
    _, old, new = amounts
    return _unit(old) != _unit(new)


_CHANGE_WORD = re.compile(r"\b(?:from|now|previously|formerly|instead|was)\b", re.I)


def mixed_unit_change(a: str, b: str) -> _Reading | None:
    """A conversion can need review against either endpoint, a third
    reading or a second change. Only compare the same property and service."""
    if not (_CHANGE_WORD.search(a) or _CHANGE_WORD.search(b)):
        return None
    a, b = _after_intro(a, b, for_review=True)
    if different_targets(a, b):
        return None
    left, right = _change_amounts(a), _change_amounts(b)
    for change, other, history in ((left, b, right), (right, a, left)):
        if not change:
            continue
        subject, old, new = change
        # A bare number can share a unit with the other amount.
        # A clock time can belong to a schedule or a separate predicate.
        # A day after it is not a change of unit.
        if _TIME.search(old) or _TIME.search(new):
            continue
        before, after = _unit(old), _unit(new)
        if not subject or not before or not after or before == after:
            continue
        if history:
            peer = history[0]
        else:
            claim = _scoped_statement(_SERVICE_BEFORE_VALUE.sub("", other))
            if not (amount := _QUALIFIED_MEASURE.search(claim)):
                continue
            peer = claim[: amount.start()]
        # A measurement can end with its environment or machine name.
        # Only remove a service named on both sides of the comparison.
        x, y = _without_shared_target(a, b)
        if subject.casefold() != peer.casefold() or _value_context(x) != _value_context(y):
            return "different_targets"
        return "different_values"
    return None


def same_content_words(a: str, b: str) -> bool:
    """True when two values carry the same content words, one side possibly
    adding to the other (`_content_word_sets`: canonical form, function words
    dropped, a word's plural and tenses read as the word).
    Cosine above the duplicate gate says "about the same thing"; this says
    "saying the same thing" — the difference between a restatement and a
    one-word update, which the duplicate step must not swallow. Two values that
    differ make an update however the words around them changed ("my PB is 27:10" /
    "beat my PB, 26:30"), and so does one replaced span (`_value_replaced`). Two values
    whose `negations` differ say different things, though one side's words hold all of the
    other's ("supports X" / "does not support X", "The Stop hook runs" / "The Stop hook does
    not run"), wherever the words stand, so a restatement that adds a negated clause goes to
    the conflict check too; one negation in other words ("does not skip" / "never skips") is
    the same. Negations are counted, not placed: one moved to another clause reads as the
    same ("never retries uploads but retries downloads" / "retries uploads but does not
    retry downloads"). Each negation word counts as one "not", so "None of the tests pass" /
    "Not all of the tests pass" read as the same."""
    # an aside counts ("resumable (not in Safari)"), not the old value an update names
    a, b = _HISTORY_ASIDE_RE.sub("", plain_claim(a)), _HISTORY_ASIDE_RE.sub("", plain_claim(b))
    left, right = current_claims(a, b)
    changed = (left, right) != (a, b)
    # The final state of a reversal or an unparsed past and present pair
    # is unclear. Preserve both accounts for comparison.
    if (
        a != b
        and not changed
        and any(
            _ambiguous_change(t) or _USED_TO.search(t) or _WAS_NOW.search(t) or _mixed_units(t)
            for t in (a, b)
        )
    ):
        return False
    if (
        left != right
        and (_CLAUSE_GAP.search(left) or _CLAUSE_GAP.search(right))
        and _separate_readings(left, right, schedule_changed=_schedule_changed(a, b))
    ):
        return False
    a, b = left, right
    # Counts and durations can share a number without repeating a fact.
    if separate_facts_reason(a, b) or compatible_bounds(a, b) is True:
        return False
    # Moving a service name can hide a change from “on” to “off”
    # when the word comparison drops prepositions.
    if negations(a) != negations(b) or opposing_decisions(a, b, old_key="", new_key=""):
        return False
    reading = reading_change(a, b)
    if reading == "same_current_value":
        return True
    if (
        reading == "different_values"
        or (reading == "different_targets" and _symbol_change(a, b))
        or (canonical(a) == canonical(b) and not same_written_values(a, b))
    ):
        return False
    if _value_replaced(a, b):
        return False
    a, b = strip_parentheticals(a), strip_parentheticals(b)
    # the main clauses must agree too: "resumable (not in Safari)" / "not resumable"
    if values_differ(a, b) or negations(a) != negations(b) or _value_replaced(a, b):
        return False
    wa, wb = _content_word_sets(a, b, negation_as_not=True)
    if not wa or not wb:
        return canonical(a or "") == canonical(b or "")
    # A restatement may add or drop words ("PR 1 has a bug" / "PR 1 has a bug:
    # the root cause is a missing null check"). A paraphrase shares few words
    # and the cosine gate is the better witness ("likes the beach" / "enjoys
    # spending time by the seashore"). The shape that is NOT a duplicate is
    # the templated substitution: most words shared, each side holding a
    # word the other lacks ("… field of politician" / "… field of soldier",
    # "… is 26" / "… is 27").
    # A later sentence can repeat the old value for a different subject.
    first_a, first_b = first_statement(a), first_statement(b)
    if changed and canonical(first_a) != canonical(first_b):
        return False
    if (first_a, first_b) != (a, b) and (
        values_differ(first_a, first_b) or _value_replaced(first_a, first_b)
    ):
        return False
    if wa <= wb or wb <= wa:
        return True
    if changed:
        return False
    if templated_substitution(a, b):
        return False  # the same shape with a different fill is an update, not a restatement
    jaccard = len(wa & wb) / len(wa | wb)
    return jaccard < 0.5


def _value_replaced(a: str, b: str) -> bool:
    """Whether the two texts differ by one replaced span that says something else
    ("dark_mode is enabled" / "dark_mode is disabled"): a changed value, however short the
    span ("Option A" / "Option B") and however few words the texts share. Another form or
    spacing of the same words ("retries" / "retried", "10 km" / "10km"), a contraction
    ("she's" / "she is") and a span that only adds words ("NY" / "downtown NY since May")
    say the same. A swap of function words alone ("a" / "the") reads as the same, also where
    it changes the meaning ("to" / "from"). A synonym ("likes" / "enjoys") reads as a new
    value: nothing in the words tells the two apart."""
    from server.memory.domain.triples_follow_rows import replaced_span

    spans = replaced_span(a, b)
    if spans is None:
        return False
    old, new = (canonical(s).replace(" ", "") for s in spans)
    if old == new or _contracts(*spans) or _contracts(*reversed(spans)):
        return False
    # between two texts of one word each, the span can be a piece of the word ("s" / "d")
    one_word = " " not in canonical(a) + canonical(b)
    # "no" is too short to count as a word; as "not" it meets "doesn't" ("has no" / "doesn't have")
    said = [" ".join("not" if w == "no" else w for w in s.split()) for s in spans]
    wa, wb = _content_word_sets(*((a, b) if one_word else said), negation_as_not=True)
    if wa and wb:
        return not (wa <= wb or wb <= wa)
    wa, wb = (set(canonical(s).split()) for s in spans)
    return not (wa < wb or wb < wa or wa | wb <= _CONTENT_STOP)


def _contracts(span: str, other: str) -> bool:
    """Whether `span` is `other` with an apostrophe for the space and the one or two letters
    after it ("she's" / "she is", "I've" / "I have"). With more letters another verb would
    read as a contraction ("she's" / "she needs")."""
    return "'" in span and bool(re.fullmatch(re.escape(span).replace("'", r" \w{1,2}"), other))


# The fold below takes only the Porter stemmer's inflection steps and its short-word test:
# its later steps join derived words ("operation" / "operator"), which a duplicate check
# must keep apart.
_VOWELS = frozenset("aeiouy")

# Words the fold keeps whole: singulars that end in "s" ("news", "status"), protocols
# whose "s" makes another protocol ("https" beside "http"), and "embed", whose "-ed" is
# its own.
_WHOLE = frozenset(
    "news status alias bias canvas corpus focus bonus virus campus bus gas lens embed "
    "https ftps smtps imaps ldaps pop3s sips ircs".split()
)


def _singular(word: str) -> str:
    """`word` without its plural or third-person "s": "jobs" / "job", "menus" / "menu",
    "policies" / "policy", "batches" / "batch", "PDFs" / "PDF". A word of three letters
    or fewer, one ending in "ss" and one in `_WHOLE` keep it; the "-es" plural of one in
    `_WHOLE` reads as it ("statuses", "buses")."""
    if len(word) <= 3 or not word.endswith("s") or word.endswith("ss") or word in _WHOLE:
        return word
    if word.endswith("es") and word[:-2] in _WHOLE:
        return word[:-2]
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "ches", "shes", "xes", "zzes")):
        return word[:-2]
    return word[:-1]


# The consonants an "-ed" or "-ing" form doubles ("stopped", "committed", "planned"); not
# "f", "l", "s" or "z", which end words of their own ("staff", "fill", "pass").
_DOUBLED = frozenset("bdgmnprt")


def _r1(word: str) -> int:
    """Where the Porter stemmer's R1 region of `word` starts: after the first consonant
    that follows a vowel."""
    for i in range(1, len(word)):
        if word[i] not in _VOWELS and word[i - 1] in _VOWELS:
            return i + 1
    return len(word)


def _ends_short_syllable(w: str) -> bool:
    """Whether `w` ends in a short syllable: consonant, vowel, consonant ("sav", "stat")
    or, as the whole word, vowel, consonant ("us"); the last not "w", "x" or "y"."""
    if len(w) < 2 or w[-1] in "aeiouwxy" or w[-2] not in _VOWELS:
        return False
    return len(w) == 2 or w[-3] not in _VOWELS


def _without_tail(word: str) -> str:
    """`word` without an "-ing" or "-ed" tail, cut once and only where a vowel is left
    ("bring" and "shed" keep theirs), a doubled consonant undone ("stopped" to "stop") and
    the "e" a short word, a "-ue" or a "-ie" lost put back ("saved" to "save", "stated" to
    "state", "queued" to "queue", "tied" to "tie"), and "-ied" read as "-y" ("tried" to
    "try")."""
    for tail in ("ing", "ed"):
        stem = word[: -len(tail)]
        if word.endswith(tail) and len(stem) >= 2 and not _VOWELS.isdisjoint(stem):
            if len(stem) >= 4 and stem[-1] == stem[-2] and stem[-1] in _DOUBLED:
                return stem[:-1]
            if tail == "ed" and len(stem) > 2 and stem.endswith("i"):
                return stem[:-1] + "y"
            short = _ends_short_syllable(stem) and _r1(stem) == len(stem)
            lost_e = short or stem.endswith("u") or (len(stem) == 2 and stem[1] == "i")
            return stem + "e" if lost_e else stem
    return word


def _word_stem(word: str) -> tuple[str, bool]:
    """The form the inflections of `word` meet at, and whether a tail was cut ("-ing",
    "-ed", or the "es" of "caches"): its singular, without an "-ing" or "-ed" tail
    ("-eed" is read as "-ee": "agreed", "exceed").
    "save", "saves" and "saved" read "save"; "try", "tries" and "tried" read "try";
    "meeting" and "meetings" read "meet"; "created" reads "creat", which
    `_meet_cut_stems` lets "create" meet. A final "y" stays ("Katy" / "Katie"); a name
    ending in "s" meets the same name without it ("Jens" / "Jen")."""
    w = _singular(word)
    if w in _WHOLE:
        return w, False
    stem = w if w.endswith("eed") else _without_tail(w)
    if stem.endswith("eed") and len(stem) >= 6:
        stem = stem[:-1]
    # a doubled consonant ("planned" to "plan") never stands for a word ending in "e"
    doubled = len(stem) < len(w) and w[len(stem)] == stem[-1]
    return stem, (stem != w and not doubled) or w + "es" == word


def _content_word_sets(
    a: str, b: str, *, negation_as_not: bool = False
) -> tuple[set[str], set[str]]:
    """The content words of `a` and of `b`, each as its `_word_stem`: canonical form,
    function words and words under three letters dropped (a number of any length is a
    content word: "26" vs "27"), the stems joined by `_meet_cut_stems`. With
    `negation_as_not` every negation word reads as "not", for the duplicate test once the
    `negations` agree ("never skips" / "does not skip"); a templated substitution keeps
    each word, so "Without … is None" / "Without … is 30" holds two fills."""
    stems = [
        [
            ("not", False) if negation_as_not and "not" in negations(w) else _word_stem(w)
            for w in canonical(t or "").split()
            if (len(w) >= 3 or w.isdigit()) and w not in _CONTENT_STOP
        ]
        for t in (a, b)
    ]
    wa, wb = _meet_cut_stems(stems)
    return wa, wb


def _meet_cut_stems(texts: list[list[tuple[str, bool]]]) -> list[set[str]]:
    """The `_word_stem`s of each text as a set, where a word ending in "e" meets the stem a
    cut tail left in any of them ("create" / "created" read "creat", "cache" / "caches"
    read "cach"); otherwise a word and the same word plus "e" stay apart ("Simon" /
    "Simone", "plan" / "plane")."""
    cut = {s for text in texts for s, was_cut in text if was_cut}
    return [{s[:-1] if s.endswith("e") and s[:-1] in cut else s for s, _ in text} for text in texts]


def templated_substitution(a: str, b: str) -> bool:
    """Two statements of the same shape with different fills: most content
    words shared, each side holding at least one the other lacks, lengths
    within a word of each other — "basketball was created in the country of
    United States of America" / "… of Soviet Union", "the chairperson of
    Fatah is Hugo Banks" / "… is Ivo Lark". This is the shape of an
    update to a single-valued attribute, and under a `newest_wins` namespace
    it needs no judge: the row being written is the newer statement (the
    judge calls the Soviet Union statement a restatement, which would file
    the update as a duplicate of the original)."""
    wa, wb = _content_word_sets(strip_parentheticals(a), strip_parentheticals(b))
    if not wa or not wb or wa <= wb or wb <= wa:
        return False
    shared = len(wa & wb)
    if shared < 2 or shared < min(len(wa), len(wb)) // 2:
        return False
    return abs(len(wa) - len(wb)) <= 2


def _keys_name_their_values(old: str, new: str, old_key: str, new_key: str) -> bool:
    """Whether each key holds a word of its own value that the other key and the other
    value lack ("allergy_peanuts" / "allergy_shellfish"). Words meet in the forms the
    duplicate test folds ("allergy_peanut" names "peanuts")."""
    from server.memory.domain.triples_follow_rows import _fold, split_words

    stems = [
        [_word_stem(w) for w in split_words(_fold(text).replace("-", " "))]
        for text in (readable_json(old), readable_json(new), old_key, new_key)
    ]
    old_words, new_words, in_old, in_new = _meet_cut_stems(stems)
    names_old = (in_old & old_words) - in_new - new_words
    names_new = (in_new & new_words) - in_old - old_words
    return bool(names_old and names_new)


# Read the whole rate before looking for a service.
_QUALIFIED_MEASURE = re.compile(
    rf"{_MEASURE_VERB}(?P<value>{_RATE})"
    rf"(?P<history>(?:,\s*(?:(?:up|down)\s+from|previously|formerly)|\s+instead\s+of)"
    rf"\s+{_RATE})?(?P<context>(?:(?:{_QUALIFIER.pattern}|[.!?]\s+).*)?)\Z",
    re.I | re.S,
)
_FROM = re.compile(_CHANGE_PREFIX, re.I)
_TO = re.compile(r"\s+to\s+", re.I)
_WAS = re.compile(r"\b(?:was|were|used to be)\s+", re.I)
_NAMED_VALUE = re.compile(r"\b(?:is|are)\s+(?:(?:now|currently)\s+)?", re.I)


def _with_target(text: str) -> str:
    """Put the service on the claim and keep any sentences that follow it."""
    if applies := _APPLIES.search(text):
        before = text[: applies.start()].rstrip(".!?")
        start = len(before) - len(_SENTENCE_GAP.split(before)[-1])
        scope = applies["scope"].rstrip(".!?")
        end = applies.start("scope") + len(scope)
        return text[:start] + _add_service(before[start:], scope) + text[end:]
    return text


def _scoped_statement(text: str) -> str:
    return first_statement(_with_target(text)).rstrip(".!?")


def _value_context(text: str) -> str:
    """In “12 for billing” the service identifies which limit changed."""
    claim = _scoped_statement(text)
    if measure := _QUALIFIED_MEASURE.search(claim):
        return " ".join(measure["context"].casefold().split())
    # A qualifier can make the old value too long to remove safely.
    # Read it up to the next value, without discarding any of the claim.
    if change := _FROM.search(claim):
        values = _TO.split(claim[change.end() :], maxsplit=1)
    elif prior := _WAS.search(claim):
        now = _NOW.search(claim, prior.end())
        if not now:
            return ""
        values = [claim[prior.end() : now.start()], claim[now.end() :]]
    elif (current := _NAMED_VALUE.search(claim)) and _NAMED_ATTRIBUTE.search(
        claim[: current.start()]
    ):
        return _qualifier(claim[current.end() :])
    else:
        return ""
    if len(values) != 2:
        return ""
    return " ".join(dict.fromkeys(_qualifier(value) for value in values)).strip()


def _qualifier(value: str) -> str:
    if match := _QUALIFIER.search(value):
        return " ".join(value[match.start() :].casefold().split())
    return ""


def different_measured_amounts(a: str, b: str, *, old_key: str, new_key: str) -> bool:
    """Compare the quantities even when the words on either side are identical."""
    a, b = _after_intro(a, b, for_review=True)
    a, b = _scoped_statement(_review_times(a)), _scoped_statement(_review_times(b))
    reading = _compare_amounts(*_without_shared_target(a, b), allow_history=True)
    return reading in ("update", "different_values") and not _keys_name_their_values(
        a, b, old_key, new_key
    )


_ATTACHED_UNIT = re.compile(r"\d°?[^\W\d_]")


def _compact_values(text: str) -> set[str]:
    return {
        value[0]
        for value in _VALUE_RE.finditer(text)
        if _ATTACHED_UNIT.search(value[0]) and not _TIME.search(value[0])
    }


def shares_last_unit(left: str, right: str, a: str, b: str) -> bool:
    """In “from 12 to 40 ms”, a bare 12 can take the unit of 40.
    The two current claims must not name different units."""
    if (left, right) == (a, b):
        return False
    for written, claim, peer in ((left, a, b), (right, b, a)):
        if written == claim:
            continue
        current = _QUALIFIED_MEASURE.search(claim.rstrip(".!?"))
        other = _QUALIFIED_MEASURE.search(peer.rstrip(".!?"))
        if not current or not other or not _unit(current["value"]) or _unit(other["value"]):
            continue
        _, previous = _stated_values(written, peer)
        if any(
            _MEASURED_VALUE.fullmatch(old)
            and not _unit(old)
            and _amount_number(old) == _amount_number(other["value"])
            for old in previous
        ):
            return True
    return False


def _symbol_change(a: str, b: str) -> _Reading | None:
    """Different symbols prevent replacement. Only corresponding claims need review."""

    def units(text: str) -> Iterator[tuple[re.Match[str], str]]:
        for amount in _MEASURED_VALUE.finditer(text):
            if unit := _unit(amount[0]):
                yield amount, unit

    for (left, old), (right, new) in zip(units(a), units(b), strict=False):
        if old != new and old.casefold() == new.casefold():
            if a[: left.start()].casefold() != b[: right.start()].casefold() or (
                a[left.end() :].rstrip(".!?").casefold()
                != b[right.end() :].rstrip(".!?").casefold()
            ):
                return "different_targets"
            return "different_values"
    return None


_Reading = Literal["update", "different_values", "different_targets", "same_current_value"]


def reading_change(a: str, b: str) -> _Reading | None:
    """Compare an amount with or without a space before its unit.

    A suffix can identify a flight, a site or a date. Only a measurement
    of the same property on the same scale can replace such a token.
    Shared tokens such as the 5K in race times leave the overlap test intact.
    """
    if a == b or not re.search(r"\d", a) or not re.search(r"\d", b):
        return None
    if change := mixed_unit_change(a, b):
        return change
    if _same_clock_text(a, b):
        return "same_current_value"
    compact = bool(_ATTACHED_UNIT.search(a) or _ATTACHED_UNIT.search(b)) and _compact_values(
        a
    ) != _compact_values(b)
    reading = None
    if compact or (_MEASURE_START.search(a) and _MEASURE_START.search(b)):
        # Compare symbols before removing a shared service name. The qualifier
        # itself can name a unit, even without another number.
        if _context_symbol_change(a, b):
            return "different_values"
        a, b = _comparable_claims(a, b)
        reading = _compare_amounts(a, b, allow_history=False)
        # Two equal readings can both use different notation. A shared
        # measurement can establish agreement, never authorize retirement.
        if reading == "different_targets" and _SENTENCE_GAP.search(a):
            left, right = _after_intro(a, b, for_review=True)
            if (
                left != a
                and _compare_amounts(left, right, allow_history=False) == "same_current_value"
            ):
                return "same_current_value"
    if not reading and (change := _symbol_change(a, b)):
        return change
    if compact:
        return reading or "different_targets"
    # A different scope rules out retirement even when both units
    # were separated from their amounts by spaces.
    return None if reading == "update" else reading


def _context_symbol_change(a: str, b: str) -> bool:
    def context(text: str) -> str:
        claim = text.rstrip(".!?")
        if measure := _QUALIFIED_MEASURE.search(claim):
            return claim[: measure.start("value")] + measure["context"]
        return claim

    # Equal readings can lead into an instruction with a symbol but no number.
    a, b = _after_intro(a, b, for_review=True)
    first, second = context(a), context(b)
    return (
        first != second
        and first.casefold() == second.casefold()
        and _symbol_case(first, prose=True) != _symbol_case(second, prose=True)
    )


def _different_amounts(a: str, b: str) -> bool:
    """For review, compare amounts on the same scale and for the same subject."""
    return _compare_amounts(a, b, allow_history=True) == "update"


def _compare_amounts(a: str, b: str, *, allow_history: bool) -> _Reading | None:
    left, right = (
        _QUALIFIED_MEASURE.search(a.rstrip(".!?")),
        _QUALIFIED_MEASURE.search(b.rstrip(".!?")),
    )
    if not left or not right:
        return None
    if not allow_history and (left["history"] or right["history"]):
        # The change parser left a comparison intact. Its history can still matter.
        return None

    def context(text: str) -> str:
        # A qualifier may continue onto another line with a second measurement.
        # Treat its unit symbols as carefully as those of the first.
        return text if re.search(r"\d", text) else _symbol_case(text, prose=True)

    if not (_QUANTITY.search(a[: left.start()]) or _QUANTITY.search(b[: right.start()])):
        # An unfamiliar property does not establish an update. A qualifier
        # on either side can still identify another site or service.
        def scope(m: re.Match[str]) -> str:
            prefix = " " + m.string[: m.start()].rstrip()
            if match := _QUALIFIER.search(prefix):
                prefix = prefix[match.start() :]
            elif _VALUE_RE.search(prefix):
                # An earlier amount can be the reading that changed.
                prefix = ""
            # Even a bare zone can name a site. Keep it when checking whether
            # two readings would allow an automatic replacement.
            return _SERVICE_DAY.sub("", prefix + m["context"]).strip()

        if context(scope(left)) != context(scope(right)):
            return "different_targets"
        return None

    if context(a[: left.start("value")]) != context(b[: right.start("value")]) or context(
        left["context"]
    ) != context(right["context"]):
        return "different_targets"
    if _unit(left["value"]) != _unit(right["value"]):
        return "different_values"
    if _amount_number(left["value"]) == _amount_number(right["value"]):
        return "same_current_value"
    return "update"


def _amount_number(value: str) -> Decimal | str:
    """Compare the first amount only. A rate can repeat it in the denominator."""
    number = _THOUSANDS.sub("", value).replace("−", "-")
    if fraction := re.match(rf"-?{_FRACTION}", number):
        return fraction[0]
    if not _TIME.search(value) and (m := re.match(r"-?\d+(?:\.\d+)?(?![\d.,:])", number)):
        return Decimal(m[0])
    return next(_values(value))


def updates_value(old: str, new: str, *, old_key: str, new_key: str) -> bool:
    """Whether `new`, written under another key, states a new value of the one attribute
    `old` states: what retires `old` under `newest_wins` with no judge. The word shape alone
    pairs two attributes of one subject ("X is 28 years old" / "X is a software engineer")
    and two subjects of one object, so the texts must also share their subject and predicate
    and differ in the object alone (`object_substitution`). A key names the subject and the
    attribute, so keys that each name their own value list the members of a set ("Alice is
    allergic to peanuts" / "... to shellfish"), and both stay."""
    from server.memory.domain.triples_follow_rows import object_substitution

    if not (
        templated_substitution(old, new)
        and object_substitution(old, new) is not None
        and not _keys_name_their_values(old, new, old_key, new_key)
    ):
        return False
    first, second = plain_claim(old), plain_claim(new)
    if several_changes(first, second):
        return False
    left, right = current_claims(first, second)
    if left == right or separate_facts_reason(old, new) or compatible_bounds(old, new) is not None:
        return False
    if different_targets(left, right) or reading_change(left, right) not in (
        None,
        "update",
    ):
        return False
    left, right = _without_shared_target(left, right)
    a, b = _value_context(left), _value_context(right)
    return not (a and b and a != b)


def kept_versions(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The row FINAL keeps of each key a bulk writes. Its entries share one identity,
    so two rows of one key are two versions of one row: the higher version is kept."""
    kept: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = str(r.get("memory_key") or "")
        if key not in kept or int(r.get("version") or 0) >= int(kept[key].get("version") or 0):
            kept[key] = r
    return kept


# Stop before materializing an entire dense set of sibling pairs. A partial
# set could make the write retire one of the records a reviewer allowed.
_MAX_SIBLING_PAIRS = 1024  # not a setting: bounds one write's exception checks


def intra_batch_supersessions(
    values: list[str], keys: list[str], types: list[str] | None = None
) -> list[tuple[int, int]]:
    """The value updates INSIDE one write (`updates_value`). A 35-statement chunk holds
    both "The capital of Soviet Union is Moscow" and "… is Russellville"; the
    verdicts compare each new row with the store, never with its batch
    siblings, and the value-update linker skips same-day pairs — so both would
    land active and the reader could cite Moscow. Within a batch the later row
    is the newer statement of the attribute (the extractor keeps reading
    order): returns (older index, newer index) pairs, same memory type only. Pure."""
    out: list[tuple[int, int]] = []
    n = len(values)
    for j in range(n):
        vj = values[j] or ""
        if not vj or (types and j < len(types) and types[j] in JUDGED_ALONE_TYPES):
            continue  # judged alone: two definitions are two terms, two hypotheses two claims
        for i in range(j):
            if types and i < len(types) and j < len(types) and types[i] != types[j]:
                continue
            vi = values[i] or ""
            if vi and updates_value(vi, vj, old_key=keys[i], new_key=keys[j]):
                if len(out) == _MAX_SIBLING_PAIRS:
                    return []
                out.append((i, j))
    return out


def stamp_intra_batch_supersessions(
    memory_rows: list[dict[str, Any]],
    embedding_rows: list[dict[str, Any]],
    pairs: list[tuple[int, int]],
    now: datetime,
) -> list[tuple[str, str]]:
    """Apply `intra_batch_supersessions` pairs to the rows about to be
    inserted: the earlier row of each pair takes status `superseded`, `superseded_by` =
    the later row's id and `invalid_at` = `now` on the record-time axis,
    mirrored on its own version's embedding row. A pair under one key is two versions
    of one row, which FINAL already settles: it is skipped (a guard; the bulk passes only
    the versions it keeps). Every memory row ends with
    the same key set — `ch.insert` derives the column list from row 0, and a key present
    on some rows only fails the whole batch. Returns the (older id, newer id) pairs
    stamped. Pure."""
    for row in memory_rows:
        row.setdefault("status", "active")
        row.setdefault("superseded_by", "")
        row.setdefault("invalid_at", None)
    # By key and version: a key written twice has an embedding row per version.
    emb_of = {(str(e.get("memory_key") or ""), e.get("version")): e for e in embedding_rows}
    out: list[tuple[str, str]] = []
    for i, j in pairs:
        if not (0 <= i < len(memory_rows) and 0 <= j < len(memory_rows)):
            continue
        older, newer = memory_rows[i], memory_rows[j]
        if older.get("memory_key") == newer.get("memory_key"):
            continue
        if str(older.get("status") or "active") == "superseded":
            continue
        older["status"] = "superseded"
        older["superseded_by"] = str(newer.get("memory_id") or "")
        older["invalid_at"] = now
        e = emb_of.get((str(older.get("memory_key") or ""), older.get("version")))
        if e is not None:
            e["status"] = "superseded"
            if "invalid_at" in e:
                e["invalid_at"] = now
            if "superseded_by" in e:
                e["superseded_by"] = str(newer.get("memory_id") or "")
        out.append((str(older.get("memory_id") or ""), str(newer.get("memory_id") or "")))
    return out


def refused_refines(result: ConflictResult, refused: list[str]) -> ConflictResult:
    """A `refines` verdict as it landed: `conflict` with the peers left live once any
    of them was not retired (`refused`: their ids, flagged for review instead)."""
    if not refused:
        return result
    kept = [p for p in result.refined_peers if p.memory_id in refused]
    return replace(result, verdict="conflict", peers=kept, refined_peers=[])


def same_written_values(a: str, b: str) -> bool:
    """A punctuation and case match can conflate 1.2 and 12, or MB and Mb."""
    if a == b:
        return True
    return (
        tuple(_values(a)) == tuple(_values(b))
        and _compact_values(a) == _compact_values(b)
        and reading_change(a, b) not in ("different_values", "different_targets")
    )


def canonical(text: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation.

    Deliberately shallow: stemming/stopword removal would false-match
    "Postgres is great" with "Postgres is the worst".
    """
    # Keep a leading sign distinct from the dash inside a date or a ticket number.
    s = _MINUS.sub("minus", text.lower())
    s = _PUNCT.sub("", s)
    s = _WHITESPACE.sub(" ", s).strip()
    return s


def query_max_distance(threshold: float) -> float:
    """The cosine-distance ceiling the peer statement filters on."""
    return 1.0 - threshold


def _as_datetime(v: Any) -> datetime | None:
    """`v` as naive UTC, the form stored peers' dates come in; None when not a datetime."""
    return to_naive_utc(v) if isinstance(v, datetime) else None


def conflict_date(valid_at: datetime | None, valid_to: datetime | None) -> datetime | None:
    """The date a new fact is ordered against its peers by: its start; else, for a fact
    with an end and no start, a second before that end, so a peer that starts at or after
    the end (the fact that replaced it, or a later plan) is later: `later_valid_peers`
    lists it, and the substitution check keeps it as a conflict."""
    if valid_at is not None or valid_to is None:
        return valid_at
    return valid_to - timedelta(seconds=1)


def later_valid_peers(
    peers: list[ConflictPeer], new_valid_at: datetime | None
) -> list[ConflictPeer]:
    """The contradicted peers whose fact is dated AFTER the new row's (`conflict_date`).
    Both dates must be known; a peer without a `valid_at`, or a new row with no date,
    falls back to arrival order and is never in this list."""
    if new_valid_at is None:
        return []
    ref = _as_datetime(new_valid_at)
    if ref is None:
        return []
    return [p for p in peers if p.valid_at is not None and p.valid_at > ref]


def merge_or_run_duplicate(
    peer: ConflictPeer,
    peers: list[ConflictPeer],
    *,
    new_run_id: str = "-",
) -> ConflictResult:
    """The one place a restatement becomes a verdict:
    under a run, a restatement of a row another scope wrote — another run,
    or no run — is `duplicate` (insert, `duplicate_of` the peer) so the run's
    reads find what the run wrote; a same-run restatement, or any unscoped
    write, is `merge` (no insert)."""
    if new_run_id not in ("", "-") and peer.run_id != new_run_id:
        return ConflictResult(
            verdict="duplicate",
            peers=peers,
            duplicate_of_id=peer.memory_id,
        )
    return ConflictResult(
        verdict="merge",
        peers=peers,
        existing_memory_id=peer.memory_id,
        existing_namespace=peer.namespace,
        merge_scope=merge_scope(new_run_id, peer.run_id),
    )


def merge_scope(new_run_id: str, peer_run_id: str) -> str:
    """Which scope a merge folds into: "unscoped" when the write names no run,
    "same_run" when the peer is this run's, "cross_run" otherwise — a case
    that must not reach a merge, kept as a name so the write path can count it."""
    if new_run_id in ("", "-"):
        return "unscoped"
    return "same_run" if str(peer_run_id or "-") == new_run_id else "cross_run"


def substitution_result(
    subst: list[ConflictPeer],
    peers: list[ConflictPeer],
    *,
    new_valid_at: datetime | None = None,
) -> ConflictResult:
    """The verdict for peers that are templated substitutions of the new value
    under `newest_wins`: the row being written is the newest statement of the
    attribute, so the peers are superseded through `apply_refines`. This is what
    reaches the attribute stated under two coined keys (`x_module_assignment` vs
    `x_assigned_module`), which same-key supersession cannot bridge.

    The clock is the calendar before it is the arrival: when the new row and a
    peer both carry a `valid_at` and the peer's is later, the row being written
    is the OLDER statement, and retiring the peer would put the store back in
    time. Then the pair stays a `conflict` to review. A changed amount (a year,
    a count, a time) is what an update of this shape changes, so it never keeps
    the old row."""
    if later_valid_peers(subst, new_valid_at):
        return ConflictResult(verdict="conflict", peers=subst)
    return ConflictResult(verdict="refines", peers=peers, refined_peers=subst)


def pair_exempts(kept: tuple[str, str], written_sha256: str, peer_sha256: str) -> bool:
    """Whether an allowed pair exempts a write from the check against one peer row.
    `kept` is the pair's recorded hashes, the written key's first: a pair recorded
    without hashes exempts any text, and one with hashes only the two texts it was
    allowed for. A pair that holds one hash exempts nothing."""
    return not any(kept) or (all(kept) and kept == (written_sha256, peer_sha256))


@dataclass(frozen=True)
class WriteConfig:
    """The per-namespace reads a point write makes before its statement,
    fetched together. None on any field means "not prefetched; read as before" — a
    failed prefetch costs nothing but the round trips it meant to save."""

    threshold: float | None = None
    duplicate_threshold: float | None = None
    policy: str | None = None
    # Peer key to the hashes its allowed pair holds, the written key's first.
    allowlisted: dict[str, tuple[str, str]] | None = None
    type_config: Any = None
    memory_type: str = ""

    def check_kwargs(self) -> dict[str, Any]:
        return {
            "resolved_threshold": self.threshold,
            "resolved_duplicate_threshold": self.duplicate_threshold,
            "resolved_policy": self.policy,
            "allowlisted_keys": self.allowlisted,
        }
