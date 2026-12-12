"""What the grammar lanes outside the stamp share: one iterative, source-order walk over a
tree-sitter tree that declares symbols and records reference sites against them.

A lane subclasses `LaneWalk` with its own `visit`. `parse_<lang>` runs the walk for the
symbols, and `reference_sites` runs the same walk again over the same tree for the sites:
the walk is deterministic, so each site's owner index lines up with `pf.symbols`.

Qualified names are file-scoped, `<dotted file scope>::<Type>[::<Nested>]::<member>`, with
`::` as the only separator: the shape `members_of` and the dispatch hierarchy walk read, and
two files that declare one namespace and class keep apart in `code_symbols`, whose sort key
holds no path.
"""

from __future__ import annotations

import codecs
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain.extract.lane_units import OwnedSite, dotted_scope
from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text

MAX_DOC = 2000  # not a setting: the cut every doc_comment of these lanes takes
MAX_SIGNATURE = 300  # not a setting: a longer parameter list is cut, ids stay stable

SITE_CALL, SITE_BARE, SITE_NEW, SITE_HERITAGE = "call", "bare", "new", "heritage"
KIND_FUNCTION = "function"


class Skip:
    """The type of `SKIP`."""


SKIP = Skip()  # a `visit` result: do not descend into the node


@dataclass(slots=True)
class Frame:
    """Where a node reads: the enclosing definitions' names, outermost first; the index in
    `LaneWalk.symbols` of the innermost one, -1 at the top level; and the parameter and
    local names of the innermost function, one set shared by the frames inside its body."""

    names: tuple[str, ...]
    owner: int
    locals: set[str]


class LaneWalk:
    """One file's symbols and reference sites, read from its tree in source order without
    recursion. A lane subclasses it with `visit(node, frame)`, which returns the frame the
    node's children read in, None to read them in `frame`, or `SKIP`. ERROR nodes are
    named, so a lane that does not know them descends into them like any other node."""

    COMMENT_TYPES: frozenset[str] = frozenset({"comment"})

    def __init__(self, pf: ParsedFile) -> None:
        self.pf, self.source = pf, pf.source
        self.scope = dotted_scope(pf.path)
        self.symbols: list[Symbol] = []
        self.sites: list[OwnedSite] = []
        # the include specifiers the walk reads, for the lane's resolve_imports to turn into paths
        self.includes: list[str] = []
        # the node `visit` reads, the named siblings of it or of the wrapper it starts, and
        # its index among them: where `doc_above` reads
        self._node: Any = None
        self._siblings: Sequence[Any] = ()
        self._index = 0

    def run(self) -> LaneWalk:
        root = self.pf.tree.root_node
        stack: list[tuple[Any, Frame, Sequence[Any], int]] = [
            (root, Frame((), -1, set()), (root,), 0)
        ]
        while stack:
            self._node, frame, self._siblings, self._index = stack.pop()
            node = self._node
            got = self.visit(node, frame)
            if got is SKIP:
                continue
            inner = got if isinstance(got, Frame) else frame
            kids = node.named_children
            if len(kids) == 1 and kids[0].start_byte == node.start_byte:
                # a wrapper that starts with its only child (C#'s `global_statement`) leaves
                # the child in its place, beside the comment run above both
                stack.append((kids[0], inner, self._siblings, self._index))
            else:
                stack.extend((kids[i], inner, kids, i) for i in range(len(kids) - 1, -1, -1))
        return self

    def visit(self, node: Any, frame: Frame) -> Frame | Skip | None:
        raise NotImplementedError

    def text(self, node: Any) -> str:
        return node_text(node, self.source)

    def declare(
        self,
        node: Any,
        name: str,
        kind: str,
        frame: Frame,
        *,
        signature: str,
        has_body: bool = True,
        return_type: str = "",
        doc: str = "",
    ) -> Frame:
        """Append the symbol `node` defines, spanning the node's lines, and return the frame
        its body reads in: a function's with a set of locals of its own, which starts as a
        copy of the enclosing body's when the function is local to one and so captures them;
        any other's with the locals around it."""
        names = (*frame.names, name)
        self.symbols.append(
            Symbol(
                qualified_name=f"{self.scope}::{'::'.join(names)}",
                name=name,
                kind=kind,
                signature=signature[:MAX_SIGNATURE],
                path=self.pf.path,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                doc_comment=doc,
                has_body=has_body,
                return_type=return_type,
            )
        )
        if kind == KIND_FUNCTION:
            local = set(frame.locals) if self.in_body(frame) else set()
        else:
            local = frame.locals
        return Frame(names, len(self.symbols) - 1, local)

    def site(self, node: Any, name: str, kind: str, frame: Frame) -> None:
        """Record a site of `kind` on the line of `node`, read in `frame`'s owner; an empty
        name, or a `bare` one that names a parameter or local, is none."""
        if name and not (kind == SITE_BARE and name in frame.locals):
            self.sites.append((node.start_point[0] + 1, name, kind, frame.owner))

    def in_body(self, frame: Frame) -> bool:
        """Whether `frame` reads inside a function body or the file's top-level statements,
        where a declared name is a local, not a member."""
        return frame.owner < 0 or self.symbols[frame.owner].kind == KIND_FUNCTION

    def doc_above(self) -> str:
        """The run of comments that ends on the line above the node `visit` reads, joined
        and cut at `MAX_DOC`; a blank line breaks the run, and a comment after code on its
        line is not in it. Read from the sibling list: a node's own `prev_named_sibling`
        walks its parent's children from the first. A node that is the only child of a
        wrapper starting where it starts reads the run above the wrapper."""
        parts: list[str] = []
        expect = self._node.start_point[0] - 1
        j = self._index - 1
        while j >= 0:
            sib = self._siblings[j]
            if sib.type not in self.COMMENT_TYPES or sib.end_point[0] != expect:
                break
            # code before it on its line, an opening brace included, makes it a trailing
            # comment; a UTF-8 BOM that opens the file is no code
            line_start = self.source.rfind(b"\n", 0, sib.start_byte) + 1
            if self.source[line_start : sib.start_byte].strip().removeprefix(codecs.BOM_UTF8):
                break
            parts.append(self.text(sib))
            expect = sib.start_point[0] - 1
            j -= 1
        return "\n".join(reversed(parts))[:MAX_DOC]


def squash(text: str) -> str:
    return " ".join(text.split())


__all__ = [
    "KIND_FUNCTION",
    "MAX_DOC",
    "MAX_SIGNATURE",
    "SITE_BARE",
    "SITE_CALL",
    "SITE_HERITAGE",
    "SITE_NEW",
    "SKIP",
    "Frame",
    "LaneWalk",
    "Skip",
    "squash",
]
