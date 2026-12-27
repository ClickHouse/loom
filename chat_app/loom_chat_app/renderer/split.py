"""An answer's blocks split into messages the platform takes whole.

`expand` cuts one block into blocks each within one platform block: text at a sentence
end, else at a space, else at the limit; a list between its items first; code only
between lines, each part a complete code block that keeps its language; a table the
platform cannot show as a table becomes code. `parts` packs the blocks into messages,
never splitting one between two, and keeps an answer within `MESSAGES_PER_ANSWER`
messages by leaving out the end of its body, which the omission line states. The tail
(support lines, sources, buttons) is never left out.

Sizes are measured conservatively (`size`): the plain text, plus what an adapter's
markup can add to it, with every escapable character counted as its longest escape. A
block inside a quote or a list is fitted with what its containers add to each of its
lines (`indent`), so each block is fitted once however deep it sits, and measured once
for packing.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Final, NamedTuple

from loom_chat_app.renderer import ir, markdown


@dataclass(frozen=True)
class Limits:
    """What one message of the platform takes."""

    blocks_per_message: int
    chars_per_block: int  # the text of one block
    chars_per_message: int  # this app's budget for the text of one message
    table_rows: int  # the rows of a table shown as a table, its header left out
    table_cols: int
    table_chars_per_message: int  # the cell text of every table in one message
    tables_per_message: int  # the tables one message shows; 0: a table shows as code


# Not a setting: one answer never fills a thread.
MESSAGES_PER_ANSWER: Final = 4
# An escapable character's longest escape adds this many characters (`&` as `&amp;`).
_ESCAPE_EXTRA: Final = 4
_ESCAPED: Final = re.compile(r"[&<>|]")
# What a nesting level of a list adds to each of its lines in an adapter's markup.
_LIST_INDENT: Final = 4
# What a quote adds to each of its lines: `> `, its `>` escaped.
_QUOTE_INDENT: Final = 2 + _ESCAPE_EXTRA
# The blank line between two blocks of the plain text.
_GAP: Final = 2
# Where text splits first: after a sentence end or a line break; then after a space.
_SENTENCE: Final = re.compile(r"(?<=[.?!] )|(?<=\n)")
_SPACE: Final = re.compile(r"(?<=\s)")
# A budget no block is cut below, so a container's markup never starves its content.
_MIN_BUDGET: Final = 16


def _chars(text: str, indent: int = 0) -> int:
    """The characters `text` takes escaped, with `indent` for each line it starts."""
    return len(text) + _ESCAPE_EXTRA * len(_ESCAPED.findall(text)) + indent * text.count("\n")


def _flags(t: ir.Text) -> int:
    return 2 * (t.bold + t.italic + t.strike + t.code)


def _inline_markup(i: ir.Inline) -> int:
    """What an adapter's markup adds to an inline's plain text: a text's style marks, and
    for a link whose plain text is its URL alone, the URL again as its label
    (`<url|url>`)."""
    if isinstance(i, ir.Text):
        return _flags(i)
    return _chars(i.url) + 3 if i.label in ("", i.url) else 0


def _inline_size(i: ir.Inline, indent: int = 0) -> int:
    text = i.text if isinstance(i, ir.Text) else ir.link_text(i.label, i.url)
    return _chars(text, indent) + _inline_markup(i)


def _markup(block: ir.Block) -> int:
    """What an adapter's markup adds to the block's plain text: what it adds to each
    inline (`_inline_markup`), a heading's marks, and the indent of each line of a nested
    list."""
    match block:
        case ir.Paragraph(inlines) | ir.Context(inlines):
            return sum(map(_inline_markup, inlines))
        case ir.Heading(_, inlines):
            return 2 + sum(map(_inline_markup, inlines))
        case ir.ListBlock(_, _, items):
            return sum(
                _markup(b) + _LIST_INDENT * _lines(ir.plain_blocks((b,)))
                for item in items
                for b in item
            )
        case ir.Quote(blocks) | ir.Section(_, blocks):
            return sum(_markup(b) for b in blocks)
        case _:
            return 0


def _lines(text: str) -> int:
    return text.count("\n") + 1


def size(block: ir.Block, indent: int = 0) -> int:
    """At least the characters the block takes in any adapter's form: its plain text and
    its markup, escaped, with `indent` for each of its lines."""
    if isinstance(block, ir.Actions):
        return sum(len(b.text) for b in block.buttons)
    return _chars(ir.plain_blocks((block,)), indent) + indent + _markup(block)


def message_chars(blocks: Sequence[ir.Block]) -> int:
    """The characters the blocks take of one message as packing counts them (`_Fill`):
    each block's size and the blank line after it."""
    return sum(_sized(block).cost for block in blocks)


