"""The document write path's secret screen (`server/knowledge/domain/screen.py`) with
what it reads: the policy that applies, the decisions a person took on the document's
held values, the deployment's hold key and whether every replica reads the screen's
hidden reasons (docs/features/knowledge.md#secret-screening).

Every document write screens its text before it is judged, chunked or embedded: a
single write (`writes.prepare_text`), a bulk write's entries, an upload's extracted
artifact (`ingest_run`), and through them a sync, a source worker's put, an archive
import and a repository's documents.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final

from server.auth.machines import ROLLOUT_INCOMPLETE
from server.core import governance_journal, instances, sealed_keys
from server.core.caller_regex import compile_caller_regex
from server.core.diagnostics import log_apart
from server.core.errors import OverloadedError, SecretRefusedError
from server.core.hashing import as_valid_unicode
from server.core.label_scope import LabelScope
from server.core.naming import target_of
from server.core.sealed_keys import SealedKey
from server.core.secrets_at_rest import seal
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.extract.artifact import Artifact, Block, Table
from server.knowledge.domain.hidden_text import HiddenMarks, HiddenSpan
from server.knowledge.domain.source_controls import SCREEN_MIGRATION, Controls, ControlsUnreadable
from server.knowledge.store import held_items
from server.knowledge.store import sources as sources_store
from server.memory.app.labels import unserved_apart
from server.memory.domain.lineage import source_name_of
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)
# A failed retirement of a hidden document's held rows, the whole line where the request's
# diagnostics withhold lines: no error, whose type can tell what the rows are.
_RETIREMENT_FAILED = "screen: the held rows of a document a write replaced stay until its purge"

HELD_SPAN_PURPOSE: Final = "knowledge.held_span"
HOLD_KEY: Final = SealedKey("knowledge.hold_key", "loom.knowledge_hold_key")
# not a setting: an allow pattern's RE2 program, run on every write of its source
ALLOW_PATTERN_MAX_MEM = 1 << 20

# An internal rewrite's policy, by (org, namespace, source name): a rechunk or an erasure
# reads a source's controls and compiles its allow patterns once, not once per document.
_owner_policies: TtlCache[tuple[str, str, str], ScreenPolicy] = TtlCache(
    30, name="knowledge.owner_screen_policy"
)
_hold_key: bytes | None = None
_hold_key_lock = asyncio.Lock()


@dataclass(frozen=True)
class ScreenPolicy:
    """What applies to one write: the policy, the compiled allow patterns, and the source
    the write is of ('' for a direct write)."""

    policy: screen.Policy
    allow: tuple[Any, ...] = ()
    source_name: str = ""


@dataclass(slots=True)
class Counts:
    """What the screen did over one sync turn: values masked and held in the documents
    it stored (`after_stored`), and documents a refuse policy kept out."""

    masked: int = 0
    held: int = 0
    refused: int = 0


_counts: ContextVar[Counts | None] = ContextVar("screen_counts", default=None)
_turn_policy: ContextVar[ScreenPolicy | None] = ContextVar("screen_turn_policy", default=None)


@contextlib.contextmanager
def sync_turn(policy: ScreenPolicy) -> Iterator[Counts]:
    """A sync turn's screening: `policy` for every write in the block (`turn_policy`), and
    what every screen there does, counted."""
    counts = Counts()
    counted, chosen = _counts.set(counts), _turn_policy.set(policy)
    try:
        yield counts
    finally:
        _turn_policy.reset(chosen)
        _counts.reset(counted)


def turn_policy() -> ScreenPolicy | None:
    """The policy of the sync turn the caller runs in; None outside one."""
    return _turn_policy.get()


@dataclass(frozen=True)
class Screened:
    """One write's text as the screen leaves it: what is stored, and how to carry the
    received text's hidden passages and turn map onto it."""

    content: str
    title: str
    description: str
    edits: screen.Edits
    # The screen's hidden spans of `content`: comments, hidden elements, held placeholders.
    spans: tuple[HiddenSpan, ...]
    held: tuple[screen.SecretSpan, ...]
    held_places: tuple[tuple[int, int], ...]
    sealed: tuple[str, ...]  # each held value sealed, aligned with `held`
    # Values masked, each link that lost a credential's signature counted as one.
    masked: int
    tag_runs: int
    # The text was masked, held or lost a link's signature: the original's bytes still
    # hold what the text no longer does, so the revision stores none.
    drop_original: bool
    source_name: str = ""

    def remapped(self, hidden: HiddenMarks | None) -> HiddenMarks | None:
        """The received text's hidden passages (an extraction's) on `content`."""
        if hidden is None or not self.edits.items:
            return hidden
        return HiddenMarks(self.edits.spans(hidden.spans, self.content), hidden.checked)

    def turn_map(self, tm: TurnMap | None) -> TurnMap | None:
        return self.edits.turn_map(tm) if tm is not None else None


