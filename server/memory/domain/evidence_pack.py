"""Evidence packing for bounded agent context.

Retrieval returns candidates; agents need compact evidence. This module groups
hits by source, deduplicates citations, preserves source diversity, and renders
bounded bullets for context.pack and future search/evidence surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from server.memory.domain import code_change, session_change
from server.memory.domain.context_layout import label_part, one_item
from server.memory.domain.cut_mark import cut_mark
from server.memory.domain.use_guidance import UseGuidance


@dataclass(frozen=True)
class EvidenceItem:
    citation: str
    text: str
    # The kind of hit (` source=…` on the line); a plain `fact` prints none.
    source: str = "fact"
    group: str = ""
    score: float = 0.0
    temporal_anchor: str = ""
    conflict: bool = False
    # Who wrote it (` by=…` on the line, from author_label); "" where the plane has no
    # writer of its own (knowledge, conversations cite their source instead) and for a
    # memory the caller wrote.
    author: str = ""
    # The keys a digest compressed, so a summary says what it derives from.
    derived_from: tuple[str, ...] = ()
    # The state of a memory that names code, as `<state>@<commit>` when a commit put it
    # there (`code_change.label`); "" for one that names none. The line shows it as
    # ` code_state=…` unless it is `fresh` (`code_change.shown`).
    code_state: str = ""
    use_guidance: UseGuidance | None = None
    # The commit its worst link was anchored at (` rev=…` on a line that shows a state);
    # "" with no link.
    code_rev: str = ""
    # When the text served of a memory that names code was written, for a search hit
    # (` written=<day>` on a line that shows a state).
    code_written: str = ""
    # When a memory that names code was first written, for an item read from its row
    # (` first_written=<day>` on a line that shows a state).
    code_first_written: str = ""
    # For a memory that states code as it was before a change its own session made: the
    # commit that holds that change, or `unknown` (` changed_in=…` on the line,
    # `session_change.changed_in`).
    changed_in: str = ""
    # For a text that is the head of a longer record (a summary served short): the call
    # that reads the whole record (the hit's `next`), which a mark at the line's end names.
    # The citation alone does not name another user's row. "" for a whole text.
    rest_call: str = ""


@dataclass(frozen=True)
class PackedEvidence:
    rendered: str
    citations: list[str]
    source_count: int
    truncated: bool
    groups: list[str] = field(default_factory=list)
    # The item printed for each of `citations`, in their order: of the items that share a
    # citation one is printed.
    kept: list[EvidenceItem] = field(default_factory=list)


def _trim(text: str, char_budget: int) -> tuple[str, bool]:
    if len(text) <= char_budget:
        return text, False
    if char_budget <= 20:
        return text[:char_budget], True
    return text[: char_budget - 16].rstrip() + "\n...[truncated]", True


def _derived(item: EvidenceItem) -> str:
    keys = list(item.derived_from)
    if not keys:
        return ""
    more = f"+{len(keys) - 3}" if len(keys) > 3 else ""
    return f" derived_from={','.join(label_part(k) for k in keys[:3])}{more}"


def _state(item: EvidenceItem) -> str:
    """The code state the item's line shows, without the commit `code_change.label` adds:
    '' for a fresh link (`code_change.shown`)."""
    return code_change.shown(item.code_state.partition("@")[0])


def _line(item: EvidenceItem) -> str:
    """The item's line, `- [<citation><labels>] <text>`. A label is printed only where it
    tells the reader something to act on: the source unless it is a plain fact, and the
    code state with its commit and day unless the link is fresh (`_state`)."""
    marker = " conflict=true" if item.conflict else ""
    date = f" date={item.temporal_anchor[:10]}" if item.temporal_anchor else ""
    code = ""
    if _state(item):
        code = f" code_state={item.code_state}"
        code += f" rev={item.code_rev[:12]}" if item.code_rev else ""
        code += code_change.written_on(item.code_written, item.code_first_written)
    code += session_change.label(item.changed_in)
    source = "" if item.source == "fact" else f" source={item.source}"
    labels = f"{source}{item.author}{_derived(item)}{date}{marker}{code}"
    rest = cut_mark(item.rest_call) if item.rest_call else ""
    return one_item(f"- [{label_part(item.citation)}{labels}] {item.text}{rest}")


def _opening(states: list[str], changed: bool) -> list[str]:
    """The sentences a list opens with: what was compared with code for the `states` it
    serves, and what `changed_in` means when a line carries it."""
    said = [code_change.compared(states), f"{session_change.NOTE}." if changed else ""]
    return [sentence for sentence in said if sentence]


def _shares(needs: list[int], room: int) -> list[int]:
    """`room` split between `needs`, the smallest first: each has what it needs up to an
    even share of what is left, so what a short one leaves is the longer ones'."""
    shares = [0] * len(needs)
    for taken, i in enumerate(sorted(range(len(needs)), key=needs.__getitem__)):
        shares[i] = min(needs[i], room // (len(needs) - taken))
        room -= shares[i]
    return shares


def cut_to_fit(
    items: list[EvidenceItem], calls: list[str], *, char_budget: int
) -> list[EvidenceItem]:
    """`items` as `pack_evidence` prints a line for each of them inside `char_budget`. A
    line longer than its share of the budget (`_shares`) has its text cut and ends with
    the mark that names its call of `calls`, the one that reads its whole record, or
    with the bare mark where that call is "" or its mark leaves the share no text: the
    label names the record. A line that fits without the space its text ends with loses
    that space and has no mark. An item whose share holds no text beside its label and
    the bare mark has an empty text, which `pack_evidence` leaves out."""
    said = _opening([_state(item) for item in items], any(item.changed_in for item in items))
    lines = [_line(item) for item in items]
    # Each opening sentence and each line but the last ends with the newline that joins it.
    room = char_budget - sum(len(sentence) + 1 for sentence in said) - max(0, len(items) - 1)
    fitted: list[EvidenceItem] = []
    for item, call, line, share in zip(
        items, calls, lines, _shares([len(line) for line in lines], room), strict=True
    ):
        if len(line) <= share:
            fitted.append(item)
            continue
        # The space a text ends with is given up before any of the text, and is measured
        # with it gone: a line break that ends a line prints nothing (`one_item`).
        item = replace(item, text=item.text.rstrip())
        if len(_line(item)) <= share:
            fitted.append(item)
            continue
        for rest_call in dict.fromkeys([item.rest_call or call, ""]):
            marked = replace(item, rest_call=rest_call)
            # `_line` ends a line with the mark of a call; a cut with no call ends its
            # text with the bare one.
            bare = "" if rest_call else cut_mark("")
            # A character off the text is at least one off the line (`one_item`).
            keep = max(0, len(item.text) - (len(_line(marked)) + len(bare) - share))
            text = item.text[:keep].rstrip()
            if text:
                break
        fitted.append(replace(marked, text=text + bare if text else ""))
    return fitted


def pack_evidence(
    items: list[EvidenceItem],
    *,
    char_budget: int,
    max_per_group: int = 3,
) -> PackedEvidence:
    """Render a bounded, source-diverse evidence list.

    Sorts by score descending, then lets each source group contribute up to
    `max_per_group` items before filling the remaining budget. This prevents
    one verbose transcript or document from crowding out other evidence planes.
    Order stays relevance-descending; the event date rides each line as a label
    (`_line`). When a line it renders shows a code state the list opens with what was
    compared (`code_change.compared`), and when one is of a memory that states code
    as it was before its session's change, with what that label means
    (`session_change.NOTE`), both inside the budget.
    """

    if char_budget <= 0 or not items:
        return PackedEvidence("", [], 0, False, [])

    deduped: list[EvidenceItem] = []
    seen_citations: set[str] = set()
    for item in sorted(items, key=lambda i: -float(i.score or 0.0)):
        citation = item.citation.strip()
        text = item.text.strip()
        if not citation or not text or citation in seen_citations:
            continue
        seen_citations.add(citation)
        deduped.append(item)

    group_counts: dict[str, int] = {}
    primary: list[EvidenceItem] = []
    overflow: list[EvidenceItem] = []
    for item in deduped:
        group = item.group or item.source or "fact"
        count = group_counts.get(group, 0)
        if count < max_per_group:
            primary.append(item)
            group_counts[group] = count + 1
        else:
            overflow.append(item)
    ordered = primary + overflow

    lines: list[str] = []
    kept: list[EvidenceItem] = []
    groups: list[str] = []
    truncated = False
    served: list[str] = []
    changed = False  # a line served is of a memory of code before its session's change
    for item in ordered:
        group = item.group or item.source or "fact"
        line = _line(item)
        # the line fits with the sentences the list then opens with
        said = _opening([*served, _state(item)], changed or bool(item.changed_in))
        if len("\n".join([*said, *lines, line])) > char_budget:
            truncated = True
            break
        lines.append(line)
        served.append(_state(item))
        changed = changed or bool(item.changed_in)
        kept.append(item)
        if group not in groups:
            groups.append(group)
    lines[:0] = _opening(served, changed)

    rendered, trim_truncated = _trim("\n".join(lines), char_budget)
    return PackedEvidence(
        rendered=rendered,
        citations=[item.citation for item in kept],
        source_count=len(kept),
        truncated=truncated or trim_truncated,
        groups=groups,
        kept=kept,
    )
