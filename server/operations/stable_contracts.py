"""The pinned schemas of the ops and routes that carry a contract number, and the rules
for changing them.

An op with `contract >= 1` is pinned: `tests/unit/snapshots/stable_op_contracts.json`
holds its input and output schemas flattened path by path (`flatten`), and a change to
them is classified (`diff_contract`). An additive change updates the snapshot. A breaking
change raises the op's contract by exactly one, under a row of
`server/operations/deprecations.py` that names the field (`check_bumps`). For either, and
for a first pin or an unpin, the pull request gate
(`scripts/gates/stable_contract_changelog.py`) asks for a changelog entry that names the
op in backticks, under a category that takes an entry; for a break the entry is a Backward
Incompatible Change that says `contract N`, and the row is in the newest release. An unpin
also takes a `removed` row for the op (`check_bumps`).

The diff and bump rules read only snapshots and deprecation rows, so the gate imports this
module on a checkout with no dependencies installed: the models, the registry and the
shared envelope are imported where a function reads them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import count
from typing import TYPE_CHECKING, Any, Final, Literal

from server.operations.deprecations import Deprecation, Side

if TYPE_CHECKING:
    from pydantic import BaseModel

    from server.operations.base import Operation
    from server.operations.route_contracts import RouteContract

SNAPSHOT_VERSION: Final = 1
# The schema keys a flattened path keeps beside its types: what a value must hold. Words
# (`title`, `description`, `examples`, `x-*`) and model names are left out, so rewording a
# field or renaming a model changes nothing.
KEPT_KEYS: Final = (
    "enum",
    "const",
    "format",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
    "uniqueItems",
    "multipleOf",
)
# The bounds whose rise narrows what a value may hold, and those whose fall does.
_LOWER_BOUNDS: Final = ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties")
_UPPER_BOUNDS: Final = ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties")
# The bounds any change of which narrows what a value may hold, as far as the diff tells.
# A `const` is compared as a one-value enum (`_values`).
_EXACT_BOUNDS: Final = ("pattern", "format", "uniqueItems", "multipleOf")
# What follows a path where a longer one goes on under it.
_SEPARATORS: Final = frozenset(".[{|")
# The separators as the body of a pattern's character set, and that set.
_SEPARATOR_CHARS: Final = re.escape("".join(sorted(_SEPARATORS)))
_SEPARATOR: Final = re.compile(f"[{_SEPARATOR_CHARS}]")
# The sides a client sends (a refusal's body is parsed to retry), and those it reads.
INPUT_SIDES: Final = frozenset({"input", "request", "error"})
# Where the deprecation rows live, as the gate reads them at a release tag.
DEPRECATIONS_FILE: Final = "server/operations/deprecations.py"

# A path's attributes: its types, whether its parent requires it, its kept keys and, on an
# input side, its default.
Flat = dict[str, dict[str, Any]]
ChangeKind = Literal[
    "removed",
    "added",
    "required_added",
    "required_dropped",
    "type_changed",
    "type_widened",
    "enum_removed",
    "enum_added",
    "default_changed",
    "bound_tightened",
    "bound_loosened",
    "op_added",
    "op_removed",
]


def flatten(model: type[BaseModel], *, side: Side) -> Flat:
    """`model`'s validation schema flattened (`flatten_schema`). Validation mode for both
    sides: a model with a wrap serializer has no properties in serialization mode."""
    return flatten_schema(model.model_json_schema(mode="validation"), side=side)


def flatten_schema(schema: dict[str, Any], *, side: Side) -> Flat:
    """A model's JSON schema as one entry per path: `$` for the model, `a.b` for a
    property, `a[]` for a list's items, `a[0]` for a tuple's first, `a{}` for a map's
    values and `a|<type>` for each branch of a union of several types. A nullable value
    has `null` among its types, and a value of any type has no types: an open object
    (`dict[str, Any]`) is a map whose `{}` holds any value. A model met again inside
    itself is cut: the path records the path where it began instead of expanding it."""
    defs: dict[str, Any] = schema.get("$defs", {})
    out: Flat = {}

    def walk(node: dict[str, Any], path: str, required: bool, seen: dict[str, str]) -> None:
        ref = node.get("$ref")
        if ref is not None:
            name = ref.rsplit("/", 1)[-1]
            if name in seen:
                out[path or "$"] = {"recursion": seen[name] or "$", "required": required}
                return
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            walk({**defs[name], **siblings}, path, required, {**seen, name: path})
            return
        # `_nullable` is flatten's own mark, never a schema key: a union of one type and
        # null hands it to that type's node, whose path then holds `null` among its types.
        branches = node.get("anyOf") or node.get("oneOf")
        if branches is None and len(node.get("allOf") or ()) == 1:
            branches = node["allOf"]
        if branches is not None:
            siblings = {
                k: v for k, v in node.items() if k not in ("anyOf", "oneOf", "allOf", "_nullable")
            }
            nullable = node.get("_nullable", False) or any(
                b.get("type") == "null" for b in branches
            )
            rest = [b for b in branches if b.get("type") != "null"]
            if len(rest) == 1:
                walk({**rest[0], **siblings, "_nullable": nullable}, path, required, seen)
                return
            labels = _labels(rest, defs)
            attrs: dict[str, Any] = {"union": sorted(labels), "required": required}
            if nullable:
                attrs["nullable"] = True
            if side == "input" and "default" in siblings:
                attrs["default"] = siblings["default"]
            out[path or "$"] = attrs
            for label, branch in zip(labels, rest, strict=True):
                walk(branch, f"{path or '$'}|{label}", True, seen)
            return
        types = node.get("type", [])
        types = [types] if isinstance(types, str) else list(types)
        # A value of any type is already nullable.
        if node.get("_nullable") and types:
            types.append("null")
        attrs = {"type": sorted(set(types)), "required": required}
        attrs |= {k: node[k] for k in KEPT_KEYS if k in node}
        if side == "input" and "default" in node:
            attrs["default"] = node["default"]
        out[path or "$"] = attrs
        need = set(node.get("required", ()))
        for name, sub in (node.get("properties") or {}).items():
            walk(sub, f"{path}.{name}" if path else name, name in need, seen)
        values = _map_values(node, types)
        if values is not None:
            walk(values, f"{path}{{}}", True, seen)
        items = node.get("items")
        if isinstance(items, dict):
            walk(items, f"{path}[]", True, seen)
        for i, item in enumerate(node.get("prefixItems") or ()):
            walk(item, f"{path}[{i}]", True, seen)

    walk(schema, "", True, {})
    return out


def _map_values(node: Mapping[str, Any], types: Sequence[str]) -> dict[str, Any] | None:
    """The schema of the values an object takes under keys it does not name: those its key
    patterns take, and those of any other key. An open object, `dict[str, Any]`, takes any
    value (`{}`) under any key, so a model in its place reads as its `{}` path removed.
    None when the object takes no key it does not name."""
    values = list((node.get("patternProperties") or {}).values())
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        values.append(extra)
    elif extra is True or (
        extra is None and not values and "object" in types and "properties" not in node
    ):
        values.append({})
    if not values:
        return None
    return values[0] if len(values) == 1 else {"anyOf": values}


def _labels(branches: Sequence[dict[str, Any]], defs: Mapping[str, Any]) -> list[str]:
    """Each union branch named by its type (a model's is `object`), numbered in order
    where two share one: no model name enters a path. The diff pairs such branches by
    what they hold, not by their number (`_aligned`)."""

    def kind(branch: dict[str, Any]) -> str:
        ref = branch.get("$ref")
        node = defs[ref.rsplit("/", 1)[-1]] if ref is not None else branch
        types = node.get("type", "any")
        return types if isinstance(types, str) else "+".join(sorted(types))

    kinds = [kind(b) for b in branches]
    shared = {k for k in kinds if kinds.count(k) > 1}
    seen: dict[str, int] = {}
    labels = []
    for k in kinds:
        if k in shared:
            seen[k] = seen.get(k, -1) + 1
            labels.append(f"{k}#{seen[k]}")
        else:
            labels.append(k)
    return labels


def op_contract(op: Operation) -> dict[str, Any]:
    """`op`'s snapshot entry: its contract number, its maturity and both schemas."""
    return {
        "contract": op.contract,
        "maturity": op.maturity,
        "input": flatten(op.input_model, side="input"),
        "output": flatten(op.output_model, side="output"),
    }


def route_entry(route: RouteContract) -> dict[str, Any]:
    """`route`'s snapshot entry: its contract number and the schema of each side it has."""
    entry: dict[str, Any] = {"contract": route.contract, "maturity": "stable"}
    sides: list[tuple[str, type[BaseModel] | None, Side]] = [
        ("request", route.request, "input"),
        ("response", route.response, "output"),
        ("error", route.error, "input"),
        *((f"event:{name}", model, "output") for name, model in route.events.items()),
    ]
    for name, model, side in sides:
        if model is not None:
            entry[name] = flatten(model, side=side)
    return entry


def snapshot() -> dict[str, Any]:
    """Every pinned op (`contract >= 1`) and pinned route, by name."""
    from server.operations.registry import ALL_OPERATIONS
    from server.operations.route_contracts import ROUTE_CONTRACTS

    pinned = sorted((op for op in ALL_OPERATIONS if op.contract >= 1), key=lambda op: op.name)
    return {
        "version": SNAPSHOT_VERSION,
        "ops": {op.name: op_contract(op) for op in pinned},
        "routes": {r.key: route_entry(r) for r in sorted(ROUTE_CONTRACTS, key=lambda r: r.key)},
    }


@dataclass(frozen=True)
class ContractChange:
    # The op's name, or `route:<key>`.
    key: str
    # input, output, request, response, error or event:<name>; '' for a whole op.
    side: str
    path: str
    kind: ChangeKind
    breaking: bool

    @property
    def named(self) -> str:
        """The path a refusal names: the side itself for a whole side that came or went
        (`$`), such as a route's `event:<name>`."""
        return self.side if self.path == "$" else self.path

    def line(self) -> str:
        what = "breaking" if self.breaking else "additive"
        where = f"{self.side} {self.path}" if self.side else "the op"
        return f"{self.key}: {where} {self.kind} ({what})"


def _entries(snap: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The ops and the routes of a snapshot, a route keyed `route:<key>`."""
    ops = dict(snap.get("ops", {}))
    return ops | {f"route:{k}": v for k, v in snap.get("routes", {}).items()}


def entry_name(key: str) -> str:
    """What a changelog entry and a deprecation row call an op or route: the op's name, or
    the route's key without `route:`."""
    return key.removeprefix("route:")


def _sides(entry: Mapping[str, Any]) -> list[str]:
    return [k for k in entry if k not in ("contract", "maturity")]


# A path's last segment: `.name`, `[]`, `[0]`, `{}` or `|type`.
_LAST_SEGMENT = re.compile(rf"(\.[^{_SEPARATOR_CHARS}]+|\[\d*\]|\{{\}}|\|[^{_SEPARATOR_CHARS}]+)$")
# The last segment of a path a client can be made to send: a property or a tuple's item.
_NEEDED_SEGMENT = re.compile(rf"(\.[^{_SEPARATOR_CHARS}]+|\[\d+\])$")


def _parent(path: str) -> str:
    """The path that holds `path`; `$` for a top-level one."""
    if path == "$" or not _SEPARATOR.search(path):
        return "$"
    return _LAST_SEGMENT.sub("", path) or "$"


def top_field(path: str) -> str:
    """The top-level field a path lies under."""
    return _SEPARATOR.split(path, maxsplit=1)[0]


def _can_be_needed(path: str) -> bool:
    """Whether a client can be made to send the value at `path`: a top-level field, a
    property or a tuple's item. A union's branch, a map's values and a list's items are
    each a value a client may send, never one it must."""
    return not _SEPARATOR.search(path) or _NEEDED_SEGMENT.search(path) is not None


def _types(attrs: Mapping[str, Any]) -> set[str]:
    """What a path may hold: its types, or a union's branches, `null` among them when
    nullable; a cut recursion holds what its first path holds. An empty set is any value
    (`flatten`)."""
    if "union" in attrs:
        return {*attrs["union"], *(["null"] if attrs.get("nullable") else [])}
    if "recursion" in attrs:
        return {f"recursion:{attrs['recursion']}"}
    return set(attrs.get("type", ()))


def _values(attrs: Mapping[str, Any]) -> set[str] | None:
    """The values a path may hold, when it names them: its `enum`, or its `const` as a
    one-value enum (a one-value `Literal`), each as its `repr`; None for any value of its
    types."""
    if "enum" in attrs:
        return set(map(repr, attrs["enum"]))
    return {repr(attrs["const"])} if "const" in attrs else None


def _path_changes(
    old: Mapping[str, Any], new: Mapping[str, Any], *, sent: bool
) -> list[tuple[ChangeKind, bool]]:
    """How one path changed between two flattened entries, each kind with whether it is
    breaking; `sent` for a side a client sends."""
    out: list[tuple[ChangeKind, bool]] = []
    # No types is any value: a path that gains its first type loses every other.
    was, now = _types(old), _types(new)
    if now and (not was or was - now):
        out.append(("type_changed", True))
    elif was and (not now or now - was):
        out.append(("type_widened", False) if sent else ("type_changed", True))
    held, holds = _values(old), _values(new)
    if held is not None or holds is not None:
        # A path that names no values holds any value of its types.
        if holds is None:
            lost, gained = set(), {"*"}
        elif held is None:
            lost, gained = {"*"}, set()
        else:
            lost, gained = held - holds, holds - held
        if lost:
            # A reader keeps a value it does not know, so an answer may lose one.
            out.append(("enum_removed", sent))
        if gained:
            out.append(("enum_added", False))
    if old["required"] != new["required"]:
        # A client must now send it, or may now miss it in an answer.
        if new["required"]:
            out.append(("required_added", sent))
        else:
            out.append(("required_dropped", not sent))
    if not sent:
        return out
    if "default" in old and "default" in new and old["default"] != new["default"]:
        out.append(("default_changed", True))
    tightened = loosened = False
    for key in (*_LOWER_BOUNDS, *_UPPER_BOUNDS):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        lower = key in _LOWER_BOUNDS
        if a is None or (b is not None and (b > a if lower else b < a)):
            tightened = True
        else:
            loosened = True
    for key in _EXACT_BOUNDS:
        if old.get(key) != new.get(key):
            if key in new:
                tightened = True
            else:
                loosened = True
    if tightened:
        out.append(("bound_tightened", True))
    if loosened:
        out.append(("bound_loosened", False))
    return out


def _below(path: str, root: str) -> bool:
    """Whether `path` lies under `root`."""
    return path.startswith(root) and path[len(root) : len(root) + 1] in _SEPARATORS


def _subtree(flat: Mapping[str, Any], root: str) -> dict[str, Any]:
    """The paths of `flat` at or under `root`, each relative to it."""
    return {p[len(root) :]: a for p, a in flat.items() if p == root or _below(p, root)}


def _distance(old: Flat, a: str, new: Flat, b: str, *, sent: bool) -> int:
    """How many paths differ between `old` at `a` and `new` at `b`."""
    was, now = _subtree(old, a), _subtree(new, b)
    changed = sum(len(_path_changes(was[p], now[p], sent=sent)) for p in was.keys() & now.keys())
    return len(was.keys() ^ now.keys()) + changed


def _pairing(old: Flat, new: Flat, path: str, *, sent: bool) -> dict[str, str]:
    """Each branch label of the union at `path` in `new` -> its label beside `old`: that
    of the branch of `old` of its type it differs from least, the closest pairs first and
    a tie in order; a label `old` does not use for a branch paired with none."""
    was, now = old[path]["union"], new[path]["union"]
    pairs: dict[str, str] = {}
    for kind in dict.fromkeys(label.split("#")[0] for label in now):
        olds = [label for label in was if label.split("#")[0] == kind]
        news = [label for label in now if label.split("#")[0] == kind]
        ranked = sorted(
            (_distance(old, f"{path}|{o}", new, f"{path}|{n}", sent=sent), abs(i - j), i, j)
            for i, o in enumerate(olds)
            for j, n in enumerate(news)
        )
        for *_, i, j in ranked:
            if news[j] not in pairs and olds[i] not in pairs.values():
                pairs[news[j]] = olds[i]
        # A branch paired with none keeps its label where `old` does not use it.
        rest = [label for label in news if label not in pairs]
        taken = {*was, *rest}
        free = (f"{kind}#{k}" for k in count() if f"{kind}#{k}" not in taken)
        for label in rest:
            pairs[label] = label if label not in was else next(free)
    return pairs


def _relabelled(flat: Flat, path: str, pairs: Mapping[str, str]) -> Flat:
    """`flat` with each branch `n` of the union at `path` labelled `pairs[n]`."""

    def moved(p: str) -> str:
        for n, o in pairs.items():
            root = f"{path}|{n}"
            if p == root or _below(p, root):
                return f"{path}|{o}{p[len(root) :]}"
        return p

    out: Flat = {}
    for p, attrs in flat.items():
        if "recursion" in attrs:
            attrs = {**attrs, "recursion": moved(attrs["recursion"])}
        out[moved(p)] = attrs
    out[path] = {**flat[path], "union": sorted(pairs[label] for label in flat[path]["union"])}
    return out


def _aligned(old: Flat, new: Flat, *, sent: bool) -> Flat:
    """`new` with the branches of each union `old` has too labelled as their pairs in
    `old` (`_pairing`), outer unions first. Branches of one type are numbered by place
    (`_labels`), so a branch added beside one of its type, or two such branches swapped,
    would otherwise read as a branch removed."""
    out = new
    for path in sorted((p for p in old if "union" in old[p]), key=len):
        if "union" in out.get(path, {}):
            pairs = _pairing(old, out, path, sent=sent)
            if any(n != o for n, o in pairs.items()):
                out = _relabelled(out, path, pairs)
    return out


def diff_contract(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[ContractChange]:
    """Every change between two snapshots, by op or route, side and path. A path added or
    removed is named once, at the outermost path that came or went, `$` for a whole side;
    the branches of a union are compared by what they hold (`_aligned`)."""
    before, after = _entries(old), _entries(new)
    changes: list[ContractChange] = []
    for key in sorted(before.keys() | after.keys()):
        if key not in after:
            changes.append(ContractChange(key, "", "", "op_removed", True))
            continue
        if key not in before:
            changes.append(ContractChange(key, "", "", "op_added", False))
            continue
        for side in sorted({*_sides(before[key]), *_sides(after[key])}):
            sent = side in INPUT_SIDES
            a: Flat = before[key].get(side, {})
            b = _aligned(a, after[key].get(side, {}), sent=sent)
            gone, came = a.keys() - b.keys(), b.keys() - a.keys()
            # A whole side that came or went is named at its root, `$`, the one path
            # that is its own parent.
            for path in sorted(gone):
                if path == "$" or _parent(path) not in gone:
                    changes.append(ContractChange(key, side, path, "removed", True))
            for path in sorted(came):
                if path != "$" and _parent(path) in came:
                    continue
                attrs = b[path]
                needed = (
                    sent and attrs["required"] and "default" not in attrs and _can_be_needed(path)
                )
                kind: ChangeKind = "required_added" if needed else "added"
                changes.append(ContractChange(key, side, path, kind, needed))
            for path in sorted(a.keys() & b.keys()):
                for kind, breaking in _path_changes(a[path], b[path], sent=sent):
                    changes.append(ContractChange(key, side, path, kind, breaking))
    return changes


def row_side(side: str) -> Side:
    """The deprecation-row side of a snapshot side: `input` for what a client sends."""
    return "input" if side in INPUT_SIDES else "output"


def row_field(change: ContractChange) -> str:
    """The field a deprecation row names for `change`: the top-level field of the path it
    names (`ContractChange.named`)."""
    return top_field(change.named)


def check_bumps(
    old: Mapping[str, Any], new: Mapping[str, Any], rows: Sequence[Deprecation]
) -> list[str]:
    """Why `new` may not follow `old` under the deprecation `rows`, one sentence each;
    empty when it may. A pinned op is stable. A contract rises by one at most, and only
    with a row at the new contract for each field a breaking change touches, or a
    `changed` row when no schema change shows the break. A row that names `removes`
    changes its field by removing exactly those paths. A breaking change with no rise,
    and an op leaving the set with no `removed` row, are refused. An op that appears for
    the first time may start at any contract of at least 1."""
    before, after = _entries(old), _entries(new)
    changed: dict[str, list[ContractChange]] = {}
    for change in diff_contract(old, new):
        if change.side:
            changed.setdefault(change.key, []).append(change)
    breaking = {key: [c for c in cs if c.breaking] for key, cs in changed.items()}
    errors: list[str] = []
    for key in sorted(after):
        entry = after[key]
        b = int(entry["contract"])
        if entry.get("maturity") != "stable":
            errors.append(
                f"{key}: contract {b} declared on an experimental op; a contract needs "
                "maturity stable"
            )
        if key not in before:
            continue
        a = int(before[key]["contract"])
        found = breaking.get(key, [])
        if b not in (a, a + 1):
            errors.append(f"{key}: contract went from {a} to {b}; a contract rises by one")
        elif b == a:
            errors.extend(
                f"{key}: {c.named} {c.kind} is a breaking change; "
                f"raise contract from {a} to {a + 1} and add its row to {DEPRECATIONS_FILE}"
                for c in found
            )
        else:
            at = [r for r in rows if r.op == entry_name(key) and r.contract == b]
            named = {(r.field, r.side) for r in at}
            for field_name, side in sorted({(row_field(c), row_side(c.side)) for c in found}):
                if (field_name, side) not in named:
                    errors.append(
                        f"{key}: contract {b} has no row in {DEPRECATIONS_FILE} naming "
                        f"{field_name} ({side})"
                    )
            if not found and not any(r.status == "changed" for r in at):
                errors.append(f"{key}: contract {b} names no breaking change and no `changed` row")
            errors += _removes_only(key, b, at, changed.get(key, []))
    for key in sorted(before.keys() - after.keys()):
        op = entry_name(key)
        if not any(r.op == op and r.field == "" and r.status == "removed" for r in rows):
            errors.append(f"{key}: left the stable set with no `removed` row for the op")
    return errors


def _removes_only(
    key: str, contract: int, rows: Sequence[Deprecation], changes: Sequence[ContractChange]
) -> list[str]:
    """Why a row of `rows` that names `removes` does not describe its field's change: the
    change under the field must remove those paths and nothing else, since a client model
    keeps the field's type: an answer that still sends them decodes as before."""
    errors: list[str] = []
    for r in rows:
        if not r.removes:
            continue
        under = {
            (c.path, c.kind)
            for c in changes
            if top_field(c.path) == r.field and row_side(c.side) == r.side
        }
        if under != {(p, "removed") for p in r.removes}:
            found = ", ".join(f"{p} {kind}" for p, kind in sorted(under)) or "nothing"
            errors.append(
                f"{key}: contract {contract} row on {r.field} names `removes`, but the "
                f"change under it is {found}; `removes` names a change that only removes "
                "those paths"
            )
    return errors


def bumped(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, int]:
    """Each op or route present in both snapshots whose contract number differs, with its
    number in `new`."""
    before, after = _entries(old), _entries(new)
    return {
        key: int(after[key]["contract"])
        for key in sorted(before.keys() & after.keys())
        if int(after[key]["contract"]) != int(before[key]["contract"])
    }


def envelope_conformance(op: Operation) -> list[str]:
    """Why `op`'s answer is not the shared envelope, one sentence each; empty for an op
    that changes state, or when its output subclasses `Envelope`, every path under an
    envelope field equals the shared model's and every path named `next` holds a
    `NextCall`."""
    from server.core.read_envelope import Envelope, NextCall

    if not op.read_only:
        return []
    if not issubclass(op.output_model, Envelope):
        return [f"{op.name}: output does not subclass Envelope"]
    flat = flatten(op.output_model, side="output")
    shared = flatten(Envelope, side="output")
    errors = [
        f"{op.name}: {path} differs from the shared envelope"
        for name in Envelope.model_fields
        for path in sorted(_under(shared, name) | _under(flat, name))
        if flat.get(path) != shared.get(path)
    ]
    call = {p: a for p, a in flatten(NextCall, side="output").items() if p != "$"}
    for path in sorted(p for p in flat if _SEPARATOR.split(p)[-1] == "next"):
        held = {p[len(path) + 1 :]: flat[p] for p in flat if p.startswith(f"{path}.")}
        if held != call:
            errors.append(f"{op.name}: {path} is not a NextCall")
    return errors


def _under(flat: Iterable[str], name: str) -> set[str]:
    """The paths of `flat` at or under the top-level field `name`."""
    return {p for p in flat if top_field(p) == name}


__all__ = [
    "DEPRECATIONS_FILE",
    "INPUT_SIDES",
    "KEPT_KEYS",
    "SNAPSHOT_VERSION",
    "ChangeKind",
    "ContractChange",
    "Flat",
    "bumped",
    "check_bumps",
    "diff_contract",
    "entry_name",
    "envelope_conformance",
    "flatten",
    "flatten_schema",
    "op_contract",
    "route_entry",
    "row_field",
    "row_side",
    "snapshot",
    "top_field",
]