def combined(
    base: HiddenMarks | None, spans: Sequence[HiddenSpan], content: str
) -> HiddenMarks | None:
    """The marks a write of `content` stores: `base` (an extraction's, or the head's for
    the same text) without the screen's reasons, which each write computes again, and the
    screen's `spans`, merged where they overlap."""
    stripped = hidden_text.without_screen(base)
    kept = stripped.spans if stripped is not None else ()
    if base is not None and len(kept) == len(base.spans) and not spans:
        return base
    merged = hidden_text.merged(content, [*kept, *spans])
    if not merged and base is None:
        return None
    return HiddenMarks(merged, checked=bool(base and base.checked))


def policy_for(controls: Controls | None, *, source_name: str = "") -> ScreenPolicy:
    """The source's policy, else `knowledge_secret_policy_default`, with its allow
    patterns compiled under RE2's memory bound (linear time on every write)."""
    chosen = (
        controls.secret_policy if controls else ""
    ) or settings.knowledge_secret_policy_default
    patterns = controls.secret_allow_patterns if controls else ()
    allow = tuple(
        compile_caller_regex(p, match_only=True, max_mem=ALLOW_PATTERN_MAX_MEM) for p in patterns
    )
    return ScreenPolicy(chosen, allow, source_name)  # type: ignore[arg-type]


def masking_policy(pol: ScreenPolicy) -> ScreenPolicy:
    """`pol`, where `refuse` masks instead: for text whose writer did not author all of it
    (a stored document's rewrite, the pages a source's write quoted after an item)."""
    return replace(pol, policy="redact") if pol.policy == "refuse" else pol


def quoted(whole: Screened, own: Screened) -> Screened:
    """`whole`, the screen of an item's text with the pages a source's write quoted after
    it, whose original is dropped only when `own`, the screen of the item's own text,
    drops it: the original's bytes hold the item alone, so a value masked, held or
    unsigned in a page drops nothing."""
    return replace(whole, drop_original=own.drop_original)


async def owner_policy(org: str, namespace: str, tags: Sequence[str]) -> ScreenPolicy:
    """The policy an internal rewrite of a stored document screens under (a speaker
    erasure's, a rechunk's, an instance import's): that of the source its `source:<name>`
    tag names, its allow patterns kept, else the deployment default; resolved once per
    source for `_owner_policies`' 30 s, so a run over many documents reads it once. `refuse`
    masks instead: a rewrite moves or cuts text the deployment already stores, and an
    erasure that stored nothing would leave the words it removes. Controls that cannot be
    read leave the default, which lets no value through that an allow pattern would have.
    A document stored in a derived shadow screens under its target's source: no source
    is registered under a shadow's name."""
    # Imported here: the source controls build on the source ops, which screen.
    from server.knowledge.app import source_controls

    name, target = source_name_of(tags), target_of(namespace)
    key = (org, target, name)
    pol = _owner_policies.get(key, MISS)
    if pol is MISS:
        src = await sources_store.get_source(org, target, name) if name else None
        controls = None
        if src is not None:
            with contextlib.suppress(ControlsUnreadable):
                controls = await source_controls.controls_of(src)
        pol = masking_policy(policy_for(controls, source_name=src.name if src is not None else ""))
        _owner_policies.put(key, pol)
    return pol


