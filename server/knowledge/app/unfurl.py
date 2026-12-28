"""Unfurled links at an item write: which links are fetched, the fetch under egress control,
and the two bounds on hosts that do not answer
(docs/features/knowledge.md#unfurling-links-to-allowlisted-hosts).

Every link of one item is fetched side by side under the item's own timeout, and nothing
shortens it: a sync turn's budget and a put batch's deadline only decide whether a fetch
starts. A fetch answers one of three outcomes. `Page`: a body to quote. `Unusable`: the
host answered with nothing to quote (a redirect, which is never followed, a 404, another
media type). `Unreachable`: it did not answer usefully (a refused or failed connection,
the timeout, a 5xx, 408 or 429). Both of the last count `failed`, and only `Unreachable`
is a host failure: it opens the source's breaker for that host after `BREAKER_FAILURES`
in a row, and it is what a sync turn's `UnreachableBudget` pays for, so a down host costs
a source two timeouts per `BREAKER_OPEN_S`, and a few dead links on a healthy host cost
nothing. A page's text is read from its body after the fetch, in what is left of the
item's timeout (`_quoted`): a page the extractor cannot read by then, or an empty one, is
`Unusable`, since its host answered. So is a page a person erasure's keep-out holds for the
item's address (`HeldPages`): it is left out, and the item is written without it.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit, urlunsplit

from server.clients import _http
from server.core import hosts, webhooks
from server.core.caller_regex import compile_caller_regex
from server.core.datetimes import utc_now
from server.core.document_formats import format_of_media_type
from server.core.errors import ValidationError
from server.core.ttl_cache import TtlCache, memo
from server.knowledge.app import anchoring, extractors
from server.knowledge.domain import convert, hidden_text, screen
from server.knowledge.domain.unfurl import (
    BODY_BYTES_PER_CHAR,
    Sections,
    StoredUnfurl,
    UnfurlConfig,
    append,
    capability_reason,
    clean_text,
    effective,
    host_of,
    links_in,
    stored_of,
)
from server.memory.app.log_once import LogOnce
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: Unreachable fetches in a row that open a host's breaker
BREAKER_FAILURES: Final = 2
BREAKER_OPEN_S: Final = 600  # not a setting: how long an open breaker skips its host
# not a setting: the seconds of Unreachable fetching one sync turn may spend; a fetch the
# host answered costs nothing here
TURN_BUDGET_S: Final = 60
# not a setting: a put batch's unfurl deadline, from its first fetch; an entry with a link
# to fetch starts only while its whole timeout (at most 30 s) fits before it, and it and
# the rest answer not_attempted (the worker sends them again)
BATCH_UNFURL_S: Final = 40
BATCH_FETCHING: Final = 8  # not a setting: entries of one put batch unfurling at once
KEY_PATTERN_MAX_MEM: Final = 1 << 20  # not a setting: one key pattern's RE2 program
_USER_AGENT: Final = "Loom-unfurl/1"
_ACCEPT: Final = "text/html, text/markdown;q=0.9, text/plain;q=0.8"
_QUOTED_FORMATS: Final = frozenset({"text", "markdown", "html"})
_UNREADABLE = LogOnce()
_BAD_PATTERN = LogOnce()


class SourceKey(NamedTuple):
    org: str
    namespace: str
    name: str
    source_id: str


def source_key(src: Any) -> SourceKey:
    """The key of the source `src` (a `KnowledgeSource`) its breakers and log lines use."""
    return SourceKey(src.org, src.namespace, src.name, src.source_id)


class Page(NamedTuple):
    """The host answered with a page of a quoted format: when, its body as read (at most
    the bytes `max_chars` characters take), its format and the codec of the charset its
    Content-Type names (`_codec`)."""

    at: datetime
    body: bytes
    fmt: str
    charset: str


class Fetched(NamedTuple):
    """A page's text to quote."""

    at: datetime
    text: str


class Unusable(NamedTuple):
    """The host answered, with nothing to quote: a 3xx, a 4xx other than 408 and 429,
    another media type or encoding, an empty page, a page the extractor could not read in
    time, a page a person erasure's keep-out holds."""

    reason: str  # what `apply` logs beside the host: no part of the URL


class Unreachable(NamedTuple):
    """The host did not answer usefully: a `pinned_target` refusal, a DNS, connect, TLS or
    read error, the timeout, a 5xx, 408 or 429."""

    reason: str  # what `apply` logs beside the host: no part of the URL


