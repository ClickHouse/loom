"""A correction's change plan: the rules of its items, its bounds, its hash.

A correction that found something wrong is closed `awaiting_review` with a plan of 1 to
`MAX_ITEMS` items. An item revises one memory row at a named version and hash, or adds
a row under a key that holds none, with the proposed value, the citations it rests on
and the references that support or contradict it. The stored item keeps, in place of
each citation, a reference to the cited document revision
(`server.knowledge.domain.citation_pointer`): no quoted text. The plan's hash is what a
reviewer approves. No I/O here; `server/knowledge/app/correction_plan.py` reads the
targets, checks the citations and builds the stored items.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.knowledge.domain import citation_pointer
from server.knowledge.domain.corrections import (
    CorrectionRefused,
    check_ref,
    is_uuid,
    read_ref,
    split_ref,
)

# The result a correction is closed with when it ends in a plan.
RESULT = "awaiting_review"
# The plan states a reviewer still decides in; `cancel` rejects a plan in one of them.
REJECTED = "rejected"

MAX_ITEMS = 10  # not a setting: the bound of one plan read whole
MAX_ITEM_REFS = 10  # not a setting: the bound of one item's list of references
ITEM_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
ACTIONS: tuple[str, ...] = ("revise", "add")
# The types a plan item neither revises nor adds: each has its own review path.
UNSUPPORTED_TYPES: frozenset[str] = frozenset({"definition", "procedural"})
_DEFINITION_KEYS = "definition/"

_ITEM_NAME = re.compile(ITEM_NAME_PATTERN)
_SHA256 = re.compile(r"[0-9a-f]{64}")
# What an item's target holds once stored, for both actions.
_IDENTITY = ("agent", "user_id", "session_id")


def _refused(item: str, message: str, reason: str = "") -> CorrectionRefused:
    """A refusal that names the item it is about."""
    return CorrectionRefused(f"item {item[:64]!r}: {message}", reason=reason, item=item[:64])


def target_key(item: Mapping[str, Any]) -> tuple[str, ...]:
    """What names the row an item changes: the memory id of a `revise`, the identity
    tuple and key of an `add`."""
    target = item["target"]
    if item["action"] == "revise":
        return ("revise", str(target["memory_id"]))
    return ("add", *(str(target[part]) for part in _IDENTITY), str(target["memory_key"]))


def _check_target(item: Mapping[str, Any]) -> None:
    name, target = item["item"], item["target"]
    if item["action"] == "revise":
        if not is_uuid(str(target["memory_id"])):
            raise _refused(name, "a revise names the row's memory_id")
        if not _SHA256.fullmatch(str(target["content_sha256"])) or int(target["version"]) <= 0:
            raise _refused(
                name,
                "a revise names the version and content_sha256 the row was read at",
            )
        return
    if target["memory_id"] or not target["memory_key"]:
        raise _refused(name, "an add names a memory_key and no memory_id")
    if target["agent"] == "*":
        raise _refused(name, "an add names one agent, not '*'")
    check_type(name, str(target["memory_type"]), str(target["memory_key"]))


def check_type(item: str, memory_type: str, memory_key: str) -> None:
    """Refuses a row a plan item does not change: a definition, a procedure, and a key
    under `definition/`."""
    if memory_type in UNSUPPORTED_TYPES or memory_key.startswith(_DEFINITION_KEYS):
        raise _refused(item, "a plan changes no definition and no procedure", "type_not_supported")


def check_items(items: Sequence[Mapping[str, Any]], max_citations: int) -> None:
    """Refuses a plan that is not 1 to `MAX_ITEMS` items, each with a name of
    `ITEM_NAME_PATTERN` no other item has, an action, a target of the action's form no
    other item names, at most `MAX_ITEM_REFS` references of the record's six kinds in
    each list, and at most `max_citations` citations over the whole plan. Each item is
    a mapping with `item`, `action`, `target`, `citations`, `conflicting`, `supports`
    and `resolves`."""
    if not 1 <= len(items) <= MAX_ITEMS:
        raise CorrectionRefused(f"a plan holds 1 to {MAX_ITEMS} items")
    names: set[str] = set()
    targets: set[tuple[str, ...]] = set()
    for item in items:
        name = str(item["item"])
        if not _ITEM_NAME.fullmatch(name):
            raise _refused(
                name,
                "a name is 1 to 64 letters, digits, '_', '.' and '-', and starts with a "
                "letter or a digit",
            )
        if name in names:
            raise _refused(name, "the name is used twice")
        names.add(name)
        if item["action"] not in ACTIONS:
            raise _refused(name, f"the action is one of {', '.join(ACTIONS)}")
        _check_target(item)
        if target_key(item) in targets:
            raise _refused(name, "another item names the same target", "duplicate_target")
        targets.add(target_key(item))
        for field in ("conflicting", "supports", "resolves"):
            if len(item[field]) > MAX_ITEM_REFS:
                raise _refused(name, f"{field} holds at most {MAX_ITEM_REFS}")
        for field in ("conflicting", "supports"):
            for ref in item[field]:
                try:
                    check_ref(ref, f"item {name!r}: {field} reference")
                except CorrectionRefused as e:
                    raise CorrectionRefused(str(e), item=name) from None
    if sum(len(item["citations"]) for item in items) > max_citations:
        raise CorrectionRefused(
            f"a plan holds at most {max_citations} citations", reason="too_many_citations"
        )


def check_keys(keys: Iterable[str]) -> None:
    """Refuses cited addresses that alone are past what the plan's row stores, before
    any read."""
    if citation_pointer.oversized(keys):
        raise _references_too_large()


def _references_too_large() -> CorrectionRefused:
    return CorrectionRefused(
        f"the plan's citations take more than {citation_pointer.MAX_STORED_BYTES} bytes "
        "to keep; cite fewer documents or shorter addresses",
        reason="references_too_large",
    )


def check_namespaces(home: str, cited: Sequence[Sequence[str]], most: int) -> None:
    """Refuses a plan whose citations name more than `most` namespaces, the
    correction's own (`home`) included. `cited` holds, per item, the resolved namespace
    of each citation."""
    if len({home, *(namespace for of_item in cited for namespace in of_item)}) > most:
        raise CorrectionRefused(
            f"a plan's citations name at most {most} namespaces, the correction's included",
            reason="too_many_namespaces",
        )


def supported(references: Sequence[Mapping[str, Any]], supports: Sequence[str]) -> bool:
    """Whether an item rests on evidence: a citation that read `found`, which left a
    token on one of its `references`, or a report among `supports`. A run, a
    reflection, a gap, a memory and a document are hypotheses: they are recorded and
    never suffice."""
    return any(r["recheck"] for r in references) or any(
        split_ref(ref)[0] == "report" for ref in supports
    )


def check_supported(
    item: str, references: Sequence[Mapping[str, Any]], supports: Sequence[str]
) -> None:
    if not supported(references, supports):
        raise _refused(
            item,
            "needs a citation whose quote is in the cited revision, or a report among its supports",
            "unsupported",
        )


def report_ids(refs: Sequence[str]) -> list[str]:
    """The report ids among references, in order."""
    return [ident for kind, ident in map(split_ref, refs) if kind == "report"]


def resolves(report: Mapping[str, Any], revised: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a plan resolves `report`: its target is a memory row one of the plan's
    `revise` items revises. `revised` holds those items' stored targets; a report names
    a memory by its identity tuple and key."""
    if report["target_kind"] != "memory":
        return False
    named = (*(report[part] for part in _IDENTITY), report["target_key"])
    return any(
        named == (*(target[part] for part in _IDENTITY), target["memory_key"]) for target in revised
    )