async def screen_open() -> bool:
    """True once every live replica runs `SCREEN_MIGRATION` (`instances.fleet_at_cached`);
    False while the fleet cannot be read, which the next call reads again."""
    return await instances.fleet_at_cached(SCREEN_MIGRATION)


async def require_open() -> None:
    """Refuse a write of the screen's settings, and a list of held values, until every
    live replica screens."""
    if not await screen_open():
        raise OverloadedError(ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete")


async def hold_key() -> bytes:
    """The deployment's hold key, read once per process. With no row, one key is drawn
    under the key's cluster lease, the table read again inside it, so every replica keys
    with the same one. A row that does not open refuses the write (503, retried): a value
    is never keyed under another key."""
    global _hold_key
    if _hold_key is not None:
        return _hold_key
    async with _hold_key_lock:
        if _hold_key is None:
            try:
                _hold_key = await sealed_keys.load_or_draw(HOLD_KEY, wait_s=30)
            except sealed_keys.KeyUnopened:
                raise OverloadedError(
                    "the documents' hold key cannot be opened; check the sealing secret",
                    retry_after_s=60,
                ) from None
    return _hold_key


async def screen_text(
    *,
    org: str,
    namespace: str,
    source_uri: str,
    content: str,
    title: str,
    description: str,
    policy: ScreenPolicy | None = None,
    scope: LabelScope | None = None,
) -> Screened:
    """The write's text screened under `policy` (the deployment default when None): its
    title and description masked, never held (they are not chunked). The document's
    decisions and the hold key are read only when the detector finds a value; `scope`: the
    label scope the write decides over the document at the address with, whose rows alone
    decide (`_screened`; None, a write that decides over it as read, reads every row). A
    detector failure holds the whole text once every replica reads held spans, and before
    that refuses it with a retry (`_unscreened`): nothing is stored unscreened. A refuse
    policy that meets a value raises SecretRefusedError."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    (r,), (title, description) = await _screened(
        org, namespace, [_Text(source_uri, content)], pol, open_, scope, (title, description)
    )
    _refuse(r)
    return replace(_result(r, content, pol), title=title, description=description)


async def screen_texts(
    org: str,
    namespace: str,
    texts: Sequence[tuple[str, str, str, str]],
    policy: ScreenPolicy | None = None,
    scope: LabelScope | None = None,
) -> list[Screened]:
    """Each document of a bulk write screened as `screen_text` screens one, each a
    (source_uri, content, title, description): the detector run over all of them off
    the event loop at once, and the decisions of every document it found a value in read
    in one statement, under `scope` as `screen_text` reads them. A refuse policy that
    meets a value refuses the whole call (SecretRefusedError naming the entry)."""
    screens: list[Screened] = []
    for each in await screen_each(org, namespace, texts, policy, scope):
        if isinstance(each, SecretRefusedError):
            raise each
        screens.append(each)
    return screens


async def screen_each(
    org: str,
    namespace: str,
    texts: Sequence[tuple[str, str, str, str]],
    policy: ScreenPolicy | None = None,
    scope: LabelScope | None = None,
    *,
    stop: bool = True,
) -> list[Screened | SecretRefusedError]:
    """`screen_texts` for a source worker's batch: each text's screen, or, for a text a
    refuse policy meets a value in, its refusal (naming the entry), counted. With `stop`
    the list ends at the first refusal, and the batch writes the documents before it;
    without, every text is answered, each refused one by its own refusal, and the others
    screened as they would be alone."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    found, heads = await _screened(
        org,
        namespace,
        [_Text(uri, content) for uri, content, _, _ in texts],
        pol,
        open_,
        scope,
        [head for _, _, title, description in texts for head in (title, description)],
    )
    out: list[Screened | SecretRefusedError] = []
    for i, (r, (_, content, _, _)) in enumerate(zip(found, texts, strict=True)):
        try:
            _refuse(r, entry=i)
        except SecretRefusedError as refused:
            out.append(refused)
            if stop:
                break
            continue
        out.append(
            replace(_result(r, content, pol), title=heads[2 * i], description=heads[2 * i + 1])
        )
    return out


