"""Find the requested Python class when another class describes the observation."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom import file_class_choices
from loom.file_intent import class_subject, sentences, simple_report
from loom.file_scoped_pairs import (
    OTHER_CLASS_TARGET,
    MappingKey,
    directories_agree,
    indexed_class,
    leading,
    restricted_location,
)
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
    class_report,
    class_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_scoped_pairs import Method


_SCOPE = re.compile(
    r"\b(?:paths?|files?|modules?|branches|branch|checkout|fork|directories|directory|"
    r"repos?|repository|repositories|commit|tag|version|revision|packages?|implementation|"
    r"definitions?|declarations?|locations?|sources?|callers?|callees?|helpers?|classes|"
    r"target|need(?:s|ed)?|want(?:s|ed)?|requested|required|include|included|shown|mandatory|"
    r"both|another|other|different|second|also|too|together|separate|instead|"
    r"outside|inside|under|within|via|against|from|before|at least|should|must|will)\b",
    re.I,
)
_EXTRA = re.compile(
    r"\b(?:and|if|whose|after|while|during|since|first|besides|"
    r"only|additional|by|using|show|explain|find|point)\b",
    re.I,
)


_COMPARISON = (
    r"(?:older|newer|shorter|longer|smaller|larger|earlier|later|higher|lower|"
    r"(?:more|less) (?:specific|recent|general|important))"
)
_MOVEMENT = re.compile(
    rf"(?:{_COMPARISON} )?(?:([A-Za-z]+) )?([a-z]+) behind (?:the )?{_COMPARISON} one"
)


_Words = frozenset[bytes]
_Invocation = tuple[_Words, tuple[_Words, ...]]


def _exact(part: bytes) -> bytes:
    # Keep exact spellings separate from the stemmed terms on the same operand.
    return sha256(b"=" + part.lower()).digest()


def _spellings(name: bytes) -> _Words:
    parts = re.findall(rb"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+[0-9]*|[A-Z]+[0-9]*", name)
    return frozenset(_exact(part) for part in parts)


def _key(field: bytes, name: bytes, words: Callable[[str], _Words]) -> MappingKey:
    return MappingKey(field, words(name.decode()), _spellings(name))


def key_domain(node: Node, words: Callable[[str], _Words]) -> tuple[bytes, _Words, bytes] | None:
    """Find the object tested against a key while iterating over an instance mapping."""
    block = node.parent
    loop = block.parent if block else None
    if (
        not loop
        or loop.type != "for_statement"
        or not block
        or block != loop.child_by_field_name("body")
        or block.named_child(0) != node
        or not (target := loop.child_by_field_name("left"))
        or not (items := loop.child_by_field_name("right"))
        or not (test := node.child_by_field_name("condition"))
        or test.type != "call"
        or any(x.end_byte - x.start_byte > 256 for x in (target, items, test))
        or not (pair := re.fullmatch(rb"(\w+),\s*\w+", target.text or b""))
        or not (source := re.fullmatch(rb"self\.(\w+)\.items\(\)", items.text or b""))
        or not (
            check := re.fullmatch(
                rb"(\w+)(?:\.\w+\(\))?\.\w+\((\w+)(?:\.\w+\(\))?\)", test.text or b""
            )
        )
        or pair[1] != check[2]
    ):
        return None
    return sha256(source[1]).digest(), words(pair[1].decode()), _exact(check[1])


def reinserted_keys(node: Node, words: Callable[[str], _Words]) -> tuple[MappingKey, ...]:
    """Keep the reinserted key separate from the key it is compared against."""
    if node.end_byte - node.start_byte > 512:
        return ()
    move = re.fullmatch(
        rb"([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)\[\s*([a-zA-Z_]\w*)\s*\]\s*=\s*"
        rb"\1\.pop\(\s*\2\s*\)",
        node.text or b"",
    )
    if not move:
        return ()
    mapping, key = move.groups()
    field = sha256(mapping[5:]).digest() if re.fullmatch(rb"self\.\w+", mapping) else b""
    evidence = _key(field, key, words)
    # A loop can reinsert keys selected by comparison with a new key.
    # Require the iterator to come from this same mapping.
    statement = node.parent
    block = statement.parent if statement else None
    loop = block.parent if block else None
    if (
        loop
        and loop.type == "for_statement"
        and (target := loop.child_by_field_name("left"))
        and target.text == key
        and (items := loop.child_by_field_name("right"))
        and items.type == "identifier"
        and (source := loop.prev_named_sibling)
        and source.end_byte - source.start_byte <= 512
        and (
            selection := re.fullmatch(
                rb"(\w+)\s*=\s*\[\s*(\w+) for \2 in ([\w.]+) if "
                rb"len\(\2\)\s*[<>]=?\s*len\((\w+)\)\s*\]",
                source.text or b"",
            )
        )
        and selection[1] == items.text
        and selection[3] == mapping
    ):
        return evidence, _key(field, selection[4], words)
    return (evidence,)


def operand(node: Node, words: Callable[[str], _Words]) -> _Words:
    """Read a name or a dotted expression without combining separate arguments."""
    parts: set[bytes] = set()
    while node.type == "attribute":
        attr = node.child_by_field_name("attribute")
        obj = node.child_by_field_name("object")
        if not attr or not obj:
            return frozenset()
        parts.update(words((attr.text or b"").decode()))
        node = obj
    if node.type != "identifier":
        # A suffix after a call or subscript cannot identify the receiver.
        return frozenset()
    parts.update(words((node.text or b"").decode()))
    return frozenset(parts)


def call_objects(node: Node, words: Callable[[str], _Words]) -> tuple[_Words, ...]:
    fn = node.child_by_field_name("function")
    args = node.child_by_field_name("arguments")
    if not fn or not args:
        return ()
    if not (name := operand(fn, words)):
        return ()
    results = [name]
    for arg in args.named_children:
        value = arg.child_by_field_name("value") if arg.type == "keyword_argument" else arg
        if value and (item := operand(value, words)):
            results.append(item)
    return tuple(results)


def guarded_action(
    node: Node,
    words: Callable[[str], frozenset[bytes]],
    calls: dict[Node, _Invocation],
) -> _Invocation | None:
    """A decision can select a call or a literal option on the first line of its branch."""
    block = node.child_by_field_name("consequence")
    if (
        not block
        or not block.named_child_count
        or not (step := block.named_child(0))
        or step.type not in {"return_statement", "expression_statement"}
    ):
        return None
    if step.named_child_count != 1:
        return None
    call = step.named_child(0)
    if not call or call.type != "call" or not (fn := call.child_by_field_name("function")):
        return None
    if fn.type == "attribute":
        fn = fn.child_by_field_name("attribute")
    if not fn or fn.type != "identifier":
        return None
    if call not in calls:
        return None
    # Expand only guarded calls. Stemming alone can match an HTTPS
    # request to an HTTP operand even when a different branch handles it.
    operands = call_objects(call, lambda name: words(name) | _spellings(name.encode()))
    if fn.text != b"setdefault":
        return calls[call][0], operands
    args = call.child_by_field_name("arguments")
    if (
        args
        and args.named_child_count == 2
        and (default := args.named_child(1))
        and default.type in {"integer", "float", "true", "false", "none"}
        and (field := args.named_child(0))
        and field.type == "string"
        and field.end_byte - field.start_byte <= 66
    ):
        match = re.fullmatch(rb"""['"]([a-z_]+)['"]""", field.text or b"")
        if match:
            return words(leading(match[1].decode())), operands
    return None


