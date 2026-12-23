"""A branch's `embed_exclude` globs as one RE2 expression, for the reads that decide in
ClickHouse whether a row of its repository's store is one the branch embeds.

The globs mean what the ingest's `Denylist.embed_excluded` makes of them: a glob ending in
`/` names a directory, matched as a prefix of the path or as any inner run of its segments;
any other is matched by `fnmatch` against the whole path (`*` and `?` take `/` too) and, when it
holds no `/`, against the basename.
"""

from __future__ import annotations

from collections.abc import Iterable

# The characters RE2 reads as syntax outside a class; every other one stands for itself.
_SYNTAX = frozenset("\\.+*?()|[]{}^$")


def _literal(text: str) -> str:
    return "".join("\\" + c if c in _SYNTAX else c for c in text)


def _class(body: str, *, basename: bool) -> str:
    """An fnmatch class `[...]` (its body, `!` for negation) as an RE2 class; in a basename it
    takes no `/`."""
    negated = body.startswith("!")
    if negated:
        body = body[1:]
    inner = body.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    if inner.startswith("^"):
        inner = "\\" + inner
    if negated:
        return "[^" + ("/" if basename else "") + inner + "]"
    if basename:
        inner = inner.replace("/", "")
    return "[" + inner + "]" if inner else "(?:$.)"


def _fnmatch_re2(pattern: str, *, basename: bool) -> str:
    """`pattern` as fnmatch reads it, unanchored; within a basename no part takes `/`."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        i += 1
        if c == "*":
            out.append("[^/]*" if basename else ".*")
        elif c == "?":
            out.append("[^/]" if basename else ".")
        elif c == "[":
            j = i
            if j < n and pattern[j] == "!":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append("\\[")
            else:
                out.append(_class(pattern[i:j], basename=basename))
                i = j + 1
        else:
            out.append(_literal(c))
    return "".join(out)


def _glob_re2(pattern: str) -> str:
    if pattern.endswith("/"):
        return "(?:^|/)" + _literal(pattern.rstrip("/")) + "/"
    whole = "^" + _fnmatch_re2(pattern, basename=False) + "$"
    if "/" in pattern:
        return whole
    return whole + "|(?:^|/)" + _fnmatch_re2(pattern, basename=True) + "$"


def embed_exclude_re2(patterns: Iterable[str]) -> str:
    """One RE2 expression a path matches when one of `patterns` names it; "" for none."""
    return "|".join(f"(?:{_glob_re2(p)})" for p in patterns if p)
