"""The query-shape classifier: symbol, issue or hybrid, deterministic and
LLM-free. The routes and the history leg key on its answer."""

from __future__ import annotations

import re
from typing import Literal, NamedTuple

from server.code.app.symbol.resolve import parse_file
from server.code.domain.extract.name_scope import root_python_path

# Symbol-shaped: one token that looks like an identifier, a qualified name, a file
# path or a path:line, and nothing that reads like natural language.
# :: (C++/index-canonical) or . (python surface form) qualification both
# read as symbol-shaped: agents ask for python symbols the way python spells
# them (ClickHouseCluster.wait_zookeeper_to_start), and an exact lookup
# should not go through semantic search.
_QUALIFIED_RE = re.compile(r"^~?\w+((?:::|\.)~?\w+)+$")
_PACKAGE_RE = re.compile(
    r"(?:/\.)?[A-Za-z_]\w*(?:[.-]\w+)*::[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)*"
)


_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*$")


def is_code_word(token: str) -> bool:
    """Whether `token` is an identifier no prose word is spelled like: one with an
    underscore, or a capital after its first letter unless it is all capitals."""
    return bool(_IDENTIFIER_RE.match(token)) and (
        "_" in token or (any(c.isupper() for c in token[1:]) and not token.isupper())
    )


def names_symbol(token: str) -> bool:
    """Whether `token` can be a symbol's name; `app.py` reads as `module.member` too."""
    return bool(_QUALIFIED_RE.match(token)) or is_code_word(token)


def is_package_reference(token: str) -> bool:
    """A root package or hyphenated module is worth one exact read before hybrid search."""
    if token.startswith("/") and root_python_path(token.partition("::")[0]):
        return token.isascii() and _PACKAGE_RE.fullmatch(token[1:]) is not None
    return (
        (token.startswith("/.") or "-" in token)
        and token.isascii()
        and _PACKAGE_RE.fullmatch(token) is not None
    )


class SymbolProbe(NamedTuple):
    name: str
    intent: Literal["package", "declaration", "implementation"]
    call: bool = False


_MEMBER = r"[a-z_]\w*(?:(?:::|\.)[a-z_]\w*)+(?:\(\))?"
_REFERENCE = rf"(?:`{_MEMBER}`|{_MEMBER})"
_DEFINITION = re.compile(
    rf"(?:where\s+is\s+({_REFERENCE})\s+(?:declared|defined|implemented)"
    rf"|(?:(?:which|what)\s+file\s+(?:defines|declares|implements)"
    rf"|(?:show|find|locate|where\s+is)\s+(?:the\s+)?(?:definition|declaration|implementation)\s+of)"
    rf"\s+({_REFERENCE}))[.?]?",
    re.I | re.ASCII,
)


def symbol_probe(query: str, *, questions: bool) -> SymbolProbe | None:
    """An optional exact read. A miss leaves the original search intact."""
    token = query.strip()
    if is_package_reference(token):
        return SymbolProbe(token, "package")
    if not questions or len(token) > 512 or not (match := _DEFINITION.fullmatch(token)):
        return None
    start, end = match.span(1 if match[1] else 2)
    member = token[start:end].strip("`")
    # A lowercase dotted token can be a file. A bare name can omit an owner.
    if "::" not in member and member.islower() and not member.endswith("()"):
        return None
    request = (token[:start] + token[end:]).lower()
    return SymbolProbe(
        member.removesuffix("()"),
        "implementation" if "implement" in request else "declaration",
        member.endswith("()"),
    )


def classify_query_shape(query: str) -> str:
    """'symbol' | 'issue' | 'hybrid'. Deterministic, unit-tested; false hybrids are fine
    (they still find the symbol), false symbols are not (they'd skip semantic search) —
    so multi-word queries are never symbol. 'issue' is a hybrid query that reads like a
    bug report; every hybrid path treats it as hybrid, the history leg and the listwise
    pick key on it."""
    q = query.strip()
    if not q or " " in q:
        return "issue" if is_issue_shaped(q) else "hybrid"
    return "symbol" if names_symbol(q) or parse_file(q) else "hybrid"


# Issue-shaped: the vocabulary of a bug report (an error or exception was
# raised, a stack was printed, something crashed or failed), or a long
# prose description. Matched on
# lowercased word tokens by prefix so "crashes", "failed", "exceptions"
# count; the family is deliberately small — a false "issue" only adds a
# leg, a false "hybrid" only withholds one.
_ISSUE_MIN_WORDS = 12


_ISSUE_TOKEN_PREFIXES = (
    "error",
    "exception",
    "stack",
    "trace",
    "backtrace",
    "segfault",
    "sigsegv",
    "crash",
    "abort",
    "assert",
    "fail",
    "bug",
    "wrong",
    "incorrect",
    "unexpected",
    "regression",
    "hang",
    "leak",
    "timeout",
    "corrupt",
    "logical_error",
    "cannot",
    "panic",
    "broken",
)


_ISSUE_WORD_RE = re.compile(r"[A-Za-z_]+")


def is_issue_shaped(query: str) -> bool:
    """>= 12 words, or error/exception/stack vocabulary."""
    return len(query.split()) >= _ISSUE_MIN_WORDS or mentions_failure(query)


def mentions_failure(query: str) -> bool:
    """Check the issue vocabulary independently of the length of the question."""
    for m in _ISSUE_WORD_RE.finditer(query.lower()):
        w = m.group(0)
        if any(w.startswith(p) for p in _ISSUE_TOKEN_PREFIXES):
            return True
    return False