def _generic_options(objects: tuple[_Words, ...], terms: Callable[[str], Iterator[bytes]]) -> bool:
    # Only a generic options mapping can inherit its domain from the class.
    # An explicit protocol on the operand takes precedence over the owner.
    if len(objects) != 1 or _exact(b"setdefault") not in objects[0]:
        return False
    names = "args kwargs options opts params settings config defaults"
    allowed = "self setdefault dump load encode decode render format " + names
    return bool(objects[0] & _spellings(names.encode())) and objects[0] <= (
        set(terms(allowed)) | _spellings(allowed.encode())
    )


class Question(NamedTuple):
    owner: _Declaration
    action: str
    report: str
    choice: file_class_choices.Choice | None = None

    def supports(
        self,
        methods: tuple[Method, ...],
        terms: Callable[[str], Iterator[bytes]],
        choices: frozenset[tuple[_Declaration, file_class_choices.Choice]],
    ) -> bool:
        """Match the action, or the observation a pronoun refers to, inside the requested class."""
        if self.choice:
            return (self.owner, self.choice) in choices
        members = [
            m
            for m in methods
            if m.declaration.qualified.rpartition("::")[0] == self.owner.qualified
        ]
        first, _, rest = self.action.partition(" ")
        verb = next(terms(first), b"")
        if first in {"decide", "decides", "choose", "chooses"}:
            decision = re.fullmatch(
                r"to ([a-z]+) (?:the |an? )?(?:final )?((?:[A-Za-z]+ )?[A-Za-z]+) in ([a-z]+) "
                r"(?:mode|state)(?: when (?:I|we) leave ([a-z]+) at (?:the|its) default)?",
                rest,
            )
            if not decision or not all(tuple(terms(w)) for w in decision[2].split()):
                return False
            choice, subject, mode = (set(terms(part)) for part in decision.groups()[:3])
            subject.update(_exact(w.encode()) for w in decision[2].split() if w.isupper())
            if (
                (option := decision[4])
                and not (
                    option == "formatting"
                    and decision[1] in {"align", "format", "indent", "pad", "wrap"}
                )
                and choice.isdisjoint(terms(option))
            ):
                return False
            return any(
                (
                    any(subject <= arg for arg in objects)
                    or (
                        decision[2].isupper()
                        and subject
                        <= (set(terms(self.owner.name)) | _spellings(self.owner.name.encode()))
                        and _generic_options(objects, terms)
                    )
                )
                and mode.intersection(guard)
                and choice.intersection(operation)
                for method in members
                for guard, operation, objects in method.choices
            )
        movement = first in {"move", "moves"} and _MOVEMENT.fullmatch(rest)
        if movement:
            return _moves(movement, members, verb, terms)
        obj = re.fullmatch(r"(?:(?:the|an?|its|this|that|those|these) )?([a-z]+(?: [a-z]+)?)", rest)
        if not obj or not all(tuple(terms(w)) for w in obj[1].split()):
            return False
        observed = set(terms(self.report))
        refers = re.fullmatch(r"(?:this|that|these|those) ([a-z]+)", rest)
        for method in members:
            identifiers = method.identifiers
            if verb in method.verbs and _supports_object(method, verb, obj[1], terms):
                return True
            if refers and len(observed & identifiers) >= 2:
                if (
                    first in {"make", "makes", "draw", "draws"}
                    and refers[1] in {"choice", "distinction", "decision"}
                    and any(c & observed for c in method.conditions)
                ):
                    return True
        return False


