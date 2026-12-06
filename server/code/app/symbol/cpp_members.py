"""What a changed C++ line outside every function declares, read off its text: a member of
the class whose body holds it, and the function a prototype declares.

`diff.place_lines` places such a line on the class, and a prototype on the function the
index holds too, so a claim about that definition decides the line. A line that only
shapes a scope (a brace, a class head, an access specifier, `using`, `friend`, a
namespace or preprocessor line), one holding a comment delimiter and one a macro
continues stay changes in no definition: they can move unchanged code into another scope
or change what an unchanged line means, which no claim about one definition shows.
"""

from __future__ import annotations

import re

# A line that shapes a scope rather than declare a member of it.
_SCOPE_LINE = re.compile(
    r"\s*(?:#|[{};,\s]*$|(?:public|protected|private)\s*:|(?:using|friend|namespace)\b"
    r"|(?:template\s*<.*>\s*)?(?:class|struct|union|enum)\b[^;]*$)"
)
# The head of a function declaration: the declarator's name and the `(` after it, with
# the words before it (the return type and specifiers) spelled as names, `::`, `<>`, `*`,
# `&` and `[]` only, so an assignment, a call's object or a cast is no head.
_HEAD = re.compile(
    r"\s*(?P<type>(?:[\w:<>,*&\[\]]+\s+)*?)[*&]*(?P<name>~?[A-Za-z_]\w*)\s*\((?P<rest>.*)"
)
# A line that starts a statement of a function body.
_STATEMENT = re.compile(
    r"\s*(?:(?:return|throw|co_return|co_yield|co_await|if|else|for|while|do|switch|case"
    r"|break|continue|goto|try|catch)\b|default\s*:)"
)
# Words that open a statement, which a declaration's type cannot hold.
_STATEMENT_WORDS = frozenset(
    "return throw co_return co_yield co_await new delete case else goto do if for while "
    "switch sizeof alignof decltype typeid static_assert operator".split()
)


def member_line(text: str) -> bool:
    """Whether a changed line of a class body, outside every function, declares a member
    of the class: it shapes no scope (`_SCOPE_LINE`), starts no statement (`return x;`
    is a line of a method the parser did not read), holds no comment delimiter, does not
    end with `\\` or `??/`, and opens and closes as many braces as it holds, so it
    neither starts nor ends a scope (`void f() { g(); }` does neither)."""
    s = text.rstrip()
    if _SCOPE_LINE.match(s) or "/*" in s or "*/" in s or s.endswith(("\\", "??/")):
        return False
    if _STATEMENT.match(s):
        return False
    return s.count("{") == s.count("}")


def declared_name(text: str, *, in_class: bool) -> str:
    """The name a line declares as a function, '' when it declares none: a prototype on one
    line (`bool isEmpty(const Rows & rows) const;`, `static T f(X x);`), and in a class
    body also the first line of one the next lines continue (`void setRange(`) and a
    constructor, which names no type. Outside a class the line must name a return type.
    A name spelled in capitals is a macro (`DECLARE(...)`), and one after a word that
    opens a statement (`return f(x);`) is a call."""
    m = _HEAD.match(text)
    if m is None:
        return ""
    name, words, rest = m["name"], m["type"].split(), m["rest"].rstrip()
    if name.isupper() or name in _STATEMENT_WORDS or _STATEMENT_WORDS.intersection(words):
        return ""
    if "{" in rest:
        return ""
    if rest.endswith(";"):
        return name if in_class or words else ""
    return name if in_class and (rest == "" or rest.endswith(",")) else ""
