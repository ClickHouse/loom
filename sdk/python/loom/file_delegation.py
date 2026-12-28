"""Corroborate a caller and the Go helper that propagates a named error."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_links import Link
from loom.file_selection import (
    _OTHER_INTENT,
    _locations,
    _ordered_anchors,
    _parts,
    _root,
    _spelling,
)

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


_NAME = r"([a-z_]\w*(?:\.[a-z_]\w*)*)"
_BAD = r"(?:bad|invalid|malformed|missing|corrupt|unsupported|empty)"
_INPUT = rf"(?:(?:an?|the) )?(?:{_BAD} )?([a-z]{{4,}})"
_BAD_INPUT = rf"(?:(?:an?|the) )?{_BAD} ([a-z]{{4,}})"
_STATE = r"(?:an error|a failed|a failure) state"
_RESULT = rf"(?:leaves|puts|can leave|can put) (?:the|my|a) ([a-z]+) in(?:to)? {_STATE}"
_PAST = r"(?:passed|sent|given|supplied|provided|fed)"
_SEND = r"(?:I|we) (?:give|send|pass|supply|provide|feed)"
_REPORT = re.compile(
    rf"{_INPUT} {_PAST} to {_NAME}(?: {_RESULT})?",
    re.I,
)
_DELIVERY = re.compile(
    rf"(?:passing|sending|giving|feeding|supplying|providing) {_INPUT} to {_NAME} {_RESULT}",
    re.I,
)
_INCIDENT = re.compile(rf"(?:(?:when|if) )?{_BAD_INPUT} in {_NAME} {_RESULT}", re.I)
_FAILURE = re.compile(
    rf"(?:the|my|a) ([a-z]+) (?:fails|(?:enters|goes into|ends up in|is left in) {_STATE})",
    re.I,
)
_PASSIVE = re.compile(rf"{_INPUT} is {_PAST} to {_NAME}", re.I)
_SENT = re.compile(rf"{_SEND} {_INPUT} to {_NAME}", re.I)
_GIVEN = re.compile(rf"{_SEND} {_NAME} {_INPUT}", re.I)
_RECEIVED = re.compile(rf"{_NAME} (?:receives|gets|is given) {_INPUT}", re.I)
_FIND = r"(?:find|show|identify|locate)"
_HANDOFF = re.compile(r" (?:delegates?|hands? off) ", re.I)
_BY = re.compile(r" (?:is )?(?:delegated|handed off) by ", re.I)
_TASK = re.compile(r"(?:(?:an?|the) )?([a-z]{4,}) ((?:of|for) (?:(?:an?|the) )?)?([a-z]{4,})")
_WORK = re.compile(r"(?:the (?:work|task) of )?([a-z]{4,}ing) (?:this|that|the) ([a-z]{4,})")
_HELPER = re.compile(
    rf"(?:(?:{_FIND} )?(?:which|what)|{_FIND} (?:the|a)) (?:helper|function|method) ", re.I
)
_RETURN = re.compile(r"(?:(?:that )?(?:returns|propagates)|returning|propagating) ", re.I)
_ERROR = re.compile(
    r"(?:(?:an?|the) )?(?:([a-z]{4,}) (?:error|failure)"
    r"|(?:error|failure) (?:from ([a-z]{4,})|when ([a-z]{4,}) fails\Z))"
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
    forwarded_errors: frozenset[bytes]
    subjects: frozenset[bytes]
    inputs: frozenset[bytes]
    topics: frozenset[bytes]


class Delegation(NamedTuple):
    link: Link
    subject: str
    topic: str
    action: str
    operation: str
    needs_input: bool
    verify_flow: bool = False

    def paths(
        self,
        evidence: Mapping[Link, Evidence],
        digest: Callable[[str], bytes],
    ) -> tuple[str, ...]:
        proof = evidence.get(self.link)
        if not proof:
            return ()
        for word, terms in (
            (self.operation, proof.forwarded_errors if self.verify_flow else proof.operations),
            (self.action, proof.actions),
            (self.subject, proof.subjects),
            (self.topic, proof.inputs if self.needs_input else proof.topics),
        ):
            if word and not any(digest(w) in terms for w in _roots(word)):
                return ()
        return self.link.caller.path, self.link.target.path


def _delivered(event: str, name: str) -> str:
    if sent := _SENT.fullmatch(event) or _PASSIVE.fullmatch(event):
        return sent[1] if sent[2] == name else ""
    received = _GIVEN.fullmatch(event) or _RECEIVED.fullmatch(event)
    return received[2] if received and received[1] == name else ""


def _reported_receiver(report: str, name: str, topic: str) -> str | None:
    """A delivery can omit the receiver. A failure must identify it."""
    if direct := (
        _REPORT.fullmatch(report[:1].lower() + report[1:])
        or _DELIVERY.fullmatch(report)
        or _INCIDENT.fullmatch(report)
    ):
        if direct[1] != topic or direct[2] != name:
            return None
        return (direct[3] or "").lower()
    if start := re.match(r"(?:when|if) ", report, re.I):
        event, _, result = report[start.end() :].partition(", ")
    elif ", so " in report:
        event, _, result = report.partition(", so ")
    else:
        parts = re.split(r" (?:when|if) ", report, flags=re.I)
        if len(parts) != 2:
            return None
        result, event = parts
    failure = _FAILURE.fullmatch(result)
    if not failure or _delivered(event, name) != topic:
        return None
    return failure[1].lower()


def _handoff(clause: str, name: str, event: str, has_report: bool) -> tuple[str, str, str] | None:
    """Active and passive clauses must name the sender, never the recipient."""
    clause = re.sub(rf"^(?:{_FIND}|show (?:me|us)) (?=where )", "", clause, flags=re.I)
    if not (lead := re.match(r"where(?:'s| is| does)? ", clause, re.I)):
        return None
    task = clause[lead.end() :]
    if verb := _BY.search(task):
        if "does" in lead[0].lower():
            return None
        task, subject = task[: verb.start()], task[verb.end() :]
    elif verb := _HANDOFF.search(task):
        if lead[0].lower() not in ("where ", "where does "):
            return None
        subject, task = task[: verb.start()], task[verb.end() :]
    else:
        return None
    if not re.fullmatch(_NAME, subject, re.I):
        return None
    if has_report and (work := _WORK.fullmatch(task)):
        return subject, work[2], work[1]
    if event:
        # "for" may name the caller or the input. Only a verified input
        # in the reported failure can supply a missing object.
        if task.endswith(" for " + name):
            if subject in ("it", name):
                return None
            task = task.removesuffix(" for " + name)
        elif subject != name:
            return None
        if action_only := re.fullmatch(r"(?:the )?([a-z]{4,})", task):
            return subject, event, action_only[1]
    if not (obj := _TASK.fullmatch(task)):
        return None
    first, relation, second = obj.groups()
    topic, action = (second, first) if relation else (first, second)
    return (subject, topic, action) if not event or event == topic else None


def _consequence(text: str, name: str) -> tuple[str, str] | None:
    """A relative clause must bind the failing receiver and the bad input."""
    if not (result := re.match(rf" (?:that|which) {_RESULT} ", text)):
        return None
    relation, _, condition = text[result.end() :].partition(" ")
    if relation in ("when", "if"):
        if delivered := _delivered(condition, name):
            return result[1], delivered
        arg = (
            re.fullmatch(rf"(?:(?:an?|the) )?([a-z]{{4,}}) is {_BAD}", condition)
            or re.fullmatch(rf"(?:{_SEND}|{_PAST}) {_BAD_INPUT}", condition)
            or re.fullmatch(rf"{_BAD_INPUT} is {_PAST}(?: in)?", condition)
        )
    elif relation in ("for", "on"):
        arg = re.fullmatch(_BAD_INPUT, condition)
    else:
        return None
    return (result[1], arg[1]) if arg else None


class _Request(NamedTuple):
    report: str
    receiver: str
    subject: str
    topic: str
    action: str
    operation: str
    conditional: bool


def _questions(text: str, name: str) -> _Request | None:
    parts = sentences(text)
    if not parts:
        return None
    # The two roles may share a sentence. A report cannot fill either role.
    asks = re.split(",? and ", parts[-1].action, flags=re.I)
    if len(asks) == 1 and len(parts) >= 2:
        asks.insert(0, parts[-2].action)
        parts = parts[:-1]
    if len(asks) != 2 or len(parts) > 2:
        return None
    report = ""
    if len(parts) == 2:
        if parts[0].asked:
            return None
        report = parts[0].text
    helper_first = _HELPER.match(asks[0])
    if helper_first:
        asks.reverse()
        asks[0] = asks[0].removesuffix(", too")
    helper = _HELPER.match(asks[1])
    if not helper or not (verb := _RETURN.match(asks[1], helper.end())):
        return None
    failure = _ERROR.match(asks[1], verb.end())
    if not failure or _OTHER.search(asks[0]):
        return None
    operation = failure[1] or failure[2] or failure[3]
    if _OTHER.fullmatch(operation):
        return None
    receiver = event = ""
    if tail := asks[1][failure.end() :]:
        if report:
            return None
        if tail.startswith((" when ", " if ")):
            report = tail[1:]
        elif not helper_first and (consequence := _consequence(tail, name)):
            receiver, event = consequence
        else:
            return None
    sender = _handoff(asks[0], name, event, bool(report))
    if not sender or (helper_first and sender[0] == "it"):
        return None
    return _Request(report, receiver, *sender, operation, bool(failure[3]))


def delegated_error(catalog: FileCatalog, query: str) -> Delegation | None:
    """Require a single named caller and one directed call before reading source."""
    if not catalog._links or len(query) > 256:
        return None
    text = query.replace("::", ".")
    names = _ordered_anchors(text)
    if len(names) != 1:
        return None
    name = names[0]
    if (
        not (request := _questions(text, name))
        or not _bounded(catalog)
        or _OTHER_INTENT.search(text)
    ):
        return None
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
    report, receiver, subject, topic, action, operation, conditional = request
    if report or receiver:
        if report:
            reported = _reported_receiver(report, name, topic)
            if reported is None:
                return None
            receiver = reported
        owner = caller.qualified.split("::")[-2].lower()
        if receiver and (len(caller.qualified.split("::")) != 3 or receiver != owner):
            return None
        if subject != name and (not subject.islower() or _root(subject) == _root(topic)):
            return None
        return Delegation(
            link,
            "" if subject in ("it", name) else subject,
            topic,
            action,
            operation,
            needs_input=True,
            verify_flow=bool(receiver) or conditional,
        )
    if subject == name and _root(topic) in _parts(caller.name) | _parts(target.name):
        # A conditional failure needs the actual argument and its error
        # path even if the question does not name the receiver.
        return Delegation(
            link, "", topic, action, operation, needs_input=conditional, verify_flow=conditional
        )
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


def _blocked(body: list[str], index: int) -> bool:
    # A completed early guard can precede the operation. An unconditional
    # return or an unentered branch cannot supply the selected call.
    depth = 0
    skipped = False
    for line in _setup(body, index):
        if not depth:
            if re.match(r"(?:return\b|goto\b|panic\()", line):
                return True
            skipped = line == "if false {"
        depth += line.count("{") - line.count("}")
    return skipped and depth > 0


def _assigns(caller: list[str], a: _Declaration, b: _Declaration) -> bool:
    # Another local call may not appear among the cross-file links.
    calls = []
    for index, line in enumerate(caller[1:-1], start=1):
        code = line.partition("//")[0].strip()
        # Count possible competing assignments before accepting a simple call.
        # A nested argument or a trailing comment must not hide a rival.
        if not re.search(r"(?<![!<>=])=(?!=)", code):
            continue
        match = _ASSIGN.fullmatch(code)
        if not match:
            return False
        if match[1] != "_":
            if _blocked(caller, index):
                return False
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


_CONTAINER = r"(?:\[\]|map\[\w+\])\*?(?:\w+\.)?\w+"
_ALLOCATE = re.compile(rf"(\w+) := make\({_CONTAINER}, (\w+)(?:/[1-9]\d*)?\)")
_LOOP = re.compile(r"for (\w+) := 0; \1 < (\w+); \1(?:\+\+| \+= [1-9]\d*) \{")


def _setup(body: list[str], index: int) -> list[str]:
    return [code for line in body[1:index] if (code := line.partition("//")[0].strip())]


def _stores_error(header: str, call: re.Match[str], prior: list[str], later: list[str]) -> bool:
    """Keep the receiver and the forwarded input bound across the setup."""
    receiver = re.match(r"func \((\w+) \*\w+\)", header)
    arg = call[0].partition("(")[2][:-1].removesuffix("...")
    if not receiver or not arg.isidentifier() or not re.fullmatch(rf"{receiver[1]}\.\w+", call[1]):
        return False
    # _assigns allows another call with a discarded second result. Its first
    # result must not overwrite the receiver field that held this error.
    if any(
        line.startswith(f"{call[1]},") and _ASSIGN.fullmatch(line.partition("//")[0].strip())
        for line in later
    ):
        return False
    if prior and prior[0] == f"if {call[1]} == nil {{":
        prior = prior[1:]
    if not prior:
        return True
    if len(prior) != 1:
        return False
    value = call[0].partition(",")[0]
    if decl := re.fullmatch(rf"var (\w+) {_CONTAINER}", prior[0]):
        return decl[1] == value and value not in (receiver[1], arg)
    # An unrelated result saved on the receiver cannot rebind either argument.
    return bool(re.fullmatch(rf"{receiver[1]}\.\w+, _ = \w+\(\w+\)", prior[0]))


def _returns_error(lines: list[str], err: str) -> bool:
    return bool(
        len(lines) == 3
        and lines[0] == f"if {err} != nil {{"
        and lines[1] in (f"return nil, {err}", f'return "", {err}', f"return 0, {err}")
        and lines[2] == "}"
    )


def _reads_input(target: list[str], name: str, index: int, call: re.Match[str]) -> bool:
    params = _parameters(target[0].partition(name + "(")[2].partition(")")[0])
    if len(params) != 1:
        return False
    param = next(iter(params))
    arg = call[0].partition("(")[2][:-1].strip()
    if param == "_" or not re.fullmatch(rf"{param}(?:\.\.\.|\[\w+(?:\+\d+)?\])?", arg):
        return False
    prior = _setup(target, index)
    if not prior:
        return True
    # An element may be read in a counted loop after checking the same input.
    if len(prior) not in (5, 6) or not (check := _ASSIGN.fullmatch(prior[0])):
        return False
    count = prior[0].partition(",")[0]
    if (
        not count.isidentifier()
        or param in (count, check[1])
        or check[0].partition("(")[2][:-1].removesuffix("...") != param
        or not _returns_error(prior[1:4], check[1])
        or not (loop := _LOOP.fullmatch(prior[-1]))
        or loop[1] in (count, param)
        or loop[2] != count
        or not re.fullmatch(rf"{param}\[{loop[1]}(?:\+\d+)?\]", arg)
    ):
        return False
    return len(prior) == 5 or bool(
        (out := _ALLOCATE.fullmatch(prior[4])) and out[1] not in (count, param) and out[2] == count
    )


def _subjects(
    lines: list[str], row: _Declaration, caller: list[str]
) -> tuple[set[str], set[str], bool]:
    doc = _doc(lines, row)
    verb = doc.partition(" ")[0]
    subjects = _parts(verb) | set(_spelling(row.name)[:1])
    inputs: set[str] = set()
    stores = False
    # An add operation is evidence of registration only if it consumes the returned value.
    value = ""
    for i, line in enumerate(caller[1:-1], start=1):
        code = line.partition("//")[0].strip()
        if (m := _ASSIGN.fullmatch(code)) and m[1] != "_":
            value = code.partition(",")[0]
            prior = _setup(caller, i)
            inputs = _inputs(caller[0], row.name, doc, m, " ".join(prior))
            stores = bool(inputs) and _stores_error(caller[0], m, prior, caller[i + 1 : -1])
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
    return subjects, inputs, stores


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
        forwarded: set[bytes] = set()
        subjects, inputs, stores = _subjects(lines[a.path], a, caller)
        for i in range(1, len(target) - 3):
            match = _ASSIGN.fullmatch(target[i])
            if not match or not match[1].isidentifier() or match[1] == "_":
                continue
            err, _, operation = match.groups()
            if _returns_error(target[i + 1 : i + 4], err) and not _blocked(target, i):
                # In a callback name the verb can precede the type suffix.
                words = _spelling(re.sub(r"Fn$", "Func", operation))
                if words:
                    verb = words[-2] if len(words) > 1 and words[-1] == "func" else words[0]
                    if len(verb) >= 4:
                        key = digest(verb)
                        terms.add(key)
                        if stores and _reads_input(target, b.name, i, match):
                            forwarded.add(key)
        if terms:
            result[link] = Evidence(
                frozenset(digest(w) for w in _actions(lines[b.path], b)),
                frozenset(terms),
                frozenset(forwarded),
                frozenset(map(digest, subjects)),
                frozenset(map(digest, inputs)),
                frozenset(map(digest, _topics(_doc(lines[a.path], a), link))),
            )
    return result