def refuse_unresolved(item: str) -> CorrectionRefused:
    return _refused(
        item,
        "resolves names a report that is not among the correction's inputs or the item's "
        "supports, or whose target no revise item of this plan revises",
        "report_not_resolved_by_plan",
    )


def stored_item(
    item: Mapping[str, Any], target: Mapping[str, Any], references: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """An item as the plan stores it: `target` as the server read it and the
    `references` in place of the citations."""
    return {
        "item": item["item"],
        "action": item["action"],
        "target": dict(target),
        "value": item["value"],
        "citations": [dict(r) for r in references],
        "conflicting": list(item["conflicting"]),
        "supports": list(item["supports"]),
        "resolves": list(item["resolves"]),
    }


def canonical(items: Sequence[Mapping[str, Any]]) -> str:
    """The text the plan is stored as and hashed over: JSON with sorted keys and no
    spaces, the items in their order. Refuses a value that holds text which is not
    UTF-8, and references past what one row stores."""
    text = json.dumps(list(items), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise CorrectionRefused("a value holds text that is not UTF-8") from None
    held = json.dumps(
        [r for item in items for r in item["citations"]],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if len(held.encode("utf-8")) > citation_pointer.MAX_STORED_BYTES:
        raise _references_too_large()
    return text


def plan_sha256(text: str) -> str:
    """The plan's hash: SHA-256, in hex, of the UTF-8 bytes of its `canonical` text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stored_items(plan: str) -> list[dict[str, Any]]:
    """The items of a stored `plan` column; none for a correction with no plan."""
    items: list[dict[str, Any]] = json.loads(plan) if plan else []
    return items


def references(item: Mapping[str, Any], namespace: str) -> list[dict[str, Any]]:
    """The references a stored item holds, each held as untrusted text to the form the
    reference builder reads; none for an item that cites nothing or holds another shape.
    Their size was held by `canonical` on the text the row stores."""
    return citation_pointer.listed(item.get("citations"), namespace)


def _cited(references: Sequence[Mapping[str, Any]]) -> set[tuple[str, str, int]]:
    return {(str(r["namespace"]), str(r["key"]), int(r["version"])) for r in references}


def _asked_target(item: Mapping[str, Any]) -> tuple[Any, ...]:
    """What a request states of its target: for a `revise` the id, version and hash;
    for an `add` the identity, key and type."""
    target = item["target"]
    if item["action"] == "revise":
        return (target["memory_id"], int(target["version"]), target["content_sha256"])
    return (*(target[part] for part in _IDENTITY), target["memory_key"], target["memory_type"])


def same_plan(
    stored: Sequence[Mapping[str, Any]],
    asked: Sequence[Mapping[str, Any]],
    cited: Sequence[Sequence[tuple[str, str, int]]],
) -> bool:
    """Whether `asked`, a plan as its request states it, is the plan `stored`: the item
    names, actions, targets, values, `conflicting`, `supports` and `resolves` in order,
    and per item the set of cited `(namespace, key, version)`, which `cited` holds for
    the request."""
    if len(stored) != len(asked):
        return False
    for kept, item, named in zip(stored, asked, cited, strict=True):
        fields = ("item", "action", "value", "conflicting", "supports", "resolves")
        if any(kept[f] != item[f] for f in fields):
            return False
        if _asked_target(kept) != _asked_target(item) or _cited(kept["citations"]) != set(named):
            return False
    return True


def readers(target: Mapping[str, Any]) -> str:
    """Who reads the row an item changes: `namespace` for a row of the namespace-wide
    scope, `user` for one stored for a user or a session."""
    shared = target["user_id"] == "-" and target["session_id"] == "-"
    return "namespace" if shared else "user"


def named_refs(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """Every supporting and conflicting reference of the items as it is read: a
    document without its `@<revision>`."""
    return [read_ref(ref)[0] for item in items for ref in (*item["supports"], *item["conflicting"])]