def cells(table: ir.Table) -> int:
    """The characters of a table's cells."""
    return sum(len(c) for row in (table.header, *table.rows) for c in row)


def _cut_text(t: ir.Text, room: int, indent: int = 0) -> tuple[ir.Text, ir.Text]:
    """`t` cut into a head of at most `room` characters as measured, and the rest."""
    budget = room - _flags(t)
    end = 0
    for ch in t.text:
        budget -= _chars(ch, indent)
        if budget < 0:
            break
        end += 1
    end = max(end, 1)
    return replace(t, text=t.text[:end]), replace(t, text=t.text[end:])


def _pieces(t: ir.Text, pattern: re.Pattern[str]) -> list[ir.Text]:
    return [replace(t, text=s) for s in pattern.split(t.text) if s]


def _atoms(inlines: Sequence[ir.Inline]) -> list[ir.Inline]:
    """The inlines with each text split after its sentence ends and line breaks."""
    return [a for i in inlines for a in (_pieces(i, _SENTENCE) if isinstance(i, ir.Text) else (i,))]


def _finer(atom: ir.Inline, room: int, indent: int) -> Iterator[ir.Inline]:
    """An atom over `room` as pieces within it: at spaces, else cut at the limit. A link
    that long shows as text."""
    texts = (
        [atom]
        if isinstance(atom, ir.Text)
        else [t for t in markdown.as_text(atom.label, atom.url) if isinstance(t, ir.Text)]
    )
    for t in texts:
        for word in _pieces(t, _SPACE):
            rest = word
            while _inline_size(rest, indent) > room:
                head, rest = _cut_text(rest, room, indent)
                yield head
            if rest.text:
                yield rest


def _split_inlines(
    inlines: Sequence[ir.Inline],
    budget: int,
    indent: int,
    make: Callable[[tuple[ir.Inline, ...]], ir.Block],
) -> list[ir.Block]:
    """The inlines as blocks built by `make`, each within `budget`: split between atoms,
    so at a sentence end where one falls within the budget."""
    room = max(budget - size(make(()), indent), _MIN_BUDGET)
    chunks: list[list[ir.Inline]] = [[]]
    used = 0
    for atom in _atoms(inlines):
        whole = _inline_size(atom, indent) <= room
        for piece in [atom] if whole else _finer(atom, room, indent):
            cost = _inline_size(piece, indent)
            if chunks[-1] and used + cost > room:
                chunks.append([])
                used = 0
            chunks[-1].append(piece)
            used += cost
    return [make(ir.merged(c)) for c in chunks if c]


def _split_code(code: ir.CodeBlock, budget: int, indent: int) -> list[ir.CodeBlock]:
    """The code split between lines into parts within `budget`. A line longer than a part
    is cut at the limit into parts of its own, so a cut never adds a line break inside a
    part."""
    room = max(budget - size(ir.CodeBlock("", code.lang), indent), _MIN_BUDGET)
    newline = 1 + indent  # what each line's break takes
    parts: list[list[str]] = [[]]
    used = 0
    for line in code.text.split("\n"):
        rest = ir.Text(line)
        if _chars(line) + newline > room:
            if parts[-1]:
                parts.append([])
            while _chars(rest.text) + newline > room:
                head, rest = _cut_text(rest, room - newline)
                parts[-1].append(head.text)
                parts.append([])
            used = 0
        cost = _chars(rest.text) + newline
        if parts[-1] and used + cost > room:
            parts.append([])
            used = 0
        parts[-1].append(rest.text)
        used += cost
    return [ir.CodeBlock("\n".join(p), code.lang) for p in parts]


