"""An RSS 2.0 or Atom feed as the list of its entries: the value a live operation whose
`result` is `feed` reads its rows from, one entry a row.

Every entry is one object with the same keys, whatever the feed's format, each null
where the entry holds no value:

- `id`: an RSS item's `<guid>`, an Atom entry's `<id>`;
- `title`: its `<title>`;
- `link`: an RSS item's `<link>`, the `href` of an Atom entry's first `<link>` whose
  `rel` is `alternate` or absent;
- `published`: an RSS item's `<pubDate>`, an Atom entry's `<published>`;
- `updated`: an Atom entry's `<updated>`; an RSS item has none;
- `summary`: an RSS item's `<description>`, an Atom entry's `<summary>`, else its
  `<content>`.

Only the feed's own elements fill a key, and only a child of the item or entry: an
element of another namespace (`media:title`) or of an Atom entry's `<source>` fills
none, and the first of two elements wins. A date, RFC 3339 or RFC 822, is ISO 8601 in
UTC with `Z`, and one that is neither is null. HTML, an RSS description or an Atom text
of type `html` or `xhtml`, is read as its text (`html_text.to_markdown`); other text is
kept as it is. Text is stripped of the white space around it.

The parser is expat's. A document type declaration is refused where it starts, before
anything it declares is read, so no entity beyond XML's five predefined ones is ever
expanded and no external entity is fetched. A document that is not well-formed XML,
or whose root is neither `<rss>` nor Atom's `<feed>`, is refused as `protocol`. No I/O.
"""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import escape
from typing import Final, NoReturn
from xml.parsers import expat

from .readers.html_text import to_markdown
from .sync_types import ReaderError

ATOM: Final = "http://www.w3.org/2005/Atom"
# The most entries one feed is read for: one past the most rows a live operation
# answers (`mapping.LiveOp.max_rows`), so a feed that holds more still reads
# `truncated`. Reading stops at the entry after it, which bounds the objects a feed
# can make however small its entries are.
MAX_ENTRIES: Final = 1001
KEYS: Final = ("id", "title", "link", "published", "updated", "summary")

Entry = dict[str, str | None]

# The elements that hold the entries of each format, from the root, as expat names
# them (`<namespace> <local name>`), and the key each child of an entry fills.
_RSS_ENTRY: Final = ("rss", "channel", "item")
_ATOM_ENTRY: Final = (f"{ATOM} feed", f"{ATOM} entry")
_RSS_KEYS: Final = {
    "guid": "id",
    "title": "title",
    "link": "link",
    "pubDate": "published",
    "description": "summary",
}
_ATOM_KEYS: Final = {
    f"{ATOM} {name}": key
    for name, key in (
        ("id", "id"),
        ("title", "title"),
        ("published", "published"),
        ("updated", "updated"),
        ("summary", "summary"),
        ("content", "content"),
    )
}
_ATOM_LINK: Final = f"{ATOM} link"
_DATES: Final = frozenset({"published", "updated"})
# The keys whose RSS text is HTML, and the Atom text types that are.
_RSS_HTML: Final = frozenset({"summary"})
_HTML_TYPES: Final = frozenset({"html", "text/html"})
_XHTML_TYPES: Final = frozenset({"xhtml", "application/xhtml+xml"})


class _Enough(Exception):
    """The entry past `MAX_ENTRIES` started: the feed needs no further byte."""