type FetchOutcome = Page | Unusable | Unreachable
# Which of the texts of the pages read for an item, in order, a person erasure's keep-out
# holds for the item's address (`suppression.Suppressor.held_pages`).
type HeldPages = Callable[[Sequence[str]], Awaitable[Sequence[bool]]]


@dataclass(frozen=True, slots=True)
class Unfurled:
    content: str  # the item text, then the sections fetched
    sections: Sections | None  # None: nothing to record (no option, or no link at all)
    counts: Mapping[str, int]  # outcome -> links


class HostBreaker:
    """Per process, a host's Unreachable fetches in a row for one source, keyed (org,
    source id, host), each entry living `BREAKER_OPEN_S` after the last failure: open from
    `BREAKER_FAILURES` on; a Page or Unusable answer closes it; its expiry lets the next
    fetch try the host again. One source's trouble with a host skips no other source's
    links."""

    def __init__(self, failures: TtlCache[tuple[str, str, str], int]) -> None:
        self._failures = failures

    def open(self, key: tuple[str, str, str]) -> bool:
        return self._failures.get(key, 0) >= BREAKER_FAILURES

    def record(self, key: tuple[str, str, str], ok: bool) -> bool:
        """Whether this failure is the one that opens the breaker."""
        if ok:
            self._failures.pop(key)
            return False
        failures = self._failures.get(key, 0) + 1
        self._failures.put(key, failures)
        return failures == BREAKER_FAILURES


@dataclass(slots=True)
class UnreachableBudget:
    """Seconds of Unreachable fetching left to one sync turn (on its gate). An item's
    fetches reserve their whole timeout before they start, so the turn's writes side by
    side cannot all start on what is left, and give back what they did not lose to
    Unreachable fetches: a slow healthy host is bounded by the sync pass limit, which cuts
    the turn and the next resumes it. A put (one item under one timeout) and a put batch
    (`BATCH_UNFURL_S`) carry none."""

    left_s: float = TURN_BUDGET_S

    def fits(self, timeout_s: float) -> bool:
        return self.left_s >= timeout_s

    def charge(self, seconds: float) -> None:
        self.left_s -= seconds


BREAKERS: Final = HostBreaker(
    TtlCache(BREAKER_OPEN_S, name="knowledge.unfurl_breakers", maxsize=4096)
)


class Picks(NamedTuple):
    urls: list[str]  # the links `apply` requests, in item order
    counts: Counter[str]  # outcome -> links it does not request


class UnfurlDeferred(Exception):
    """A put batch entry with a link to fetch whose timeout would end past the batch's
    deadline: it and the entries after it answer not_attempted."""


def config_for(raw: str, *, where: SourceKey) -> UnfurlConfig | None:
    """What a write of the source at `where` applies of its stored option `raw` under the
    settings as they are now; None for none. An option this build cannot read unfurls
    nothing, said once per source."""
    stored = stored_of(raw)
    if raw and stored is None and _UNREADABLE.first(where):
        log.warning(
            "source %s/%s/%s: its unfurl option cannot be read; no link is unfurled",
            where.org,
            where.namespace,
            where.name,
        )
    return in_force(stored)


def in_force(stored: StoredUnfurl | None) -> UnfurlConfig | None:
    """What a write applies of `stored` under the settings as they are now
    (`unfurl.effective`): the one place a write and a source's view read it."""
    return effective(
        stored,
        per_item_max=settings.knowledge_unfurl_links_per_item_max,
        timeout_max=settings.knowledge_unfurl_timeout_s,
        max_chars_max=settings.knowledge_unfurl_max_chars,
    )


