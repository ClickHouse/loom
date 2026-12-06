"""What a changed C++ line outside every function declares, read off its text: a member of
the class whose body holds it, and the function a prototype declares.

`diff.place_lines` places such a line on the class, and a prototype on the function the
index holds too, so a claim about that definition decides the line. Only a line shaped
as a declaration is a member line. A line that shapes a scope (a brace, a class head or
its base clause, an access specifier, `using`, `friend`, a namespace, preprocessor or
compound statement line), one that may open or close a comment or a string the diff
leaves as it was, a statement and a macro call stay changes in no definition: they can
move unchanged code into another scope or change what an unchanged line means, which no
claim about one definition shows.
"""

from __future__ import annotations

import re

# A C++ member declaration: one word or more of its type and specifiers (names, `::`,
# `<>`, `,` and `[]`), each followed by spaces, `*` or `&`, then its declarator's name,
# then what may follow a name in a declaration (`;`, `=`, `(`, `{`, `[`, `,`, or `:` of
# a bit-field). A word holds none of the characters that follow it, so a line splits
# into words one way and a line that is no declaration fails in time linear in it; a
# type holding `*` inside its brackets (`std::vector<int*>`) is not read.
_DECLARATION = re.compile(r"\s*(?:[A-Za-z_][\w:<>,\[\]]*[\s*&]+)+~?[A-Za-z_]\w*\s*[;=({\[,:]")
# A special member's head, which names no type: `explicit Widget(int w);`, `~Widget();`.
_SPECIAL = r"\s*(?:(?:explicit|constexpr|inline|virtual)\s+)*~?{name}\s*\("
# What ends a prototype without a body: `= default;`, `= delete;`, `= 0;`.
_NO_BODY = re.compile(r"=\s*(?:default|delete|0)\s*;\s*$")
# Words that shape a scope or open a statement wherever they sit on a C++ line.
_CPP_SCOPE_WORDS = re.compile(
    r"\b(?:using|friend|namespace|public|protected|private|class|struct|union|enum"
    r"|template|typedef|return|throw|co_return|co_yield|co_await|if|else|for|while|do"
    r"|switch|case|default|break|continue|goto|try|catch|operator"
    # which function a call through a base reaches, and a template head's lines, which
    # belong to the template below them
    r"|virtual|override|final|typename|requires|concept)\b"
)
# The head of a function declaration: the declarator's name and the `(` after it, with
# the words before it (the return type and specifiers) spelled as names, `::`, `<>`, `*`,
# `&` and `[]` only, so an assignment, a call's object or a cast is no head.
_HEAD = re.compile(
    r"\s*(?P<type>(?:[\w:<>,*&\[\]]+\s+)*?)[*&]*(?P<name>~?[A-Za-z_]\w*)\s*\((?P<rest>.*)"
)
# Words a declaration's type cannot hold.
_STATEMENT_WORDS = frozenset(
    "return throw co_return co_yield co_await new delete case else goto do if for while "
    "switch sizeof alignof decltype typeid static_assert operator".split()
)
# A string or character literal, whose text says nothing about the line's shape, and the
# opener of a raw string, which may span lines.
_STRING = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'")
_RAW_STRING = re.compile(r'R"')
# What a constant's direct initializer may start with, which a parameter cannot.
_LITERAL_START = (*"\"'0123456789-+.{", 'R"', 'u8"', 'L"')


def member_line(text: str, *, owner: str = "") -> bool:
    """Whether a changed C++ line outside every function declares one thing whole: a
    member of the class whose body holds it, or at file scope a prototype or a
    variable. It is shaped as a declaration (`_DECLARATION`: `int width = 0;`,
    `bool empty() const;`) or as the head of a special member of class `owner`
    (`Widget(int w);`), whole on the line: it ends with `;`, and every bracket it opens
    it closes and none it did not open, so it continues no prototype or template head
    above it. Outside its string literals it holds no word that shapes a scope or opens
    a statement (`_CPP_SCOPE_WORDS`), no `#`, `/*` or `*/`, no raw string (it may span
    lines) and no quote a literal does not close."""
    s = text.rstrip()
    if s.endswith(("\\", "??/")):
        return False
    if _RAW_STRING.search(s):
        return False
    s = _STRING.sub('""', s)
    if "/*" in s or "*/" in s or "#" in s or s.count('"') % 2:
        return False
    code = _NO_BODY.sub(";", s.split("//", 1)[0])
    special = owner != "" and re.match(_SPECIAL.format(name=re.escape(owner)), code)
    if not (special or _DECLARATION.match(code)) or _CPP_SCOPE_WORDS.search(code):
        return False
    if not code.rstrip().endswith(";"):
        return False
    for opens, closes in ("()", "[]", "{}", "<>"):
        depth = 0
        for c in code.replace("->", ""):
            depth += 1 if c == opens else -1 if c == closes else 0
            if depth < 0:
                return False
        if depth:
            return False
    return True


def names_call(text: str) -> bool:
    """Whether a C++ line names something right before a `(` the way a prototype, a call
    or a constructor does (`_HEAD`): a line of a class body that does is a function's
    declaration or nothing of the class's own."""
    return _HEAD.match(text.split("//", 1)[0]) is not None


def declared_name(text: str, *, in_class: bool) -> str:
    """The name a C++ line declares as a function, '' when it declares none: a prototype on
    one line (`bool isEmpty(const Rows & rows) const;`, `static T f(X x);`), and in a
    class body also a constructor, which names no type. Outside a class the line must
    name a return type, and what follows the `(` must not start with a literal, which
    makes the line a constant built by a constructor (`static const std::regex
    re("a+");`). A name spelled in capitals is a macro (`DECLARE(...)`), and one after a
    word that opens a statement (`return f(x);`) is a call. A trailing `//` comment is
    not read."""
    m = _HEAD.match(text.split("//", 1)[0])
    if m is None:
        return ""
    name, words, rest = m["name"], m["type"].split(), m["rest"].rstrip()
    if name.isupper() or name in _STATEMENT_WORDS or _STATEMENT_WORDS.intersection(words):
        return ""
    if "{" in rest:
        return ""
    if not rest.endswith(";"):
        return ""
    if not in_class and (not words or rest.lstrip().startswith(_LITERAL_START)):
        return ""
    return name
