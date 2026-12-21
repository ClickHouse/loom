"""The documents a read returned, as the provider search results a route with citations
sends in place of the read's text: each with its text split into blocks and the citation
marker Loom writes where a provider span cites it, and the rest of the read as details.
The read arrives fenced too (`prompt_fence.fence_untrusted`): an item copied from outside
Loom or read live keeps its fence in the blocks, its title and the details, and its marker
names its section as the read holds it."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from server.assistant.domain.citations import parse, section_path
from server.core.ifc import UNTRUSTED_CLASSES
from server.llm.agent import SearchResult
from server.memory.domain.prompt_fence import fence_parts

# A block is a citable unit: a span cites whole blocks.
BLOCK_MIN_CHARS: Final = 300
BLOCK_MAX_CHARS: Final = 2_000  # not a setting: the unit a provider span cites
MAX_BLOCKS: Final = 32  # not a setting: the rest of a document's text joins its last block
MAX_RESULTS: Final = 32  # not a setting: later documents of a read stay in its details
# A run of blank lines, with the whitespace after it: a paragraph's end.
_BLANK_RUN = re.compile(r"\n[^\S\n]*\n\s*")
# The last whitespace character of a text.
_LAST_SPACE = re.compile(r"\s(?=\S*\Z)")


def documents(
    op: str, result: Mapping[str, Any], fenced: Mapping[str, Any] | None = None
) -> tuple[list[SearchResult], str]:
    """The documents a `knowledge.search` or `knowledge.get` result read, as search
    results, and the result as JSON with each sent document's `content` replaced by
    `"search_result": <its index among them>`; ([], "") when it sends none. `fenced`:
    `result` with its untrusted items fenced (`prompt_fence.fence_untrusted`), whose text,
    titles and details are sent; each marker names the section `result` holds, which no
    fence wraps.

    A search sends each hit with text, at most MAX_RESULTS; a read sends its document when
    it was found with text. A document whose marker would not parse back to its address
    and section is not sent, and keeps its text in the details, as every later hit does."""
    sent_result = result if fenced is None else fenced
    nodes, sections = _nodes(op, sent_result), [_section(n) for n in _nodes(op, result)]
    if not nodes:
        return [], ""
    sent: list[SearchResult] = []
    shown: dict[int, int] = {}  # a node's position -> its index among `sent`
    for position, (node, section) in enumerate(zip(nodes, sections, strict=True)):
        if len(sent) == MAX_RESULTS:
            break
        document = _document(node, section)
        if document is not None:
            shown[position] = len(sent)
            sent.append(document)
    if not sent:
        return [], ""
    if op == "knowledge.get":
        details = _detail(sent_result, 0)
    else:
        results = [_detail(n, shown.get(p)) for p, n in enumerate(nodes)]
        details = {**sent_result, "results": results}
    return sent, json.dumps(details, ensure_ascii=False)


def _nodes(op: str, result: Mapping[str, Any]) -> list[Any]:
    """The documents of `result` a read of `op` sends: a search's hits, a found read's
    document; none for any other."""
    if op == "knowledge.search":
        hits = result.get("results")
        return hits if isinstance(hits, list) else []
    if op == "knowledge.get" and result.get("found") is True:
        return [result]
    return []


def _section(node: Any) -> str:
    section = node.get("section") if isinstance(node, Mapping) else None
    return section if isinstance(section, str) else ""


def _document(node: Any, section: str) -> SearchResult | None:
    if not isinstance(node, Mapping):
        return None
    source, content, title = (node.get(k) for k in ("source_uri", "content", "title"))
    if not isinstance(source, str) or not isinstance(content, str) or not content.strip():
        return None
    cite = marker(source, section)
    if cite is None:
        return None
    title = title if isinstance(title, str) and title.strip() else source
    if node.get("source_class") in UNTRUSTED_CLASSES:
        # Its fence's marker lines are blocks of their own, so a span that cites the text
        # quotes no marker.
        head, text, tail = fence_parts(content)
        return SearchResult(source, title, (head, *blocks(text), tail), cite)
    return SearchResult(source, title, blocks(content), cite)


def _detail(node: Any, index: int | None) -> Any:
    """`node` with its text replaced by its search result's index; unchanged when it was
    not sent."""
    if index is None:
        return node
    return {k: v for k, v in node.items() if k != "content"} | {"search_result": index}


def blocks(text: str) -> tuple[str, ...]:
    """`text` split into citable blocks that concatenate to it exactly, each keeping its
    trailing whitespace: after each blank-line run, a piece under BLOCK_MIN_CHARS joined
    to the next, a piece over BLOCK_MAX_CHARS cut after its last whitespace between
    BLOCK_MIN_CHARS and the bound (else at the bound), a whitespace-only piece joined to
    its neighbour, and everything past MAX_BLOCKS joined to the last block."""
    pieces: list[str] = []
    start = 0
    for run in _BLANK_RUN.finditer(text):
        pieces.append(text[start : run.end()])
        start = run.end()
    pieces.append(text[start:])
    merged: list[str] = []
    carry = ""
    for piece in pieces:
        carry += piece
        if len(carry) >= BLOCK_MIN_CHARS:
            merged.append(carry)
            carry = ""
    merged.append(carry)
    cut: list[str] = []
    for piece in merged:
        while len(piece) > BLOCK_MAX_CHARS:
            space = _LAST_SPACE.search(piece, BLOCK_MIN_CHARS, BLOCK_MAX_CHARS)
            end = space.end() if space else BLOCK_MAX_CHARS
            cut.append(piece[:end])
            piece = piece[end:]
        cut.append(piece)
    out: list[str] = []
    for piece in cut:
        if out and not (piece.strip() and out[-1].strip()):
            out[-1] += piece
        else:
            out.append(piece)
    if len(out) > MAX_BLOCKS:
        out[MAX_BLOCKS - 1 :] = ["".join(out[MAX_BLOCKS - 1 :])]
    return tuple(out)


def marker(source_uri: str, section: str) -> str | None:
    """The citation of a document's section, `[doc:<source_uri> § <section>]`, or
    `[doc:<source_uri>]` for no section, as the answer's citation grammar writes it; None
    when it would not parse back to that address and section (an address holding `]` or
    `§`, a section holding `]`)."""
    text = f"[doc:{source_uri} § {section}]" if section.strip() else f"[doc:{source_uri}]"
    parsed = parse(text)
    if (
        len(parsed) == 1
        and parsed[0].text == text
        and parsed[0].source_uri == source_uri
        and parsed[0].section == section_path(section)
        and not parsed[0].revision
    ):
        return text
    return None


__all__ = ["blocks", "documents", "marker"]
