"""Compact action words, compounds, adjacent words and numbers for passage ranking."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING

from loom import file_passage_links as connections
from loom import file_passages as passages
from loom.file_intent import coordinated_actions

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_STOP = frozenset(
    """a about all am an and any are as at be been but by can could did do does down each every
    for from had has have he her here how i if in into is it its just may me might more most must
    my of on one or other our out should so some still than that the their them then there these
    they this those to too two up us was we were what when where which while who why will with
    would you your find locate code file files function functions method implementation implemented
    run runs written used using let var type public static const private self void fn func package
    return import new def""".split()
)
_WORD = re.compile(r"[A-Za-z]\w{0,63}|\d{2,12}\b")
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]+|\d+")
_CONTROL = re.compile(
    r"\b(?:return|throw|raise|except|switch|case|if|else|for|while|match|yield|catch|try|"
    r"defer|await|panic|assert)\b|=>"
)
# Only reserved control words can activate a window. The file-level
# weight also uses soft keywords that can be ordinary parameter names.
_COMMON = frozenset({"if", "else", "for", "return"})
_PYTHON = _COMMON | {"while", "yield", "try", "except", "raise", "assert", "await"}
_GO = _COMMON | {"switch", "case", "defer"}
_RUST = _COMMON | {"match", "while", "await"}
_BRACES = _COMMON | {"while", "switch", "case", "throw", "try", "catch"}
_JAVA = _BRACES | {"assert"}
_ACTIVE = {".py": _PYTHON, ".go": _GO, ".rs": _RUST, ".java": _JAVA}


_TRANSFER = 2
# A bare return or a constant status does not establish data flow.
_RESULT = re.compile(r"[ \t]+(?!(?:None|True|False|null|nil|true|false|undefined)\b)[A-Za-z_]\w*")
_MAX_TOKENS = 524_288
_MAX_FEATURES = 131_072
_MAX_LINE = 2048
_MODIFIER = {":": 0.35, "@": 1.35, "#": 0.45}
_Digest = Callable[[str], bytes]


def _base(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "is", "us")):
        word = word[:-1]
    for suffix in ("ization", "ation", "ing", "ed", "ly"):
        if word.endswith(suffix) and len(word) >= len(suffix) + 3:
            word = word[: -len(suffix)]
            if (
                suffix in ("ed", "ing")
                and len(word) > 3
                and word[-1] == word[-2]
                and word[-1] in "bdgmnprt"
            ):
                word = word[:-1]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def _parts(word: str) -> tuple[str, ...]:
    return tuple(
        _base(k) for t in _PART.findall(word) if len(k := t.lower()) > 1 and k not in _STOP
    )


def _tokens(line: str, memo: dict[str, tuple[str, ...]]) -> Iterator[tuple[str, int]]:
    previous = ""
    for match in _WORD.finditer(line, 0, _MAX_LINE):
        word = match[0]
        if word[0].isdigit():
            yield "#" + word, match.start()
            continue
        if "_" in word or any(c.isupper() for c in word[1:]):
            yield "@" + word.lower(), match.start()
        if word not in memo:
            if len(memo) >= 4096:
                memo.clear()
            memo[word] = _parts(word)
        for part in memo[word]:
            if previous and part != previous:
                yield ":" + previous + " " + part, match.start()
            yield part, match.start()
            previous = part


def terms(name: str, digest: _Digest) -> set[bytes]:
    return {digest(t) for t in _parts(name)}


_RECEIVE = re.compile(
    rf"(?:when|where|how) {passages.SUBJECT.pattern} (?:receive|get|take|accept) (.+)", re.I
)
_FIELD_CALL = re.compile(
    r"\s*([A-Za-z_]\w{0,62})\.([A-Za-z_]\w{0,62})!?\("
    r"(\1\.\w{1,63}!?(?:, *\1\.\w{1,63}!?){0,3})\);?\s*"
)
_FIELD_WRITE = re.compile(
    r"[ \t]*([A-Za-z_]\w{0,62})\.([A-Za-z_]\w{0,62})[ \t]*=[ \t]*(?=[A-Za-z_0-9\[{(])"
)
_VALUE = re.compile(r"([A-Za-z_]\w{0,62});?\s*")


@dataclass(frozen=True, slots=True)
class Delivery:
    writer: str
    reader: str
    write: bytes
    read: bytes
    callers: frozenset[str]


@dataclass(frozen=True, slots=True)
class _FieldCall:
    link: connections.Link
    line: int
    receiver: bytes
    member: bytes
    parameter: bytes
    spelling: bytes
    recipient: frozenset[bytes]
    argument: frozenset[bytes]
    companion: bytes


@dataclass(frozen=True, slots=True)
class _Write:
    line: int
    receiver: bytes
    value: bytes


@dataclass(frozen=True, slots=True, repr=False)
class Document:
    path: str
    layout: passages.Layout
    positions: Mapping[bytes, tuple[int, ...]]
    content_digest: bytes
    active: bytes  # per section, 0 for none, 1 for control, 2 for return or yield
    deliveries: tuple[_FieldCall, ...]
    writes: Mapping[bytes, _Write | None]


def delivery(
    catalog: FileCatalog,
    docs: tuple[Document, ...],
    question: str,
    observed: set[bytes],
    first: set[bytes],
    digest: _Digest,
) -> Delivery | tuple[()] | None:
    """Require a distinct input to the recipient already named in the observation."""
    if not (match := _RECEIVE.fullmatch(question)):
        return None
    actor = terms(match[1], digest)
    requested = terms(match[2], digest)
    inputs = requested - observed - first - actor
    if not actor or not actor <= observed or not inputs:
        return None
    matches = []
    qualified = terms(match[2].lower().partition(" and ")[2], digest)
    for doc in docs:
        for use in doc.deliveries:
            if (
                not actor <= use.recipient <= observed
                or not inputs & use.argument
                or not use.argument <= requested | observed
            ):
                continue
            fields = [use.member, use.link.symbol]
            if not inputs <= use.argument:
                # A pair can use the recipient's noun followed by its qualified
                # form. Require the distinguishing modifier in the second part.
                if not use.companion or not use.argument - use.recipient <= qualified:
                    continue
                fields.append(use.companion)
            matches.append((doc, use, fields))
    if len(matches) != 1:
        return ()
    reader, use, fields = matches[0]
    # A second reference can feed another call, even across lines.
    if sum(reader.layout.code[i] == 1 for i in reader.positions.get(use.spelling, ())) != 1:
        return ()
    path = use.link.a if use.link.from_left else use.link.b
    writer = next(doc for doc in docs if doc.path == path)
    lines = []
    for name in fields:
        binding = writer.writes.get(name)
        if not binding or binding.receiver != use.receiver:
            return ()
        if name == use.member and binding.value not in (digest(match[1]), use.parameter):
            return ()
        lines.append(binding.line)

    def owner(file: str, start: int, end: int) -> _Declaration | None:
        rows = [
            edge.target
            for edge in catalog._links
            if edge.kind == "calls"
            and edge.target.path == file
            and edge.target.start <= start <= end <= edge.target.end
        ]
        if not rows or any(row is not rows[0] for row in rows):
            return None
        row = rows[0]
        return row if sum(d.path == file for d in catalog._owners[row.name]) == 1 else None

    write = owner(path, min(lines), max(lines))
    read = owner(reader.path, use.line, use.line)
    if not write or not read:
        return ()
    origins = {id(e.caller) for e in catalog._links if e.target is write}
    callers = frozenset(
        e.caller.path for e in catalog._links if e.target is read and id(e.caller) in origins
    )
    return (
        Delivery(path, reader.path, digest(write.name), digest(read.name), callers)
        if callers
        else ()
    )


def build(
    catalog: FileCatalog, verified: Mapping[str, str], digest: _Digest
) -> tuple[tuple[Document, ...], connections.Links]:
    masks: dict[str, bytearray] = {}
    links = connections.build(
        catalog, verified, digest, terms=lambda text: terms(text, digest), masks=masks
    )
    if len(masks) < 2 or any(passages._eligible(path) and path not in masks for path in verified):
        return (), MappingProxyType({})
    docs = _build(verified, masks, digest, links)
    return docs, links if docs else MappingProxyType({})


def _control(line: str, match: re.Match[str], reserved: frozenset[str]) -> bool:
    word = match[0]
    if word not in reserved:
        return False
    if reserved is _PYTHON or reserved is _GO:
        return True
    if reserved is _JAVA:
        # A dollar sign is part of a Java identifier.
        return not (line[: match.start()].endswith("$") or line.startswith("$", match.end()))
    before = line[: match.start()].rstrip()
    after = line[match.end() : _MAX_LINE].lstrip()
    if reserved is _RUST:
        # A raw identifier or the operand of a macro can spell a keyword.
        return not before.endswith(("#", "(", "[", "!{")) and bool(after) and after[0] not in ")]}"
    # In scripts a bare keyword can be a property name. Look for the
    # operand of a jump on this line. A missing operand or an intervening
    # comment leaves the role of the token open.
    if before and not before.endswith(("{", "}", ";")):
        return False
    if word in {"return", "throw"}:
        return bool(after and after[0].isidentifier())
    return word in {"try", "else"} and after.startswith("{")


def _record_call(
    call: re.Match[str],
    line: int,
    states: Mapping[bytes, connections.Link],
    deliveries: dict[bytes, _FieldCall],
    digest: _Digest,
) -> None:
    args = [arg.partition(".")[2].rstrip("!") for arg in call[3].split(",")]
    for name in args:
        key = digest(name)
        if not (state := states.get(key)):
            continue
        recipient = frozenset(terms(call[2], digest))
        argument = frozenset(terms(name, digest))
        companion = b""
        if (
            len(args) == 2
            and name == args[1]
            and argument & recipient
            and terms(args[0], digest) == argument & recipient
        ):
            companion = digest(args[0])
        deliveries[key] = _FieldCall(
            state,
            line,
            digest(call[1]),
            digest(call[2]),
            digest(call[2].strip("_")),
            digest("@" + name.lower()),
            recipient,
            argument,
            companion,
        )


def _fields(
    links: connections.Links,
) -> tuple[dict[str, dict[bytes, connections.Link]], dict[str, set[int]]]:
    readers: dict[str, dict[bytes, connections.Link]] = defaultdict(dict)
    writers: dict[str, set[int]] = defaultdict(set)
    for group in links.values():
        for edge in group:
            if edge.kind == "state" and edge.weight == 1 and len(edge.left) == len(edge.right) == 1:
                readers[edge.b if edge.from_left else edge.a][edge.symbol] = edge
                span = edge.left if edge.from_left else edge.right
                writers[edge.a if edge.from_left else edge.b].add(span[0][1] - 1)
    return readers, writers


@dataclass(slots=True)
class _FieldScanner:
    states: dict[bytes, connections.Link] | None
    blocks: set[int] | None
    typescript: bool
    mask: bytearray
    digest: _Digest
    writes: dict[bytes, _Write | None] = field(default_factory=dict)
    deliveries: dict[bytes, _FieldCall] = field(default_factory=dict)

    def scan(self, n: int, line: str, start: int, section: int) -> None:
        # Record only writes in a section that supplied a shared field.
        if (
            self.blocks
            and section in self.blocks
            and len(line) <= _MAX_LINE
            and (binding := _FIELD_WRITE.match(line))
            and self.mask.count(1, start, start + binding.end()) == binding.end()
        ):
            field = self.digest(binding[2])
            value = _VALUE.fullmatch(line, binding.end())
            self.writes[field] = (
                None
                if field in self.writes
                else _Write(n, self.digest(binding[1]), self.digest(value[1]) if value else b"")
            )
        # A truncated line could hide a second use of the argument.
        if self.states and len(line) > _MAX_LINE:
            self.states = None
            self.deliveries.clear()
        if (
            self.states
            and "(" in line
            and "." in line
            and (call := _FIELD_CALL.fullmatch(line))
            and ("!" not in line or self.typescript)
            and self.mask.count(1, start, start + len(line)) == len(line)
        ):
            _record_call(call, n, self.states, self.deliveries, self.digest)


def _build(
    verified: Mapping[str, str],
    masks: dict[str, bytearray],
    digest: _Digest,
    links: connections.Links,
) -> tuple[Document, ...]:
    """Discard the temporary lexicon when source indexing finishes."""
    remaining = _MAX_TOKENS
    memo: dict[str, tuple[str, ...]] = {}
    lexicon: dict[str, bytes] = {}
    readers, writers = _fields(links)
    docs = []
    for path, text in verified.items():
        if path not in masks:
            continue
        positions: dict[bytes, list[int]] = defaultdict(list)
        ends = []
        code = bytearray()
        control = 0
        reserved = _ACTIVE.get(path[path.rfind(".") :], _BRACES)
        active = bytearray()
        mask = masks[path]
        fields = _FieldScanner(
            readers.get(path),
            writers.get(path),
            path.endswith((".ts", ".mts", ".cts")),
            mask,
            digest,
        )
        scanning = bool(fields.blocks or fields.states)
        start = 0
        for n, line in enumerate(text.split("\n"), 1):
            if (n - 1) % passages.SECTION_LINES == 0:
                active.append(0)
            if scanning:
                fields.scan(n, line, start, len(active) - 1)
            if active[-1] < _TRANSFER or control < 3:
                first = True
                for match in _CONTROL.finditer(line, 0, _MAX_LINE):
                    if mask[start + match.start()] != 1:
                        continue
                    if first:
                        control = min(3, control + 1)
                        first = False
                    if _control(line, match, reserved):
                        active[-1] = max(active[-1], 1)
                        if match[0] in {"yield", "return"} and _RESULT.match(line, match.end()):
                            active[-1] = _TRANSFER
                            break
            for term, i in _tokens(line, memo):
                if remaining <= 0:
                    return ()
                if term not in lexicon:
                    if len(lexicon) >= _MAX_FEATURES:
                        return ()
                    lexicon[term] = digest(term)
                positions[lexicon[term]].append(len(code))
                code.append(mask[start + i])
                remaining -= 1
            start += len(line) + 1
            if n % passages.SECTION_LINES == 0:
                ends.append(len(code))
        if not ends or ends[-1] != len(code):
            ends.append(len(code))
        title = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        layout = passages.Layout(
            tuple(ends), bytes(code), frozenset(terms(title, digest)), 90, 0.35 + 0.65 * control / 3
        )
        postings = MappingProxyType({k: tuple(v) for k, v in positions.items()})
        docs.append(
            Document(
                path,
                layout,
                postings,
                sha256(text.encode()).digest(),
                bytes(active),
                tuple(fields.deliveries.values()),
                MappingProxyType(fields.writes),
            )
        )
    return tuple(docs)


def ranked(
    docs: tuple[Document, ...],
    clauses: tuple[str, ...],
    digest: _Digest,
    *,
    code_only: bool = False,
) -> list[passages.Match]:
    weights = {
        digest(term): _MODIFIER.get(term[0], 1.0)
        for part in clauses
        for term, _ in _tokens(part, {})
    }
    return passages.rank(docs, weights, code_only=code_only)


def _nearby(
    full: passages.Match,
    action: passages.Match,
    observation: passages.Match,
    scales: tuple[float, float, float],
    active: bytes = b"",
) -> tuple[float, int]:
    """Require the observation and the action in the same pair of sections."""

    def relative(hit: passages.Match, k: int, scale: float) -> float:
        return min(1.0, hit.windows.get(k, 0.0) / scale)

    x, y, z = scales
    return max(
        (
            (relative(full, k, x) * relative(action, k, y) * relative(observation, k, z), k)
            for k in full.windows
            if not active or any(active[k : k + 2])
        ),
        default=(0.0, -1),
    )


def _covers_both(actions: tuple[str, str], evidence: set[bytes], digest: _Digest) -> bool:
    left, right = (terms(part, digest) for part in actions)
    return bool(evidence & (left - right) and evidence & (right - left))


def action_in_code(
    docs: tuple[Document, ...], path: str, context: str, question: str, digest: _Digest
) -> bool:
    """A report can repeat the symptom or subject in an unrelated log message."""
    actions = coordinated_actions(question)
    actor = passages.actor_prefix(question)
    if not actor and not actions:
        return True
    doc = next((d for d in docs if d.path == path), None)
    if not doc:
        return not actions
    words = terms(question, digest) - terms(actor, digest)
    evidence = {w for w in words if any(doc.layout.code[i] == 1 for i in doc.positions.get(w, ()))}
    if actions:
        return _covers_both(actions, evidence, digest)
    # A repeated verb can still identify the operation. For a filtered
    # verb such as "return", require two words of the repeated expression.
    verb = question.partition(actor)[2].strip().partition(" ")[0]
    decisive = (words - terms(context, digest)) | (terms(verb, digest) & words)
    return bool(evidence & decisive) if decisive else len(evidence) >= 2


def colocated(docs: tuple[Document, ...], context: str, question: str, digest: _Digest) -> str:
    """A single location needs independent agreement within a passage and across files."""
    if len(docs) < 2:
        return ""
    whole = ranked(docs, (context, question), digest)
    # A log can quote the entire operation performed by another file.
    asked = ranked(docs, (question,), digest, code_only=True)
    seen = ranked(docs, (context,), digest)
    if not whole or not asked or not seen or min(asked[0].score, seen[0].score) <= 0:
        return ""
    best = whole[0]
    if best.score < 2.5 or best.local < 2:
        return ""
    actions = {m.path: m for m in asked}
    observations = {m.path: m for m in seen}
    target = actions[best.path]
    symptom = observations[best.path]
    if (
        not target.local
        or not symptom.local
        or target.score * 2 < asked[0].score
        or symptom.score < 0.95 * seen[0].score
    ):
        return ""
    scales = (best.score, asked[0].score, seen[0].score)
    doc = next(d for d in docs if d.path == best.path)
    # The winning window needs a control statement of its own.
    # All windows of other files still compete, including declarations.
    score, section = _nearby(best, target, symptom, scales, doc.active)
    if score < 0.25:
        return ""
    for rival in whole[1:]:
        other = actions[rival.path]
        close = rival.score * 1.2 >= best.score and other.score * 2 >= target.score
        # A close alternative needs twice the separation within a
        # passage. A tied overall score never has a unique winner.
        rival_score, _ = _nearby(rival, other, observations[rival.path], scales)
        if rival.score >= best.score or rival_score * (2.0 if close else 1.5) >= score:
            return ""
    # Text common to both clauses can get two votes for a single fact.
    ends = doc.layout.ends
    lo = ends[section - 1] if section else 0
    hi = ends[min(section + 1, len(ends) - 1)]

    def local(words: set[bytes]) -> set[bytes]:
        return {
            w
            for w in words
            if any(lo <= i < hi and doc.layout.code[i] == 1 for i in doc.positions.get(w, ()))
        }

    left, right = terms(context, digest), terms(question, digest)
    visible = local(left | right)
    observation_words = visible & left
    action_words = visible - left
    if (steps := coordinated_actions(question)) and not _covers_both(steps, visible, digest):
        return ""
    # The actor and one input attribute can identify a logger. A
    # single other term needs to be the action, or an operand used
    # repeatedly in code that produces a value.
    subjects = {word for name in passages.actors(question) for word in terms(name, digest)}
    evidence = action_words - subjects
    if (
        not observation_words
        or not evidence
        or (observation_words <= right and len(action_words) < 2)
    ):
        return ""
    if subjects and len(evidence) == 1:
        actor = passages.actor_prefix(question)
        verb = question.partition(actor)[2].strip().partition(" ")[0] if actor else ""
        if not evidence & terms(verb, digest):
            positions = doc.positions[next(iter(evidence))]
            if (
                " and " in question.lower()
                or _TRANSFER not in doc.active[section : section + 2]
                or sum(lo <= i < hi and doc.layout.code[i] == 1 for i in positions) < 2
            ):
                return ""
    return best.path
