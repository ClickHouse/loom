"""A correction's change plan: checked when it is submitted, served to each reader.

`knowledge.corrections.close` with `awaiting_review` submits a plan. `asked` holds the
body's rules and `checked` runs the checks under the author's token, in order: each
target at its named version, shared documents only for a namespace-wide item, one quote
check for every citation, the support rule and the references, the reports to resolve,
and a dry run of the write each item becomes. Any refusal names the item and stores
nothing. What `checked` answers is what the correction's row stores: each item with a
reference to every cited document revision in place of its citations, never a quote.

`served` is the plan as one reader reads it now: the target row's content, each stored
token checked again with the passage around its quote, and which references the reader
may be told, all under the reader's token and none of it stored. Rules live in
`server.knowledge.domain.correction_plan` (docs/architecture/corrections.md).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from typing import Any, NamedTuple

from fastapi import HTTPException

from server.core.errors import LoomServerError, PreconditionFailedError, ValidationError
from server.core.hashing import served_content_sha256
from server.knowledge.api.models_citations import MAX_CITATIONS, Citation
from server.knowledge.api.models_corrections import CorrectionPlanItem
from server.knowledge.app import citation_passage, report_refs
from server.knowledge.app import citations as citations_app
from server.knowledge.domain import citation_pointer
from server.knowledge.domain import correction_plan as rules
from server.knowledge.domain.corrections import CorrectionRefused, read_ref, split_ref
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemorySetInput
from server.memory.domain.proposal_review import pending_review
from server.observability.budget_shape import note_budget_shape

# The shape of a `close` that submits a plan and of a `get` that serves one
# (`OP_SHAPE_BUDGETS_P99_MS`): each adds one quote check of at most 50 citations.
PLAN_SHAPE = "plan"


class Asked(NamedTuple):
    """A plan as its request states it: each item as a mapping, the citations of each
    item, and the resolved namespace of each of those."""

    items: list[dict[str, Any]]
    citations: list[list[Citation]]
    namespaces: list[list[str]]

    def cited(self) -> list[list[tuple[str, str, int]]]:
        """Per item, the `(namespace, key, version)` each citation names."""
        return [
            [(ns, c.ref.key, c.ref.version) for c, ns in zip(cited, names, strict=True)]
            for cited, names in zip(self.citations, self.namespaces, strict=True)
        ]


class Submitted(NamedTuple):
    """A plan that passed every check: the text the row stores for it, the number of its
    items, the persons it rests on (the filer of each report it names, the user of each
    record it names and of each target) and the reports it names."""

    plan: str
    items: int
    people: set[str]
    report_ids: list[str]


def _refused(e: CorrectionRefused, **named: Any) -> ValidationError:
    """The 422 of a plan the rules refuse, with the rule's reason code when it has one
    and what `named` adds to the refusal."""
    return ValidationError(str(e), **({"reason": e.reason} if e.reason else {}), **named)


def asked(org: str, namespace: str, plan: Sequence[CorrectionPlanItem]) -> Asked:
    """The plan of a request, held to the rules its body alone decides: the items'
    names, targets and references, the citation and namespace bounds, and a quote on
    every citation. No read."""
    items = [item.model_dump(mode="json", exclude={"citations"}) for item in plan]
    cited = [list(item.citations) for item in plan]
    for item, of_item in zip(items, cited, strict=True):
        item["citations"] = of_item
        for n, citation in enumerate(of_item):
            if citation.recheck or not citation.quote:
                raise ValidationError(
                    f"item {item['item']!r}: citations[{n}] sends `quote`, the quoted words",
                    item=item["item"],
                    index=n,
                )
    try:
        rules.check_items(items, MAX_CITATIONS)
        rules.check_keys(c.ref.key for of_item in cited for c in of_item)
        namespaces = [citations_app.cited_namespaces(org, namespace, c) for c in cited]
        rules.check_namespaces(namespace, namespaces, citations_app.MAX_NAMESPACES)
    except CorrectionRefused as e:
        raise _refused(e) from e
    return Asked(items, cited, namespaces)


async def _each[T](reads: Sequence[Callable[[], Awaitable[T]]]) -> list[T]:
    """The answers of `reads`, in order, with at most `report_refs.READS_AT_ONCE` open."""
    gate = asyncio.Semaphore(report_refs.READS_AT_ONCE)

    async def one(read: Callable[[], Awaitable[T]]) -> T:
        async with gate:
            return await read()

    return list(await asyncio.gather(*(one(read) for read in reads)))


def _gone(item: str, reason: str, message: str) -> PreconditionFailedError:
    return PreconditionFailedError(f"item {item!r}: {message}", reason=reason, item=item)


async def _target(row: Mapping[str, Any], item: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
    """Check 1. (the target as the plan stores it, the row a `revise` changes or None
    for an `add`), read under the caller's token. A row that is absent, in another
    namespace or not the caller's to read is one answer."""
    from server.memory.app.handlers import live_row_by_id, readable_version

    org, namespace, name, target = row["org"], row["namespace"], item["item"], item["target"]
    if item["action"] == "add":
        scope = {part: target[part] for part in ("agent", "user_id", "session_id")}
        key = MemoryGetInput(org=org, namespace=namespace, memory_key=target["memory_key"], **scope)
        if await readable_version(key, exact=True) is not None:
            raise _gone(name, "key_holds_row", "the key holds a row; revise it instead")
        fresh = {"memory_id": "", "version": 0, "content_sha256": ""}
        return {
            **fresh,
            "memory_key": key.memory_key,
            "memory_type": target["memory_type"],
            **scope,
        }, None
    found = await live_row_by_id(org, namespace, target["memory_id"])
    if found is None:
        raise _gone(name, "target_not_found", "no memory row you can read has this id")
    sha = served_content_sha256(found.value)
    if (int(found.version or 0), sha) != (int(target["version"]), target["content_sha256"]):
        raise _gone(name, "target_changed", "the row is at another version; read it again")
    if pending_review(found):
        raise _gone(name, "target_not_served", "the row is a proposal that awaits review")
    try:
        rules.check_type(name, found.memory_type, found.memory_key)
    except CorrectionRefused as e:
        raise _refused(e, item=name) from e
    if served_content_sha256(item["value"]) == sha:
        raise ValidationError(
            f"item {name!r}: the value is what the row holds", reason="no_change", item=name
        )
    kept = {"memory_id": target["memory_id"], "version": int(target["version"])}
    return {
        **kept,
        "content_sha256": sha,
        "memory_key": found.memory_key,
        "memory_type": found.memory_type,
        "agent": found.agent,
        "user_id": found.user_id,
        "session_id": found.session_id,
    }, found