@memo(maxsize=256)
def _compiled(patterns: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(compile_key_pattern(p) for p in patterns)


def compile_key_pattern(pattern: str) -> Any:
    """`pattern` compiled as a key pattern is (`compile_caller_regex`): ValidationError
    when RE2 refuses it."""
    return compile_caller_regex(pattern, match_only=True, max_mem=KEY_PATTERN_MAX_MEM)


def _breaker_key(where: SourceKey, host: str) -> tuple[str, str, str]:
    return where.org, where.source_id, host


def _scheme_ok(url: str, host: str, private: frozenset[str]) -> bool:
    """https, and http only to a host of `private` (`knowledge_unfurl_private_hosts`)."""
    scheme = urlsplit(url).scheme.lower()
    return scheme == "https" or (scheme == "http" and host in private)


async def linked_from(
    cfg: UnfurlConfig, item_text: str, skip: Sequence[tuple[int, int]] = ()
) -> bool:
    """`cfg.linked_from` outside the passages no reader is served (`_unseen`), off the
    loop for a long text (`anchoring.off_loop`)."""
    return await anchoring.off_loop(
        len(item_text), lambda: cfg.linked_from(item_text, _unseen(item_text, skip))
    )


def _unseen(item_text: str, skip: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """The passages of `item_text` no reader is served: `skip`, the hidden passages of
    the file it was read from, and those the write's screen hides in any text
    (`screen.hidden_spans`: comments and the elements its markup hides). A link in one is
    never acted on."""
    return [*skip, *((s.start, s.end) for s in screen.hidden_spans(item_text, ""))]


async def picks(
    cfg: UnfurlConfig,
    item_text: str,
    *,
    where: SourceKey,
    skip: Sequence[tuple[int, int]] = (),
    budget: UnreachableBudget | None = None,
) -> Picks | None:
    """The links of `item_text` `apply` requests and the counts of the rest, with no I/O:
    a link in a passage no reader is served is left uncounted (`_unseen`); a capability
    URL, then a host not on the source's list, then a link the secret screen would edit
    (`_listed`), then a link past the per-item limit, then a host the outbound allowlist
    refuses, is never requested; a host whose breaker is open, or a link the turn's budget
    cannot cover, counts failed with no request. The links are read off the loop for a
    long text (`anchoring.off_loop`), and the rest on it, with no wait between the
    budget's check and the reservation `_fetched` makes. None when a stored key pattern no
    longer compiles: nothing is unfurled."""
    try:
        patterns = _compiled(cfg.key_patterns)
    except ValidationError:
        if _BAD_PATTERN.first(where):
            log.warning(
                "source %s/%s/%s: a stored unfurl key pattern does not compile; no link is "
                "unfurled",
                where.org,
                where.namespace,
                where.name,
            )
        return None
    private = settings.knowledge_unfurl_private_host_set()
    listed, counts = await anchoring.off_loop(
        len(item_text), lambda: _listed(cfg, item_text, skip, patterns, private)
    )
    picked: list[str] = []
    for url, host in listed:
        if len(picked) >= cfg.per_item:
            counts["over_limit"] += 1
        elif hosts.egress_check(host, component="unfurl"):
            counts["not_allowlisted"] += 1
        elif BREAKERS.open(_breaker_key(where, host)) or (
            budget is not None and not budget.fits(cfg.timeout_s)
        ):
            counts["failed"] += 1  # no request and no breaker record: tried at the next change
        else:
            picked.append(url)
    return Picks(picked, counts)


def _listed(
    cfg: UnfurlConfig,
    item_text: str,
    skip: Sequence[tuple[int, int]],
    patterns: Sequence[Any],
    private: frozenset[str],
) -> tuple[list[tuple[str, str]], Counter[str]]:
    """The links of `item_text` to the source's hosts, in order, each with its host, and
    the counts of the links left: a capability URL, a host not on the list or a scheme it
    does not take (`_scheme_ok`), a link the secret screen would edit (`_screened_out`).
    Pure, and reads no cache: `picks` runs it off the loop for a long text."""
    counts: Counter[str] = Counter()
    listed: list[tuple[str, str]] = []
    for url in links_in(item_text, _unseen(item_text, skip)):
        if capability_reason(url, patterns):
            counts["capability_url"] += 1
            continue
        host = host_of(url)
        if not host or host not in cfg.hosts or not _scheme_ok(url, host, private):
            counts["not_allowlisted"] += 1
            continue
        if _screened_out(url):
            counts["capability_url"] += 1
            continue
        listed.append((url, host))
    return listed, counts


def _screened_out(url: str) -> bool:
    """Whether the secret screen would edit `url` in the item's text (`screen.detect`: a
    value it reads as a secret, a signature it strips, a hidden character): such a link is
    never requested, nor named by a section, whatever the source's policy lets through,
    and takes no room of the per-item limit. Asked of each link to a listed host `links_in`
    reads: matches that do not overlap, so its calls together read no more than the item's
    text."""
    found = screen.detect(url)
    return bool(found.spans or found.edits.items)


async def apply(
    cfg: UnfurlConfig | None,
    item_text: str,
    *,
    item_sha256: str,
    where: SourceKey | None,
    skip: Sequence[tuple[int, int]] = (),
    budget: UnreachableBudget | None = None,
    deadline: Callable[[], float] | None = None,
    held: HeldPages | None = None,
) -> Unfurled:
    """`item_text` with the pages its links to the source's hosts point to quoted after it
    (`picks`), each fetched once, side by side, and its text read, under the item's
    `cfg.timeout_s`; the pages read in time are kept. `item_sha256`: the hash of the
    item's own text the sections record. `skip`: the hidden passages of the file the item
    was read from, whose links are left, as are those of the passages the write's screen
    hides (`_unseen`). `budget`: a sync turn's, charged by the time the item waited on
    Unreachable fetches. `deadline` (a put batch's, answering a `monotonic()` time):
    called only when a link is to be fetched, UnfurlDeferred when less than the timeout is
    left before it; an item with nothing to fetch costs no time and takes no deadline.
    `held`: which pages read a person erasure's keep-out holds; each is left out and
    counts failed, so a page keeps no item out, as a value in one refuses none. No option,
    an unreadable key pattern, or no link at all answers the item text and no sections.
    Each link requested and not quoted logs its host and the outcome's reason, and a
    breaker logs the fetch that opens it."""
    if cfg is None or where is None:
        return Unfurled(item_text, None, {})
    chosen = await picks(cfg, item_text, where=where, skip=skip, budget=budget)
    if chosen is None:
        return Unfurled(item_text, None, {})
    picked, counts = chosen
    if not picked and not counts:
        return Unfurled(item_text, None, {})
    if picked and deadline is not None and deadline() - monotonic() < cfg.timeout_s:
        raise UnfurlDeferred()
    until = monotonic() + cfg.timeout_s
    answers = await _fetched(picked, cfg, budget)
    for url, r in answers.items():
        host = host_of(url)
        if BREAKERS.record(_breaker_key(where, host), not isinstance(r, Unreachable)):
            log.info(
                "unfurl: %s skipped for %d s for source %s/%s/%s: %d unreachable fetches in a row",
                host,
                BREAKER_OPEN_S,
                where.org,
                where.namespace,
                where.name,
                BREAKER_FAILURES,
            )
    pages = [(u, r) for u, r in answers.items() if isinstance(r, Page)]
    texts = await asyncio.gather(*(_quoted(page, cfg, until) for _, page in pages))
    read: dict[str, FetchOutcome | Fetched] = dict(answers)
    read.update(zip((u for u, _ in pages), texts, strict=True))
    if held is not None:
        await _left_out(read, held)
    fetched: list[tuple[str, datetime, str]] = []
    for url, got in read.items():
        if isinstance(got, Fetched):
            fetched.append((url, got.at, got.text))
        elif isinstance(got, Unusable | Unreachable):  # the host alone: a path can hold a key
            log.info("unfurl: %s %s: %s", host_of(url), type(got).__name__.lower(), got.reason)
    counts["fetched"] = len(fetched)
    counts["failed"] += len(picked) - len(fetched)
    kept = {k: v for k, v in counts.items() if v}
    skipped = {k: v for k, v in kept.items() if k != "fetched"}
    content, sections = append(item_text, fetched, item_sha256=item_sha256, skipped=skipped)
    for outcome, n in kept.items():
        metrics.record_unfurl_links(outcome, n)
    return Unfurled(content, sections, kept)


async def _left_out(read: dict[str, FetchOutcome | Fetched], held: HeldPages) -> None:
    """Each page of `read` whose text `held` holds made Unusable, read as fetched, before
    any screen: its host answered."""
    pages = [(url, got) for url, got in read.items() if isinstance(got, Fetched)]
    if pages:
        flags = await held([got.text for _, got in pages])
        read.update(
            (url, Unusable("kept_out")) for (url, _), h in zip(pages, flags, strict=True) if h
        )


async def _fetched(
    urls: Sequence[str], cfg: UnfurlConfig, budget: UnreachableBudget | None
) -> dict[str, FetchOutcome]:
    """Each of `urls` fetched side by side under `cfg.timeout_s`, which nothing shortens;
    one not done by then is Unreachable, and the fetches still running when the write is
    cancelled are cancelled with it. `budget` is charged the timeout before the fetches
    start and, once they end or are cancelled, given back all but the time the item
    waited on its Unreachable fetches and on those cut short: a host that answered, even
    with a 404, took no timeout."""
    if not urls:
        return {}
    if budget is not None:
        budget.charge(cfg.timeout_s)  # reserved: the turn's other writes see it spent
    t0 = monotonic()
    tasks = [asyncio.create_task(_timed(u, cfg, cfg.timeout_s)) for u in urls]
    try:
        await asyncio.wait(tasks, timeout=cfg.timeout_s)
    finally:
        waited = monotonic() - t0
        for t in tasks:
            t.cancel()  # a no-op on a finished fetch
        await asyncio.gather(*tasks, return_exceptions=True)
        answers = [(Unreachable("timeout"), waited) if t.cancelled() else t.result() for t in tasks]
        if budget is not None:
            lost = max((s for o, s in answers if isinstance(o, Unreachable)), default=0.0)
            budget.charge(lost - cfg.timeout_s)  # the reservation back, less what was lost
    return {url: outcome for url, (outcome, _) in zip(urls, answers, strict=True)}


async def _timed(url: str, cfg: UnfurlConfig, timeout_s: float) -> tuple[FetchOutcome, float]:
    """`_fetch`'s answer and the seconds it took."""
    t0 = monotonic()
    outcome = await _fetch(url, cfg, timeout_s)
    return outcome, monotonic() - t0


async def _fetch(url: str, cfg: UnfurlConfig, timeout_s: float) -> FetchOutcome:
    """One GET of `url` with no fragment, to the address `webhooks.pinned_target` vetted,
    following no redirect and sending no cookie, credential or identity; at most
    `cfg.max_chars` characters' worth of bytes read, and no more: the text is read from
    them after (`_quoted`). A reason names no part of the URL but its host: `apply` logs
    it."""
    private = settings.knowledge_unfurl_private_host_set()
    host = host_of(url)
    try:  # reach the host and read its answer
        target_url = urlunsplit(urlsplit(url)._replace(fragment=""))
        refusal, target, host_header, sni = await webhooks.pinned_target(
            target_url,
            schemes=("https", "http") if host in private else ("https",),
            private_hosts=private,
        )
        if refusal:
            return Unreachable(f"refused: {refusal}")
        cap = cfg.max_chars * BODY_BYTES_PER_CHAR
        headers = {
            "Accept": _ACCEPT,
            "Accept-Encoding": "identity",
            "User-Agent": _USER_AGENT,
            **({"Host": host_header} if host_header else {}),
        }
        # One client per URL: no pooled connection crosses names, as a webhook's.
        async with (
            _http.new_client(follow_redirects=False, verify=webhooks.tls(), trust_env=False) as c,
            c.stream(
                "GET",
                target,
                headers=headers,
                timeout=timeout_s,
                extensions={"sni_hostname": sni} if sni else {},
            ) as resp,
        ):
            if resp.status_code >= 500 or resp.status_code in (408, 429):
                return Unreachable(f"status {resp.status_code}")
            if resp.status_code != 200:
                return Unusable(f"status {resp.status_code}")  # a redirect is never followed
            if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
                return Unusable("encoding")
            fmt = format_of_media_type(resp.headers.get("content-type", ""))
            if fmt not in _QUOTED_FORMATS:
                return Unusable("media_type")
            charset = _codec(resp.charset_encoding)
            body = bytearray()
            async for chunk in resp.aiter_raw():
                body += chunk
                if len(body) >= cap:
                    break
    except Exception as e:  # noqa: BLE001 — one unreachable link must not fail the item write
        return Unreachable(f"error: {type(e).__name__}")
    return Page(utc_now().replace(microsecond=0), bytes(body[:cap]), fmt, charset)


async def _quoted(page: Page, cfg: UnfurlConfig, until: float) -> Fetched | Unusable:
    """The text `page` quotes, cut to `cfg.max_chars`: a text or Markdown page decoded by
    its charset (UTF-8 by default), an HTML page as the extractor reads it by `until` (a
    `monotonic()` time, the end of the item's timeout), without the passages it hides.
    Unusable for an empty page, or one the extractor cannot read, by then or at all, which
    neither the host's breaker nor the turn's budget is charged for: the host answered."""
    try:
        if page.fmt == "html":
            async with asyncio.timeout(until - monotonic()):
                artifact = await extractors.extract(
                    page.body, name="page.html", media_type="text/html"
                )
            rendered = convert.artifact_markdown(artifact)
            text = hidden_text.without_hidden(rendered.content, rendered.spans)[0]
        else:
            text = page.body.decode(page.charset, errors="replace")
    except Exception as e:  # noqa: BLE001 — a page the extractor cannot read, in time or at all, must not fail the item write
        return Unusable(f"extract: {type(e).__name__}")
    text = clean_text(text, cfg.max_chars)
    return Fetched(page.at, text) if text else Unusable("empty")


def _codec(charset: str | None) -> str:
    """The codec of the charset a Content-Type names (`Response.charset_encoding`), when
    Python knows it; else UTF-8."""
    if charset:
        try:
            return codecs.lookup(charset).name
        except LookupError:
            pass
    return "utf-8"
