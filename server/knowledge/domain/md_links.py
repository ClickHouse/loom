"""Which Markdown links of a document name a Loom document, and where they point.

The document check reports a link to a Loom document that does not exist
(`document_link_broken`); a parse stores the links it follows (`document_parses.md_links`),
so the check reads no document text. External links are never followed, so nothing is fetched.

Pure: no I/O. Masking and link extraction run in linear time without backtracking across a document.
"""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import unquote

from server.code.domain.index.repo_documents import address, is_markdown
from server.knowledge.domain.hidden_text import blank_ranges
from server.knowledge.domain.section_split import (
    _html_block,
    closes_fence,
    fence_marker,
    frontmatter_end,
    prose_lines,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection
from server.knowledge.domain.text_owner import TextOwnerKind

LINKS_MAX = 500  # not a setting: one parse row's bound; a document keeps its first 500
RAW_CHARS_MAX = 2_048  # not a setting: a stored target is cut here
KNOWLEDGE_PREFIX = "knowledge:"

_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
# An address with a host: its scheme and host, then its path up to a query or fragment.
_URL = re.compile(r"(?P<root>[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*)(?P<path>[^?#]*)")
_INLINE = re.compile(
    r"(!?)\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]"  # text, one nested [..] allowed
    r"\(\s*(<[^<>\n]*>|[^\s()<>]+(?:\([^\s()<>]*\)[^\s()<>]*)*)"  # target, balanced (..) inside
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"  # optional title
)
# A destination that opens with `<` closes with `>`, else the line defines no link.
_REFERENCE = re.compile(r"^ {0,3}\[(?!\^)([^\]\n]+)\]:[ \t]*(<[^<>\n]*>|[^<\s]\S*)")
_TICKS = re.compile(r"`+")
# Block boundaries that stop an inline code span from pairing across lines.
_QUOTE_PREFIX = re.compile(r" {0,3}> ?")
_ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$|\r$)")
_THEMATIC_BREAK = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*\r?$")
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*\r?$")
_LIST_ITEM = re.compile(
    r"^(?P<indent>[ \t]*)(?P<marker>(?P<bullet>[-*+])|(?P<num>\d{1,9})[.)])"
    r"(?:(?P<gap>[ \t]+)(?P<nonempty>\S)|[ \t]*\r?$)"
)

Target = tuple[str, str, str]  # (target_namespace, target_uri, alt_uri)


@dataclass(frozen=True)
class DocLink:
    section_key: str  # the key of the section holding the link; '' document level
    line: int  # 1-based line of the link in the stored text
    raw: str  # the target as written, angle brackets removed, cut at RAW_CHARS_MAX
    target_namespace: str  # '' the namespace the document is in: a relative link
    target_uri: str
    alt_uri: str = ""  # a second address that also satisfies the link; '' none

    def as_column(self) -> tuple[str, int, str, str, str, str]:
        """The element of the parse record's `md_links` column, in its column order."""
        return (
            self.section_key,
            self.line,
            self.raw,
            self.target_namespace,
            self.target_uri,
            self.alt_uri,
        )


@dataclass(frozen=True)
class TextLinks:
    """The links of one text the document check follows."""

    found: list[DocLink]  # at most LINKS_MAX, in text order
    cut: bool = False  # the text holds more: those past the LINKS_MAX-th are not kept


def _blank_span(segment: str) -> str:
    """Replace non-newline characters of `segment` with spaces so line numbers and
    character offsets stay exact."""
    if "\n" not in segment:
        return " " * len(segment)
    return "\n".join(" " * len(part) for part in segment.split("\n"))


def _strip_quotes(line: str) -> tuple[int, str]:
    """Return `(quote_depth, inner)` after stripping leading CommonMark blockquote markers."""
    depth = 0
    pos = 0
    while m := _QUOTE_PREFIX.match(line, pos):
        depth += 1
        pos = m.end()
    return depth, line[pos:]


def _is_escaped(buf: str, idx: int) -> bool:
    """Whether `buf[idx]` is preceded by an odd run of backslashes (CommonMark escape)."""
    k = idx - 1
    while k >= 0 and buf[k] == "\\":
        k -= 1
    return ((idx - 1) - k) % 2 == 1


def _col_width(prefix: str, start: int = 0) -> int:
    """Visual column width of spaces/tabs starting at column `start` (4-column tab stops)."""
    col = start
    for ch in prefix:
        col = col + (4 - col % 4) if ch == "\t" else col + 1
    return col - start