def _moves(
    movement: re.Match[str],
    members: list[Method],
    verb: bytes,
    terms: Callable[[str], Iterator[bytes]],
) -> bool:
    """A qualifier describes one key or an object tested against that key on the same mapping."""
    noun = frozenset(terms(movement[2]))
    modifier = _exact(movement[1].encode()) if movement[1] else None
    if not noun or movement[1] and not tuple(terms(movement[1])):
        return False
    qualified = (
        {
            (field, key)
            for m in members
            for field, key, domain in m.key_domains
            if key == noun and modifier == domain
        }
        if movement[1] and movement[1].isupper()
        else set()
    )
    return any(
        noun <= key.terms
        and (modifier is None or modifier in key.spellings or (key.field, key.terms) in qualified)
        for m in members
        if verb in m.identifiers
        for key in m.reinserted_keys
    )


def _supports_object(
    method: Method, verb: bytes, phrase: str, terms: Callable[[str], Iterator[bytes]]
) -> bool:
    requested = set(terms(phrase))
    if any(
        verb in action and any(requested <= arg for arg in args)
        for action, args in method.invocations
    ):
        return True
    name = method.declaration.qualified.rpartition("::")[2]
    if verb not in terms(leading(name)):
        return False
    noun = set(terms(phrase.split()[-1]))
    return noun <= method.operation and (
        requested <= method.operation
        or any(requested <= guard for guard in method.condition_operands)
    )


