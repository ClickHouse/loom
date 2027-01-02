"""Sensitivity backfill and sweep (the tier is `memory.domain.sensitivity`).

`resolve_sensitivity` runs on the write paths — `memory.set`, `memory.bulk_set`,
`memory.update` and the extractor's entries. Rows that arrive by `observe.record`, `copy_to`, the
imports, or were written before the column existed carry `sensitivity = ''`
whatever they hold, so a row with an `sk-`-shaped key or an e-mail address can
sit unlabelled, embedded and returned by every search leg.

The sweep is the detector, run late:

  1. a coarse ClickHouse `match()` narrows live unlabelled rows to the
     shapes the detector could label;
  2. `detect_sensitivity` — the write path's own regexes, in Python —
     decides the level exactly, so a swept row is labelled as it would have
     been on write;
  3. `apply` writes ONE new `loom.memory` version per labelled row
     (`build_memory_version_row` carries every column; never `ALTER UPDATE`)
     with the level and its `sensitivity:<level>` tag. A `high` row's
     embedding rows and entity vectors are re-emitted with a tombstone — the
     sensitivity invariant, "a high row has no embedding row". A `medium`
     row's embedding rows are re-emitted with the tag, which is the only
     place the tier rides on the table search reads. Each relabelled row
     is announced to the namespace's webhooks as `memory.revised`.

`retire_under_high` holds the same invariant for a row that is already `high`, and the
one beside it, "a high row's writer has no live chunk of its long value": it retires the
live embedding rows and chunks under a live `high` head, which no scan reads, since it
reads unlabelled rows only.

Read-only by construction until `apply` and `retire_under_high`; `scan` is what
`--dry-run` prints.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from time import monotonic
from typing import Any

from server.core import pg
from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import caller_text
from server.core.repo_base import _CHClient, _default_client
from server.memory.app import intent_marks, webhooks
from server.memory.app.high_fence import (
    fence_committed,
    fence_high,
    fenced_once_committed,
    tombstone_chunks_of,
)
from server.memory.app.projection_errors import (
    ProjectionScope,
    TriplesRepairFailed,
    record_input_projection_failure,
    restated_repair_payload,
)
from server.memory.app.projection_failures import (
    SENSITIVITY_FACTS,
    TRIPLES_RECONCILE,
    facts_owed_payload,
    record_projection_failure,
)
from server.memory.domain import protection
from server.memory.domain.sensitivity import (
    ASSIGNMENT_KEYS,
    ASSIGNMENT_WORDS,
    HIGH,
    KEYED_SECRET_WORDS,
    MEDIUM,
    PASSWORD_CLIENTS,
    PIN_CODE_LABEL,
    PIN_LABEL,
    POSTCODE_LIKE_PIN_LABEL,
    SPACED_PASSWORD_CLIENTS,
    SSN_KEYS,
    detect_sensitivity,
    detector_text,
    pin_grammar,
    sensitivity_tags,
)
from server.memory.domain.webhook_events import EventType, memory_change
from server.memory.store import pg_memory
from server.memory.store.rows import (
    IdentityKey,
    MemoryRow,
    build_memory_version_row,
    identity_key,
    version_over,
)
from server.memory.store.sensitivity_sweep_sql import (
    AGENT_KEY,
    SORT_KEY,
    keys_sql,
    past_agent,
    scan_sql,
    under_high_keys_sql,
)

log = logging.getLogger(__name__)

# The scan matches JSON text: the `json.dumps` text in `value`, and `toString(value_json)`
# for an object value. So an escape (`\n`, `\u000B`, `\/`) or `_` may start a PIN
# or IBAN label, and a control escape counts as whitespace, as the detector reads it
# decoded; `\v` is listed because RE2's `\s` lacks it.
_JSON_BOUNDARY = r"(?:\b|_|\\[bfnrt]|\\u[0-9a-fA-F]{4})"
_JSON_SPACE = r"(?:[\s\v]|\\[fnrt]|\\u000[bB])"
_PIN_FOR, _PIN_VALUE_AFTER = pin_grammar(_JSON_SPACE)
# `pin` and `pin code` take a 3-5 digit value, as the detector reads them, so a postal code
# (`PIN: 560001`, `PIN code 560001`) is not selected; every other label takes 3-8.
_POSTCODE_LIKE_PIN_VALUE = r"[0-9]{3,5}(?:[^0-9]|$)"
_COARSE_PIN = (
    rf"(?i:{_JSON_BOUNDARY}{PIN_LABEL}{_PIN_FOR}{_PIN_VALUE_AFTER}[0-9]{{3}}"
    rf"|{_JSON_BOUNDARY}{PIN_LABEL}{_JSON_SPACE}+[0-9]{{3}}"
    rf"|{_JSON_BOUNDARY}{POSTCODE_LIKE_PIN_LABEL}{_PIN_FOR}{_PIN_VALUE_AFTER}"
    rf"{_POSTCODE_LIKE_PIN_VALUE}"
    rf"|{_JSON_BOUNDARY}{PIN_CODE_LABEL}{_JSON_SPACE}+{_POSTCODE_LIKE_PIN_VALUE})"
)

# What separates a key's words, in JSON text: non-alphanumerics and escapes, up to the
# key's closing quote.
_KEY_SEP = r'(?:[^A-Za-z0-9"\\]|\\(?:["bfnrt/\\]|u[0-9a-fA-F]{4}))*'
_KEY_VALUE = rf'{_KEY_SEP}"{_JSON_SPACE}*:{_JSON_SPACE}*"?{_JSON_SPACE}*'


def _key_words(keys: Iterable[tuple[str, ...]]) -> str:
    """Key words as RE2, with a separator run between them, as the detector splits a key."""
    return "|".join(_KEY_SEP.join(words) for words in keys)


_PIN_KEYS = _key_words(w for w, label in KEYED_SECRET_WORDS.items() if label == "pin")
_OTHER_KEYS = _key_words(w for w, label in KEYED_SECRET_WORDS.items() if label != "pin")
# One character of a JSON string value as stored: a plain one or an escape.
_VALUE_CHAR = r'(?:[^\s"\\]|\\u[0-9a-fA-F]{4}|\\[\\/"b])'
# A credential key's words, with any separator run between them (`api.key`, `apiKey`).
_CREDENTIAL_KEYS = _key_words(ASSIGNMENT_KEYS)
# A key that ends in a label, then its value (3-5 digits under a `pin` key, so a postal
# code is not selected; 8 token characters under a credential key): a superset of the
# detector's key rule, as security.md describes.
_COARSE_KEYED = (
    rf"(?i:(?:{_PIN_KEYS}){_KEY_VALUE}[0-9]{{3,5}}(?:[^0-9]|$)"
    rf"|(?:{_OTHER_KEYS}|{_key_words(SSN_KEYS)}){_KEY_VALUE}[0-9]{{3}}"
    rf"|(?:{_CREDENTIAL_KEYS}){_KEY_VALUE}{_VALUE_CHAR}{{8}})"
)

# The whitespace the detector's Unicode `\s` reads (`str.isspace`; U+3000 is the last), as
# literal characters, since RE2's `\s` is ASCII and lacks `\v`; or a JSON escape.
_UNICODE_SPACES = "".join(c for c in map(chr, range(0x3001)) if c.isspace())
_ASSIGN_SPACE = rf"(?:[{_UNICODE_SPACES}]|\\[bfnrt]|\\u[0-9a-fA-F]{{4}})"
# An `&` and an `=` as stored: an encoder that escapes them for HTML writes `\u0026` and
# `\u003d`, which the detector reads decoded.
_JSON_AMP = r"(?:&|\\u0026)"
_JSON_EQ = r"(?:=|\\u003[dD])"
# A `password=…` assignment, as the detector reads one: the word, `:` or `=`, then 8
# characters of the value, which may start with a quote (`\"` in JSON text). So prose that
# only names the word ("I forgot my password") is not selected.
_COARSE_ASSIGNMENT = (
    rf"(?i:{_JSON_BOUNDARY}(?:{ASSIGNMENT_WORDS})\b"
    rf"{_ASSIGN_SPACE}*(?::|{_JSON_EQ}){_ASSIGN_SPACE}*"
    r"""(?:\\?"|')?[^\s"',;]{8})"""
)

