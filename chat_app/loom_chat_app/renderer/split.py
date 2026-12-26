"""An answer's blocks split into messages the platform takes whole.

`expand` cuts one block into blocks each within one platform block: text at a sentence
end, else at a space, else at the limit; a list between its items first; code only
between lines, each part a complete code block that keeps its language and its place
(`CodeBlock.part`); a table the platform cannot show as a table becomes code. `parts`
packs the blocks into messages, never splitting one between two, and keeps an answer
within `MESSAGES_PER_ANSWER` messages by leaving out the end of its body, which the
omission line states. The tail (support lines, sources, buttons) is never left out.

Sizes are measured conservatively (`size`): the plain text, plus what an adapter's
markup can add to it, with every escapable character counted as its longest escape.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Final

from loom_chat_app.renderer import ir


@dataclass(frozen=True)
class Limits:
    """What one message of the platform takes."""

    blocks_per_message: int
    chars_per_block: int  # the text of one block
    chars_per_message: int  # this app's budget for the text of one message
    table_rows: int  # the rows of a table shown as a table, its header left out
    table_cols: int
    table_chars_per_message: int  # the cell text of every table in one message
    tables_as_blocks: bool  # whether the platform shows a table; else it shows as code


# Not a setting: one answer never fills a thread.
MESSAGES_PER_ANSWER: Final = 4
# What a code block's fences add to its text.
FENCES: Final = 8
# An escapable character's longest escape adds this many characters (`&` as `&amp;`).
_ESCAPE_EXTRA: Final = 4
_ESCAPED: Final = re.compile(r"[&<>|]")
# What a nesting level of a list adds to each of its lines in an adapter's markup.
_LIST_INDENT: Final = 4
# Where text splits first: after a sentence end or a line break; then after a space.
_SENTENCE: Final = re.compile(r"(?<=[.?!] )|(?<=\n)")
_SPACE: Final = re.compile(r"(?<=\s)")
# A budget no block is cut below, so a container's markup never starves its content.
_MIN_BUDGET: Final = 16


def _chars(text: str) -> int:
    return len(text) + _ESCAPE_EXTRA * len(_ESCAPED.findall(text))


def _flags(t: ir.Text) -> int:
    return 2 * (t.bold + t.italic + t.strike + t.code)


def _inline_size(i: ir.Inline) -> int:
    if isinstance(i, ir.Text):
        return _chars(i.text) + _flags(i)
    return _chars(i.label) + _chars(i.url) + 3


def _markup(block: ir.Block) -> int:
    """What an adapter's markup adds to the block's plain text: style marks, a heading's
    marks, and the indent of each line of a nested list."""
    match block:
        case ir.Paragraph(inlines) | ir.Context(inlines):
            return sum(_flags(i) for i in inlines if isinstance(i, ir.Text))
        case ir.Heading(_, inlines):
            return 2 + sum(_flags(i) for i in inlines if isinstance(i, ir.Text))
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


def size(block: ir.Block) -> int:
    """At least the characters the block takes in any adapter's form: its plain text, and
    its markup, escaped."""
    if isinstance(block, ir.Actions):
        return sum(len(b.text) for b in block.buttons)
    return _chars(ir.plain_blocks((block,))) + _markup(block)


def cells(table: ir.Table) -> int:
    """The characters of a table's cells."""
    return sum(len(c) for row in (table.header, *table.rows) for c in row)


def _cut_text(t: ir.Text, room: int) -> tuple[ir.Text, ir.Text]:
    """`t` cut into a head of at most `room` characters as measured, and the rest."""
    budget = room - _flags(t)
    end = 0
    for ch in t.text:
        budget -= _chars(ch)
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


def _finer(atom: ir.Inline, room: int) -> Iterator[ir.Inline]:
    """An atom over `room` as pieces within it: at spaces, else cut at the limit. A link
    that long shows as text."""
    texts = (
        [atom]
        if isinstance(atom, ir.Text)
        else [t for t in _as_text(atom) if isinstance(t, ir.Text)]
    )
    for t in texts:
        for word in _pieces(t, _SPACE):
            rest = word
            while _inline_size(rest) > room:
                head, rest = _cut_text(rest, room)
                yield head
            if rest.text:
                yield rest