async def _refuse_unshared(
    row: Mapping[str, Any], plan: Asked, targets: Sequence[Mapping[str, Any]]
) -> None:
    """Check 2. An item every reader of the namespace reads cites only the namespace's
    own shared documents."""
    for item, cited, target in zip(plan.items, plan.citations, targets, strict=True):
        if rules.readers(target) != "namespace" or not cited:
            continue
        n = await citations_app.first_unshared(row["org"], row["namespace"], cited)
        if n is not None:
            raise ValidationError(
                f"item {item['item']!r}: citations[{n}]: an item for the whole namespace "
                "cites only the namespace's own shared documents",
                reason="citation_not_shared",
                item=item["item"],
                index=n,
            )


async def _references(row: Mapping[str, Any], plan: Asked) -> list[list[dict[str, Any]]]:
    """Check 3. The references each item keeps, from one quote check of every citation
    of the plan under the caller's token. A citation the check could not compare
    refuses the plan with the check's reason; one whose words are not in the cited
    revision is counted on its reference."""
    every = [c for cited in plan.citations for c in cited]
    answers = (
        (await citations_app.check_citations(row["org"], row["namespace"], every)).citations
        if every
        else []
    )
    kept, at = [], 0
    for item, cited, namespaces in zip(plan.items, plan.citations, plan.namespaces, strict=True):
        own = answers[at : at + len(cited)]
        at += len(cited)
        for n, answer in enumerate(own):
            if answer.verdict == "unchecked":
                raise ValidationError(
                    f"item {item['item']!r}: citations[{n}] could not be checked: {answer.reason}",
                    reason="citation_unchecked",
                    check_reason=answer.reason,
                    item=item["item"],
                    index=n,
                )
        kept.append(citation_pointer.build(cited, own, namespaces))
    return kept