def _observation(report: str, name: str) -> bool:
    # A test can supply the input. A request to locate the test needs another file.
    if re.search(
        r"\b(?:questions?|answers?|requests?|requested|requesting|part of|code|too|add|"
        r"included|targets?|expected|cover|wish|seeking|interested|appears?)\b",
        report,
        re.I,
    ):
        return False
    if class_report(report):
        return not restricted_location(report)
    text = re.sub(rf"\b{re.escape(name)}\b", "Component", report)
    if re.match(r"^In (?:an?|the|my|our) Component test, (?=[a-z]+ing )", text):
        text = "The " + text.split(", ", 1)[1]
        text = re.sub(r",? but (?=[a-z]+ing )", " but the ", text)
    elif re.search(r" in (?:my|our|the|an?) Component test$", text):
        text = text.rsplit(" in ", 1)[0].replace(", but ", " but ")
    elif (
        not re.match(
            r"^(?:I|We) (?:registered|created|configured|installed|used|added|selected|loaded) "
            r"(?:an?|the|my|our) (?:[a-z]+ )?Component(?: |$)",
            text,
        )
        or class_request(text.partition("Component")[2])
        or re.search(r"\b(?:and|but|at|on|in|request|code)\b", text, re.I)
    ):
        return False
    else:
        # A recognized first-person setup has already been checked after the class.
        return _simple_observation(text)
    # An ordinal inside the test input is a data position.
    statement = re.sub(
        r"(?<=ing the )(?:first|last) (?=(?:[a-z]+ )?(?:entry|row|item|element|record)\b)",
        "",
        text,
    )
    return not class_request(statement) and _simple_observation(text)


def _simple_observation(text: str) -> bool:
    return bool(
        not _OTHER_INTENT.search(text)
        and not restricted_location(text)
        and not re.search(
            r"\b(?:not|nor|never|neither|cannot|or|either|then|plus|alongside|"
            r"asked|please|requires?|expect|expecting)\b|n't\b",
            text,
            re.I,
        )
        and simple_report(text)
        and re.match(r"(?:(?:The|My|Our|An?) [a-zA-Z]+ |(?:I|We) [a-z]+ed )", text)
    )


def request(catalog: FileCatalog, query: str) -> Question | None:
    if "  " in query:
        return None
    parts = sentences(query)
    if len(parts) == 2 and parts[0].asked != parts[1].asked:
        question, lead = parts if parts[0].asked else parts[::-1]
    elif len(parts) == 1 and parts[0].asked:
        question, lead = parts[0], None
    else:
        return None
    role = class_subject(question.action) or file_class_choices.indirect(question.action)
    if (
        not role
        or _OTHER_OWNER.search(query)
        or _OTHER_INTENT.search(question.text)
        or _EXCLUSION.search(query)
        or _ordered_anchors(role.action)
    ):
        return None
    choice = file_class_choices.action(role.name, role.action)
    # Only the decision grammar can consume a modal such as "needs to".
    if _SCOPE.search(role.action if choice else question.text) or (
        lead and _SCOPE.search(lead.text)
    ):
        return None
    if not lead:
        owner = indexed_class(catalog, role.name) if choice else None
        if (
            owner
            and _locations(query, (owner.path,))
            and directories_agree(catalog, query, owner.path)
        ):
            return Question(owner, role.action, "", choice)
        return None
    if not choice and (
        not re.fullmatch("[a-z][a-zA-Z -]+", role.action)
        or OTHER_CLASS_TARGET.search(role.action)
        or _EXTRA.search(role.action)
        or re.search(
            r"\b(?:on|for|in(?! [a-z]+ (?:mode|state)\b)|at(?! (?:its|the) default$))\b",
            role.action,
            re.I,
        )
    ):
        return None
    # The live preview checks explicit action names in a simple report.
    # Conditional requests with a leading report use the branch validator.
    if not choice and not parts[0].asked and (class_report(lead.text) or question.has("when")):
        return None
    names = [word for word in re.findall(r"\b[A-Z]\w*\b", query) if word in catalog._owners]
    if len(names) != 2 or len(set(names)) != 2 or role.name not in names:
        return None
    names.remove(role.name)
    context = names[0]
    anchors = _ordered_anchors(query)
    if (
        context not in lead.words
        or (not anchors and not choice)
        or set(anchors) - {context, role.name}
        or not (
            _observation(lead.text, context)
            or (choice and choice.setup(lead.text, context, role.name))
        )
    ):
        return None
    owner = indexed_class(catalog, role.name)
    other = indexed_class(catalog, context)
    if (
        not owner
        or not other
        or owner.path == other.path
        or not _locations(query, (owner.path,))
        or not directories_agree(catalog, query, owner.path, other.path)
    ):
        return None
    report = re.sub(rf"\b{re.escape(context)}\b(?: test\b)?", "", lead.text)
    return Question(owner, role.action, report, choice)