def _quoted(pieces: Sequence[ir.Block], budget: int, indent: int) -> list[ir.Block]:
    """Consecutive pieces joined into quotes, each within `budget`."""
    groups: list[list[ir.Block]] = []
    used = 0
    for piece in pieces:
        cost = size(ir.Quote((piece,)), indent)
        if groups and used + _GAP + indent + cost <= budget:
            groups[-1].append(piece)
            used += _GAP + indent + cost
        else:
            groups.append([piece])
            used = cost
    return [ir.Quote(tuple(g)) for g in groups]


def table_fits(table: ir.Table, limits: Limits) -> bool:
    """Whether the platform shows `table` as a table in one message; else it shows as
    code."""
    cols = max((len(r) for r in (table.header, *table.rows)), default=0)
    return (
        limits.tables_per_message > 0
        and len(table.rows) <= limits.table_rows
        and cols <= limits.table_cols
        and cells(table) <= limits.table_chars_per_message
        and size(table) + _GAP <= limits.chars_per_message
    )


def _list(block: ir.ListBlock, budget: int, indent: int, limits: Limits) -> list[ir.Block]:
    """A list over `budget` split between its items, each part numbered on; an item over
    it keeps its first piece in the list and follows with the rest."""
    out: list[ir.Block] = []
    open_size = -1  # the size of `out[-1]` while it is a part of this list, else -1
    for n, item in enumerate(block.items, block.start):
        head = ir.ListBlock(block.ordered, n, (item,))
        rest: list[ir.Block] = []
        if (cost := size(head, indent)) > budget:
            inner = indent + len(f"{n}. " if block.ordered else "- ") + _LIST_INDENT
            first, *rest = [p for b in item for p in _fit(b, budget, inner, limits)]
            head = ir.ListBlock(block.ordered, n, ((first,),))
            cost = size(head, indent)
        last = out[-1] if out else None
        if open_size >= 0 and isinstance(last, ir.ListBlock) and open_size + 1 + cost <= budget:
            out[-1] = replace(last, items=last.items + head.items)
            open_size += 1 + cost
        else:
            out.append(head)
            open_size = cost
        if rest:
            out += rest
            open_size = -1
    return out


def _fit(block: ir.Block, budget: int, indent: int, limits: Limits) -> list[ir.Block]:
    """`block` as blocks each within `budget` characters, with `indent` for each line."""
    if isinstance(block, ir.Table):
        # A table inside a quote or a list shows as code.
        if not indent and table_fits(block, limits):
            return [block]
        code = ir.CodeBlock(ir.table_text(block.header, block.rows))
        return _fit(code, budget, indent, limits)
    if isinstance(block, ir.Section):
        return [
            ir.Section(block.block_id, (piece,))
            for child in block.blocks
            for piece in _fit(child, budget, indent, limits)
        ]
    if size(block, indent) <= budget:
        return [block]
    match block:
        case ir.Paragraph(inlines):
            return _split_inlines(inlines, budget, indent, ir.Paragraph)
        case ir.Context(inlines):
            return _split_inlines(inlines, budget, indent, ir.Context)
        case ir.Heading(level, inlines):
            return _split_inlines(inlines, budget, indent, lambda i: ir.Heading(level, i))
        case ir.CodeBlock():
            return list(_split_code(block, budget, indent))
        case ir.ListBlock():
            return _list(block, budget, indent, limits)
        case ir.Quote(blocks):
            inner = indent + _QUOTE_INDENT
            pieces = [p for b in blocks for p in _fit(b, budget, inner, limits)]
            return _quoted(pieces, budget, indent)
        case _:
            return [block]


def expand(block: ir.Block, limits: Limits) -> list[ir.Block]:
    """`block` as blocks each within one platform block: a section's under its id."""
    return _fit(block, limits.chars_per_block, 0, limits)


