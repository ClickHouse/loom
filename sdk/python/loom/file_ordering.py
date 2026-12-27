"""Corroborate Rust's default comparison at two indexed method locations."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from itertools import chain, pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration


class OrderSite(NamedTuple):
    name: str
    path: str
    imported: bool
    start: int
    end: int
    partial: int


def read_orders(owners: Mapping[str, tuple[_Declaration, ...]]) -> tuple[OrderSite, ...]:
    """Only one plain type and one pair of parser methods in the same module."""
    if (
        not {"cmp", "partial_cmp"} <= owners.keys()
        or {"Ord", "PartialOrd", "Ordering"} & owners.keys()
    ):
        return ()
    methods: dict[str, list[_Declaration]] = defaultdict(list)
    for row in chain(owners["cmp"], owners["partial_cmp"]):
        if row.path.endswith(".rs") and (
            match := re.fullmatch(
                r"crate(?:::\w+)*::([A-Z][a-zA-Z0-9]*)::(?:partial_)?cmp", row.qualified
            )
        ):
            methods[match[1]].append(row)
    sites = []
    for name, rows in methods.items():
        types = owners.get(name, ())
        if len(rows) != 2 or len(types) != 1 or types[0].kind not in ("struct", "enum"):
            continue
        cmp, partial = rows
        owner = types[0]
        receiver = cmp.qualified.removesuffix("::cmp")
        imported = cmp.path != owner.path
        directory, _, filename = cmp.path.rpartition("/")
        if (
            cmp.path != partial.path
            or any(
                r.tier != "treesitter" or not 1 <= r.start <= r.end for r in (owner, cmp, partial)
            )
            or any(r.kind != "function" for r in rows)
            or cmp.name != "cmp"
            or partial.name != "partial_cmp"
            or partial.qualified != receiver + "::partial_cmp"
            or partial.end != partial.start + 2
            or min(cmp.start, partial.start) < 2
            or cmp.end <= cmp.start + 1
            or (not imported and receiver != owner.qualified)
            or (
                imported
                and (
                    owner.qualified != "crate::" + name
                    or owner.path != directory + "/lib.rs"
                    or receiver != f"crate::{filename[:-3]}::{name}"
                )
            )
        ):
            continue
        sites.append(OrderSite(name, cmp.path, imported, cmp.start, cmp.end, partial.start))
    return tuple(sites) if len(sites) <= 64 else ()


_ASK = re.compile(
    r"\b(?:where (?:in the (?:default )?ordering (?:for|of) @ )?(?:is|are|does)"
    r"|(?:which|what) (?:part of|rule in) the (?:default )?ordering (?:for|of) @(?: values)? makes"
    r"|(?:which|what) (?:method|function|code)) "
)
_DEFAULT = re.compile(r"(?:the |its )?(?:default|natural) (?:sort order|ordering|order)")
_SORT = re.compile(r"(?:when )?(?:i sort|sorting) @(?: values)?")
_POSITION = re.compile(
    r"(first|last|(?:before|above|ahead of|after|below|behind) (?:others|another|the rest))$"
)
_COMPARE = re.compile(
    r" (?:come|comes|sort|sorts|ordered|compared|ranked|placed|considered)(?: |$)"
)
_OPPOSITE = re.compile(
    r"(above|below|before|after|greater than|less than|higher than|lower than) "
    r"(?:a |the )?non-?([a-z]+) ([a-z]+)"
)
_TIES = re.compile(
    r"with (?:the )?(?:original )?([a-z]+) (?:breaking ties|as (?:a |the )?tie ?breaker)"
)


def _comparison(text: str, owner: str) -> tuple[str, ...] | None:
    """A direction or tie-breaker belongs to the operand being compared."""
    if text.startswith("the comparison put "):
        words = text.removeprefix("the comparison put ")
        if not (position := _POSITION.search(words)) or not words[: position.start()].endswith(" "):
            return None
        label, relation = words[: position.start()].rstrip(), position[0]
    elif action := _COMPARE.search(text):
        label = text[: action.start()]
        relation = text[action.end() :]
    else:
        return None
    subject = re.fullmatch(r"(?:an? |the )?([a-z]+)(?: ([a-z]+))?", label)
    if not subject:
        return None
    name, noun = subject.groups("")
    opposite = _OPPOSITE.fullmatch(relation)
    text_operand = False
    if noun and relation in ("above another", "below another") and " ranked " in text:
        # A singular category ranked against another needs the matching
        # boolean predicate on the receiver, not just a similar field.
        if not label.startswith(("a ", "an ")) or noun.endswith("s"):
            return None
        direction = "first:" if relation.startswith("above") else "last:"
        return direction + name, "predicate:" + name
    if noun:
        nouns = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", owner).lower().split()
        if noun.removesuffix("s") not in (*nouns, "value", "item", "one"):
            if not opposite or name != "empty" or noun.removesuffix("s") not in ("label", "tag"):
                return None
            # Textual descriptions need both operands read as strings in this comparison.
            text_operand = True
    if opposite:
        if opposite[2] != name or opposite[3] not in ("one", "ones", noun):
            return None
        # Ranked above is a position. Ordered above means a greater value.
        if opposite[1] in ("above", "below") and " ordered " not in text:
            return None
        # A higher rank can come first. Only a comparison of sort values
        # gives "higher than" the same direction as "greater than".
        if opposite[1] in ("higher than", "lower than") and not re.search(
            r" sorts? (?:higher|lower) than ", text
        ):
            return None
        prefix = (
            "first:" if opposite[1] in ("before", "below", "less than", "lower than") else "last:"
        )
        return (prefix + name, "text:") if text_operand else (prefix + name,)
    if not relation:
        return (name,)
    if ties := _TIES.fullmatch(relation):
        return name, ties[1]
    if not _POSITION.fullmatch(relation):
        return None
    if relation.startswith(("above ", "below ")):
        if " ordered " in text:
            return (("last:" if relation.startswith("above ") else "first:") + name,)
        if " ranked " not in text:
            return None
    direction = "first" if relation.startswith(("first", "before", "above", "ahead")) else "last"
    return (direction + ":" + name,)


def _observed(text: str, owner: str) -> tuple[str, ...] | None:
    """Require the sorting observation to name the exact type."""
    if sort := _SORT.search(text):
        if sort.start():
            if not sort[0].startswith("when ") or sort.end() != len(text):
                return None
            return _comparison(text[: sort.start()].rstrip(", "), owner)
        rest = text[sort.end() :].lstrip(", ")
        # Example inputs cannot supply a field or direction for the question.
        if not rest or re.fullmatch(
            r"(?:puts|places|orders|ranks) \d+ (before|after|above|below) \d+"
            r"(?: and both \1 \d+)?",
            rest,
        ):
            return ()
        return _comparison(rest, owner)
    if text.endswith(" in @"):
        return _comparison(text[:-5], owner)
    return None


def _ordering_roles(action: str, report: str, owner: str) -> tuple[str, ...] | None:
    # The punctuation markers stand for the verified type and the exact trait name.
    if not report:
        if action in ("! implemented for @", "the ! implementation for @", "@ implement !"):
            return ()
        default = _DEFAULT.sub("order", action, count=1)
        if default != action and re.fullmatch(
            r"(?:(?:implements|defines) )?order (?:of|for) @(?: implemented| defined)?"
            r"|@ get order|@'s order (?:implemented|defined)",
            default,
        ):
            return ()
        return None
    observed = _observed(report, owner)
    if observed is None:
        return None
    if observed and re.fullmatch(
        r"(?:that order|the comparison|the default ordering) (?:implemented|defined)|compares them",
        action,
    ):
        return observed
    compared = _comparison(action, owner)
    if observed and compared == (observed[0].split(":")[-1],):
        return observed
    return compared if not observed or observed == compared else None


def order_request(
    query: str, sites: tuple[OrderSite, ...]
) -> tuple[OrderSite, tuple[str, ...]] | None:
    """Bind a default order or an observed comparison to a single type."""
    parts = sentences(query)
    if (
        not parts
        or len(parts) > 2
        or any(not re.fullmatch("[A-Za-z0-9 ,'-]+", p.action) for p in parts)
    ):
        return None
    text = ". ".join(p.action for p in parts)
    matches = []
    for site in sites:
        words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", site.name).lower()
        spellings = (site.name, words) if " " in words else (site.name,)
        bound, count = re.subn(r"\b(?:" + "|".join(spellings) + r")\b", "@", text)
        if count == 1:
            matches.append((site, bound))
    if len(matches) != 1:
        return None
    site, bound = matches[0]
    clauses = re.sub(r"\bOrd\b", "!", bound).lower().split(". ")
    if len(clauses) == 2 and _ASK.match(clauses[0]):
        clauses.reverse()
    request = clauses.pop()
    if not (ask := _ASK.search(request)):
        return None
    if ask.start():
        clauses.append(request[: ask.start()].rstrip(", "))
    if len(clauses) > 1:
        return None
    action = request[ask.end() :]
    if "@" in ask[0]:
        if ask[0].endswith(" makes ") and not _OPPOSITE.search(action):
            return None
        operands = None if clauses else _comparison(action, site.name)
    else:
        operands = _ordering_roles(action, clauses[0] if clauses else "", site.name)
    return (site, operands) if operands is not None else None


_USE = re.compile(r"use ((?:\w+::)+)(\w+|\{\w+(?:, \w+)*\});")
_CMP = re.compile(r"fn cmp\(&self, (\w+): &Self\) -> Ordering \{")
_PARTIAL = re.compile(r"fn partial_cmp\(&self, (\w+): &Self\) -> Option<Ordering> \{")


def _bounded_body(body: str) -> bool:
    # The closing brace on the indexed end line must belong to this method.
    # Strings, block comments and macros have already ruled out this lookup.
    if re.search(r"'[{}]'", body):
        return False
    depth = 0
    for brace in re.findall(r"[{}]", body):
        depth += 1 if brace == "{" else -1
        if depth < 0:
            return False
    return depth == 0


_ARM = r"\((true,false|false,true)\)=>Ordering::(Less|Greater),"


def _direction(body: str, other: str) -> str:
    """Only complementary boolean arms establish which operand sorts first."""
    compact = re.sub(r"\s+", "", body)
    # An identity shortcut may precede the comparison. Both distinct cases
    # must return immediately, before any further ordering of equal flags.
    guard = re.match(rf"ifself\.(\w+)\.ptr_eq\(&{other}\.\1\)\{{returnOrdering::Equal;\}}", compact)
    if direct := re.match(
        rf"matchself\.(\w+(?:\(\))?)\{{true=>returnOrdering::(Less|Greater),"
        rf"falseif{other}\.\1=>returnOrdering::(Less|Greater),false=>\{{\}},?\}}",
        compact[guard.end() if guard else 0 :],
    ):
        if direct[2] == direct[3]:
            return ""
        field = direct[1].removesuffix("()").removeprefix("is_")
        return ("first:" if direct[2] == "Less" else "last:") + field
    match = re.fullmatch(
        rf"match\(self\.(\w+(?:\(\))?),{other}\.\1\)\{{{_ARM}{_ARM}_=>Ordering::Equal,?\}}",
        compact,
    )
    if not match or match[2] == match[4] or match[3] == match[5]:
        return ""
    first = (match[2] == "true,false") == (match[3] == "Less")
    field = match[1].removesuffix("()").removeprefix("is_")
    return ("first:" if first else "last:") + field


def order_operands(source: str, sites: list[OrderSite]) -> Iterator[tuple[OrderSite, set[str]]]:
    """Reject indirect imports and syntax that can hide or replace the trait names."""
    lines = [line.partition("//")[0].rstrip() for line in source.split("\n")]
    # Malformed spans must not make us scan the same text for multiple receivers.
    spans = sorted(
        span for s in sites for span in ((s.start - 1, s.end + 1), (s.partial - 1, s.partial + 3))
    )
    if any(a[1] >= b[0] for a, b in pairwise(spans)) or spans[-1][1] > len(lines):
        return
    if re.search(r'["#]|/\*|!\s*[\[({]|\b(?:extern|mod|macro_rules)\b', "\n".join(lines)):
        return
    imports: dict[str, str] = {}
    for line in lines:
        if not re.search(r"\buse\b", line):
            continue
        item = _USE.fullmatch(line)
        if not item:
            return
        for name in item[2].strip("{}").split(", "):
            if name in imports or name in ("self", "std", "core"):
                return
            imports[name] = item[1]
    if any(
        imports.get(t, "") not in ("std::cmp::", "core::cmp::", "") for t in ("Ord", "PartialOrd")
    ) or imports.get("Ordering") not in ("std::cmp::", "core::cmp::"):
        return
    for site in sites:
        start, end, partial = site.start, site.end, site.partial
        delegate = _PARTIAL.fullmatch(lines[partial - 1].strip())
        if (
            imports.get(site.name) != ("crate::" if site.imported else None)
            or lines[start - 2] != f"impl Ord for {site.name} {{"
            or not (comparison := _CMP.fullmatch(lines[start - 1].strip()))
            or lines[end - 1].strip() != "}"
            or lines[end] != "}"
            or lines[partial - 2] != f"impl PartialOrd for {site.name} {{"
            or not delegate
            or lines[partial].strip() != f"Some(self.cmp({delegate[1]}))"
            or lines[partial + 1].strip() != "}"
            or lines[partial + 2] != "}"
        ):
            continue
        # A detail must occur on an operand in this method, not in comments or nearby code.
        body = "\n".join(lines[start : end - 1])
        if _bounded_body(body):
            operands = {word.removeprefix("is_") for word in re.findall(r"\.(\w+)", body)}
            if "len" in operands:
                operands.add("length")
            if direction := _direction(body, comparison[1]):
                operands.add(direction)
                if predicate := re.search(r"\bself\.is_(\w+)\(\)", body):
                    operands.add("predicate:" + predicate[1])
                if all(
                    re.search(rf"(?<![\w.]){operand}\.as_str\(\)", body)
                    for operand in ("self", comparison[1])
                ):
                    operands.add("text:")
            yield site, operands
