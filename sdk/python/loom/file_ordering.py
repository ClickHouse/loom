"""Corroborate Rust's default comparison at two indexed method locations."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from itertools import chain, pairwise
from typing import TYPE_CHECKING, NamedTuple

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


_DEFAULT = re.compile(
    r"[Ww]here is (?:Ord implemented for |(?:the )?(?:default|natural) "
    r"(?:ordering|sort order) (?:for|of) )"
    r"([a-zA-Z0-9 ]+?)(?: implemented| defined)?[?.]?"
)
# A preface can illustrate the ordering. A separate action needs live search.
_RELATION = r"[a-z0-9]+ (?:(?:before|after|above|below) [a-z0-9]+|first|last)"
_DETAIL = re.compile(
    r"(?:[Ww]hen )?[Ss]orting ([a-zA-Z0-9 ]+?)(?: values)?"
    rf"(?: (?:puts|places|orders|ranks) {_RELATION}(?: and {_RELATION})*)?[,.] "
    r"[Ww]here (?:is|are) (?:an? |the )?([a-z]+)(?: [a-z]+){0,2} (?:ordered|compared|ranked)"
    r"(?: (?:before|after|above|below|against) (?:(?:an?|the) )?[a-z]+(?: ones?)?"
    r"| with (?:the )?(?:original )?([a-z]+) (?:breaking ties|as (?:a |the )?tie ?breaker))?[?.]?"
)
_ALTERNATE = re.compile(
    r"\b(?:by|custom|reverse|descending|keys?|comparator|using|via|instead|alternate|alternative"
    r"|for|from|in|on|during|within|inside|under|when|while|if|per)\b"
)


def order_request(
    query: str, sites: tuple[OrderSite, ...]
) -> tuple[OrderSite, tuple[str, ...]] | None:
    """Require the whole type name and a single comparison question."""
    match = _DEFAULT.fullmatch(query) or _DETAIL.fullmatch(query)
    if (
        not match
        or _ALTERNATE.search(query, match.end(1))
        or (match.re is _DETAIL and re.search(r"\b(?:and|or)\b", query[match.start(2) :]))
    ):
        return None
    matches = []
    for site in sites:
        words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", site.name).lower()
        if match[1] == site.name or (" " in words and match[1] == words):
            matches.append(site)
    if len(matches) != 1:
        return None
    operands = tuple(word for word in match.groups()[1:] if word)
    return matches[0], operands


_USE = re.compile(r"use ((?:\w+::)+)(\w+|\{\w+(?:, \w+)*\});")
_CMP = re.compile(r"fn cmp\(&self, \w+: &Self\) -> Ordering \{")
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


def order_operands(source: str, sites: list[OrderSite]) -> Iterator[tuple[OrderSite, str]]:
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
            or not _CMP.fullmatch(lines[start - 1].strip())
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
            operands = re.findall(r"\.(\w+)", body)
            if "len" in operands:
                operands.append("length")
            yield site, " ".join(operands)
