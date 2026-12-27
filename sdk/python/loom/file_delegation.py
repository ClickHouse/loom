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


_NAME = r"([a-z_]\w*(?:\.[a-z_]\w*)*)"
_INPUT = (
    r"(?:(?:an?|the) )?(?:(?:bad|invalid|malformed|missing|corrupt|unsupported|empty) )?"
    r"([a-z]{4,})"
)
_STATE = r"(?:an error|a failed|a failure) state"
_PAST = r"(?:passed|sent|given|supplied|provided|fed)"
_SEND = r"(?:I|we) (?:give|send|pass|supply|provide|feed)"
_REPORT = re.compile(
    rf"{_INPUT} {_PAST} to {_NAME}(?: (?:leaves|puts) (?:the|my|a) ([a-z]+) in {_STATE})?",
    re.I,
)
_FAILURE = re.compile(
    rf"(?:the|my|a) ([a-z]+) (?:fails|(?:enters|goes into|ends up in|is left in) {_STATE})",
    re.I,
)
_PASSIVE = re.compile(rf"{_INPUT} is {_PAST} to {_NAME}", re.I)
_SENT = re.compile(rf"{_SEND} {_INPUT} to {_NAME}", re.I)
_GIVEN = re.compile(rf"{_SEND} {_NAME} {_INPUT}", re.I)
_RECEIVED = re.compile(rf"{_NAME} (?:receives|gets|is given) {_INPUT}", re.I)
_QUESTION = re.compile(
    rf"where does {_NAME} (?:delegate|hand off) "
    r"(?:(?:an?|the) )?([a-z]{4,}) (of (?:the )?)?([a-z]{4,})(?:,? and |\? )"
    r"(?:which|what) (?:helper|function|method) (?:returns|propagates) "
    r"(?:(?:an?|the) )?(?:([a-z]{4,}) (?:error|failure)|(?:error|failure) from ([a-z]{4,}))\??",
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
    subjects: frozenset[bytes]
    inputs: frozenset[bytes]
    topics: frozenset[bytes]


class Delegation(NamedTuple):
    link: Link
    subject: str
    topic: str
    action: str
    operation: str
    reported: bool

    def paths(
        self,
        evidence: Mapping[Link, Evidence],
        digest: Callable[[str], bytes],
    ) -> tuple[str, ...]:
        proof = evidence.get(self.link)
        if not proof:
            return ()
        for word, terms in (
            (self.operation, proof.operations),
            (self.action, proof.actions),
            (self.subject, proof.subjects),
            (self.topic, proof.inputs if self.reported else proof.topics),
        ):
            if word and not any(digest(w) in terms for w in _roots(word)):
                return ()
        return self.link.caller.path, self.link.target.path


def _reported_input(report: str, name: str, owner: str, topic: str) -> bool:
    """Bind the input to the named recipient and the failure to its receiver."""
    if direct := _REPORT.fullmatch(report[:1].lower() + report[1:]):
        return (
            direct[1] == topic
            and direct[2] == name
            and (not direct[3] or direct[3].lower() == owner)
        )
    if start := re.match(r"(?:when|if) ", report, re.I):
        event, _, result = report[start.end() :].partition(", ")
    else:
        parts = re.split(r" (?:when|if) ", report, flags=re.I)
        if len(parts) != 2:
            return False
        result, event = parts
    failure = _FAILURE.fullmatch(result)
    if not failure or failure[1].lower() != owner:
        return False
    if sent := _SENT.fullmatch(event) or _PASSIVE.fullmatch(event):
        return sent[1] == topic and sent[2] == name
    received = _GIVEN.fullmatch(event) or _RECEIVED.fullmatch(event)
    return bool(received and received[1] == name and received[2] == topic)


def delegated_error(catalog: FileCatalog, query: str) -> Delegation | None:
    """Require a single named caller and one directed call before reading source."""
    if not catalog._links or len(query) > 256 or not query.isascii():
        return None
    text = query.replace("::", ".")
    report, _, request = text.rpartition(". ")
    match = _QUESTION.fullmatch(request)
    if not match or not _bounded(catalog) or _OTHER_INTENT.search(text) or _OTHER.search(request):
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
    subject, first, of, second, error, cause = match.groups()
    topic, action = (second, first) if of else (first, second)
    operation = error or cause
    if not all(word.islower() for word in (topic, action, operation)):
        return None
    if report:
        owner = caller.qualified.split("::")[-2].lower()
        if not _reported_input(report, name, owner, topic):
            return None
        if subject != name and (not subject.islower() or _root(subject) == _root(topic)):
            return None
        return Delegation(
            link, "" if subject in ("it", name) else subject, topic, action, operation, True
        )
    if subject == name and _root(topic) in _parts(caller.name) | _parts(target.name):
        # Both names are checked against the selected source headers.
        return Delegation(link, "", topic, action, operation, False)
    return None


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
    calls = []
    for line in caller[1:-1]:
        code = line.partition("//")[0].strip()
        # Count possible competing assignments before accepting a simple call.
        # A nested argument or a trailing comment must not hide a rival.
        if not re.search(r"(?<![!<>=])=(?!=)", code):
            continue
        match = _ASSIGN.fullmatch(code)
        if not match:
            return False
        if match[1] != "_":
            calls.append(match)
    if len(calls) != 1:
        return False
    _, receiver, name = calls[0].groups()
    body = "\n".join(caller[1:-1])
    if name != b.name or len(re.findall(rf"\b{re.escape(name)}\b", body)) != 1:
        return False
    owners = b.qualified.split("::")[1:-1]
    if not owners:
        return (
            not receiver
            and not re.search(rf"\b{re.escape(name)}\b", caller[0])
            and a.path.rpartition("/")[0] == b.path.rpartition("/")[0]
            and a.qualified.partition("::")[0] == b.qualified.partition("::")[0]
        )
    # Accept a method on a typed parameter only.
    return bool(
        receiver
        and len(owners) == 1
        and len(re.findall(rf"\b{re.escape(receiver)}\b", body)) == 1
        and re.search(rf"\b{re.escape(receiver)} \*?(?:\w+\.)?{re.escape(owners[0])}\b", caller[0])
    )


def _doc(lines: list[str], row: _Declaration) -> str:
    # Only the attached documentation can contribute words to this declaration.
    end = row.start - 1
    start = end
    while start and end - start < 12 and lines[start - 1].startswith("//"):
        start -= 1
    if start == end or not lines[start].startswith(f"// {row.name} "):
        return ""
    first = " ".join(line[2:].strip() for line in lines[start:end]).partition(".")[0]
    if len(first) > 256 or _OTHER.search(first):
        return ""
    return first[len(row.name) :].strip()


def _actions(lines: list[str], helper: _Declaration) -> set[str]:
    actions = set(_spelling(helper.name)[:1])
    verb = _doc(lines, helper).split()[:1]
    if verb:
        actions.update(_parts(verb[0]))
    return actions


_PARAMETER = re.compile(
    r"([A-Za-z_]\w*)(?:[ \t]+(?:\.\.\.)?(?:\[\])?\*?(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*))?"
)
_PRIMITIVES = frozenset(
    "any bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 "
    "rune string uint uint8 uint16 uint32 uint64 uintptr".split()
)
_GENERIC = _parts("data value arg input pair")
_INPUT_VERBS = frozenset(
    "accepts adds checks converts decodes dispatches imports loads parses processes reads "
    "receives registers takes validates".split()
)


_ELEMENT_PROPERTY = re.compile(
    r"(?:a |the )?(?:sequence|list|set|collection|slice|array) of "
    r"([a-z]+)/([a-z]+) pairs, where (?:the|each) ([a-z]+) "
    r"(?:has|supports|uses) (?:a |an )?([a-z]+)(?: support)?"
)


def _input_words(doc: str, name: str) -> set[str]:
    verb, _, description = doc.partition(" ")
    if verb not in _INPUT_VERBS:
        return set()
    if obj := re.fullmatch(r"(?:(?:an?|the) )?([a-zA-Z]+)", description):
        return _parts(obj[1])
    # A collection can describe a property of an input element. A mention
    # elsewhere may describe the result of converting that element.
    property_of = _ELEMENT_PROPERTY.fullmatch(description)
    if not property_of or property_of[3] not in property_of.group(1, 2):
        return set()
    named = _parts(name)
    if named & {"regex", "regexp"}:
        named.update(("regex", "regexp"))
    return named.intersection(_parts(property_of[4]))


def _topics(doc: str, link: Link) -> set[str]:
    # A question without a reported input can name either operation, but
    # a value explicitly produced from something else cannot be its input.
    names = _parts(link.caller.name) | _parts(link.target.name)
    output = re.match(
        r"(?:creates|builds|makes|generates|returns|emits) (?:an? |the )?(\w+) from ", doc
    )
    if output:
        names.difference_update(_parts(output[1]))
    return names


def _parameters(params: str) -> dict[str, str]:
    # A grouped declaration shares the type that follows the last name.
    typed: dict[str, str] = {}
    kind = ""
    for raw in reversed(params.split(",")):
        part = _PARAMETER.fullmatch(raw.strip())
        if not part or part[1] in typed:
            return {}
        kind = part[2] or kind
        if not kind:
            return {}
        typed[part[1]] = kind
    return typed


def _inputs(header: str, name: str, doc: str, call: re.Match[str], earlier: str) -> set[str]:
    params, _, result = header.partition(name + "(")[2].partition(")")
    args = call[0].partition("(")[2][:-1].rstrip().removesuffix("...")
    if not params or "(" in params or '"' in args or "'" in args:
        return set()
    typed = _parameters(params)
    names = typed.keys() - {call[2]}
    passed = names & {arg.strip() for arg in args.split(",")}
    # A short declaration or a grouped var can introduce a nearer binding.
    if re.search(r"\b(?:var|const|type)\b|:=", earlier) and passed.intersection(
        re.findall(r"\w+", earlier)
    ):
        return set()
    inputs = _parts(" ".join(passed))
    for param in passed:
        if typed[param] not in _PRIMITIVES:
            inputs.update(_parts(typed[param]))
    # Only fill gaps in an opaque signature. The object of a verb such as
    # "creates" describes the output, even if it never appears in the return type.
    if passed and passed == names and inputs <= _GENERIC:
        inputs |= _input_words(doc, name) - _parts(result)
    return inputs


def _subjects(lines: list[str], row: _Declaration, caller: list[str]) -> tuple[set[str], set[str]]:
    doc = _doc(lines, row)
    verb = doc.partition(" ")[0]
    subjects = _parts(verb) | set(_spelling(row.name)[:1])
    inputs: set[str] = set()
    # An add operation is evidence of registration only if it consumes the returned value.
    value = ""
    for i, line in enumerate(caller[1:-1], start=1):
        code = line.partition("//")[0].strip()
        if (m := _ASSIGN.fullmatch(code)) and m[1] != "_":
            value = code.partition(",")[0]
            earlier = " ".join(s.partition("//")[0] for s in caller[1:i])
            inputs = _inputs(caller[0], row.name, doc, m, earlier)
        elif (
            value
            and value.isidentifier()
            and value != "_"
            and re.search(rf"\b{re.escape(value)}\b", code)
        ):
            # An earlier use could bind or overwrite the value.
            if re.fullmatch(rf"(?:return )?\w+\.add[A-Z]\w*\((?:{value}|\w+\({value}\))\)", code):
                subjects.add("register")
            break
    if inputs & {"regexp", "regex"}:
        inputs.add("pattern")
    return subjects, inputs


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
            subjects, inputs = _subjects(lines[a.path], a, caller)
            result[link] = Evidence(
                frozenset(digest(w) for w in _actions(lines[b.path], b)),
                frozenset(terms),
                frozenset(map(digest, subjects)),
                frozenset(map(digest, inputs)),
                frozenset(map(digest, _topics(_doc(lines[a.path], a), link))),
            )
    return result
