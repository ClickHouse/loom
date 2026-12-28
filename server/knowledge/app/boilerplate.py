"""Stored copies stripped again after a source profile's strip rules change
(docs/guides/source-profiles.md#boilerplate).

A copy written under other strip rules than the profile's now (`strip_profile`) is one
of two cases. When every rule that removed text from it still runs as it did, the
current rules strip at least what its stored text lacks: it is stripped again from that
text and written through the write path, its stored vectors reused, and its write
derives it. Otherwise a rule that removed text from it is gone or changed: only the
upstream holds that text, so the copy waits for a fetch (`needs_refetch`, which the sync's
listing marks). A copy an earlier build wrote unstripped holds its whole text and is
stripped again like the first. Its description is stripped with it: taken again from the
stripped text when the stored one was taken from the text, as the sync takes one, else
stripped by the same rules. Only a copy the source's sync wrote is stripped again: a
person's write at a synced address keeps the text its writer gave.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from server.core.ch_errors import store_wide
from server.core.error_summary import error_summary
from server.core.errors import LoomServerError
from server.knowledge.app import anchoring, copy_rewrite, dependency_checks, source_profile
from server.knowledge.app.item_links_write import (
    defer_links,
    read_turn_maps,
    sync_wrote,
    written_by_source,
)
from server.knowledge.domain import convert, failures, hidden_text, machine_blocks
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.hidden_text import HiddenMarks
from server.knowledge.domain.source_profile import StoredProfile
from server.knowledge.domain.sources import KnowledgeSource, json_object, mirror_synced
from server.knowledge.store import documents as documents_store
from server.knowledge.store.documents import DocumentRow
from server.workers import pass_context

log = logging.getLogger("loom.knowledge.boilerplate")


@dataclass(slots=True)
class Restrips:
    """What the re-strips of one turn did: the copies written, each derived by its write;
    the copies kept at their stored text, by the reason their write failed
    (`copy_rewrite.refusal`): `checks_required` when a required regression suite holds
    the stripped text, else the write path's refusal or a program's own error's type;
    the copies whose write failed as a later try may pass (`copy_rewrite.passes_later`),
    by that reason, which the turn does not derive and whose records read `pending` for a
    later turn to strip them, set aside for FAILED_RETRY_S when the failure was their
    own; and the copies left as they are: a person's write, one stripped under the
    profile's rules already, one only a fetch makes whole, or one whose stored text the
    rules leave whole. A copy any of them names is not tried again in the turn.
    `texts_read` counts the stored rows read with their text."""

    written: set[str] = field(default_factory=set)
    kept: dict[str, str] = field(default_factory=dict)
    later: dict[str, str] = field(default_factory=dict)
    unchanged: set[str] = field(default_factory=set)
    texts_read: int = 0

    def __contains__(self, uri: object) -> bool:
        return uri in self.written or uri in self.kept or uri in self.later or uri in self.unchanged

    def to_derive(self, uris: Iterable[str]) -> list[str]:
        """`uris` but the copies a re-strip wrote, which their writes derived, and those
        a later turn strips, which wait `pending`."""
        return [u for u in uris if u not in self.written and u not in self.later]


@dataclass(frozen=True, slots=True)
class _Cut:
    """A copy stripped again: its text, its hidden passages on that text, and its
    description."""

    stripped: machine_blocks.Stripped
    hidden: HiddenMarks | None
    description: str


def _visible(text: str, marks: HiddenMarks | None) -> str:
    return hidden_text.without_hidden(text, marks.spans)[0] if marks else text


def _cut(row: DocumentRow, strip: source_profile.Strip) -> _Cut:
    """`row`'s stored text stripped by `strip`, its hidden passages carried onto what is
    left, and its description: taken again from the visible stripped text when the
    stored one is the stored text's (`convert.description_of`, as the sync takes one),
    else the stored one stripped. Pure: run in the restrip's worker thread."""
    cut = strip(row.content)
    if cut.text == row.content:
        return _Cut(cut, None, row.description)
    marks = hidden_text.carried(row, row.content)
    hidden = machine_blocks.remap_marks(marks, cut.removed, cut.text)
    if row.description == convert.description_of(_visible(row.content, marks)):
        description = convert.description_of(_visible(cut.text, hidden))
    else:
        description = strip(row.description).text
    return _Cut(cut, hidden, description)


