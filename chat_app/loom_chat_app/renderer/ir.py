"""The neutral form of a message, and the sealed payload every post takes.

`inventory.document` fills an entry's template into a `Document` of blocks; an answer's
blocks come from its Markdown (`renderer.markdown`) and the composer
(`renderer.compose`). An adapter renders the document into an unsealed `Payload`, and
only the inventory seals that into a `Rendered`. Building a `Rendered`,
`dataclasses.replace` on one included, needs the seal, and every adapter posting method
takes a `Rendered`, so nothing but an inventory entry can be posted; a `Dialog` is
sealed the same way. This module imports nothing from the package, so the inventory
imports the seal from it without a cycle.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import KW_ONLY, InitVar, dataclass
from typing import Any, Final, Literal

# Who sees a post: the conversation, the asker alone, the asker's direct conversation
# with the app, or the app's owner; or a person's Home of the app, a view and no post.
Place = Literal["thread", "private", "dm", "owner", "home"]


@dataclass(frozen=True)
class Text:
    """Text in the styles its flags name. The adapter escapes it, so it never writes a
    mention or a link; a platform that reads style marks, such as `*` or `_`, may still
    read them in it."""

    text: str
    bold: bool = False
    italic: bool = False
    strike: bool = False
    code: bool = False


@dataclass(frozen=True)
class Link:
    """A link: one the app built, or one the answer wrote whose host a citation names."""

    label: str
    url: str


Inline = Text | Link


@dataclass(frozen=True)
class Paragraph:
    inlines: tuple[Inline, ...]


@dataclass(frozen=True)
class Heading:
    level: int
    inlines: tuple[Inline, ...]


@dataclass(frozen=True)
class ListBlock:
    """A list, numbered from `start` when `ordered`; each item holds its own blocks."""

    ordered: bool
    start: int
    items: tuple[tuple[Block, ...], ...]


@dataclass(frozen=True)
class Quote:
    blocks: tuple[Block, ...]


@dataclass(frozen=True)
class CodeBlock:
    """Code, shown whole: a long one is split between lines into code blocks of its own."""

    text: str
    lang: str = ""


@dataclass(frozen=True)
class Table:
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Rule:
    """A divider."""


@dataclass(frozen=True)
class Context:
    """Small print: support lines, sources, notes."""

    inlines: tuple[Inline, ...]


@dataclass(frozen=True)
class Image:
    """An image the platform holds as an uploaded file: `file` names it, `title` shows
    with it and `alt` describes it to a screen reader."""

    file: str
    alt: str
    title: str


@dataclass(frozen=True)
class Confirm:
    """What the platform asks before it sends a click: its title and text, and the words
    of the buttons that send it and that do not."""

    title: str
    text: str
    ok: str
    cancel: str


@dataclass(frozen=True)
class Button:
    """A button whose click comes back as an action event: `action` is its neutral name,
    such as "stop", and `value` what the event carries."""

    action: str
    text: str
    value: str
    style: str = ""  # "danger" for one that ends something
    label: str = ""  # its name in words when `text` is a symbol; "" reads `text`
    confirm: Confirm | None = None


@dataclass(frozen=True)
class Actions:
    """Buttons, in a row. Plain text leaves them out."""

    buttons: tuple[Button, ...]


@dataclass(frozen=True)
class Section:
    """A named group of blocks: the adapter marks each with an id under `block_id`, which
    a later read of the post finds them by."""

    block_id: str
    blocks: tuple[Block, ...]


Block = (
    Paragraph
    | Heading
    | ListBlock
    | Quote
    | CodeBlock
    | Table
    | Rule
    | Context
    | Image
    | Actions
    | Section
)

# The sections of an answer's header, of the line in place of the end of its body and of
# its sources, which a later read of the answer finds them by.
HEADER_BLOCK: Final = "loom_header"
OMITTED_BLOCK: Final = "loom_omitted"
SOURCES_BLOCK: Final = "loom_sources"


@dataclass(frozen=True)
class Document:
    """An inventory entry with its vars filled in, as blocks."""

    entry: str
    place: Place
    nodes: tuple[Block, ...]
    vars: Mapping[str, str]


def merged(inlines: Sequence[Inline]) -> tuple[Inline, ...]:
    """Neighbouring texts of the same style as one, and empty texts dropped: two runs of
    one style side by side would close and open their marks between them."""
    out: list[Inline] = []
    for i in inlines:
        if isinstance(i, Text) and not i.text:
            continue
        last = out[-1] if out else None
        if isinstance(i, Text) and isinstance(last, Text) and _style(last) == _style(i):
            out[-1] = Text(last.text + i.text, i.bold, i.italic, i.strike, i.code)
        else:
            out.append(i)
    return tuple(out)


def _style(t: Text) -> tuple[bool, bool, bool, bool]:
    return t.bold, t.italic, t.strike, t.code


def link_text(label: str, url: str) -> str:
    """A link as plain text: `label (url)`, or the URL alone when the label is empty or
    the URL."""
    return url if label in ("", url) else f"{label} ({url})"


def inline_text(inlines: Sequence[Inline]) -> str:
    """Inline nodes as plain text, a link as `label (url)`."""
    return "".join(i.text if isinstance(i, Text) else link_text(i.label, i.url) for i in inlines)


def table_text(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A table as aligned columns: the header, a rule under it, then each row."""
    lines = [list(header), *(list(r) for r in rows)]
    cols = max(len(line) for line in lines)
    lines = [line + [""] * (cols - len(line)) for line in lines]
    widths = [max(len(line[c]) for line in lines) for c in range(cols)]
    rule = ["-" * w for w in widths]
    shown = [lines[0], rule, *lines[1:]]
    return "\n".join(
        " | ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip()
        for line in shown
    )