def _next_list_body_col(
    inner: str, *, in_para: bool, list_body_col: int | None
) -> tuple[int, bool] | None:
    """If `inner` starts a list item under CommonMark §5.2, return `(body_col, has_content)`."""
    m = _LIST_ITEM.match(inner)
    if m is None:
        return None
    indent = _col_width(m.group("indent"))
    marker_end = indent + len(m.group("marker"))
    has_content = m.group("nonempty") is not None
    gap_w = _col_width(m.group("gap") or "", start=marker_end) if has_content else 1
    body_col = marker_end + (gap_w if 1 <= gap_w <= 4 else 1)
    if list_body_col is not None and indent < list_body_col:
        return body_col, has_content
    if indent - (list_body_col or 0) > 3:
        return None
    if not in_para:
        return body_col, has_content
    # Only a non-empty bullet or a non-empty ordered list starting at 1 interrupts prose.
    if has_content and (m.group("bullet") is not None or int(m.group("num")) == 1):
        return body_col, True
    return None


def _paragraph_ids(entries: Sequence[tuple[int, int, str]]) -> list[int]:
    """Group prose lines into CommonMark blocks across which inline code spans may pair.
    A gap in line numbers (fenced or HTML block), a deeper blockquote, a blank line, a
    heading, a thematic break, or a list item that starts/continues a list begins a new
    block; headings and blank/rule lines are isolated from both neighbors."""
    ids: list[int] = []
    para = 0
    prev_line_no: int | None = None
    prev_quote_depth = 0
    in_para = False
    list_body_col: int | None = None
    list_quote_depth = 0
    for line_no, _, line in entries:
        if prev_line_no is not None and line_no != prev_line_no + 1:
            para += 1
            prev_quote_depth = 0
            in_para = False
            list_body_col = None
        quote_depth, inner = _strip_quotes(line)
        if quote_depth > prev_quote_depth:
            para += 1
            in_para = False
            list_body_col = None
        elif list_body_col is not None and quote_depth < list_quote_depth:
            list_body_col = None
        if not inner.strip():
            para += 1
            ids.append(para)
            para += 1
            prev_quote_depth = quote_depth
            in_para = False
        elif (
            _ATX_HEADING.match(inner) is not None
            or _THEMATIC_BREAK.match(inner) is not None
            or _SETEXT_UNDERLINE.match(inner) is not None
        ):
            para += 1
            ids.append(para)
            para += 1
            prev_quote_depth = 0
            in_para = False
            list_body_col = None
        else:
            item = _next_list_body_col(inner, in_para=in_para, list_body_col=list_body_col)
            if item is not None:
                para += 1
                list_body_col, in_para = item
                list_quote_depth = quote_depth
            else:
                if list_body_col is not None and not in_para:
                    lead = len(inner) - len(inner.lstrip(" \t"))
                    if _col_width(inner[:lead]) < list_body_col:
                        list_body_col = None
                in_para = True
            ids.append(para)
            prev_quote_depth = quote_depth
        prev_line_no = line_no
    return ids


def _html_gap_closes(
    text: str,
    entries: Sequence[tuple[int, int, str]],
    line_ends: Sequence[int],
) -> list[int]:
    """Buffer end offsets immediately before skipped non-fenced lines that contain `-->`.
    When `prose_lines` drops a nested HTML-block comment inside an inline-opened comment,
    its closing `-->` still closes the open inline comment at that gap boundary; `-->`
    inside a fenced code block is ignored."""
    all_lines = text.split("\n")
    closes: list[int] = []
    for idx, (line_no, _, _) in enumerate(entries):
        gap_start = line_no + 1
        gap_end = entries[idx + 1][0] - 1 if idx + 1 < len(entries) else len(all_lines)
        if gap_start > gap_end:
            continue
        fence: str | None = None
        html_end: str | None = None
        for ln in all_lines[gap_start - 1 : gap_end]:
            if fence is not None:
                if closes_fence(ln, fence):
                    fence = None
                continue
            if html_end is not None:
                if "-->" in ln:
                    closes.append(line_ends[idx])
                    break
                if (not html_end and not ln.strip()) or (html_end and html_end in ln.lower()):
                    html_end = None
                continue
            if fm := fence_marker(ln):
                fence = fm
                continue
            if opened := _html_block(ln):
                if "-->" in ln:
                    closes.append(line_ends[idx])
                    break
                end_marker = opened[0]
                html_end = None if end_marker and end_marker in ln.lower() else end_marker
    return closes


