"""The documents a read returned, as the provider search results a route with citations
sends in place of the read's text: each with its text split into blocks and the citation
marker Loom writes where a provider span cites it, and the rest of the read as details.
The read arrives fenced (`prompt_fence.fence_untrusted`): an item copied from outside Loom
or read live keeps its fence in the blocks, its title and the details, and its marker names
its section, which no fence wraps."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from server.assistant.domain.citations import parse, section_path
from server.llm.agent import SearchResult
from server.memory.domain.prompt_fence import fence_parts
from server.memory.domain.provenance import names_copied

# A block is a citable unit: a span cites whole blocks.
BLOCK_MIN_CHARS: Final = 300
BLOCK_MAX_CHARS: Final = 2_000  # not a setting: the unit a provider span cites
MAX_BLOCKS: Final = 32  # not a setting: the rest of a document's text joins its last block
MAX_RESULTS: Final = 32  # not a setting: later documents of a read stay in its details
# A run of blank lines, with the whitespace after it: a paragraph's end.
_BLANK_RUN = re.compile(r"\n[^\S\n]*\n\s*")
# The last whitespace character of a text.
_LAST_SPACE = re.compile(r"\s(?=\S*\Z)")


def documents(op: str, fenced: Mapping[str, Any]) -> tuple[list[SearchResult], str]:
    """The documents a `knowledge.search`, `search.query` or `knowledge.get` result read,
    as search results, and the result as JSON with each sent document's `content` replaced
    by `"search_result": <its index among them>`; ([], "") when it sends none. `fenced`:
    the result as `prompt_fence.fence_untrusted` fenced it, so the text of an item copied
    from outside Loom or read live is a fence block.

    A search sends each document hit with text, at most MAX_RESULTS: a `search.query`'s
    are its `knowledge` section's; a read sends its document when it was found with text.
    A document whose marker would not parse back to its address and section is not sent,
    and keeps its text in the details, as every later hit does."""
    section: Mapping[str, Any] = fenced
    if op == "search.query":
        found = fenced.get("knowledge")
        section = found if isinstance(found, Mapping) else {}
    if op in ("knowledge.search", "search.query"):
        hits = section.get("results")
        nodes = hits if isinstance(hits, list) else []
    elif op == "knowledge.get" and fenced.get("found") is True:
        nodes = [fenced]
    else:
        return [], ""
    sent: list[SearchResult] = []
    shown: dict[int, int] = {}  # a node's position -> its index among `sent`
    for position, node in enumerate(nodes):
        if len(sent) == MAX_RESULTS:
            break
        document = _document(node)
        if document is not None:
            shown[position] = len(sent)
            sent.append(document)
    if not sent:
        return [], ""
    if op == "knowledge.get":
        details = _detail(fenced, 0)
    else:
        listed = {**section, "results": [_detail(n, shown.get(p)) for p, n in enumerate(nodes)]}
        details = {**fenced, "knowledge": listed} if op == "search.query" else listed
    return sent, json.dumps(details, ensure_ascii=False)


def _document(node: Any) -> SearchResult | None:
    if not isinstance(node, Mapping):
        return None
    source, content, title, section = (
        node.get(k) for k in ("source_uri", "content", "title", "section")
    )
    if not isinstance(source, str) or not isinstance(content, str) or not content.strip():
        return None
    cite = marker(source, section if isinstance(section, str) else "")
    if cite is None:
        return None
    title = title if isinstance(title, str) and title.strip() else source
    # The node is read after the fence marked it, so it is taken as copied exactly where
    # the fence takes a record no other holds (`provenance.names_copied`).
    if names_copied(node.get("source_class")):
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