def indented(text: str, first: str, rest: str) -> str:
    """`text` with `first` before its first line and `rest` before each other line that
    is not empty."""
    lines = text.split("\n")
    return "\n".join([first + lines[0], *(rest + line if line else line for line in lines[1:])])


def _plain(block: Block) -> Iterator[str]:
    """`block` as plain text, or nothing for one that shows none."""
    match block:
        case Paragraph(inlines) | Heading(_, inlines) | Context(inlines):
            if text := inline_text(inlines):
                yield text
        case ListBlock(ordered, start, items):
            lines = []
            for n, item in enumerate(items, start):
                marker = f"{n}. " if ordered else "- "
                lines.append(indented(plain_blocks(item), marker, " " * len(marker)))
            yield "\n".join(lines)
        case Quote(blocks):
            yield indented(plain_blocks(blocks), "> ", "> ")
        case CodeBlock(text, lang):
            yield f"```{lang}\n{text}\n```"
        case Table(header, rows):
            yield table_text(header, rows)
        case Rule():
            yield "---"
        case Image(_, _, title):
            yield title
        case Section(_, blocks):
            if text := plain_blocks(blocks):
                yield text
        case Actions():
            pass


def plain_blocks(blocks: Sequence[Block]) -> str:
    """The complete plain text of `blocks`: lists with `- ` or their numbers, quotes with
    `> `, code fenced with backticks, tables as aligned columns, links as `label (url)`,
    an image as its title, and buttons left out."""
    return "\n\n".join(text for block in blocks for text in _plain(block))


def plain(doc: Document) -> str:
    return plain_blocks(doc.nodes)


@dataclass(frozen=True)
class Payload:
    """What `Adapter.render` returns. No posting method takes it."""

    body: Mapping[str, Any]  # the platform payload, minus where it goes
    text: str  # the complete plain-text fallback
    omitted: int = 0  # characters left out under the platform's limit


# Imported by `inventory` alone, which is what makes it the one builder of a `Rendered`.
_SEAL: Final = object()


@dataclass(frozen=True)
class Rendered:
    """A payload the inventory sealed: what every adapter posting method takes."""

    entry: str
    place: Place
    body: Mapping[str, Any]
    text: str
    vars: Mapping[str, str]
    omitted: int = 0
    _: KW_ONLY
    # Not kept on the instance and without a default, so `dataclasses.replace` refuses a
    # call that does not pass it again.
    _sealed: InitVar[object]

    def __post_init__(self, _sealed: object) -> None:
        if _sealed is not _SEAL:
            raise TypeError("post only inventory payloads")


@dataclass(frozen=True)
class Dialog:
    """A form a click opens for the clicker alone, from an inventory entry the inventory
    sealed: its title and submit words, the context lines above its fields, a choice of
    one option or none (`choices`, each a value and its words), and a note of at most
    `note_chars` characters, none at 0. `private` is what its submit carries back: ids
    only, never text a person wrote."""

    entry: str
    title: str
    submit: str
    blocks: tuple[Block, ...]
    choice_label: str
    choices: tuple[tuple[str, str], ...]
    note_label: str
    note_chars: int
    private: str
    _: KW_ONLY
    _sealed: InitVar[object]

    def __post_init__(self, _sealed: object) -> None:
        if _sealed is not _SEAL:
            raise TypeError("open only inventory dialogs")
