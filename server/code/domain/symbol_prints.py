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
- `sig`: its head (`_head`: its attributes, the line naming it with a wrapped parameter
  list's lines, up to its body);
- `own`: `doc_blind`'s text with each direct child definition (a method, a nested type, a
  SQL column) written as its name and head, so a child's body edit leaves it while a
  child added, removed, renamed or retyped, or a line of the container's own (a proto
  field, a C# auto-property, which the index does not list) moves it;
- `members_sig`: the direct children's names and heads alone ('' with none), the print a
  tree-sitter lane takes from `Definition.members_sig`.

Every print but `body` writes the definition's own name `_`, so a definition the follow
finds renamed reads renamed, not changed. In a language whose whitespace beside
punctuation is layout (`_FREE_SPACING`), every print but `body` also drops most of that
whitespace, by the rule `_kept` states: `id : ID!` prints as `id:ID!`.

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

# Bump with any rule below and with any change to the prints a row holds (a tree-sitter
# lane's `Definition.head_hash` included): rows printed under another version are
# printed again.
PRINTS_VERSION: Final = 3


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
    "sql": CommentSyntax(("--",), (*_C_BLOCK, ("{#", "#}"))),  # `{# #}`: a dbt model's Jinja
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


# The languages whose lexer splits tokens at punctuation, so whitespace beside it is
# layout, as `_kept` states: `id : ID!` is `id: ID!`. Ruby and the shell are not among
# them (a space there separates a call's arguments: `f -1` is not `f - 1`), nor Swift (it
# decides whether an operator is prefix, postfix or infix), Scala (an identifier can end
# in operator characters after `_`: `empty_? : Boolean` is not `empty_?: Boolean`), YAML
# (`key:value` is no pair) or markup, whose text keeps its spaces.
_FREE_SPACING: Final = frozenset(
    {
        "sql",
        "proto",
        "thrift",
        "prisma",
        "flatbuffers",
        "graphql",
        "csharp",
        "kotlin",
        "php",
        "jsonnet",
        "hcl",
    }
)


def _strings(syntax: CommentSyntax) -> str:
    """The pattern of a string: from its quote to the closing one or the end of its line,
    so a stray quote cannot hide the comments of the lines after it."""
    return "|".join(f"{q}(?:\\\\.|[^{q}\\\\\\n])*{q}?" for q in map(re.escape, syntax.quotes))


def _scanner(syntax: CommentSyntax) -> re.Pattern[str]:
    """One left-to-right pass: code that starts like a comment, comments (the `comment`
    group) and strings (the `string` group), in that order where two start at one place,
    and a block before a line comment (Lua's `--[[` is no `--`). An unclosed block comment
    runs to the end."""
    comments = [
        *(f"{re.escape(a)}(?s:.*?)(?:{re.escape(b)}|\\Z)" for a, b in syntax.block),
        *(f"{re.escape(p)}[^\\n]*" for p in syntax.line),
    ]
    code = [re.escape(c) for c in syntax.code]
    return re.compile(
        "|".join([*code, f"(?P<comment>{'|'.join(comments)})", f"(?P<string>{_strings(syntax)})"])
    )


_SCANNERS: Final = {language: _scanner(s) for language, s in COMMENT_SYNTAX.items()}
# the characters `_kept` reads on either side of a whitespace run
_OPERATORS: Final = frozenset("-+*/%=<>!&|^~?.")
_SIGNS: Final = frozenset("-+")
_BEFORE_SIGN: Final = frozenset("=<>*/")
# `_LAYOUT` matches a string, or a whitespace run with punctuation on either side, for
# `_kept` to print. It runs over the lines before they are folded, so a string ends at its
# line. Each whitespace alternative matches a run only from its first character (`(?<!`
# before a possessive `\s++`): one free to start inside a run would read the rest of it
# again from each of its characters, quadratic in a run between two words, which neither
# matches.
_LAYOUT: Final = {
    language: re.compile(
        f"(?P<string>{_strings(COMMENT_SYNTAX[language])})"
        r"|(?<![\w\s])\s++|(?<!\s)\s++(?![\w\s])"
    )
    for language in _FREE_SPACING
}


def _blank(m: re.Match[str]) -> str:
    """A comment as one space and the line breaks it held; a string or code as written."""
    if m.group("comment") is None:
        return m.group()
    return " " + "\n" * m.group().count("\n")