# A space or a tab, as stored: a tab may be escaped (`\t`).
_BLANK = r"(?:[ \t]|\\t)"
_CLIENTS = "|".join(map(re.escape, PASSWORD_CLIENTS))
_SPACED_CLIENTS = "|".join(map(re.escape, SPACED_PASSWORD_CLIENTS))

# The detector's URL, command-line and link credentials, each by what starts it and the
# first characters of its value. A `/` may be stored escaped (`\/`).
_COARSE_LINKS = (
    # a credentialed URL: `://user:` (the user may be empty), then a value with a digit
    # before an `@`, neither holding a `/`, so a port and an `@` later in the path are not one
    r":\\?/\\?/[^\s/@]*:[^\s/@]*[0-9][^\s/@]*@"
    # a password argument: a client name, then on its line a password flag after a space or
    # a tab, its value attached or, for a client that reads one there, after spaces, and 6
    # characters of the value, quoted or not, that starts with no template marker, mask or
    # flag (the mysql family's `--password <word>` prompts, then names a database)
    rf"|(?:{_JSON_BOUNDARY}(?:{_CLIENTS})[^\n]*{_BLANK}(?:-p|--pass(?:word)?{_JSON_EQ})"
    rf"|{_JSON_BOUNDARY}(?:{_SPACED_CLIENTS})[^\n]*{_BLANK}(?:-p|-a|--pass(?:word)?){_BLANK}{{1,8}})"
    r"""(?:\\?"|')?[^\s"'$<{%\[-][^\s"']{5}"""
    # or an environment name that ends in a password word, then such a value
    rf"""|(?:PASSWORD|PASSWD|_PWD){_JSON_EQ}(?:\\?"|')?[^\s"'$<{{%\[-][^\s"']{{5}}"""
    # a signed link and a capability URL: the query parameter, then its value, whose `+`
    # and `=` may be stored escaped
    rf"|(?i:(?:\?|{_JSON_AMP})(?:(?:[a-z0-9]{{1,16}}-){{0,3}}signature|sig){_JSON_EQ}"
    r"(?:[A-Za-z0-9%+=_.-]|\\?/|\\u[0-9a-fA-F]{4}){16})"
    rf"|(?i:(?:\?|{_JSON_AMP})(?:access_token|private_token|token|api_key|apikey|key|auth)"
    rf"{_JSON_EQ}[A-Za-z0-9%_.~-]{{20}})"
    # a webhook URL: a `hooks.` or `webhook(s).` host, or a `/hooks/` or `/webhook(s)/` path,
    # then a digit (its last segment holds one)
    r"|(?i:https:\\?/\\?/(?:[A-Za-z0-9-]{1,63}\.){0,3}(?:hooks|webhooks?)\.[^\s\"]*[0-9]"
    r'|https:\\?/\\?/[^\s"]*\\?/(?:webhooks?|hooks)\\?/[^\s"]*[0-9])'
)