@dataclass(frozen=True)
class _Text:
    """One text of a document to screen: its document, its format, and whether a value
    found in it may be held (a heading's or a table cell's is masked: neither has a
    hidden form)."""

    source_uri: str
    text: str
    fmt: str = ""
    holds: bool = True


async def _screened(
    org: str,
    namespace: str,
    texts: Sequence[_Text],
    pol: ScreenPolicy,
    open_: bool,
    scope: LabelScope | None,
    heads: Sequence[str] = (),
) -> tuple[list[screen.ScreenResult], list[str]]:
    """Each text screened off the event loop, and each of `heads` (a title, a description,
    a heading in a section path) masked in the same thread call (`masked`); the decisions
    of the documents the detector found a value in read in one statement, those of the
    held rows `scope`, the label scope the write decides over the document at the address
    with, admits (`held_items.decisions_for`; every row with none), and the hold key once,
    only when it found a value or failed. So a decision on a document at the same address
    the writer cannot read (another label's in the derived shadow, or one that carries a
    removal the writer lacks), or on one no row can say the writer reads, is none, and
    the answer, the stored text and the screen's statements are those of an address that
    holds none. A detector failure holds that text (`screen.held_on_error`); a read of
    the decisions or the key that fails raises as it is."""
    found, masked_heads = await asyncio.to_thread(
        _detect_all, [t.text for t in texts], heads, pol.allow
    )
    decisions: Mapping[str, screen.Decisions] = {}
    key = b""
    if any(f is None or f.spans for f in found):
        if any(f is None for f in found) and not open_:
            raise _unscreened()
        key = await hold_key()
        if uris := {t.source_uri for t, f in zip(texts, found, strict=True) if f and f.spans}:
            decisions = await held_items.decisions_for(org, namespace, sorted(uris), scope=scope)
    documents = [screen.document_key(org, namespace, t.source_uri) for t in texts]
    out = await asyncio.to_thread(_screen_all, found, texts, documents, pol, decisions, open_, key)
    if any(r is None for r in out):
        raise _unscreened()
    return [r for r in out if r is not None], masked_heads


def _detect_all(
    texts: Sequence[str], heads: Sequence[str], allow: Sequence[Any]
) -> tuple[list[screen.Detected | None], list[str]]:
    out: list[screen.Detected | None] = []
    for text in texts:
        try:
            out.append(screen.detect(text))
        except Exception as e:  # noqa: BLE001 — a detector failure holds the text, never passes it
            _failed(e)
            out.append(None)
    return out, [masked(h, allow) for h in heads]


def _screen_all(
    found: Sequence[screen.Detected | None],
    texts: Sequence[_Text],
    documents: Sequence[str],
    pol: ScreenPolicy,
    decisions: Mapping[str, screen.Decisions],
    open_: bool,
    key: bytes,
) -> list[screen.ScreenResult | None]:
    """Each text screened, its held values referenced in its document (`documents`,
    aligned); one the detector failed on held whole, or None before the screen's gate
    (the caller refuses)."""
    out: list[screen.ScreenResult | None] = []
    for f, t, document in zip(found, texts, documents, strict=True):
        try:
            if f is not None:
                out.append(
                    screen.screened(
                        f,
                        policy=pol.policy,
                        allow=pol.allow,
                        decisions=decisions.get(t.source_uri),
                        hidden_reasons=open_ and t.holds,
                        fmt=t.fmt,
                        hold_key=key,
                        document=document,
                    )
                )
                continue
        except Exception as e:  # noqa: BLE001 — a detector failure holds the text, never passes it
            _failed(e)
        out.append(
            screen.held_on_error(t.text, hidden_reasons=True, hold_key=key, document=document)
            if open_
            else None
        )
    return out