def _uncommented(text: str, language: str) -> str:
    """`text` with its comments blanked, every line still at its place."""
    scanner = _SCANNERS.get(language)
    return text if scanner is None else scanner.sub(_blank, text)


def _spaced(m: re.Match[str]) -> str:
    """A string as spaces, so what follows it keeps its column; a comment or code as
    written."""
    return m.group() if m.group("string") is None else " " * len(m.group())


def _unquoted(text: str, language: str) -> str:
    """`text` with its strings blanked: a name, a bracket or a `{` quoted in it is text,
    not code. A string ends at its line, so every line keeps its length."""
    scanner = _SCANNERS.get(language)
    return text if scanner is None else scanner.sub(_spaced, text)


def _folded(text: str) -> str:
    return " ".join(text.split())


def _kept(m: re.Match[str]) -> str:
    """What `_LAYOUT` matched, as a print holds it, by the layout rule of a
    `_FREE_SPACING` language, which the other comments here point to:

    - A string, from a quote to the next same quote on its line or to the line's end
      (`_strings`), is held as written; `_printed`'s fold then makes each of its
      whitespace runs one space (`'a  b'` prints as `'a b'`). So on a later line of a
      multi-line string or a heredoc the text outside such quotes is code: in
      `It's late, isn't it , sorry` the string is `'s late, isn'`, and the last space is
      dropped. On the line a multi-line string closes on, its closing quote opens a string
      as any quote there does, so `c' AS t` does not print as `c'AS t`.
    - A whitespace run beside a character that is no word character is dropped:
      `id : ID!` is `id:ID!`. A run between two word characters is no match and stays:
      `NOT NULL` is not `NOTNULL`.
    - But a run between two `_OPERATORS` is kept, as two can join one operator (`i++ + j`
      is not `i + ++j`). It is kept also where the two join none (`x = !y`, `$a . -1`): an
      extra flag costs less than a missed one. But a run between one of `_BEFORE_SIGN`
      and a sign is dropped, as those join no operator outside the limits below:
      `x = -1` is `x=-1`, while `- -1` is not `--1` and PostgreSQL reads `%-` as one
      operator.

    Known limits, spaces that change the code printed as layout: PostgreSQL joins a sign
    to an operator that holds one of ~ ! @ # % ^ & | ` ? (`!=-`, `@>-`) and to the operator
    characters after the sign (`<->`), and HCL's `<<-` opens a heredoc, so `!= -1` prints
    as `!=-1`, `a <-> b` as `a < -> b` and `<<-EOT` as `<< -EOT`. `#`, `@` and a backtick
    are no `_OPERATORS`, so `x # -1` prints as `x #-1`, though PostgreSQL reads `#-` as one
    operator. PHP's `1 . 2`, a concatenation, prints as the number `1.2`.
    """
    if m.group("string") is not None:
        return m.group()
    text, start, end = m.string, m.start(), m.end()
    before, after = text[start - 1 : start], text[end : end + 1]
    joins = before in _OPERATORS and after in _OPERATORS
    return m.group() if joins and not (before in _BEFORE_SIGN and after in _SIGNS) else ""


def _printed(text: str, own_name: re.Pattern[str] | None, language: str) -> str:
    """`text`'s lines as a print holds them: laid out by `_kept` where `language` makes
    whitespace beside punctuation layout, folded, and the definition's own name
    (`own_name`) written `_`."""
    layout = _LAYOUT.get(language)
    text = _folded(text if layout is None else layout.sub(_kept, text))
    return text if own_name is None else own_name.sub("_", text)


def clean(text: str, language: str) -> str:
    """`text` without the comments `language` writes, every run of whitespace one space."""
    return _folded(_uncommented(text, language))


def clean_lines(text: str, language: str) -> list[str]:
    """`text`'s lines, each as `clean` gives it: comments are removed from the whole text
    first, so a line inside a block comment that opened on an earlier line is blank."""
    return [_folded(line) for line in _uncommented(text, language).split("\n")]


