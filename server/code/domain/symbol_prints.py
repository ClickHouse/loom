"""A definition's prints taken from its lines, for a language with no tree-sitter grammar
here (`declaration.has_grammar` is False: SQL, proto, Prisma, GraphQL, Thrift, C#, Kotlin,
Ruby, Markdown, …).

The fingerprint rules stand for a declaration they cannot parse by its whole text
(`declaration.Member.unparsed`), so a comment fixed in a SQL table or a C# class would
read as a change of its head. Here each language's comments are blanked by one scan that
skips its strings, and the prints are read from what is left:

- `body`: the text as written;
- `doc_blind`: the text without comments, every run of whitespace one space, so a comment
  edit, a reflow or a reindent leaves it;
- `sig`: its first line left, the definition's name written `_`, so a rename is a rename
  and not a change of its head;
- `own`: `doc_blind`'s text with each direct child definition (a method, a nested type, a
  SQL column) written as its name and head line, so a child's body edit leaves it while a
  child added, removed, renamed or retyped, or a line of the container's own (a proto
  field, a C# property, which the index does not list) moves it;
- `members_sig`: the direct children's names and head lines alone ('' with none), the
  print a tree-sitter lane takes from `Definition.members_sig`.

A language with no comment syntax here (Markdown, plain text) only has its whitespace
folded: a comment edit there is a change. Memory links and document anchors do not read
these prints, so a rule here changes none of theirs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, NamedTuple

from server.code.domain.anchor import Definition, bare_name
from server.code.domain.anchor_state import fingerprint

# Bump with any rule below and with any change to the prints a row holds: rows printed
# under another version are printed again. Version 1 holds members_sig.
PRINTS_VERSION: Final = 1


class Prints(NamedTuple):
    """The five prints that tell a definition's material change from a quiet one, from
    either source: its tree-sitter parse (`Definition`) or `symbol_prints`."""

    sig: str
    doc_blind: str
    own: str
    body: str
    members_sig: str


@dataclass(frozen=True, slots=True)
class CommentSyntax:
    line: tuple[str, ...] = ()  # line-comment prefixes
    block: tuple[tuple[str, str], ...] = ()  # block-comment delimiters
    # string delimiters, one character each: a comment marker inside a string is text
    quotes: tuple[str, ...] = ('"', "'")
    # text that starts like a comment and is code
    code: tuple[str, ...] = ()


_C_BLOCK = (("/*", "*/"),)
_C_LIKE = CommentSyntax(("//",), _C_BLOCK)
_C_AND_HASH = CommentSyntax(("//", "#"), _C_BLOCK)
# a single-file component's script and its markup
_COMPONENT = CommentSyntax(("//",), (*_C_BLOCK, ("<!--", "-->")), quotes=('"', "'", "`"))

# keyed by the language the index names a path by (`anchor.language`)
COMMENT_SYNTAX: Final[Mapping[str, CommentSyntax]] = {
    "sql": CommentSyntax(("--",), _C_BLOCK),
    **dict.fromkeys(
        ("csharp", "kotlin", "swift", "scala", "proto", "prisma", "flatbuffers"), _C_LIKE
    ),
    **dict.fromkeys(("jsonnet", "hcl", "thrift"), _C_AND_HASH),
    "php": CommentSyntax(("//", "#"), _C_BLOCK, code=("#[",)),  # `#[...]` is an attribute
    "graphql": CommentSyntax(("#",)),
    # `=begin` and `=end` open and close a comment only at a line's start: `x=begin_at` is code
    "ruby": CommentSyntax(("#",), (("\n=begin", "\n=end"),)),
    "shell": CommentSyntax(("#",), code=("$#", "${#")),  # the argument count, a length
    "config": CommentSyntax(("#",)),
    "lua": CommentSyntax(("--",), (("--[[", "]]"),)),
    **dict.fromkeys(("vue", "svelte", "astro"), _COMPONENT),
    "angular_template": CommentSyntax(block=(("<!--", "-->"),)),
    # `x'` is the next value of x, not a string
    "tla": CommentSyntax(("\\*",), (("(*", "*)"),), quotes=('"',)),
    # the `}}` after a comment's `*/` stays as text: it does not change with the comment
    "gotemplate": CommentSyntax(block=(("{{/*", "*/"), ("{{- /*", "*/"))),
}


def _scanner(syntax: CommentSyntax) -> re.Pattern[str]:
    """One left-to-right pass: code that starts like a comment, comments (the `comment`
    group) and strings, in that order where two start at one place, and a block before
    a line comment (Lua's `--[[` is no `--`). A string ends at its closing quote or at
    the end of its line, so a stray quote cannot hide the comments of the lines after
    it; an unclosed block comment runs to the end."""
    comments = [
        *(f"{re.escape(a)}(?s:.*?)(?:{re.escape(b)}|\\Z)" for a, b in syntax.block),
        *(f"{re.escape(p)}[^\\n]*" for p in syntax.line),
    ]
    strings = [f"{q}(?:\\\\.|[^{q}\\\\\\n])*{q}?" for q in map(re.escape, syntax.quotes)]
    code = [re.escape(c) for c in syntax.code]
    return re.compile("|".join([*code, f"(?P<comment>{'|'.join(comments)})", *strings]))


_SCANNERS: Final = {language: _scanner(s) for language, s in COMMENT_SYNTAX.items()}


def _blank(m: re.Match[str]) -> str:
    """A comment as one space and the line breaks it held; a string or code as written."""
    if m.group("comment") is None:
        return m.group()
    return " " + "\n" * m.group().count("\n")


def _uncommented(text: str, language: str) -> str:
    """`text` with its comments blanked, every line still at its place."""
    scanner = _SCANNERS.get(language)
    return text if scanner is None else scanner.sub(_blank, text)


def _folded(text: str) -> str:
    return " ".join(text.split())


def clean(text: str, language: str) -> str:
    """`text` without the comments `language` writes, every run of whitespace one space."""
    return _folded(_uncommented(text, language))


def _head(lines: Sequence[str]) -> str:
    """The first line that holds more than whitespace, folded; '' when none does."""
    return next((folded for t in lines if (folded := _folded(t))), "")


def _children(d: Definition, defs: Sequence[Definition]) -> list[Definition]:
    """The definitions directly inside `d`, in line order: within its lines and not within
    another of them. One that spans exactly the lines of another is not inside it (a SQL
    table and its statement, two columns on one line)."""
    span = (d.start_line, d.end_line)
    inside = sorted(
        (
            c
            for c in defs
            if d.start_line <= c.start_line
            and c.end_line <= d.end_line
            and (c.start_line, c.end_line) != span
        ),
        key=lambda c: (c.start_line, -c.end_line),
    )
    out: list[Definition] = []
    for c in inside:
        last = out[-1] if out else None
        if (
            last is not None
            and c.end_line <= last.end_line
            and (c.start_line, c.end_line) != (last.start_line, last.end_line)
        ):
            continue  # within the child before it
        out.append(c)
    return out


def symbol_prints(
    d: Definition, defs: Sequence[Definition], lines: Sequence[str], language: str
) -> Prints:
    """`d`'s prints from `lines` (its file's) under `language`'s comment syntax; `defs` are
    the file's definitions, of which those directly inside `d` are its children."""
    first = d.start_line
    text = "\n".join(lines[first - 1 : d.end_line])
    bare = _uncommented(text, language).split("\n")
    children = _children(d, defs)
    heads = [
        (bare_name(c.name), _head(bare[c.start_line - first : c.end_line - first + 1]))
        for c in children
    ]
    # each child's lines as one line naming it; `d`'s first line is its own head, kept
    # whole even when a child starts on it
    own: list[str] = []
    at = 0
    for c, (child, head) in zip(children, heads, strict=True):
        start, end = max(c.start_line - first, 1), c.end_line - first + 1
        if start >= end:
            continue
        own.extend(bare[at:start])
        own.append(f"{child} {head}")
        at = max(at, end)
    own.extend(bare[at:])
    name = bare_name(d.name)
    sig = _head(bare)
    if name:
        sig = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "_", sig)
    return Prints(
        sig=fingerprint([sig]),
        doc_blind=fingerprint([_folded("\n".join(bare))]),
        own=fingerprint([_folded("\n".join(own))]),
        body=fingerprint([text]),
        members_sig=fingerprint([f"{n}\0{h}" for n, h in heads]),
    )