def _failed(e: Exception) -> None:
    log.warning("screen: the detector failed (%s); the text is held", type(e).__name__)
    metrics.record_secrets("detector_error")


def _unscreened() -> OverloadedError:
    """The refusal of a text the detector failed on while a live replica cannot read a held
    span: 503, retried, and once every replica can, the retry holds the text."""
    return OverloadedError(
        "this text could not be screened; retry it once every replica runs this build",
        retry_after_s=30,
        reason="screen_failed",
    )


def _refuse(r: screen.ScreenResult, *, entry: int | None = None) -> None:
    """SecretRefusedError, counted, when the refuse policy met a value in `r` (`entry`:
    the bulk write's entry it is)."""
    if r.refused:
        metrics.record_secrets("refused")
        if (counts := _counts.get()) is not None:
            counts.refused += 1
        raise SecretRefusedError(kinds=r.refused, entry=entry)


def _record(screens: Sequence[Screened]) -> None:
    """The values the screens of stored writes masked and held, counted."""
    n_masked = sum(s.masked for s in screens)
    n_held = sum(len(s.held) for s in screens)
    metrics.record_secrets("masked", n_masked)
    metrics.record_secrets("held", n_held)
    if (counts := _counts.get()) is not None:
        counts.masked += n_masked
        counts.held += n_held


def _result(r: screen.ScreenResult, content: str, pol: ScreenPolicy) -> Screened:
    """`r`, the screen of `content` that no policy refused, as a write stores it: each
    held value sealed."""
    return Screened(
        content=r.text,
        title="",
        description="",
        edits=r.edits,
        spans=r.hidden_spans,
        held=r.held,
        held_places=r.held_places,
        sealed=tuple(
            seal(HELD_SPAN_PURPOSE, as_valid_unicode(content[s.start : s.end])) for s in r.held
        ),
        masked=len(r.masked) + r.links_unsigned,
        tag_runs=r.tag_runs_removed,
        drop_original=bool(r.masked or r.held or r.links_unsigned),
        source_name=pol.source_name,
    )


async def held_rows(
    s: Screened | None,
    *,
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
    author: Mapping[str, str],
    actor: str,
    at: datetime,
    label: Mapping[str, Any],
    scope: LabelScope | None,
    carried: bool = True,
) -> list[dict[str, Any]]:
    """The held rows a write's stored text describes at `revision`, inserted before its
    row lands: each value this screen held, sealed, and each value an earlier write held
    whose placeholder the text keeps (a speaker erasure's or a rechunk's text, a draft's
    publish), read and placed again, its preview cut from this text: a row `scope`, the
    label scope the write decides over the document at the address with, reads
    (`held_items.held_by_ref`; every row with none, so a rewrite with no caller carries
    each), and a placeholder of any other is text. `chunk_of`: the chunk that holds a
    place. Every row takes `label`, the label of the version the write stores
    (`held_items.label_of` its row), whose readers alone read its decisions. Not
    `carried`, for a write over a document its writer is not served: the rows are read as
    at an address that holds none, and none of them is placed again, so neither the
    sealed value of a text its writer never read nor who held it carries into the new
    document."""
    if s is None:
        return []
    rows = held_items.held_rows(
        s.held,
        s.held_places,
        s.sealed,
        text=s.content,
        org=org,
        namespace=namespace,
        source_uri=source_uri,
        revision=revision,
        chunk_of=chunk_of,
        author=author,
        actor=actor,
        source_name=s.source_name,
        at=at,
        label=label,
    )
    places = screen.placeholders(s.content)
    for sp in s.held:
        places.pop(sp.ref, None)
    if places:
        kept = await held_items.held_by_ref(org, namespace, source_uri, places, scope=scope)
        if carried:
            rows += held_items.placed_again(
                kept, places, text=s.content, revision=revision, chunk_of=chunk_of, label=label
            )
    return rows