def _as_text(link: ir.Link) -> tuple[ir.Inline, ...]:
    if link.label in ("", link.url):
        return (ir.Text(link.url, code=True),)
    return ir.Text(f"{link.label} ("), ir.Text(link.url, code=True), ir.Text(")")


def _split_inlines(
    inlines: Sequence[ir.Inline], budget: int, make: Callable[[tuple[ir.Inline, ...]], ir.Block]
) -> list[ir.Block]:
    """The inlines as blocks built by `make`, each within `budget`: split between atoms,
    so at a sentence end where one falls within the budget."""
    room = max(budget - size(make(())), _MIN_BUDGET)
    chunks: list[list[ir.Inline]] = [[]]
    used = 0
    for atom in _atoms(inlines):
        for piece in [atom] if _inline_size(atom) <= room else _finer(atom, room):
            cost = _inline_size(piece)
            if chunks[-1] and used + cost > room:
                chunks.append([])
                used = 0
            chunks[-1].append(piece)
            used += cost
    return [make(ir.merged(c)) for c in chunks if c]


def _split_code(code: ir.CodeBlock, budget: int) -> list[ir.CodeBlock]:
    """The code split between lines into parts within `budget`. A line longer than a part
    is cut at the limit into parts of its own, so a cut never adds a line break inside a
    part."""
    room = max(budget - size(ir.CodeBlock("", code.lang)), _MIN_BUDGET)
    parts: list[list[str]] = [[]]
    used = 0
    for line in code.text.split("\n"):
        rest = ir.Text(line)
        if _chars(line) + 1 > room:
            if parts[-1]:
                parts.append([])
            while _chars(rest.text) + 1 > room:
                head, rest = _cut_text(rest, room - 1)
                parts[-1].append(head.text)
                parts.append([])
            used = 0
        cost = _chars(rest.text) + 1
        if parts[-1] and used + cost > room:
            parts.append([])
            used = 0
        parts[-1].append(rest.text)
        used += cost
    n = len(parts)
    return [ir.CodeBlock("\n".join(p), code.lang, (k, n)) for k, p in enumerate(parts, 1)]


def _wrapped(
    blocks: Sequence[ir.Block], budget: int, limits: Limits, wrap: Callable[[ir.Block], ir.Block]
) -> list[ir.Block]:
    """Each block fitted so that `wrap` of each piece is within `budget`: the inner budget
    shrinks by what the wrapping adds until every piece fits."""
    out: list[ir.Block] = []
    for block in blocks:
        inner = budget
        while True:
            pieces = _fit(block, inner, limits)
            over = max(size(wrap(p)) for p in pieces) - budget
            if over <= 0 or inner <= _MIN_BUDGET:
                break
            inner = max(inner - over, _MIN_BUDGET)
        out += pieces
    return out


def _grouped(
    pieces: Sequence[ir.Block], budget: int, make: Callable[[tuple[ir.Block, ...]], ir.Block]
) -> list[ir.Block]:
    """Consecutive pieces joined into blocks built by `make`, each within `budget`."""
    groups: list[list[ir.Block]] = []
    for piece in pieces:
        if groups and size(make((*groups[-1], piece))) <= budget:
            groups[-1].append(piece)
        else:
            groups.append([piece])
    return [make(tuple(g)) for g in groups]


def _table_fits(table: ir.Table, limits: Limits) -> bool:
    cols = max((len(r) for r in (table.header, *table.rows)), default=0)
    return (
        limits.tables_as_blocks
        and len(table.rows) <= limits.table_rows
        and cols <= limits.table_cols
        and cells(table) <= limits.table_chars_per_message
        and size(table) + 2 <= limits.chars_per_message
    )