def utc_text(value: str) -> str | None:
    """`value`, an RFC 3339 or an RFC 822 time, as ISO 8601 in UTC with `Z`; None for
    one that is neither. A time without an offset is read as UTC."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    try:
        when = when.replace(tzinfo=when.tzinfo or UTC).astimezone(UTC)
    except OverflowError:
        return None
    return when.isoformat().replace("+00:00", "Z")


class _Reader:
    """One feed, read as expat parses it: each finished entry in `entries`."""

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._path: list[str] = []
        self._entry_path: tuple[str, ...] = ()
        self._keys: dict[str, str] = {}
        self._entry: Entry | None = None
        # The key the element being read fills, how its text reads (`text`, `html` or
        # `xhtml`), its depth and the text so far.
        self._key = ""
        self._kind = "text"
        self._depth = 0
        self._text: list[str] = []
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True
        parser.StartDoctypeDeclHandler = self._refuse
        parser.EntityDeclHandler = self._refuse
        parser.UnparsedEntityDeclHandler = self._refuse
        parser.ExternalEntityRefHandler = self._refuse
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._data
        self._parser = parser

    @staticmethod
    def _refuse(*_: object) -> NoReturn:
        raise ReaderError("protocol")

    def read(self, text: str) -> list[Entry]:
        try:
            self._parser.Parse(text, True)
        except _Enough:
            pass
        except expat.ExpatError:
            raise ReaderError("protocol") from None
        return self.entries

    def _start(self, name: str, attributes: dict[str, str]) -> None:
        self._path.append(name)
        depth = len(self._path)
        if depth == 1:
            self._root(name)
        elif self._key:
            if self._kind == "xhtml":
                self._text.append(f"<{name.rpartition(' ')[2]}>")
        elif depth == len(self._entry_path) and tuple(self._path) == self._entry_path:
            # The depth first: a deep document costs no comparison of its path.
            if len(self.entries) == MAX_ENTRIES:
                raise _Enough
            self._entry = dict.fromkeys((*KEYS, "content"))
        elif self._entry is not None and depth == len(self._entry_path) + 1:
            self._child(name, attributes)

    def _root(self, name: str) -> None:
        if name == _RSS_ENTRY[0]:
            self._entry_path, self._keys = _RSS_ENTRY, _RSS_KEYS
        elif name == _ATOM_ENTRY[0]:
            self._entry_path, self._keys = _ATOM_ENTRY, _ATOM_KEYS
        else:
            raise ReaderError("protocol")

    def _child(self, name: str, attributes: dict[str, str]) -> None:
        """Start reading a child of the entry: the text of one that fills a key, or
        the address of an Atom link to the entry itself."""
        assert self._entry is not None  # _start
        if name == _ATOM_LINK:
            href = attributes.get("href", "").strip()
            if attributes.get("rel", "alternate") == "alternate" and href:
                self._entry["link"] = self._entry["link"] or href
            return
        key = self._keys.get(name)
        if key is None:
            return
        self._key, self._depth, self._text = key, len(self._path), []
        if self._keys is _RSS_KEYS:
            self._kind = "html" if key in _RSS_HTML else "text"
            return
        kind = attributes.get("type", "text")
        self._kind = "html" if kind in _HTML_TYPES else "xhtml" if kind in _XHTML_TYPES else "text"

    def _data(self, data: str) -> None:
        if self._key:
            self._text.append(escape(data, quote=False) if self._kind == "xhtml" else data)

    def _end(self, name: str) -> None:
        depth = len(self._path)
        if self._key and depth == self._depth:
            self._finish()
        elif self._key and self._kind == "xhtml":
            self._text.append(f"</{name.rpartition(' ')[2]}>")
        elif self._entry is not None and depth == len(self._entry_path):
            content = self._entry.pop("content")
            self._entry["summary"] = self._entry["summary"] or content
            self.entries.append(self._entry)
            self._entry = None
        self._path.pop()

    def _finish(self) -> None:
        """End the element being read: its key takes its text, unless an element
        before it filled that key."""
        assert self._entry is not None  # _child
        raw = "".join(self._text)
        text = to_markdown(raw).text if self._kind != "text" else raw
        text = text.strip()
        value = utc_text(text) if self._key in _DATES and text else text
        if self._entry[self._key] is None and value:
            self._entry[self._key] = value
        self._key, self._text = "", []


def entries(text: str) -> list[Entry]:
    """The entries of the RSS 2.0 or Atom feed `text`, in its order, at most
    `MAX_ENTRIES`. A document that holds a document type declaration, that is not
    well-formed XML, or that is no feed raises `ReaderError("protocol")`."""
    return _Reader().read(text)