class _Sized(NamedTuple):
    """A block, and what it takes of a message."""

    block: ir.Block
    cost: int  # its size, and the blank line after it in the plain text
    cells: int  # a table's cell characters
    table: bool


def _sized(block: ir.Block) -> _Sized:
    cost = size(block) + _GAP
    if isinstance(block, ir.Table):
        return _Sized(block, cost, cells(block), True)
    return _Sized(block, cost, 0, False)


@dataclass
class _Fill:
    """The messages blocks packed in order took, and what the last one holds."""

    limits: Limits
    messages: int = 0
    blocks: int = 0
    chars: int = 0
    table_chars: int = 0
    tables: int = 0

    def add(self, s: _Sized) -> bool:
        """`s` in the last message, or in a new one when it would pass a limit there;
        whether it started a new one."""
        new = (
            not self.messages
            or self.blocks + 1 > self.limits.blocks_per_message
            or self.chars + s.cost > self.limits.chars_per_message
            or self.table_chars + s.cells > self.limits.table_chars_per_message
            or self.tables + s.table > self.limits.tables_per_message
        )
        if new:
            self.messages += 1
            self.blocks = self.chars = self.table_chars = self.tables = 0
        self.blocks += 1
        self.chars += s.cost
        self.table_chars += s.cells
        self.tables += s.table
        return new


def _pack(sized: Sequence[_Sized], limits: Limits) -> list[tuple[ir.Block, ...]]:
    """The blocks in messages, in order, each message as full as the limits allow; a block
    is never split between two."""
    fill = _Fill(limits)
    messages: list[list[ir.Block]] = []
    for s in sized:
        if fill.add(s):
            messages.append([])
        messages[-1].append(s.block)
    return [tuple(m) for m in messages]


class Parts(NamedTuple):
    """An answer as messages, and whether the end of its body was left out to fit."""

    messages: list[tuple[ir.Block, ...]]  # one block tuple each
    cut: bool


def parts(
    body: Sequence[ir.Block],
    tail: Sequence[ir.Block],
    limits: Limits,
    *,
    omission: Callable[[int], ir.Block],
) -> Parts:
    """The answer as messages: its body, then its tail. Past `MESSAGES_PER_ANSWER`
    messages the body's last blocks are left out, and `omission(chars)`, given the
    characters left out, takes their place before the tail, which always posts whole."""
    pieces = [(n, x) for n, b in enumerate(body) for x in expand(b, limits)]
    kept = [_sized(x) for _, x in pieces]
    end = [_sized(x) for b in tail for x in expand(b, limits)]
    whole = _Fill(limits)
    for s in (*kept, *end):
        whole.add(s)
    if whole.messages <= MESSAGES_PER_ANSWER:
        return Parts(_pack([*kept, *end], limits), cut=False)
    # The longest start of the body the omission line and the tail still fit after, in
    # one pass: the characters left out are those of the plain text of the rest, with a
    # blank line between two of its body blocks but none between pieces cut from one.
    shown = [len(ir.plain_blocks((s.block,))) for s in kept]
    last = {n: k for k, (n, _) in enumerate(pieces) if shown[k]}  # a block's last text
    ends = [last.get(n) == k for k, (n, _) in enumerate(pieces)]
    left, blocks = sum(shown), sum(ends)
    fill = _Fill(limits)
    best: tuple[int, list[_Sized]] = (0, [])
    for k in range(len(kept) + 1):
        if k:
            fill.add(kept[k - 1])
            left, blocks = left - shown[k - 1], blocks - ends[k - 1]
            if fill.messages > MESSAGES_PER_ANSWER:
                break
        dropped = left + _GAP * (blocks - 1) if blocks else 0
        line = [_sized(x) for x in expand(omission(dropped), limits)]
        trial = dataclasses.replace(fill)
        for s in (*line, *end):
            trial.add(s)
        if k and trial.messages > MESSAGES_PER_ANSWER:
            break
        best = (k, line)
    k, line = best
    return Parts(_pack([*kept[:k], *line, *end], limits), cut=True)
