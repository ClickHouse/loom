"""Corroborate a caller and the Go helper that propagates a named error."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_links import _OTHER_INTENT, Link
from loom.file_selection import _locations, _ordered_anchors, _parts, _root, _spelling

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_sources import _Document


_QUESTION = re.compile(
    r"(?:(?:(?:an?|the) )?(?:(?:bad|invalid|malformed|missing|corrupt|unsupported|empty) )?"
    r"([a-z]{4,}) (?:passed|sent|given|supplied|provided|fed) to "
    r"([\w.]+)((?: [a-z]+){0,8})\. )?where does ([\w.]+) (?:delegate|hand off) "
    r"(?:(?:an?|the) )?([a-z]{4,}) ([a-z]{4,}),? "
    r"and (?:which|what) (?:helper|function|method) (?:returns|propagates) "
    r"(?:(?:an?|the) )?([a-z]{4,}) (?:error|failure)\??",
    re.I | re.ASCII,
)
_OTHER = re.compile(
    r"\b(?:if|unless|except|or|not|no|never|before|after|instead|without|but|then|while|when|during|between)\b",
    re.I,
)
_MAX_LINKS = 256


def _bounded(catalog: FileCatalog) -> bool:
    # Limit the temporary line lists as well as the number of function pairs.
    return (
        len(catalog._links) <= _MAX_LINKS
        and sum(m.loc for m in catalog._modules if m.path.endswith(".go")) <= 65_536
    )


def _roots(word: str) -> set[str]:
    """Include the verb behind a noun such as validation or compression."""
    word = word.lower()
    roots = {_root(word)}
    for suffix, replacement in (("ion", ""), ("ation", ""), ("sion", "t"), ("tration", "ter")):
        if word.endswith(suffix):
            roots.add(word[: -len(suffix)] + replacement)
    return {w for w in roots if len(w) >= 4}


class Evidence(NamedTuple):
    actions: frozenset[bytes]
    operations: frozenset[bytes]


class Delegation(NamedTuple):
    link: Link
    subjects: tuple[str, ...]
    action: str
    operation: str

    def paths(
        self,
        evidence: Mapping[Link, Evidence],
        docs: tuple[_Document, ...],
        digest: Callable[[str], bytes],
    ) -> tuple[str, ...]:
        proof = evidence.get(self.link)
        if not proof or not any(digest(w) in proof.operations for w in _roots(self.operation)):
            return ()
        if not any(digest(w) in proof.actions for w in _roots(self.action)):
            return ()
        paths = self.link.caller.path, self.link.target.path
        text = next(doc.positions for doc in docs if doc.path == self.link.caller.path)
        for subject in self.subjects:
            if not any(digest(w) in text for w in _roots(subject)):
                return ()
        return paths


def delegated_error(catalog: FileCatalog, query: str) -> Delegation | None:
    """Require a single named caller and one directed call before reading source."""
    if not catalog._links or len(query) > 256 or not query.isascii():
        return None
    text = query.replace("::", ".")
    match = _QUESTION.fullmatch(text)
    if (
        not match
        or not _bounded(catalog)
        or _OTHER_INTENT.search(text)
        or _OTHER.search(text)
        or text.lower().count(" and ") != 1
    ):
        return None
    names = _ordered_anchors(text)
    if len(names) != 1:
        return None
    name = names[0]
    callers = catalog._matches(name)
    if len(callers) != 1:
        return None
    caller = callers[0]
    links = [link for link in catalog._links if link.caller == caller and link.kind == "calls"]
    if len(links) != 1:
        return None
    link = links[0]
    target = link.target
    if (
        any(
            not row.path.endswith(".go") or row.kind != "function" or "::" not in row.qualified
            for row in (caller, target)
        )
        or not _locations(query, (caller.path, target.path))
        or len(catalog._matches(target.qualified.replace("::", "."))) != 1
    ):
        return None
    context, recipient, effect, subject, topic, action, operation = match.groups()
    subjects: tuple[str, ...]
    # A name in an earlier sentence must receive the same input the question describes.
    if context:
        if recipient != name or context.lower() != topic.lower():
            return None
        if effect:
            words = effect.lower().split()
            owner = caller.qualified.split("::")[-2].lower()
            if owner not in words or not {"error", "failure", "fails"}.intersection(words):
                return None
        subjects = (topic,) if subject in ("it", name) else (topic, subject)
    elif subject == name and _root(topic) in _parts(caller.name) | _parts(target.name):
        # Both names are checked against the selected source headers.
        subjects = ()
    else:
        return None
    return Delegation(link, subjects, action, operation)


_HEADER = re.compile(r"func (?:\(\w+ \*?(\w+)\) )?(\w+)\(")
_ASSIGN = re.compile(r"[\w.]+, +([\w.]+) +:?= +(?:(\w+)\.)?(\w+)\([^()]*\)")


def _body(lines: list[str], row: _Declaration) -> list[str]:
    start, end = row.start, row.end
    if row.tier != "treesitter" or start < 1 or not 2 <= end - start <= 48 or end > len(lines):
        return []
    body = lines[start - 1 : end]
    if any(len(s) > 512 or "`" in s for s in body):
        return []
    header = _HEADER.match(body[0])
    if not header or not body[0].rstrip().endswith("{") or body[-1].rstrip() != "}":
        return []
    receiver, name = header.groups()
    expected = [receiver, name] if receiver else [name]
    if row.name != name or row.qualified.split("::")[1:] != expected:
        return []
    depth = 1
    for line in body[1:-1]:
        code = line.partition("//")[0]
        depth += code.count("{") - code.count("}")
        if depth < 1 or "func" in code:
            return []
    if depth != 1:
        return []
    return [s.strip() for s in body]


def _assigns(caller: list[str], a: _Declaration, b: _Declaration) -> bool:
    # Another local call may not appear among the cross-file links.
    calls = [m for line in caller if (m := _ASSIGN.fullmatch(line)) and m[1] != "_"]
    if len(calls) != 1:
        return False
    _, receiver, name = calls[0].groups()
    if name != b.name:
        return False
    owners = b.qualified.split("::")[1:-1]
    if not owners:
        return (
            not receiver
            and a.path.rpartition("/")[0] == b.path.rpartition("/")[0]
            and a.qualified.partition("::")[0] == b.qualified.partition("::")[0]
        )
    # Accept a method on a typed parameter only.
    return bool(
        receiver
        and len(owners) == 1
        and re.search(rf"\b{re.escape(receiver)} \*?(?:\w+\.)?{re.escape(owners[0])}\b", caller[0])
    )


def _actions(lines: list[str], helper: _Declaration) -> set[str]:
    # Take the leading action or returned object, not unrelated words in a comment.
    actions = set(_spelling(helper.name)[:1])
    if helper.start > 1:
        line = lines[helper.start - 2]
        # A doc can wrap onto another line.
        for i in range(helper.start - 3, max(-1, helper.start - 6), -1):
            if not line.startswith("// ") or not lines[i].startswith("// "):
                break
            line = lines[i]
        if len(line) <= 256 and line.startswith(f"// {helper.name} "):
            words = line.split()[2:]
            if words:
                actions.update(_parts(" ".join(words[1:4]) if words[0] == "returns" else words[0]))
    return actions


def error_operations(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[Link, Evidence]:
    """Index immediate Go error returns at verified call targets. Keep no source."""
    if not sources or not _bounded(catalog):
        return {}
    calls = [link for link in catalog._links if link.kind == "calls"]
    count = Counter(link.caller for link in calls)
    lines: dict[str, list[str]] = {}
    result = {}
    for link in calls:
        a, b = link.caller, link.target
        if count[a] != 1 or a.path not in sources or b.path not in sources or b.end - b.start < 5:
            continue
        for path in (a.path, b.path):
            if path not in lines:
                text = sources[path]
                # Unsupported multiline syntax can hide a declaration or call.
                raw = [] if "/*" in text else text.split("\n")
                lines[path] = (
                    [] if "`" in text and any(line.count("`") % 2 for line in raw) else raw
                )
        caller = _body(lines[a.path], a)
        if not _assigns(caller, a, b):
            continue
        target = _body(lines[b.path], b)
        if not target or not target[0].endswith(", error) {"):
            continue
        terms: set[bytes] = set()
        for i in range(1, len(target) - 3):
            match = _ASSIGN.fullmatch(target[i])
            if not match or not match[1].isidentifier() or match[1] == "_":
                continue
            err, _, operation = match.groups()
            if (
                target[i + 1] == f"if {err} != nil {{"
                and target[i + 2] in (f"return nil, {err}", f'return "", {err}', f"return 0, {err}")
                and target[i + 3] == "}"
            ):
                # In a callback name the verb can precede the type suffix.
                words = _spelling(operation)
                if words:
                    verb = words[-2] if len(words) > 1 and words[-1] == "func" else words[0]
                    if len(verb) >= 4:
                        terms.add(digest(verb))
        if terms:
            result[link] = Evidence(
                frozenset(digest(w) for w in _actions(lines[b.path], b)), frozenset(terms)
            )
    return result
