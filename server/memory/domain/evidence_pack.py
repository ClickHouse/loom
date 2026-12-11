"""Evidence packing for bounded agent context.

Retrieval returns candidates; agents need compact evidence. This module groups
hits by source, deduplicates citations, preserves source diversity, and renders
bounded bullets for context.pack and future search/evidence surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from server.memory.domain import code_change, session_change
from server.memory.domain.context_layout import (
    DISPUTE_READ,
    DISPUTE_UNSHOWN,
    escape_data,
    label_part,
    one_item,
)
from server.memory.domain.cut_mark import cut_mark
from server.memory.domain.use_guidance import UseGuidance


@dataclass(frozen=True)
class OtherDefinitions:
    """The other claims of one disputed definition, as the list that prints it reads its
    dispute object."""

    citations: tuple[str, ...]  # of the claims the object lists
    # The object's `incomplete` (`DefinitionDisputeDetail.incomplete`).
    incomplete: bool = False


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
    # The citation of the item this one is printed directly after: another claim of a
    # disputed definition, printed under that definition's line. "" for an item that is
    # ordered by its own score.
    follows: str = ""
    # For a disputed definition, the other claims of its own dispute object: of the
    # items that share a citation, the one printed speaks for its own. None otherwise.
    others: OtherDefinitions | None = None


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
    """`items` as `pack_evidence` prints a line for each of them inside `char_budget`.
    Every text loses the space it ends with. A line then longer than its share of the
    budget (`_shares`) has its text cut and ends with the mark that names its call of
    `calls`, the one that reads its whole record, or with the bare mark where that call
    is "" or its mark leaves the share no text: the label names the record. A line inside
    its share gains no mark. An item whose share holds no text beside its label and the
    bare mark has an empty text, which `pack_evidence` leaves out."""
    # A line break that ends a line prints nothing (`one_item`), so the texts are
    # measured without the space they end with.
    items = [replace(item, text=item.text.rstrip()) for item in items]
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


def _in_print_order(
    items: list[EvidenceItem], max_per_group: int
) -> tuple[list[EvidenceItem], dict[str, list[EvidenceItem]]]:
    """The items ordered by their own score, one a citation, each group's first
    `max_per_group` ahead of the rest; and, by the citation they follow, the items
    printed after another's line (`EvidenceItem.follows`), one a citation too."""
    deduped: list[EvidenceItem] = []
    seen_citations: set[str] = set()
    for item in sorted(items, key=lambda i: -float(i.score or 0.0)):
        citation = item.citation.strip()
        text = item.text.strip()
        if item.follows or not citation or not text or citation in seen_citations:
            continue
        seen_citations.add(citation)
        deduped.append(item)
    followers: dict[str, list[EvidenceItem]] = {}
    for item in items:
        if item.follows and item.text.strip() and item.citation not in seen_citations:
            seen_citations.add(item.citation)
            followers.setdefault(item.follows, []).append(item)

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
    return primary + overflow, followers


@dataclass
class _Lines:
    """The lines of one list as they are fitted inside its budget."""

    char_budget: int
    lines: list[str] = field(default_factory=list)
    kept: list[EvidenceItem] = field(default_factory=list)
    served: list[str] = field(default_factory=list)  # the code state of each kept line
    changed: bool = False  # a kept line is of a memory of code before its session's change
    printed: set[str] = field(default_factory=set)

    def unshown(self, kept: list[EvidenceItem], printed: set[str]) -> list[bool]:
        """For each of `kept`, whether it is a disputed definition whose other claims
        the list does not show whole: one its dispute object lists is not in `printed`,
        or the object is incomplete."""
        owed: list[bool] = []
        for item in kept:
            other = None if item.follows else item.others
            owed.append(
                other is not None and (other.incomplete or not printed.issuperset(other.citations))
            )
        return owed

    def add(self, item: EvidenceItem, line: str) -> bool:
        """Keep `line` when it fits with the sentences the list then opens with and the
        room of each `DISPUTE_UNSHOWN` the list would then owe. The list is measured as
        its section stores it (`escape_data`): a `<` or `>` in a text or a label is
        three characters longer there."""
        said = _opening([*self.served, _state(item)], self.changed or bool(item.changed_in))
        owed = sum(self.unshown([*self.kept, item], self.printed | {item.citation}))
        stored = escape_data("\n".join([*said, *self.lines, line]))
        size = len(stored) + owed * len(DISPUTE_UNSHOWN)
        if size > self.char_budget:
            return False
        self.lines.append(line)
        self.served.append(_state(item))
        self.changed = self.changed or bool(item.changed_in)
        self.kept.append(item)
        self.printed.add(item.citation)
        return True

    def rendered(self) -> str:
        marked = [
            line + (DISPUTE_UNSHOWN if unshown else "")
            for line, unshown in zip(self.lines, self.unshown(self.kept, self.printed), strict=True)
        ]
        return "\n".join([*_opening(self.served, self.changed), *marked])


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
    (`session_change.NOTE`), both inside the budget. The budget is of the list as its
    section stores it, with `<` and `>` escaped (`escape_data`); `rendered` is not
    escaped.

    An item that `follows` another is outside the sort and the group cap: it is printed
    directly after that item's line when that line was kept, inside the budget, and one
    that does not fit is skipped without ending the list. The first one printed ends
    with `DISPUTE_READ`. A kept definition that carries its other claims
    (`EvidenceItem.others`) ends with `DISPUTE_UNSHOWN` when one of them is not printed
    or its dispute object is incomplete, and the room of that note is counted from when
    its line is fitted.
    """

    if char_budget <= 0 or not items:
        return PackedEvidence("", [], 0, False, [])
    ordered, followers = _in_print_order(items, max_per_group)
    fitted = _Lines(char_budget)
    groups: list[str] = []
    truncated = False
    read_named = False  # a following item carries `DISPUTE_READ`
    for item in ordered:
        group = item.group or item.source or "fact"
        if not fitted.add(item, _line(item)):
            truncated = True
            break
        if group not in groups:
            groups.append(group)
        for other in followers.get(item.citation, ()):
            if fitted.add(other, _line(other) + ("" if read_named else DISPUTE_READ)):
                read_named = True
            else:
                truncated = True

    rendered, trim_truncated = _trim(fitted.rendered(), char_budget)
    return PackedEvidence(
        rendered=rendered,
        citations=[item.citation for item in fitted.kept],
        source_count=len(fitted.kept),
        truncated=truncated or trim_truncated,
        groups=groups,
        kept=fitted.kept,
    )