async def restrip(
    src: KnowledgeSource,
    stored: StoredProfile,
    namespace: str,
    uris: Sequence[str],
    tried: Restrips,
) -> None:
    """Strip again the live copies of `uris` in `namespace` that the source's sync wrote
    and whose stored text a rule of its profile (`stored`) could strip more, each
    written over the version read, which derives it; a copy `tried` names already is
    skipped. Each address joins `tried.written` as its write lands, so the caller counts
    it written when a later write of the call raises. One whose write a later try may
    pass (`copy_rewrite.passes_later`: the embedder, the legal holds or a statement past
    its deadline) joins `tried.later`, with the reason, and is counted deferred with its
    record marked `pending` once the call's writes ran (`item_links_write.defer_links`),
    logged once a call: the caller does not derive it, and the sync's catch-up of any
    source kind strips it at a later turn. Its failure is charged to it, as a background
    pass charges one, unless the dependency it names is confirmed down (`_charged`): a
    charged copy's record counts it failed alone, so the catch-up leaves it for
    FAILED_RETRY_S rather than strip it again at every turn. One whose stripped text the
    write refuses (a required regression suite holds it, the write path refuses it), or
    that a program's own error fails, which the pass records as failed, joins
    `tried.kept`, with the reason: it keeps its stored text, which the caller derives
    with the rest, so its record reads as derived and no later turn strips it again
    before it changes. A failure of the store (`ch_errors.store_wide`) raises. A copy it
    leaves as it is joins `tried.unchanged`; one only a fetch makes whole
    (`needs_refetch`) is the caller's to count. One read of the copies' metadata, and of
    the text of the ones due and the turn maps of the discussions among those it strips
    again; none while the profile strips nothing. A write raced by another leaves its
    copy to the caller. A stopped pass or a lost lease writes no further copy
    (`PassStopped`)."""
    strip = source_profile.strip_of(stored, source=src.source_id)
    uris = [u for u in uris if u not in tried]
    if not uris or strip is None:
        return
    entries = profiles.strip_entries(stored.profile)
    heads = await documents_store.head_columns(
        src.org, namespace, uris, ("metadata", "actor", "tags"), deleted=False
    )
    due: list[str] = []
    for uri, head in heads.items():
        metadata = json_object(head.get("metadata") or "")
        if (
            # a person's write keeps the text its writer gave
            sync_wrote(str(head.get("actor") or ""), uri, head.get("tags") or ())
            and str(metadata.get(profiles.STRIP_PROFILE_KEY) or "") != strip.digest
            and not profiles.needs_refetch(profiles.stripped_by(metadata), entries)
        ):
            due.append(uri)
        else:
            tried.unchanged.add(uri)
    if not due:
        return
    # not served: the stored text is stripped and written again as the sync writes it;
    # only the copies' addresses leave
    rows = [
        r
        for r in await documents_store.get_many_by_uris(src.org, namespace, due)
        # as the heads: a write since their read may be a person's
        if r.superseded_at is None and written_by_source(r)
    ]
    tried.texts_read += len(rows)
    cuts = await anchoring.off_loop(
        sum(len(r.content) for r in rows), lambda: [_cut(r, strip) for r in rows]
    )
    changed: list[tuple[DocumentRow, _Cut]] = []
    for r, c in zip(rows, cuts, strict=True):
        if c.stripped.text == r.content:
            tried.unchanged.add(r.source_uri)
        else:
            changed.append((r, c))
    maps = await read_turn_maps(src.org, [r for r, _ in changed])
    later: list[tuple[DocumentRow, BaseException]] = []
    for row, cut in changed:
        pass_context.check_stop()
        turn_map = maps.get((namespace, row.source_uri, row.revision))
        try:
            landed = await _rewrite(row, cut, strip.digest, turn_map)
        except Exception as e:  # re-raised if the store failed; else the copy waits or is kept
            if store_wide(e):
                raise
            reason = copy_rewrite.refusal(e)
            if copy_rewrite.passes_later(e):
                tried.later[row.source_uri] = reason
                later.append((row, e))
                continue
            own = not isinstance(e, LoomServerError)  # a program's own error, not a refusal
            if own:
                pass_context.note_failure(e, "restrip")
            if not mirror_synced(src):
                why = error_summary(e) if own else reason
                log.warning("a copy of source %s was not stripped again: %s", src.source_id, why)
            tried.kept[row.source_uri] = reason
        else:
            if landed:
                tried.written.add(row.source_uri)
    if later:
        await _defer(src, namespace, later, tried)


async def _defer(
    src: KnowledgeSource,
    namespace: str,
    later: Sequence[tuple[DocumentRow, BaseException]],
    tried: Restrips,
) -> None:
    """Log the copies `later` a later turn strips again, once by their reasons, and mark
    their records `pending` (`defer_links`), each whose failure is its own (`_charged`)
    counted failed alone."""
    if not mirror_synced(src):
        why = ", ".join(sorted({tried.later[r.source_uri] for r, _ in later}))
        log.warning(
            "copies of source %s left to strip again at a later turn: %d (%s)",
            src.source_id,
            len(later),
            why,
        )
    charged = await _charged(src, later)
    await defer_links(src.org, namespace, [r for r, _ in later], charged=charged)


async def _charged(
    src: KnowledgeSource, later: Sequence[tuple[DocumentRow, BaseException]]
) -> set[str]:
    """The addresses of the copies in `later` whose failure is their own, as a background
    pass charges it: one that names no dependency, or names one that answers now, each
    dependency asked once (`dependency_checks.down`). An extractor failure is charged: a
    re-strip asks no extractor service."""
    named = {r.source_uri: failures.dependency_of(e) for r, e in later}
    asked = {d for d in named.values() if d is not None and d != "extractor"}
    down = {d for d in sorted(asked) if await dependency_checks.down(d, src=src)}
    return {uri for uri, d in named.items() if d not in down}


async def _rewrite(row: DocumentRow, cut: _Cut, digest: str, turn_map: TurnMap | None) -> bool:
    """Write a copy's text stripped again, over the version read, as the sync writes it
    (`copy_rewrite.rewrite`): its passages and turns carried onto the stripped text, its
    description stripped, the rules that stripped it before and now named, the matches
    past the bound of this strip alone. Whether it landed: False when another write
    moved its head; raises as the write path raises."""
    s = cut.stripped
    metadata = json_object(row.metadata)
    entries = sorted({*profiles.stripped_by(metadata), *s.stripped_by})
    metadata.pop(profiles.STRIP_CAPPED_KEY, None)
    metadata |= source_profile.strip_metadata(
        machine_blocks.Stripped(s.text, s.removed, tuple(entries), s.capped), digest
    )
    return await copy_rewrite.rewrite(
        row,
        content=s.text,
        description=cut.description,
        metadata=metadata,
        hidden=cut.hidden,
        turn_map=machine_blocks.remap_turns(turn_map, s.removed),
    )