async def _supported(
    row: Mapping[str, Any],
    plan: Asked,
    references: Sequence[Sequence[Mapping[str, Any]]],
    *,
    admin: bool,
    person: str | None,
) -> set[str]:
    """Check 4. Every supporting and conflicting reference is read under the caller's
    token, and each item rests on a found quote or a report. Answers the persons the
    records read belong to. A reference that is absent and one the caller may not read
    refuse the plan with one answer."""
    named = list(dict.fromkeys(rules.named_refs(plan.items)))
    found = await report_refs.read_each(dict(row), named, admin=admin, person=person)
    reads = dict(zip(named, found, strict=True))
    for item, kept in zip(plan.items, references, strict=True):
        for field in ("supports", "conflicting"):
            for n, ref in enumerate(item[field]):
                if reads[read_ref(ref)[0]] is None:
                    raise ValidationError(
                        f"item {item['item']!r}: {field}[{n}] was not found",
                        reason="reference_not_found",
                        item=item["item"],
                        field=field,
                        index=n,
                    )
        try:
            rules.check_supported(item["item"], kept, item["supports"])
        except CorrectionRefused as e:
            raise _refused(e, item=item["item"]) from e
    return {read.person for read in reads.values() if read is not None}


async def _resolved(
    row: Mapping[str, Any],
    plan: Asked,
    targets: Sequence[Mapping[str, Any]],
    *,
    admin: bool,
    person: str | None,
) -> set[str]:
    """Check 5. Each report an item resolves is among the correction's inputs or the
    item's supports, and is about a row a `revise` item of the plan revises. Answers
    the reports' filers. A report the caller cannot read resolves nothing."""
    opened_on = set(rules.report_ids([i["ref"] for i in json.loads(row["inputs"])]))
    wanted = list(dict.fromkeys(ident for item in plan.items for ident in item["resolves"]))
    reports = await report_refs.readable_reports(
        row["org"], row["namespace"], wanted, admin=admin, person=person
    )
    revised = [t for item, t in zip(plan.items, targets, strict=True) if item["action"] == "revise"]
    for item in plan.items:
        allowed = opened_on | set(rules.report_ids(item["supports"]))
        for ident in item["resolves"]:
            report = reports.get(ident)
            if ident not in allowed or report is None or not rules.resolves(report, revised):
                refusal = rules.refuse_unresolved(item["item"])
                raise ValidationError(str(refusal), reason=refusal.reason, item=item["item"])
    return {str(report["reporter"]) for report in reports.values()}