def _list(block: ir.ListBlock, budget: int, limits: Limits) -> list[ir.Block]:
    """A list over `budget` split between its items, each part numbered on; an item over
    it keeps its first piece in the list and follows with the rest."""
    out: list[ir.Block] = []
    for n, item in enumerate(block.items, block.start):

        def one(b: ir.Block, n: int = n) -> ir.Block:
            return ir.ListBlock(block.ordered, n, ((b,),))

        whole = ir.ListBlock(block.ordered, n, (item,))
        if size(whole) <= budget:
            pieces: list[ir.Block] = [whole]
        else:
            inner = _wrapped(item, budget, limits, one)
            pieces = [one(inner[0]), *inner[1:]]
        for piece in pieces:
            last = out[-1] if out else None
            if (
                isinstance(piece, ir.ListBlock)
                and isinstance(last, ir.ListBlock)
                and last.ordered == block.ordered
                and last.start + len(last.items) == piece.start
                and size(joined := replace(last, items=last.items + piece.items)) <= budget
            ):
                out[-1] = joined
            else:
                out.append(piece)
    return out


def _fit(block: ir.Block, budget: int, limits: Limits) -> list[ir.Block]:
    """`block` as blocks each within `budget` characters."""
    if isinstance(block, ir.Table):
        if _table_fits(block, limits):
            return [block]
        code = ir.CodeBlock(ir.table_text(block.header, block.rows))
        return _fit(code, budget, limits)
    if isinstance(block, ir.Section):
        return [
            ir.Section(block.block_id, (piece,))
            for child in block.blocks
            for piece in _fit(child, budget, limits)
        ]
    if size(block) <= budget:
        return [block]
    match block:
        case ir.Paragraph(inlines):
            return _split_inlines(inlines, budget, ir.Paragraph)
        case ir.Context(inlines):
            return _split_inlines(inlines, budget, ir.Context)
        case ir.Heading(level, inlines):
            return _split_inlines(inlines, budget, lambda i: ir.Heading(level, i))
        case ir.CodeBlock():
            return list(_split_code(block, budget))
        case ir.ListBlock():
            return _list(block, budget, limits)
        case ir.Quote(blocks):
            pieces = _wrapped(blocks, budget, limits, lambda b: ir.Quote((b,)))
            return _grouped(pieces, budget, ir.Quote)
        case _:
            return [block]


def expand(block: ir.Block, limits: Limits) -> list[ir.Block]:
    """`block` as blocks each within one platform block: a section's under its id."""
    return _fit(block, limits.chars_per_block, limits)


def pack(blocks: Sequence[ir.Block], limits: Limits) -> list[tuple[ir.Block, ...]]:
    """The blocks in messages, in order, each message as full as the limits allow; a block
    is never split between two."""
    messages: list[list[ir.Block]] = []
    chars = table_chars = 0
    for block in blocks:
        cost = size(block) + 2  # the blank line between two blocks of the plain text
        table = cells(block) if isinstance(block, ir.Table) else 0
        if (
            not messages
            or len(messages[-1]) + 1 > limits.blocks_per_message
            or chars + cost > limits.chars_per_message
            or table_chars + table > limits.table_chars_per_message
        ):
            messages.append([])
            chars = table_chars = 0
        messages[-1].append(block)
        chars += cost
        table_chars += table
    return [tuple(m) for m in messages]


def parts(
    body: Sequence[ir.Block],
    tail: Sequence[ir.Block],
    limits: Limits,
    *,
    omission: Callable[[int], ir.Block],
) -> list[tuple[ir.Block, ...]]:
    """The answer as messages, one block tuple each: its body, then its tail. Past
    `MESSAGES_PER_ANSWER` messages the body's last blocks are left out, and
    `omission(chars)`, given the characters left out, takes their place before the
    tail, which always posts whole."""
    kept = [x for b in body for x in expand(b, limits)]
    end = [x for b in tail for x in expand(b, limits)]
    messages = pack(kept + end, limits)
    if len(messages) <= MESSAGES_PER_ANSWER:
        return messages
    whole = list(kept)

    def cut() -> list[tuple[ir.Block, ...]]:
        dropped = len(ir.plain_blocks(whole[len(kept) :]))
        return pack([*kept, *expand(omission(dropped), limits), *end], limits)

    while kept and len(messages := cut()) > MESSAGES_PER_ANSWER:
        kept.pop()
    return messages if kept else cut()