# RE2, for ClickHouse `match()`: a superset of the shapes in
# `memory/domain/sensitivity.py`'s high and medium patterns, by the shape `_shapes` gives
# the row. Anything this misses the detector would miss too; anything it over-selects the
# detector drops.
_COARSE_BY_SHAPE = {
    "credential": (
        # the detector reads these prefixes at a word boundary, so `task-` and `disk-` are not
        rf"{_JSON_BOUNDARY}(?:sk-|pk-lf-|AKIA|ASIA|gh[opusr]_|github_pat_|xox[abeoprs]-|xapp-"
        r"|xoxe\.|eyJ|AIza)"
        r"|PRIVATE KEY"
        rf"|{_COARSE_LINKS}"
        rf"|{_COARSE_ASSIGNMENT}"
        # A card number, as `_has_card` reads one: a lone 15- or 16-digit group, or a
        # printed grouping that starts with a 4-digit group, each with a network's leading
        # digit. So epoch milliseconds and 19-digit ids are not selected.
        # The left edge may be a `\uXXXX` escape, whose last hex digit can be a digit.
        r"|(?:^|[^0-9]|\\u[0-9a-fA-F]{4})[2-6][0-9]{14,15}(?:[^0-9]|$)"
        r"|(?:^|[^0-9]|\\u[0-9a-fA-F]{4})[2-6][0-9]{3}[ -][0-9]{4,6}[ -][0-9]{4}"
        r"|[0-9]{3}-[0-9]{2}-[0-9]{4}"  # SSN
        rf"|{_COARSE_PIN}"
        rf"|{_COARSE_KEYED}"
    ),
    "email": r"@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    # the detector allows one Unicode space between groups, which JSON text may escape
    "phone": (
        rf"[0-9]{{3}}(?:[\s.()-]|{_ASSIGN_SPACE})*"
        rf"[0-9]{{3}}(?:[\s.-]|{_ASSIGN_SPACE})*[0-9]{{4}}"
    ),
    "other": rf"{_JSON_BOUNDARY}[A-Z]{{2}}[0-9]{{2}}(?: ?[A-Z0-9]{{4}}){{2}}",  # IBAN
}


def coarse_shape_re(shapes: set[str]) -> str:
    """The coarse filter for rows of the named shapes (every shape when none is named), so
    a pass that keeps only some shapes never selects a row it would drop: a phone-shaped
    row the scheduled pass leaves unlabelled would be selected again on every pass."""
    return "|".join(rx for shape, rx in _COARSE_BY_SHAPE.items() if not shapes or shape in shapes)


@dataclass
class SweepCandidate:
    memory_id: str
    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    level: str  # 'high' | 'medium'
    shapes: tuple[str, ...]  # 'credential' | 'email' | 'phone' | 'other'
    # The scanned row's sort key as stored, for the worker's cursor.
    sort_key: dict[str, Any]
    version: int


@dataclass
class SweepReport:
    scanned: int = 0  # candidate rows the coarse filter returned
    candidates: list[SweepCandidate] = field(default_factory=list)
    # Whether the scan stopped before reading every key it meant to (pages, `limit` or
    # `seconds` ran out), or the candidates were cut to `limit`.
    truncated: bool = False
    # The sort key the next pass starts after: the last key read, or the last candidate's
    # when the candidates were cut to the limit, or its first columns alone (`past_agent`)
    # when the scan moved past that agent. None when the next pass should start at the
    # first key: the scan read from the first key to the last, or it reached the last key
    # with no page left to read the keys before its start.
    resume_after: dict[str, Any] | None = None
    # Whether the read that set `resume_after` stopped on a page with a stale key: one the
    # FINAL read gave no current row for, because its only match is an older version. Such
    # a page never moves the scan past its agent.
    last_page_had_stale_key: bool = False

    @property
    def by_level(self) -> Counter[str]:
        return Counter(c.level for c in self.candidates)

    @property
    def by_shape(self) -> Counter[str]:
        return Counter(s for c in self.candidates for s in c.shapes)

    def by_namespace(self) -> dict[tuple[str, str], Counter[str]]:
        out: dict[tuple[str, str], Counter[str]] = {}
        for c in self.candidates:
            out.setdefault((c.org, c.namespace), Counter())[c.level] += 1
        return out


def _shapes(text: str, level: str) -> tuple[str, ...]:
    shapes: list[str] = []
    # The `credential` shape names every row the detector reads as high, whatever it holds
    # (a key, a card number, an SSN, a stated PIN): the scheduled pass applies `credential`
    # and `email` rows by default. An IBAN-only row is `other`, applied by the operator's run.
    if level == HIGH:
        shapes.append("credential")
    from server.memory.domain.sensitivity import PHONE, has_email

    if has_email(text):  # the detector's own shapes
        shapes.append("email")
    if PHONE.search(text):
        shapes.append("phone")
    return tuple(shapes) or ("other",)