def _code_closers(
    buf: str,
    line_ends: Sequence[int],
    para_ids: Sequence[int],
) -> tuple[list[tuple[int, int]], list[int], list[int | None]]:
    """Backtick runs in `buf`, each run's effective opener start (skipping a leading
    escaped backtick), and the index of its matching closer in the same block (or None).
    Backslashes inside an open code span stay literal, so every run registers its full
    raw length as a potential closer for earlier spans."""
    runs = [m.span() for m in _TICKS.finditer(buf)]
    run_para: list[int] = []
    line_idx = 0
    for start, _ in runs:
        while start > line_ends[line_idx]:
            line_idx += 1
        run_para.append(para_ids[line_idx])

    opener_starts: list[int] = [0] * len(runs)
    closer: list[int | None] = [None] * len(runs)
    next_of_size: dict[tuple[int, int], int] = {}
    for i in range(len(runs) - 1, -1, -1):
        start, end = runs[i]
        raw_len = end - start
        escaped = _is_escaped(buf, start)
        opener_starts[i] = start + 1 if escaped else start
        opener_len = raw_len - 1 if escaped else raw_len
        closer[i] = next_of_size.get((run_para[i], opener_len)) if opener_len > 0 else None
        next_of_size[(run_para[i], raw_len)] = i
    return runs, opener_starts, closer


def _line_ends(entries: Sequence[tuple[int, int, str]]) -> list[int]:
    """Exclusive end offset of each entry's line inside `"\n".join(...)`."""
    ends: list[int] = []
    pos = 0
    for _, _, line in entries:
        pos += len(line)
        ends.append(pos)
        pos += 1  # '\n'
    return ends


def _comment_end(
    buf: str,
    c_pos: int,
    next_close: int,
    gap_closes: Sequence[int],
    gap_idx: int,
) -> tuple[int, int, int]:
    """Return `(end, next_close, gap_idx)` for an inline comment opened at `c_pos`,
    or `(-1, ...)` when no closing `-->` remains in prose or non-fenced HTML gaps."""
    # Search from c_pos + 2 so CommonMark `<!-->` and `<!--->` close immediately.
    if next_close != -1 and next_close < c_pos + 2:
        next_close = buf.find("-->", c_pos + 2)
    while gap_idx < len(gap_closes) and gap_closes[gap_idx] < c_pos + 4:
        gap_idx += 1
    inline_end = next_close + 3 if next_close >= 0 else -1
    gap_end = gap_closes[gap_idx] if gap_idx < len(gap_closes) else -1
    if inline_end < 0 and gap_end < 0:
        return -1, next_close, gap_idx
    end = inline_end if gap_end < 0 or (0 <= inline_end <= gap_end) else gap_end
    return end, next_close, gap_idx


def _mask_inline(text: str, entries: Sequence[tuple[int, int, str]]) -> list[str]:
    """Return each prose line with inline code spans and inline HTML comments blanked.

    Inline code spans pair equal-length backtick runs within the same paragraph (including
    across soft line breaks), while inline-opened HTML comments `<!-- ... -->` span until
    their closing `-->` across prose lines (or a non-fenced HTML-block gap holding `-->`).
    Precedence is left-to-right so `<!--` inside a code span does not open a comment and
    backticks inside a comment do not open a code span; unclosed openers remain plain text.
    Runs in linear time in total input length."""
    if not entries:
        return []
    buf = "\n".join(line for _, _, line in entries)
    line_ends = _line_ends(entries)
    gap_closes = _html_gap_closes(text, entries, line_ends)
    runs, opener_starts, closer = _code_closers(buf, line_ends, _paragraph_ids(entries))

    parts: list[str] = []
    pos = 0
    run_idx = 0
    gap_idx = 0
    next_comment_open = buf.find("<!--", 0)
    next_comment_close = -2

    while True:
        while run_idx < len(runs) and runs[run_idx][0] < pos:
            run_idx += 1
        if 0 <= next_comment_open < pos:
            next_comment_open = buf.find("<!--", pos)

        t_pos = runs[run_idx][0] if run_idx < len(runs) else -1
        c_pos = next_comment_open
        if t_pos == -1 and c_pos == -1:
            break

        if t_pos != -1 and (c_pos == -1 or t_pos < c_pos):
            j = closer[run_idx]
            if j is None:
                # Unclosed or escaped backtick run is plain text; keep scanning after it.
                parts.append(buf[pos : runs[run_idx][1]])
                pos = runs[run_idx][1]
                run_idx += 1
                continue
            start, end = opener_starts[run_idx], runs[j][1]
            parts.append(buf[pos:start])
            parts.append(_blank_span(buf[start:end]))
            pos = end
            run_idx = j + 1
            continue

        end = -1
        if not _is_escaped(buf, c_pos):
            end, next_comment_close, gap_idx = _comment_end(
                buf, c_pos, next_comment_close, gap_closes, gap_idx
            )
        if end < 0:
            # Escaped or unclosed `<!--` is plain text; advance past it.
            parts.append(buf[pos : c_pos + 4])
            pos = c_pos + 4
            continue
        parts.append(buf[pos:c_pos])
        parts.append(_blank_span(buf[c_pos:end]))
        pos = end

    parts.append(buf[pos:])
    return "".join(parts).split("\n")