async def after_stored(
    org: str, namespace: str, stored: Mapping[str, tuple[Screened | None, Any]]
) -> None:
    """What follows the writes' rows once they are in, by source_uri (the screen of each
    write's text and the head it replaced, or None): the values the screens masked and
    held counted (`loom.knowledge.secrets`, and the sync turn's `Counts`), so a write
    settled unchanged or held as a draft counts none, and the held rows of the values a
    text no longer holds retired (`retire_dropped`). Never raises: the rows a failed
    retirement leaves are the document's purge's."""
    _record([s for s, _ in stored.values() if s is not None])
    try:
        await retire_dropped(org, namespace, stored)
    except Exception as e:  # noqa: BLE001 — a published row's effects must run
        log.warning(
            "screen: the held rows of values a write dropped stay until its document's purge: %s",
            type(e).__name__,
        )


async def retire_dropped(
    org: str, namespace: str, dropped: Mapping[str, tuple[Screened | None, Any]]
) -> None:
    """Once the writes' rows are in, by source_uri (the screen of each write's text and
    the head it replaced, or None): the held rows of values a document's text no longer
    holds a placeholder of go, in one statement, for each document whose head held a
    placeholder the new text drops; no statement when none does. A released or purged
    row stays. A replace delete: the new revision supersedes what the old one held. It
    reads no legal hold: a hold covers a document's text, and a held row follows the
    live text."""
    await _retire_absent(
        org,
        namespace,
        {
            uri: (head, tuple(screen.placeholders(s.content)))
            for uri, (s, head) in dropped.items()
            if s is not None
        },
    )


async def _retire_absent(
    org: str, namespace: str, held: Mapping[str, tuple[Any, tuple[str, ...]]]
) -> None:
    """`retire_dropped` of each document's head by source_uri, with the references of the
    values its new text holds a row of."""
    kept: dict[str, tuple[str, ...]] = {}
    for uri, (head, refs) in held.items():
        if head is None or not (before := screen.placeholders(head.content)):
            continue
        if not before.keys() <= set(refs):
            kept[uri] = refs
    if kept:
        with governance_journal.not_journalled("knowledge.reingest"):
            await held_items.retire_absent(org, namespace, kept)


async def retire_unserved(
    org: str, namespace: str, left: Mapping[str, tuple[Screened | None, Any]]
) -> None:
    """Once the writes' rows are in, by source_uri (the screen of each write's text and
    the head it went over, a deleted document at its address that its writer is not
    served): `retire_dropped` of each head with the new text holding only the values its
    own screen held, since none of the head's rows was placed again in it (`held_rows`'
    `carried`), so each of the head's held rows goes but one of a value the screen held
    again, which the write's own row replaced; in one statement, none when no head held
    a placeholder. As private work apart from the request (`labels.unserved_apart`): the
    request's counted statements, spans, metrics, memos, `degraded` notes and the lines
    that carry its request id show nothing of a document its caller cannot read. Never
    raises, as `after_stored`: a failure is logged for the operator from no request
    (`diagnostics.log_apart`), as `_RETIREMENT_FAILED` with the error's type, or that text
    alone where the request's diagnostics withhold lines."""
    held = {
        uri: (head, tuple(span.ref for span in s.held))
        for uri, (s, head) in left.items()
        if s is not None
    }
    if not held:
        return
    try:
        with unserved_apart():
            await _retire_absent(org, namespace, held)
    except Exception as e:  # noqa: BLE001 — a published row's effects must run
        log_apart(
            log, logging.WARNING, _RETIREMENT_FAILED, "%s: %s", _RETIREMENT_FAILED, type(e).__name__
        )