async def scan(
    *,
    org: str | None = None,
    namespace: str | None = None,
    since_days: int | None = None,
    limit: int,
    page_size: int,
    pages: int | None,
    only_shapes: Iterable[str] | None = None,
    start_after: dict[str, Any] | None = None,
    skip_noisy_agents: bool = False,
    seconds: float | None = None,
    ch: _CHClient | None = None,
) -> SweepReport:
    """Live unlabelled rows the detector labels, read from `value` and an object's
    `value_json`. Read-only. `only_shapes` narrows the ClickHouse filter to those probe
    shapes' alternatives (`credential`, `email`, `phone`, `other`) and keeps only candidates
    that carry one of them.

    Reads pages of `page_size` keys in the table's sort key order, then the current version
    of each, until `limit` candidates are found, the rows run out, `pages` pages are read
    (`None`: no page cap) or `seconds` have passed (`None`: no time cap), starting after the
    sort key `start_after`, or past its columns when it holds the first ones only
    (`past_agent`), or at the first key when None. `skip_noisy_agents` is the scheduled
    pass's paging; its rules are in docs/architecture/security.md, "Sensitivity"."""
    ch = ch or _default_client()
    keep = {str(x).strip().lower() for x in (only_shapes or ()) if str(x).strip()}
    report = SweepReport()
    shape_re = coarse_shape_re(keep)
    if not shape_re:  # no shape the detector gives
        return report
    params: dict[str, Any] = {"shape": shape_re, "lim": page_size}
    if org:
        params["org"] = org
    if namespace:
        params["ns"] = namespace
    if since_days:
        params["days"] = int(since_days)
    run = _Run(
        ch=ch,
        params=params,
        scope={"org": org, "namespace": namespace, "since_days": since_days},
        keep=keep,
        limit=limit,
        pages=pages,
        report=report,
        stop_at=None if seconds is None else monotonic() + seconds,
    )
    start = dict(start_after or {})
    first = await _read_range(run, after=start, skip=skip_noisy_agents)
    ranges = [first]
    report.resume_after = first.last
    report.last_page_had_stale_key = first.last_page_had_stale_key
    if first.reached_end:
        # The scan reached the last key, so the next pass starts at the first. With
        # `start_after`, read the keys before it too, or they wait for a later pass and can
        # leave the window; once they are all read, the next pass starts where this one did.
        report.resume_after = None
        if start_after:
            wrap = await _read_range(run, after={}, stop=start, skip=skip_noisy_agents)
            ranges.append(wrap)
            report.resume_after = start if wrap.reached_end else wrap.last or None
            report.last_page_had_stale_key = wrap.last_page_had_stale_key
    # The rest of each agent the scan moved past, with the pages left. Every pass starts
    # these reads after the same page, since the cursor names no key inside an agent: a
    # row behind more than a pass's pages of such keys in its agent waits until they leave
    # the window, or for the operator's run. The cursor stays where the reads above left it.
    for key in run.skipped:
        ranges.append(await _read_range(run, after=key, stop=past_agent(key), skip=False))
    report.truncated = not all(r.reached_end for r in ranges)
    if len(report.candidates) > limit:
        report.candidates = report.candidates[:limit]
        report.truncated = True
        report.resume_after = report.candidates[-1].sort_key
        report.last_page_had_stale_key = False
    return report


@dataclass
class _Run:
    """One scan's reads, its caps, and the agents it moved past."""

    ch: _CHClient
    params: dict[str, Any]
    scope: dict[str, Any]
    keep: set[str]
    limit: int
    pages: int | None
    report: SweepReport
    # The `monotonic()` time the scan reads no more pages after; None for no time cap.
    stop_at: float | None = None
    pages_read: int = 0
    # The last key read in each agent the scan moved past, kept for this scan only: the
    # stored cursor names no user or memory key.
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def more_wanted(self) -> bool:
        """Pages and time are left and fewer than `limit` candidates were found."""
        pages_left = self.pages is None or self.pages_read < self.pages
        time_left = self.stop_at is None or monotonic() < self.stop_at
        return pages_left and time_left and len(self.report.candidates) < self.limit


@dataclass
class _Range:
    """How one `_read_range` ended."""

    reached_end: bool  # the range's last key was read
    last: dict[str, Any]  # the key (or `past_agent` place) the next page would start after
    # The range stopped before its end on a page with a stale key in its last key's agent:
    # one the FINAL read gave no current row for, because its only match is an older version.
    last_page_had_stale_key: bool = False


async def _read_range(
    run: _Run,
    *,
    after: dict[str, Any],
    stop: dict[str, Any] | None = None,
    skip: bool,
) -> _Range:
    """Pages after `after` (from the first key when empty) and up to `stop`, while the scan
    wants more."""
    report = run.report
    last = dict(after)
    stale = False
    while run.more_wanted():
        run.pages_read += 1
        keys, rows = await _read_page(run.ch, run.params, run.scope, after=last, stop=stop)
        report.scanned += len(rows)
        found = len(report.candidates)
        _add_candidates(report, rows, run.keep)
        if len(keys) < run.params["lim"]:
            return _Range(reached_end=True, last=last)
        # A page moves the scan past its agent only when the FINAL read gave back a current
        # unlabelled row for each of its keys. A key whose only match is an older version
        # (a row `apply` labelled, or one deleted, before the parts merge) gives none, and
        # skipping on a page of those would leave the agent's later rows unread. The FINAL
        # read may also return keys written between the two reads, so compare keys, not
        # counts. Only the last key's agent counts: a stale key in an earlier agent sorts
        # before the cursor and does not hold the next agent back.
        last = keys[-1]
        current = _sort_keys(rows)
        stale = any(
            k not in current for k in _sort_keys(keys) if k[: len(AGENT_KEY)] == _agent(last)
        )
        if (
            skip
            and not stale
            and len(report.candidates) == found
            and _agent(keys[0]) == _agent(last)
        ):
            run.skipped.append(last)
            last = past_agent(last)
    return _Range(reached_end=False, last=last, last_page_had_stale_key=stale)