def links(
    text: str,
    sections: Sequence[DocSection],
    *,
    source_uri: str,
    owner: TextOwnerKind,
    repo: str = "",
    repo_path: str = "",
    hidden: Sequence[tuple[int, int]] = (),
) -> TextLinks:
    """Every link of `text` the document check follows, in text order, at most LINKS_MAX
    (`cut` when it holds more): inline links `[t](target "title")` and reference
    definitions `[id]: target`, outside fenced code and HTML blocks, inline code spans and
    HTML comments; never an image `![a](src)`, an autolink or a footnote. A link inside a
    `hidden` range (`hidden_text.row_ranges`) is left out, as the parse leaves out the
    anchors there. A link belongs to the section whose body holds it: one on a heading
    line to the section above, one in a document with no heading to the document."""
    text = blank_ranges(text, hidden)
    starts = [s.start for s in sections]
    out: list[DocLink] = []
    entries = list(prose_lines(text, start=frontmatter_end(text)))
    for (line_no, offset, raw_line), clean in zip(
        entries, _mask_inline(text, entries), strict=True
    ):
        found = [(m.start(), m.group(2)) for m in _INLINE.finditer(clean) if not m.group(1)]
        if (ref := _REFERENCE.match(clean)) and raw_line[: clean.index("[")].strip(" ") == "":
            found.append((ref.start(), ref.group(2)))
        for col, written in found:
            raw = written[1:-1] if written.startswith("<") else written
            t = target(
                raw,
                source_uri=source_uri,
                owner=owner,
                repo=repo,
                repo_path=repo_path,
            )
            if t is None:
                continue
            if len(out) == LINKS_MAX:
                return TextLinks(out, cut=True)
            k = bisect_right(starts, offset + col) - 1
            key = sections[k].key if k >= 0 else DOCUMENT_KEY
            cut = [part[:RAW_CHARS_MAX] for part in (raw, *t)]
            out.append(DocLink(key, line_no, *cut))
    return TextLinks(out)


def target(
    raw: str,
    *,
    source_uri: str,
    owner: TextOwnerKind,
    repo: str = "",
    repo_path: str = "",
) -> Target | None:
    """(target_namespace, target_uri, alt_uri) of one link target; None when it names no
    Loom document this check follows. A `knowledge:` link names its namespace, its own
    too, so a page moved to another namespace still points where it did; a relative link
    points into the namespace the page is in, '' wherever that is."""
    if not raw or raw.startswith(("#", "//")):
        return None
    if raw.startswith(KNOWLEDGE_PREFIX):
        ns, _, uri = raw.removeprefix(KNOWLEDGE_PREFIX).partition("/")
        return (ns, unquote(uri.partition("#")[0]), "")
    if _SCHEME.match(raw):
        return None
    path = unquote(re.split(r"[?#]", raw, maxsplit=1)[0])
    if not path:
        return None
    if owner == "repository":
        if not is_markdown(path):
            return None
        return ("", address(repo, _relative(path, repo_path)), "")
    if owner == "loom":
        rooted = path.startswith("/")
        rel = _relative(path, source_uri) if rooted else _from_page(path, source_uri)
        # A page's link holds at its resolved address or at the path as written.
        return ("", rel, "" if rooted or path == rel else path)
    return None  # a synced page's or a file's relative links point at their origin


def _relative(path: str, base: str) -> str:
    """`path` from the root when it starts with `/`, else from `base`'s directory; a path
    that climbs above the root keeps its `../` and names nothing."""
    if path.startswith("/"):
        return posixpath.normpath(path[1:])
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), path))


def _from_page(path: str, page: str) -> str:
    """`path` from the folder of the page at `page`. An address with a host keeps its
    scheme and host as written, which normpath would fold, and drops its query and
    fragment: `b.md` from `doc://story/a.md` is `doc://story/b.md`."""
    url = _URL.match(page)
    if url is None:
        return _relative(path, page)
    return url["root"] + _relative(path, url["path"] or "/")