def item_write(
    correction: Mapping[str, Any], item: Mapping[str, Any], row: Any, *, dry_run: bool
) -> MemorySetInput:
    """The `memory.set` a plan item becomes, in the correction's namespace. `row` is
    the row a `revise` changes as it is read now, None for an `add`. A `revise` writes
    under the row's identity, key and type and carries the row's tags, entities,
    confidence, pin and validity: a `memory.set` on a held key writes the columns its
    input names, and a write that does not pin never replaces a pinned row. It replaces
    only the content the item names. An `add` writes only where the key holds no row."""
    scope = {"org": correction["org"], "namespace": correction["namespace"]}
    target = item["target"]
    if row is None:
        return MemorySetInput(
            **scope,
            agent=target["agent"],
            user_id=target["user_id"],
            session_id=target["session_id"],
            memory_key=target["memory_key"],
            memory_type=target["memory_type"],
            value=item["value"],
            if_match_sha256="absent",
            dry_run=dry_run,
        )
    return MemorySetInput(
        **scope,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        value=item["value"],
        tags=list(row.tags or []),
        entities=list(row.entities or []),
        confidence=float(row.confidence),
        pinned=bool(row.pinned),
        valid_at=row.valid_at,
        valid_to=row.valid_to,
        if_match_sha256=target["content_sha256"],
        dry_run=dry_run,
    )


async def _dry_run(correction: Mapping[str, Any], item: Mapping[str, Any], row: Any) -> None:
    """Check 6. The write the item becomes, judged and not made. A refusal the write
    raises is the plan's, with the write's own status and code and the item's name;
    a text another key already states, and a pinned row close to it, refuse too."""
    from server.memory.app.write import handle_memory_set

    name = item["item"]
    try:
        out = await handle_memory_set(item_write(correction, item, row, dry_run=True))
    except LoomServerError as e:
        e.extra["item"] = name
        raise
    except HTTPException as e:
        if isinstance(e.detail, dict):
            e.detail["item"] = name
        raise
    if out.merged_into_key:
        raise PreconditionFailedError(
            f"item {name!r}: the key {out.merged_into_key!r} already states this",
            reason="already_stated",
            item=name,
            memory_key=out.merged_into_key,
        )
    if out.conflict_verdict == "rejected":
        # A dry run answers as a verdict the refusal the write raises.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PINNED_CONFLICT",
                "message": f"item {name!r}: a pinned row holds or is close to this value",
                "item": name,
            },
        )


async def checked(
    row: Mapping[str, Any], plan: Asked, *, admin: bool, person: str | None
) -> Submitted:
    """The plan as the correction `row` stores it, once every check passed under the
    caller's token. `admin` and `person` are the caller's, as `report_refs` takes them.
    Raises the first refusal, in the order of the checks; nothing is written here."""
    found = await _each([partial(_target, row, item) for item in plan.items])
    targets = [target for target, _ in found]
    await _refuse_unshared(row, plan, targets)
    references = await _references(row, plan)
    people = await _supported(row, plan, references, admin=admin, person=person)
    people |= await _resolved(row, plan, targets, admin=admin, person=person)
    people |= {target["user_id"] for target in targets}
    stored = [
        rules.stored_item(item, target, kept)
        for item, target, kept in zip(plan.items, targets, references, strict=True)
    ]
    try:
        text = rules.canonical(stored)
    except CorrectionRefused as e:
        raise _refused(e) from e
    await _each(
        [partial(_dry_run, row, item, at) for item, (_, at) in zip(stored, found, strict=True)]
    )
    note_budget_shape(PLAN_SHAPE)
    reports = rules.report_ids([ref for item in plan.items for ref in item["supports"]])
    reports += [ident for item in plan.items for ident in item["resolves"]]
    return Submitted(text, len(stored), people, list(dict.fromkeys(reports)))


def _citations(
    references: Sequence[Mapping[str, Any]], checks: Sequence[citation_passage.Passage]
) -> list[dict[str, Any]]:
    """An item's citations as one reader is served them: one entry per stored token
    with its verdict now, then one per citation that was counted as missed. A document
    is named only when the reader's check read its head: every token of the reference
    read `found`, `not_in_cited_revision`, or `unchecked` as `superseded` or
    `too_large`. A reference with no token names none."""
    entries: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    rest = iter(checks)
    for reference in references:
        own = [next(rest) for _ in reference["recheck"]]
        named = bool(own) and all(citation_pointer.read_head(check.answer) for check in own)
        where = {
            part: reference[part] if named else None for part in ("namespace", "key", "version")
        }
        entries += [
            {
                **where,
                "verdict": check.answer.verdict,
                "reason": check.answer.reason,
                "passage": check.passage,
                "quote_spans": check.quote_spans,
            }
            for check in own
        ]
        missed += [{**where, "verdict": "not_in_cited_revision", "reason": ""}] * int(
            reference["missed"]
        )
    return entries + missed