# a line that starts with one is an attribute or an annotation: `[HttpGet]`, `@Override`,
# `#[Route('/x')]`
_ANNOTATIONS = ("[", "@", "#[")
# what a head ends at after the name: a line break outside parentheses, a body's `{` or
# `=>`, and `=` once a parameter list closed (`fun total() = a + b`); before that, `=`
# binds a value (`M.total = function(a, b)`), which stays in the head as a constant's
# does on the grammar lanes
_HEAD_ENDS = re.compile(r"[(){\n]|=>|(?<![=!<>])=(?!=)")
# the languages whose definition's head is its first line: a SQL table's `(` opens its
# columns, a Markdown heading is one line
_LINE_HEADS = frozenset({"sql", "doc"})
# a SQL function's or procedure's head runs on through its parameters and what it
# returns, to its body: `AS` or `IS` (PL/SQL), `BEGIN` or `$$`. ClickHouse writes a
# function's parameters after its `AS` (`AS (x, k) -> k * x`): an `AS` before a `(`
# stays in the head, which then ends at the `->`. An aggregate keeps its first line,
# which holds its argument types (`CREATE AGGREGATE sum_sq (int) (`)
_SQL_ROUTINES = frozenset({"function", "procedure"})
_SQL_ROUTINE_ENDS = re.compile(r"[()]|\b(?:AS|IS)\b(?!\s*\()|\bBEGIN\b|\$\$|->", re.IGNORECASE)


def _head(lines: Sequence[str], name: str, language: str, kind: str) -> str:
    """A definition's head from its comment-blanked lines, without its blank lines and
    not folded (`_printed` folds it); '' when all are blank. It runs from its first line
    holding more than whitespace through the attribute and annotation lines before the
    line naming it, and from the name on through the lines a parenthesis stays open over
    (a wrapped parameter list), up to its body. Where it names, nests and ends is read
    outside strings: `@GetMapping("/orders")` does not name `orders`. A SQL function's or
    procedure's head ends at its body; any other SQL or Markdown head is its first line."""
    rows = [row for row in lines if row.strip()]
    routine = language == "sql" and kind in _SQL_ROUTINES
    if not rows or language in _LINE_HEADS and not routine:
        return rows[0] if rows else ""
    code = _unquoted("\n".join(rows), language).split("\n")
    named = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)") if name else None
    i, depth = 0, 0  # depth: the brackets an attribute left open
    while True:
        found = named.search(code[i]) if named else None
        if found or i + 1 == len(rows):
            break
        if depth <= 0 and not code[i].lstrip().startswith(_ANNOTATIONS):
            break
        depth += sum(map(code[i].count, "([")) - sum(map(code[i].count, ")]"))
        i += 1
    text = "\n".join(rows[i:])
    end, depth, closed = len(text), 0, False
    ends = _SQL_ROUTINE_ENDS if routine else _HEAD_ENDS
    for mark in ends.finditer("\n".join(code[i:]), found.end() if found else 0):
        if mark[0] == "(":
            depth += 1
        elif mark[0] == ")":
            depth -= 1
            closed = closed or depth == 0
        elif depth <= 0 and (mark[0] != "=" or closed):
            end = mark.start()
            break
    return "\n".join([*rows[:i], text[:end]])


def direct_children(d: Definition, defs: Sequence[Definition]) -> list[Definition]:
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
    children = direct_children(d, defs)
    heads = []
    for c in children:
        child_name = bare_name(c.name)
        rows = bare[c.start_line - first : c.end_line - first + 1]
        heads.append((child_name, _head(rows, child_name, language, c.kind)))
    # each child's lines as one line naming it; `d`'s first line is its own head, kept
    # whole even when a child starts on it
    own: list[str] = []
    at = 0
    for c, (child_name, head) in zip(children, heads, strict=True):
        start, end = max(c.start_line - first, 1), c.end_line - first + 1
        if start >= end:
            continue
        own.extend(bare[at:start])
        own.append(f"{child_name} {head}")
        at = max(at, end)
    own.extend(bare[at:])
    name = bare_name(d.name)
    own_name = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)") if name else None

    def printed(s: str) -> str:
        return _printed(s, own_name, language)

    return Prints(
        sig=fingerprint([printed(_head(bare, name, language, d.kind))]),
        doc_blind=fingerprint([printed("\n".join(bare))]),
        own=fingerprint([printed("\n".join(own))]),
        body=fingerprint([text]),
        # a child named as its container is renamed with it (a C# constructor)
        members_sig=fingerprint([f"{printed(n)}\0{printed(h)}" for n, h in heads]),
    )