async def _read_page(
    ch: _CHClient,
    params: dict[str, Any],
    scope: dict[str, Any],
    *,
    after: dict[str, Any],
    stop: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One page: its sort keys after `after` (from the first key when empty) and up to
    `stop`, then the current version of each."""
    # `after` and `stop` hold the sort key, or the first columns of it when they name the
    # place past (or up to the end of) an agent, a namespace or an org.
    page_params = dict(params) | {f"after_{col}": value for col, value in after.items()}
    page_params |= {f"stop_{col}": value for col, value in (stop or {}).items()}
    sql = keys_sql(**scope, after=tuple(after), stop=tuple(stop or ()))
    keys = await ch.query_all(sql, params=page_params)
    if not keys:
        return [], []
    # The FINAL read takes the page's key range as a subquery, not its keys as a list: a
    # list of thousands of keys is a parameter too long for the request URL.
    page_params |= {f"upto_{col}": keys[-1][col] for col in SORT_KEY}
    rows = await ch.query_all(scan_sql(**scope, after=tuple(after)), params=page_params)
    return keys, rows


def _agent(key: dict[str, Any]) -> tuple[str, ...]:
    return tuple(key[col] for col in AGENT_KEY)


def _sort_keys(rows: list[dict[str, Any]]) -> set[tuple[str, ...]]:
    return {tuple(r[col] for col in SORT_KEY) for r in rows}


def scan_text(row: dict[str, Any]) -> str:
    """The text the detector reads for a scanned row: `value`, and `object_text` (value_json)
    when it holds an object, each decoded as the write path reads it (in the stored JSON a
    token after a newline follows `\\n`, and the detector's word boundary never matches
    there)."""
    texts = [row.get("value") or ""]
    if (row.get("object_text") or "{}") != "{}":
        texts.append(row["object_text"])
    return detector_text([_decoded(t) for t in texts])


def _decoded(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):  # raw text, or nested too deep to parse
        return text


def _add_candidates(report: SweepReport, rows: list[dict[str, Any]], keep: set[str]) -> None:
    for r in rows:
        text = scan_text(r)
        level = detect_sensitivity(text)
        if level not in (HIGH, MEDIUM):
            continue
        shapes = _shapes(text, level)
        if keep and not keep.intersection(shapes):
            continue
        report.candidates.append(
            SweepCandidate(
                memory_id=str(r["memory_id"]),
                org=str(r["org"]),
                namespace=str(r["namespace"]),
                agent=str(r["agent"]),
                user_id=str(r["user_id"]),
                session_id=str(r["session_id"]),
                memory_key=str(r["memory_key"]),
                level=level,
                shapes=shapes,
                sort_key={col: r[col] for col in SORT_KEY},
                version=int(r["version"]),
            )
        )


@dataclass
class ApplyResult:
    relabelled: int = 0
    high: int = 0
    medium: int = 0
    # High candidates' embedding rows retired before the relabel, on ClickHouse only (under
    # Postgres the commit's delivery retires them); the retire after it is not counted.
    embeddings_tombstoned: int = 0
    embeddings_tagged: int = 0  # medium rows' embedding rows re-emitted with the tag
    # Candidates whose head was gone or had moved since the scan.
    left: list[SweepCandidate] = field(default_factory=list)
    failed: list[tuple[SweepCandidate, str]] = field(default_factory=list)  # with the error

    @property
    def errors(self) -> list[str]:
        return [error for _, error in self.failed]

    def as_dict(self) -> dict[str, Any]:
        return {
            "relabelled": self.relabelled,
            "high": self.high,
            "medium": self.medium,
            "embeddings_tombstoned": self.embeddings_tombstoned,
            "embeddings_tagged": self.embeddings_tagged,
            "left": len(self.left),
            "errors": len(self.errors),
        }


async def _tag_embeddings(c: SweepCandidate, *, ch: _CHClient) -> int:
    """Re-emit a medium row's live embedding rows with the `sensitivity:`
    tag (the embeddings table has no sensitivity column; the ranking reads
    the tag)."""
    from server.memory.store import (
        EMBEDDING_PERSISTED_COLS,
        build_embedding_row,
        insert_embedding_rows,
        live_embedding_rows_for_key,
        reemit_version,
        retire_copies_under_unembedded_heads,
    )

    rows = await live_embedding_rows_for_key(
        ch,
        org=c.org,
        namespace=c.namespace,
        agent=c.agent,
        user_id=c.user_id,
        session_id=c.session_id,
        memory_key=c.memory_key,
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        tags = list(r.get("tags") or [])
        extra = sensitivity_tags(c.level, tags)
        if not extra:
            continue
        out.append(
            build_embedding_row(
                **(
                    {col: val for col, val in r.items() if col in EMBEDDING_PERSISTED_COLS}
                    | {"tags": [*tags, *extra], "version": reemit_version(r)}
                )
            )
        )
    if out:
        admitted = await insert_embedding_rows(out, ch=ch)
        await retire_copies_under_unembedded_heads(out, ch=ch)
        return len(admitted)
    return 0


async def _close_mined_facts(
    key: IdentityKey, memory_id: str, version: int, *, ch: _CHClient
) -> None:
    """A row relabelled high: what its text gave the graph closes (its triples, the edges
    of entities not on the row); the edges of the entities on the row stay, its writer's
    or the extractor's when it tagged the row, as the row keeps those entities. `version`:
    the relabel's, which dates the dropped edges' end. Judged from ClickHouse's rows. Both
    run whatever the other does, and a failure raises (the triples' when both fail), so
    the owed record stays and closes them again."""
    from server.memory.app.edge_links import drop_undeclared_links
    from server.memory.app.triple_projections import close_dropped_facts

    org, namespace, agent, user_id, _session, _memory_key = key
    scope = ProjectionScope(org=org, namespace=namespace, agent=agent, user_id=user_id)
    edges_failed: Exception | None = None
    try:
        await drop_undeclared_links(scope, {memory_id: version}, ch=ch, op="sensitivity_sweep")
    except Exception as e:  # noqa: BLE001 — the triples close all the same; raised after
        edges_failed = e
    try:
        await close_dropped_facts(scope, [memory_id], ch=ch)
    except Exception as e:
        if edges_failed is not None:  # the triples' error is raised: this one would be lost
            log.warning(
                "sensitivity_sweep: owed facts: edge drop of %s failed: %s",
                memory_id,
                error_summary(edges_failed),
            )
        if isinstance(e, TriplesRepairFailed):
            # The restate is in and its repair is not: owed as the reconcile owes it.
            await record_input_projection_failure(
                scope,
                projection=TRIPLES_RECONCILE,
                error=e,
                payload={"memory_ids": [memory_id], "reopen": False, **restated_repair_payload(e)},
                source_operation="sensitivity_sweep",
                source_resource_id=f"sensitivity_sweep:{memory_id}",
                ch=ch,
            )
        raise
    if edges_failed is not None:
        raise edges_failed


async def _owe_facts(c: SweepCandidate, key: IdentityKey, version: int, *, ch: _CHClient) -> str:
    """Record, right before a 'high' relabel at `version` commits, the close of the facts
    its text gave the graph (`SENSITIVITY_FACTS`): whatever fails after, the projection
    repair closes them (`close_owed_facts`). Returns the record's id."""
    return await record_projection_failure(
        org=c.org,
        namespace=c.namespace,
        agent=c.agent,
        user_id=c.user_id,
        projection=SENSITIVITY_FACTS,
        source_operation="sensitivity_sweep",
        memory_keys=[c.memory_key],
        error="relabelled high: its facts to close",
        payload=facts_owed_payload(key, c.memory_id, version),
        ch=ch,
    )


async def _close_owed_now(
    key: IdentityKey, memory_id: str, version: int, owed: str, *, ch: _CHClient
) -> None:
    """Close a relabel's facts now, and resolve their record, when ClickHouse holds it;
    otherwise the record stays for the projection repair. Fail-open: the repair closes
    what this leaves."""
    try:
        if await close_owed_facts(key, memory_id, version, ch=ch):
            intent_marks.resolve_soon(key[0], [owed])
    except Exception as e:  # noqa: BLE001 — recorded; the projection repair closes them
        log.warning(
            "sensitivity_sweep: facts of %s/%s left to the repair: %s",
            key[1],
            key[5],
            error_summary(e),
        )


async def close_owed_facts(
    key: IdentityKey, memory_id: str, version: int, *, ch: _CHClient
) -> bool:
    """Close the facts a 'high' relabel at `version` owes, judged from ClickHouse's rows as
    the graph is. True once nothing is owed: also when the authority's head of the key, a
    tombstone included, settled below `version` (the relabel did not land) or the key
    holds no row; False while ClickHouse lacks the relabel. Under Postgres the head is
    read once no commit still holds it (`settled_head_versions`), so a COMMIT waiting on
    the standby is waited for, and a wait past the lock timeout raises."""
    import server.memory.store as memory_repo

    published = (await memory_repo.clickhouse_head_versions([key], ch=ch)).get(key)
    # On the ClickHouse authority ClickHouse's head is the authority's.
    head = (await pg_memory.settled_head_versions([key])).get(key) if pg.enabled() else published
    if head is None or head < version:
        return True
    if published is None or published < version:
        return False
    await _close_mined_facts(key, memory_id, version, ch=ch)
    return True


def _moved(c: SweepCandidate, head: MemoryRow) -> bool:
    """Whether the key's head is not the one scanned: a newer head holds text the detector
    did not read, or its writer's own label."""
    return head.version != c.version or str(head.memory_id) != c.memory_id


async def _commit_relabel(
    row: dict[str, Any],
    head: MemoryRow,
    fence: list[tuple[IdentityKey, int]],
    *,
    ch: _CHClient,
    on_commit: Callable[[], None],
) -> bool:
    """Write `row` over `head`, and whether it is in: False when the commit is refused for
    a head moved since the read. Under Postgres a 'high' one is fenced once its commit may
    have landed (`fenced_once_committed`), so a refused one leaves no fence above that head.
    `on_commit` is called once the row is in, before anything after it can fail."""
    import server.memory.store as memory_repo

    try:
        async with fenced_once_committed(lambda: fence, op="sensitivity_sweep", ch=ch) as answer:

            def committed() -> None:
                answer.mark_committed()
                on_commit()

            # A secret leaves search whoever stands behind the memory.
            with protection.exempt("sensitivity"):
                await memory_repo.insert_versions_over_heads(
                    [row], [head], ch=ch, on_commit=committed
                )
    except pg_memory.AdmissionContendedError:
        return False
    return True


def _relabel_row(head: MemoryRow, level: str, version: int, now: datetime) -> dict[str, Any]:
    """The scanned head's next version, labelled `level`, at `version`."""
    tags = list(head.tags)
    return build_memory_version_row(
        head,
        sensitivity=level,
        tags=[*tags, *sensitivity_tags(level, tags)],
        updated_at=now,
        version=version,
    )


async def apply(candidates: list[SweepCandidate], *, ch: _CHClient | None = None) -> ApplyResult:
    """Label each candidate as the write path would have: one new memory
    version, then the tier's mirror on the tables search reads."""
    import server.memory.store as memory_repo

    ch = ch or _default_client()
    result = ApplyResult()
    now = naive_utc_now()
    # Announced in one insert, in a `finally`: a pass cut short still announces
    # what it relabelled, since the next scan reads only unlabelled rows.
    relabelled: list[tuple[EventType, dict[str, Any]]] = []
    try:
        for c in candidates:
            try:
                # The relabel's, which the high retire carries: above the head scanned.
                version = version_over(c)
                # The key's head, read strong (a write acts on it) and by key: a namespace
                # restored into itself under another agent holds the same id under another key.
                key = (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key)
                heads = await memory_repo.memory_rows_by_identity_keys(
                    [key], ch=ch, sequential=True
                )
                head = heads.get(key)
                if head is None or _moved(c, head):
                    result.left.append(c)
                    continue
                fence = [(key, version)] if c.level == HIGH else []
                if fence and not pg.enabled():
                    # On ClickHouse vectors and chunks go first, at the relabel's version: if
                    # they fail, the row keeps its empty label and the next pass retries it
                    # (the scan only reads unlabelled rows).
                    result.embeddings_tombstoned += await memory_repo.retire_vectors_for_keys(
                        fence, ch=ch, bare=True
                    )
                    await fence_high(fence, ch=ch)
                row = _relabel_row(head, c.level, version, now)
                # Announced once in, so one that fails or is cancelled after is too.
                stated = {"tags": row["tags"], "sensitivity": row["sensitivity"]}
                change = memory_change(c, version) | stated
                announce = partial(relabelled.append, ("memory.revised", change))
                owed = await _owe_facts(c, key, version, ch=ch) if c.level == HIGH else ""
                if not await _commit_relabel(row, head, fence, ch=ch, on_commit=announce):
                    if owed:
                        intent_marks.resolve_soon(c.org, [owed])  # refused: nothing landed
                    result.left.append(c)
                    continue
                result.relabelled += 1
                if c.level == HIGH:
                    result.high += 1
                    await _close_owed_now(key, c.memory_id, version, owed, ch=ch)
                    # Again now the label is in: a chunk writer re-checks the head after its
                    # insert, and so does a reindex, so chunks or a vector that landed before
                    # the relabel saw an unlabelled head and stayed.
                    await _retire_under_high_head(key, version, ch=ch)
                else:
                    result.medium += 1
                    result.embeddings_tagged += await _tag_embeddings(c, ch=ch)
            except Exception as e:  # noqa: BLE001 — one row's failure never stops the sweep
                result.failed.append((c, f"{c.namespace}/{c.memory_key}: {e}"))
    finally:
        await webhooks.announce(relabelled)
    return result


async def _retire_under_high_head(key: IdentityKey, version: int, *, ch: _CHClient) -> int | None:
    """Retire what the key of a live `high` head at `version` still has: its live set
    chunks, then its entity vectors, then its live embedding rows. The head is read again
    after the chunks, strong (under Postgres the read is the authority's, so this holds
    while a publish is pending): when it is no longer at `version` a later write owns the
    key's vectors, none is retired and the answer is None. The embedding tombstones hold
    none of the row's text and take a version drawn now, so a row written above the head's
    fence is retired too, and `retire_vectors_for_keys` cuts the entity vectors at that
    version's second. Returns the embedding rows retired."""
    import server.memory.store as memory_repo

    await tombstone_chunks_of([key], ch=ch)
    heads = await memory_repo.memory_rows_by_identity_keys([key], ch=ch, sequential=True)
    head = heads.get(key)
    if head is None or head.version != version:
        return None
    # The embedding tombstones take a key with a live embedding row off the invariants'
    # list, so they go last: a failure before them leaves the key listed, and the next run
    # takes it again. A key listed for its chunks alone leaves the list with them.
    return await memory_repo.retire_vectors_for_keys(
        [(key, memory_repo.next_version())], ch=ch, bare=True, entity_vectors_first=True
    )


@dataclass
class HighRetireResult:
    """What `retire_under_high` did."""

    retired: int = 0  # keys whose chunks and embedding rows were retired
    embeddings_tombstoned: int = 0
    left: int = 0  # keys whose head was no longer the live `high` row the list read
    # One line per key that failed or whose fence failed, and one for a page of keys that
    # was not read.
    errors: list[str] = field(default_factory=list)
    # Whether `max_keys` or `seconds` ended the run before a page ended the list.
    truncated: bool = False
    # The failure of a page read, for a worker pass to note; not served.
    read_failure: Exception | None = None

    def as_dict(self) -> dict[str, int]:
        return {
            "retired": self.retired,
            "embeddings_tombstoned": self.embeddings_tombstoned,
            "left": self.left,
            "errors": len(self.errors),
        }


async def retire_under_high(
    *,
    org: str | None = None,
    namespace: str | None = None,
    page_size: int,
    max_keys: int | None,
    seconds: float | None = None,
    takes: Callable[[str], bool] | None = None,
    ch: _CHClient | None = None,
) -> HighRetireResult:
    """Retire what a live `high` memory still has: for each key the two sensitivity
    invariants list in `org` and `namespace` (a live `high` head with a live embedding row,
    or with a live chunk of its own writer), the key's live set chunks, entity vectors and
    embedding rows, as a `high` relabel retires them, then the fence a `high` write leaves.
    The chunks and the embedding rows are what the invariants count. The embedding rows go
    last of the retire: they take a key that has one off the list, so a key whose retire
    fails before them stays listed for the next run. A fence that fails is recorded in the
    drop ledger as a write's is (`fence_failed` under `sensitivity_sweep`, which
    `loom drops` and the `loom.memory.drops` counter report) and in `errors`.

    Reads pages of `page_size` keys in sort-key order, each after the last key of the one
    before, so a key that fails or is left is read once a run, until no key is left,
    `max_keys` keys were tried (`None`: no cap) or `seconds` have passed (`None`: no time
    cap); `truncated` says that one of the two caps ended the run before a page ended the
    list. `takes` says which orgs' keys are retired (`None`: every org's); a key of another
    org is passed over, and counts neither in the result nor toward `max_keys`. A page
    that cannot be read ends the run with the counts so far, one line in `errors` and the
    failure in `read_failure`.

    A key is retired only while its head, read strong, is the live `high` row at the
    version the list read: for a head deleted, relabelled or written again since, the key
    is counted as left and its vectors are not retired. One key's failure is reported in
    `errors` and the next is tried."""
    ch = ch or _default_client()
    result = HighRetireResult()
    stop_at = None if seconds is None else monotonic() + seconds

    def capped(tried: int) -> bool:
        out_of_time = stop_at is not None and monotonic() >= stop_at
        return out_of_time or (max_keys is not None and tried >= max_keys)

    after: dict[str, Any] = {}
    tried = 0
    while True:
        if capped(tried):
            result.truncated = True
            break
        try:
            rows = await _under_high_keys(org, namespace, after, page_size, ch=ch)
        except Exception as e:  # noqa: BLE001 — the keys retired so far keep their counts
            log.warning(
                "sensitivity_sweep: the keys under live high rows were not read: %s",
                error_summary(e),
            )
            result.errors.append(f"keys not read: {caller_text(e)}")
            result.read_failure = e
            return result
        for row in rows:
            if capped(tried):
                result.truncated = True
                return result
            if takes is None or takes(str(row["org"])):
                tried += 1
                await _retire_listed(row, result, ch=ch)
        if len(rows) < page_size:
            break
        after = {col: rows[-1][col] for col in SORT_KEY}
    return result


async def _under_high_keys(
    org: str | None, namespace: str | None, after: dict[str, Any], limit: int, *, ch: _CHClient
) -> list[dict[str, Any]]:
    """One page of the two invariants' keys after `after` (from the first key when empty),
    each with the version of the head read."""
    params: dict[str, Any] = {"lim": limit}
    if org:
        params["org"] = org
    if namespace:
        params["ns"] = namespace
    params |= {f"after_{col}": value for col, value in after.items()}
    sql = under_high_keys_sql(org=org, namespace=namespace, after=tuple(after))
    with decision_reads():  # the list decides which keys' rows are retired
        return await ch.query_all(sql, params=params)


async def _retire_listed(row: dict[str, Any], result: HighRetireResult, *, ch: _CHClient) -> None:
    """Retire what the listed key `row` still has, into `result`."""
    import server.memory.store as memory_repo

    key = identity_key(row)
    try:
        heads = await memory_repo.memory_rows_by_identity_keys([key], ch=ch, sequential=True)
        head = heads.get(key)
        # The version too: a head written since the list read it has its own follow-ups,
        # and under Postgres one ClickHouse does not hold yet is not the row the list read.
        if head is None or head.sensitivity != HIGH or head.version != int(row["version"]):
            result.left += 1
            return
        tombstoned = await _retire_under_high_head(key, head.version, ch=ch)
        if tombstoned is None:
            result.left += 1
            return
        result.retired += 1
        result.embeddings_tombstoned += tombstoned
        # The fence a `high` write leaves after its row: the tombstones above cover the
        # models and scopes that held a row, the fence the served model's whether or not
        # one did. It runs last, as on a ClickHouse relabel, so its re-check finds no live
        # row to retire with text.
        if not await fence_committed([(key, head.version)], op="sensitivity_sweep", ch=ch):
            result.errors.append(f"{key[1]}/{key[5]}: fence not written (fence_failed drop)")
    except Exception as e:  # noqa: BLE001 — one key's failure never stops the retire
        log.warning(
            "sensitivity_sweep: retiring what the high row %s/%s still has failed: %s",
            key[1],
            key[5],
            error_summary(e),
        )
        result.errors.append(f"{key[1]}/{key[5]}: {caller_text(e)}")


# The two sensitivity invariants ("a high row has no embedding row" and "a high row's
# writer has no live chunk of its long value"), each as a count over the statement
# `loom integrity-repair` counts, the chunk statement in the count's own scope (the
# `loom.integrity.high_with_embedding` and `loom.integrity.high_with_chunk` gauges'
# invariants).
from server.memory.store.integrity import (  # noqa: E402
    HIGH_WITH_EMBEDDING_SQL,
    high_with_chunk_sql,
)


async def _listed_count(
    listing: str, org: str | None, namespace: str | None, ch: _CHClient | None
) -> int:
    """How many rows the invariant statement `listing` holds in `org` and `namespace`."""
    ch = ch or _default_client()
    where = ""
    params: dict[str, Any] = {}
    if org:
        where += " AND org = {org:String}"
        params["org"] = org
    if namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = namespace
    row = await ch.query_one(f"SELECT count() AS n FROM ({listing}) WHERE 1 {where}", params=params)
    return int((row or {}).get("n") or 0)


async def high_with_embedding_count(
    *, org: str | None = None, namespace: str | None = None, ch: _CHClient | None = None
) -> int:
    return await _listed_count(HIGH_WITH_EMBEDDING_SQL, org, namespace, ch)


async def high_with_chunk_count(
    *, org: str | None = None, namespace: str | None = None, ch: _CHClient | None = None
) -> int:
    """The count over the chunk statement of `org` and `namespace`, which names the scope
    in its own subqueries: the condition on the counted rows reaches neither."""
    listing = high_with_chunk_sql(org=org, namespace=namespace)
    return await _listed_count(listing, org, namespace, ch)


__all__ = [
    "HIGH_WITH_EMBEDDING_SQL",
    "ApplyResult",
    "HighRetireResult",
    "SweepCandidate",
    "SweepReport",
    "apply",
    "coarse_shape_re",
    "high_with_chunk_count",
    "high_with_embedding_count",
    "retire_under_high",
    "scan",
]