async def _existing(
    row: Mapping[str, Any], item: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, bool | None]:
    """(what the row a `revise` changes holds now, whether the target moved), as the
    reader reads it: `memory.get_by_id`'s own read, so its receipt and its audit of a
    sensitive read apply. A row the reader cannot read and one that is gone are both
    (None, None). An `add` has no row: its second value is whether the key holds one
    now."""
    from server.memory.app.handlers import handle_memory_get_by_id, readable_version

    org, namespace, target = row["org"], row["namespace"], item["target"]
    if item["action"] == "add":
        key = MemoryGetInput(
            org=org,
            namespace=namespace,
            agent=target["agent"],
            user_id=target["user_id"],
            session_id=target["session_id"],
            memory_key=target["memory_key"],
        )
        return None, await readable_version(key, exact=True) is not None
    out = await handle_memory_get_by_id(MemoryGetByIdInput(org=org, memory_id=target["memory_id"]))
    if not out.found or out.namespace != namespace:
        return None, None
    at = (int(out.version or 0), out.content_sha256)
    current = {"value": out.value, "version": at[0], "content_sha256": at[1]}
    return current, at != (int(target["version"]), target["content_sha256"])


def _reference(ref: str, now: Mapping[str, int | None]) -> dict[str, Any]:
    """A supporting or conflicting reference as one reader is served it: named only
    where that reader reads the record now."""
    readable = now.get(read_ref(ref)[0]) is not None
    return {"ref": ref if readable else None, "kind": split_ref(ref)[0], "readable": readable}


async def served(
    row: Mapping[str, Any], items: Sequence[Mapping[str, Any]], now: Mapping[str, int | None]
) -> list[dict[str, Any]]:
    """The stored `items` of the correction `row` as the current principal is served
    them. One quote check answers every stored token of the plan, with its passage;
    each target is read as `memory.get_by_id` reads it; `now` holds, for each
    supporting and conflicting reference as it is read, its revision for this reader or
    None. Nothing here is stored."""
    org, namespace = row["org"], row["namespace"]
    held = [rules.references(item, namespace) for item in items]
    checks = await citation_passage.passages(org, namespace, [r for refs in held for r in refs])
    existing = await _each([partial(_existing, row, item) for item in items])
    note_budget_shape(PLAN_SHAPE)
    out, at = [], 0
    for item, references, (current, changed) in zip(items, held, existing, strict=True):
        tokens = sum(len(r["recheck"]) for r in references)
        own = checks[at : at + tokens]
        at += tokens
        counts = citation_pointer.summarize(references, [check.answer for check in own])
        target = item["target"]
        revises = item["action"] == "revise"
        out.append(
            {
                "item": item["item"],
                "action": item["action"],
                "target": target,
                "proposed": item["value"],
                "existing": current,
                "target_changed": changed,
                "citations": _citations(references, own),
                "verdict_counts": counts["verdict_counts"],
                "reason_counts": counts["reason_counts"],
                "note": citations_app.NOTE,
                "supports": [_reference(ref, now) for ref in item["supports"]],
                "conflicting": [_reference(ref, now) for ref in item["conflicting"]],
                "resolves": item["resolves"],
                "readers": rules.readers(target),
                "affects": [
                    {
                        "kind": "memory",
                        "memory_id": target["memory_id"],
                        "memory_key": target["memory_key"],
                        "version_text": str(target["version"]) if revises else "",
                    }
                ],
            }
        )
    return out