@dataclass(frozen=True)
class HeldWrite:
    """The held rows of one namespace's write (`held_write`), put in before its document
    rows, and the stored rows of the same values they replace: `undo` puts the store back
    for the documents whose rows did not land."""

    rows: Sequence[dict[str, Any]] = ()
    replaced: Sequence[dict[str, Any]] = ()

    async def insert(self) -> None:
        await held_items.insert_held(self.rows)

    async def undo(self, source_uris: Collection[str] | None = None) -> None:
        """The rows of `source_uris` (every document's when None) taken back
        (`held_items.restore`). Logged, never raised: the write's own error answers."""

        def of(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            return [r for r in rows if source_uris is None or r["source_uri"] in source_uris]

        try:
            with governance_journal.not_journalled("knowledge.reingest"):
                await held_items.restore(of(self.rows), of(self.replaced))
        except Exception as e:  # noqa: BLE001 — the write's own error is the answer, not this one
            log.warning(
                "screen: the held rows of a write that did not land stay: %s", type(e).__name__
            )


NO_HELD = HeldWrite()


async def held_write(rows: Sequence[dict[str, Any]]) -> HeldWrite:
    """`rows`, the held rows of one namespace's write, with the stored rows of their values
    they will replace, read before they go in."""
    if not rows:
        return NO_HELD
    replaced = await held_items.stored_rows(
        rows[0]["org"], rows[0]["namespace"], [(r["source_uri"], r["match_hmac"]) for r in rows]
    )
    return HeldWrite(rows, replaced)


def draft_text(s: Screened) -> str:
    """`s.content` as a draft stores it: each value this screen held masked instead. A
    draft keeps no held value: its row would replace the document's own row of the same
    value, and outlive a draft no one publishes."""
    text = s.content
    for span, (start, end) in sorted(
        zip(s.held, s.held_places, strict=True), key=lambda x: x[1], reverse=True
    ):
        text = text[:start] + screen.mask(span.kind) + text[end:]
    return text


def masked(text: str, allow: Sequence[Any] = ()) -> str:
    """A title, a description, a heading of a section path, or a table's cell or column
    name with every value masked but one an `allow` pattern (the source's, compiled)
    matches whole; it has no hidden form, so is never held, and a mask keys no value."""
    if not text:
        return text
    try:
        return screen.scan(
            text, policy="redact", allow=allow, hidden_reasons=False, hold_key=None
        ).text
    except Exception as e:  # noqa: BLE001 — a detector failure stores no part of the text
        _failed(e)
        return screen.mask(screen.DETECTOR_ERROR)


async def masked_all(texts: Sequence[str], allow: Sequence[Any] = ()) -> list[str]:
    """`masked` of each of `texts` in one worker-thread call: the detector runs off the
    event loop."""
    return await asyncio.to_thread(lambda: [masked(t, allow) for t in texts])


async def screen_artifact(
    org: str,
    namespace: str,
    source_uri: str,
    artifact: Artifact,
    policy: ScreenPolicy | None = None,
) -> tuple[Artifact, ArtifactScreen]:
    """An extracted artifact screened block by block before it is rendered: a block
    whose value is held holds the placeholder and is marked `secret_held`, so its chunk
    is cut apart, hidden and left unembedded; a block that holds a comment or a hidden
    element is marked with it (`_block_mark`). A heading's values, each heading of a
    block's section path (which every chunk cut from the block carries into its context,
    its metadata and its embedding) and a table's column names and cells (the source of
    its typed datasets) are masked, never held: none has a hidden form. A refusal raises
    SecretRefusedError."""
    open_ = await screen_open()
    pol = policy or policy_for(None)
    texts = [
        _Text(source_uri, b.text, "code:" if b.type == "code" else "", holds=b.type != "heading")
        for b in artifact.blocks
    ]
    paths = sorted({h for b in artifact.blocks for h in b.section_path})
    results, masked_paths = await _screened(org, namespace, texts, pol, open_, None, paths)
    for r in results:
        _refuse(r)
    path_of = dict(zip(paths, masked_paths, strict=True))
    out = ArtifactScreen(source_name=pol.source_name)
    blocks: list[Block] = []
    for b, r in zip(artifact.blocks, results, strict=True):
        s = _result(r, b.text, pol)
        mark = _block_mark(s, b) if open_ else None
        attrs = {**b.attrs, "hidden_text": mark} if mark else b.attrs
        path = tuple(path_of[h] for h in b.section_path)
        changed = s.content != b.text or mark or path != b.section_path
        blocks.append(replace(b, text=s.content, attrs=attrs, section_path=path) if changed else b)
        out.add(b.id, s)
    tables = await asyncio.to_thread(
        lambda: tuple(_masked_table(t, pol.allow) for t in artifact.tables)
    )
    out.drop_original = out.drop_original or tables != artifact.tables or masked_paths != paths
    return replace(artifact, blocks=tuple(blocks), tables=tables), out


@dataclass
class ArtifactScreen:
    """What screening an artifact did, for the publish: the blocks whose values were
    held, by id, and what the text alone no longer holds."""

    held: dict[str, Screened] = field(default_factory=dict)
    masked: int = 0
    tag_runs: int = 0
    drop_original: bool = False
    source_name: str = ""

    def add(self, block_id: str, s: Screened) -> None:
        self.masked += s.masked
        self.tag_runs += s.tag_runs
        self.drop_original = self.drop_original or s.drop_original
        if s.held:
            self.held[block_id] = s

    def joined(self, content: str, starts: Mapping[str, int]) -> Screened:
        """The artifact's screen as one text's: `content` its rendered text, in which
        each block starts at `starts` (by id, `hidden_text.Rendered.starts`); each held
        value's place in it. Its hidden spans are the blocks' marks, which the render
        makes."""
        held: list[screen.SecretSpan] = []
        places: list[tuple[int, int]] = []
        sealed: list[str] = []
        for block_id, s in self.held.items():
            at = starts[block_id]
            held += s.held
            places += [(a + at, b + at) for a, b in s.held_places]
            sealed += s.sealed
        return Screened(
            content=content,
            title="",
            description="",
            edits=screen.NO_EDITS,
            spans=(),
            held=tuple(held),
            held_places=tuple(places),
            sealed=tuple(sealed),
            masked=self.masked,
            tag_runs=self.tag_runs,
            drop_original=self.drop_original,
            source_name=self.source_name,
        )


def _block_mark(s: Screened, b: Block) -> dict[str, str] | None:
    """The `hidden_text` mark a screened block takes: a held value's, else that of the
    first comment or hidden element it holds, in part or whole. A block is served or left
    out whole, as its chunk is, so a paragraph with a comment inside is left out of agent
    reads as the same text written through `knowledge.upsert` hides the comment. An
    extractor's own mark is kept, and a heading takes none (it has no hidden form)."""
    held = next((sp for sp in s.spans if sp.reason == hidden_text.HELD), None)
    if held is not None:
        return {"reason": hidden_text.HELD, "place": held.place}
    if "hidden_text" in b.attrs or b.type == "heading" or not s.spans:
        return None
    return {"reason": s.spans[0].reason, "place": s.spans[0].place}


def _masked_table(t: Table, allow: Sequence[Any]) -> Table:
    """`t` with each column name and each text cell masked; `t` itself when none changes."""
    columns = tuple(replace(c, name=masked(c.name, allow)) for c in t.columns)
    rows = tuple(
        tuple(masked(c, allow) if isinstance(c, str) else c for c in row) for row in t.rows
    )
    if columns == t.columns and rows == t.rows:
        return t
    return replace(t, columns=columns, rows=rows)


__all__ = [
    "HELD_SPAN_PURPOSE",
    "HOLD_KEY",
    "NO_HELD",
    "ArtifactScreen",
    "Counts",
    "HeldWrite",
    "ScreenPolicy",
    "Screened",
    "after_stored",
    "combined",
    "draft_text",
    "held_rows",
    "held_write",
    "hold_key",
    "masked",
    "masked_all",
    "owner_policy",
    "policy_for",
    "require_open",
    "retire_dropped",
    "screen_artifact",
    "screen_each",
    "screen_open",
    "screen_text",
    "screen_texts",
    "sync_turn",
    "turn_policy",
]
